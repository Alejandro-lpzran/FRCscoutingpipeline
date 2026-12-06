"""
Builds the training table for the match-outcome neural net: every official qualification match, 2022-2026.

    python -m pipeline.season_data

Writes data/processed/season_matches.parquet, one row per match. Alliances, scores, winner and RP come
from TBA. Pre-match EPA comes from Statbotics: each /v3/matches object has a pre_epas field holding every
team's EPA from before that match was played.

Every raw API response is cached in data/raw/cache/ (gzipped), so a rerun makes no API calls.
Delete a cache file to fetch it again.

No leakage: each team's features for a match come only from that team's earlier matches.
"""
import gzip
import json
import os
import time

import numpy as np
import pandas as pd
import requests
from dotenv import load_dotenv

from pipeline.paths import CACHE_DIR, PROCESSED_DIR

load_dotenv()

SEASONS = range(2022, 2027)
OUTPUT = PROCESSED_DIR / "season_matches.parquet"

TBA_URL = "https://www.thebluealliance.com/api/v3"
STATBOTICS_URL = "https://api.statbotics.io/v3"
STATBOTICS_PAGE = 1000   # the most /v3/matches returns per request

# Regional, district, district champs, champs division, Einstein, district champs division.
# Offseason and preseason events are left out: Statbotics doesn't rate them and their rules vary.
OFFICIAL_EVENT_TYPES = {0, 1, 2, 3, 4, 5}

# Statbotics pre_epas field -> our feature name
EPA_FIELDS = {"epa": "epa", "auto_epa": "epa_auto", "teleop_epa": "epa_teleop", "endgame_epa": "epa_endgame"}
FEATURES = [*EPA_FIELDS.values(), "epa_trend", "matches_played", "rp_per_match"]
SLOTS = ["red1", "red2", "red3", "blue1", "blue2", "blue3"]

tba = requests.Session()
tba.headers["X-TBA-Auth-Key"] = os.getenv("TBAKEY")
statbotics = requests.Session()


# ── Fetching ──────────────────────────────────────────────────────────────────

def fetch(session, url, cache_name, params=None, pause=0.0):
    """
    GET a JSON response, cached as data/raw/cache/<cache_name>.json.gz.
    Retries rate limits and server errors with a growing wait. Failed responses are never cached.
    """
    path = CACHE_DIR / f"{cache_name}.json.gz"
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)

    for attempt in range(6):
        response = session.get(url, params=params, timeout=60)
        if response.status_code == 200:
            break
        if response.status_code != 429 and response.status_code < 500:
            response.raise_for_status()
        wait = 5 * 2 ** attempt
        print(f"  {response.status_code} from {url}, retrying in {wait}s")
        time.sleep(wait)
    else:
        raise RuntimeError(f"Gave up on {url} after repeated {response.status_code} errors. Rerun later; "
                           "everything fetched so far is cached.")

    data = response.json()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with gzip.open(temp, "wt", encoding="utf-8") as f:
        json.dump(data, f)
    temp.replace(path)   # a crash mid-write never leaves a half-written cache file
    time.sleep(pause)
    return data


def tba_events(year):
    events = fetch(tba, f"{TBA_URL}/events/{year}/simple", f"tba/events_{year}")
    return sorted(e["key"] for e in events if e["event_type"] in OFFICIAL_EVENT_TYPES)


def tba_matches(event):
    return fetch(tba, f"{TBA_URL}/event/{event}/matches", f"tba/matches_{event}")


def statbotics_season(year):
    """
    Pre-match EPAs and weeks for every qual match in a season, paged from /v3/matches.
    Returns ({match_key: {team: {feature: value}}}, {match_key: week}).
    """
    epas, weeks, offset = {}, {}, 0
    while True:
        page = fetch(statbotics, f"{STATBOTICS_URL}/matches", f"statbotics/matches_{year}_{offset}",
                     params={"year": year, "elim": "false", "metric": "key", "ascending": "true",
                             "limit": STATBOTICS_PAGE, "offset": offset},
                     pause=1.0)   # their docs ask to be nice to the servers
        for match in page:
            weeks[match["key"]] = match.get("week")
            epas[match["key"]] = {
                str(team): {name: values.get(field) for field, name in EPA_FIELDS.items()}
                for team, values in (match.get("pre_epas") or {}).items()
            }
        if len(page) < STATBOTICS_PAGE:
            break
        offset += STATBOTICS_PAGE

    if weeks and not any(epas.values()):
        raise RuntimeError(f"Statbotics returned {len(weeks)} matches for {year} but none have pre_epas. "
                           "The API may have changed; check https://api.statbotics.io/docs")
    return epas, weeks


# ── Building ──────────────────────────────────────────────────────────────────

def event_rows(event, matches, epas, weeks):
    """
    One row per played qual match at an event. Teams' features come from their earlier quals here,
    and each match is added to the teams' history only after its own row is complete.
    """
    played = [m for m in matches
              if m["comp_level"] == "qm"
              and m["alliances"]["red"]["score"] >= 0 and m["alliances"]["blue"]["score"] >= 0
              and len(m["alliances"]["red"]["team_keys"]) == 3 and len(m["alliances"]["blue"]["team_keys"]) == 3]
    played.sort(key=lambda m: m["match_number"])

    # team -> EPA before its first match here, quals played, RP earned, matches that count for RP
    history = {}
    rows = []
    for match in played:
        alliances = match["alliances"]
        row = {
            "match_key":   match["key"],
            "season":      int(match["key"][:4]),
            "event":       event,
            "week":        weeks.get(match["key"]),
            "winner":      match["winning_alliance"],   # "" for a tie
            "margin":      alliances["red"]["score"] - alliances["blue"]["score"],
            "has_epa":     match["key"] in epas,
        }
        match_epas = epas.get(match["key"], {})

        for color in ["red", "blue"]:
            for position, key in enumerate(alliances[color]["team_keys"], start=1):
                team = key.removeprefix("frc")
                slot = f"{color}{position}"
                past = history.setdefault(team, {"start_epa": None, "played": 0, "rp": 0.0, "rp_matches": 0})
                epa = match_epas.get(team, {})
                if epa.get("epa") is None:
                    row["has_epa"] = False

                row[slot] = int(team)
                for name in EPA_FIELDS.values():
                    row[f"{slot}_{name}"] = epa.get(name)
                if past["start_epa"] is None:
                    past["start_epa"] = epa.get("epa")
                row[f"{slot}_epa_trend"] = (epa["epa"] - past["start_epa"]
                                            if epa.get("epa") is not None and past["start_epa"] is not None else None)
                row[f"{slot}_matches_played"] = past["played"]
                row[f"{slot}_rp_per_match"] = past["rp"] / past["rp_matches"] if past["rp_matches"] else None
        rows.append(row)

        # Now that this match's row is built, it counts as history for the next ones.
        # Surrogate matches don't count toward ranking RP, and a DQ'd team earns 0 RP.
        for color in ["red", "blue"]:
            rp = ((match.get("score_breakdown") or {}).get(color) or {}).get("rp")
            for key in alliances[color]["team_keys"]:
                past = history[key.removeprefix("frc")]
                past["played"] += 1
                if rp is None or key in alliances[color].get("surrogate_team_keys", []):
                    continue
                past["rp"] += 0 if key in alliances[color].get("dq_team_keys", []) else rp
                past["rp_matches"] += 1
    return rows


def zscore_by_season(df):
    """
    (value - season mean) / season std for every feature and the margin.
    A feature's stats pool all six slots, so a team's z-score doesn't depend on its driver station.
    """
    df = df.copy()
    feature_columns = [f"{slot}_{feature}" for slot in SLOTS for feature in FEATURES]
    df[feature_columns] = df[feature_columns].astype(float)   # matches_played arrives as int
    for _, group in df.groupby("season"):
        for feature in FEATURES:
            columns = [f"{slot}_{feature}" for slot in SLOTS]
            values = group[columns].to_numpy(dtype=float)
            std = np.nanstd(values)
            df.loc[group.index, columns] = (values - np.nanmean(values)) / (std if std > 0 else 1)
        margin = group["margin"]
        df.loc[group.index, "margin_z"] = (margin - margin.mean()) / margin.std(ddof=0)

    # A team's first match has no RP yet. 0 is the season average, and matches_played tells the net why.
    rp_columns = [f"{slot}_rp_per_match" for slot in SLOTS]
    df[rp_columns] = df[rp_columns].fillna(0.0)
    return df


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    # TBA first, so its cache fills even when Statbotics is down
    events = {}
    for year in SEASONS:
        events[year] = tba_events(year)
        print(f"TBA {year}: {len(events[year])} official events")
        for i, event in enumerate(events[year], start=1):
            tba_matches(event)
            if i % 50 == 0:
                print(f"  {i}/{len(events[year])} events")

    rows = []
    for year in SEASONS:
        epas, weeks = statbotics_season(year)
        print(f"Statbotics {year}: {len(weeks)} qual matches")
        for event in events[year]:
            rows += event_rows(event, tba_matches(event), epas, weeks)

    df = pd.DataFrame(rows)
    played = len(df)
    no_epa = ~df["has_epa"]
    ties = df["winner"] == ""
    df = df[~no_epa & ~ties]
    print(f"\n{played} played qual matches. Dropped {int(no_epa.sum())} missing a Statbotics EPA "
          f"and {int((ties & ~no_epa).sum())} ties.")

    df["red_won"] = (df["winner"] == "red").astype(int)
    df["week"] = df["week"].astype(int)
    df = zscore_by_season(df)

    columns = ["match_key", "season", "event", "week", *SLOTS,
               *[f"{slot}_{feature}" for slot in SLOTS for feature in FEATURES], "red_won", "margin_z"]
    # Rows were built in play order within each event, and a stable sort keeps that (qm2 before qm10)
    df = df[columns].sort_values(["season", "week"], kind="stable").reset_index(drop=True)

    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
    df.to_parquet(OUTPUT, index=False)
    print(f"Wrote {OUTPUT} ({len(df)} matches, {len(columns)} columns)\n")

    summary = df.groupby("season").agg(matches=("red_won", "size"), red_won=("red_won", "mean"))
    summary["red_won"] = (summary["red_won"] * 100).round(1).astype(str) + "%"
    print(summary.to_string())
    print(f"All seasons: {len(df)} matches, red won {df['red_won'].mean():.1%}")


if __name__ == "__main__":
    main()
