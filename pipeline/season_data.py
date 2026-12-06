"""
Builds the training table for the match-outcome neural net: every official qualification match,
2016-2026 except 2021.

    python -m pipeline.season_data

Everything comes from the Statbotics v3 API; TBA isn't needed. Each /v3/matches object holds the alliances,
the result (scores, winner, bonus RP flags) and pre_epas: every team's EPA from before that match was played.
Matches are paged 1000 per request. Statbotics' CSV archive stops in early 2024, so it can't cover 2024-2026.

Writes:
    data/processed/season_matches.parquet  one row per match, features z-scored within their season
    data/processed/season_norms.json       {season: {feature: {"mean", "std"}}} used for that z-scoring, to
                                           normalize live data the same way. std is the population std
                                           (ddof=0, NumPy's default). "margin" is the red - blue score margin.

Every raw API response is cached in data/raw/cache/statbotics/ (gzipped), so a rerun makes no API calls.
Delete a cache file to fetch it again.

No leakage: each team's features for a match come only from that team's earlier matches.
"""
#fully made by Claude Code, data processing exclusively, neural net made from this information later
import gzip
import json
import time
from collections import Counter, defaultdict
import numpy as np
import pandas as pd
import requests

from pipeline.paths import CACHE_DIR, PROCESSED_DIR

SEASONS = [year for year in range(2016, 2027) if year != 2021]   # 2021 had no in-person quals so we dont take it into account.
OUTPUT = PROCESSED_DIR / "season_matches.parquet"
NORMS = PROCESSED_DIR / "season_norms.json"

STATBOTICS_URL = "https://api.statbotics.io/v3"
PAGE = 1000   # the most Statbotics list endpoints return per request

#Statbotics' event list has no offseason or preseason events; this keeps it that way if that changes
OFFICIAL_EVENT_TYPES = {"regional", "district", "district_cmp", "champs_div", "einstein"}

#Match RP = win RP (a tie is 1) + one per bonus RP flag in the result. Checked against TBA: per-match RP
#for 2018-2026, event rankings for 2016-2017 (TBA has no per-match RP before 2018).
WIN_RP = {year: 3 if year >= 2025 else 2 for year in SEASONS}
TIE_RP = 1

# Statbotics pre_epas field -> our feature name
EPA_FIELDS = {"epa": "epa", "auto_epa": "epa_auto", "teleop_epa": "epa_teleop", "endgame_epa": "epa_endgame"}
FEATURES = [*EPA_FIELDS.values(), "epa_trend", "matches_played", "rp_per_match"]
SLOTS = ["red1", "red2", "red3", "blue1", "blue2", "blue3"]

session = requests.Session()

# ── Fetching ──────────────────────────────────────────────────────────────────

def fetch(url, cache_name, params=None):
    """
    GET a JSON response, cached as data/raw/cache/<cache_name>.json.gz.
    Retries rate limits, server errors and dropped connections with a growing wait. Failures are never cached.
    """
    path = CACHE_DIR / f"{cache_name}.json.gz"
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)

    for attempt in range(6):
        try:
            response = session.get(url, params=params, timeout=120)
            if response.status_code == 200:
                break
            if response.status_code != 429 and response.status_code < 500:
                response.raise_for_status()
            problem = response.status_code
        except (requests.ConnectionError, requests.Timeout) as error:
            problem = type(error).__name__
        wait = 5 * 2 ** attempt
        print(f"  {problem} on {cache_name}, retrying in {wait}s")
        time.sleep(wait)
    else:
        raise RuntimeError(f"Gave up on {cache_name} after repeated {problem} errors. Rerun later; "
                           "everything fetched so far is cached.")

    data = response.json()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with gzip.open(temp, "wt", encoding="utf-8") as f:
        json.dump(data, f)
    temp.replace(path)   # a crash mid-write never leaves a half-written cache file
    time.sleep(1.0)      # their docs ask to be nice to the servers
    return data


def fetch_season(endpoint, year, **params):
    """Every result of a Statbotics list endpoint (events, matches) for one season, paged in key order."""
    results, offset = [], 0
    while True:
        page = fetch(f"{STATBOTICS_URL}/{endpoint}", f"statbotics/{endpoint}_{year}_{offset}",
                     params={**params, "year": year, "metric": "key", "ascending": "true",
                             "limit": PAGE, "offset": offset})
        results += page
        if len(page) < PAGE:
            return results
        offset += PAGE


# ── Building ──────────────────────────────────────────────────────────────────

def match_rp(match, color):
    """Ranking points an alliance earned in a qual match, before DQs."""
    result = match["result"]
    rp = WIN_RP[match["year"]] if result["winner"] == color else TIE_RP if result["winner"] == "tie" else 0
    return rp + sum(bool(result.get(f"{color}_rp_{i}")) for i in (1, 2, 3))


def event_rows(event, matches):
    """
    One row per played qual match at an event. Teams' features come from their earlier quals here,
    and each match is added to the teams' history only after its own row is complete.
    """
    played = [m for m in matches
              if m["status"] == "Completed"
              and m["result"]["red_score"] is not None and m["result"]["blue_score"] is not None
              and len(m["alliances"]["red"]["team_keys"]) == 3 and len(m["alliances"]["blue"]["team_keys"]) == 3]
    played.sort(key=lambda m: m["match_number"])

    # team -> EPA before its first match here, quals played, RP earned, matches that count for RP
    history = {}
    rows = []
    for match in played:
        result = match["result"]
        row = {
            "match_key":   match["key"],
            "season":      match["year"],
            "event":       event,
            "week":        match["week"],
            "winner":      result["winner"],   # "red", "blue" or "tie"
            "margin":      result["red_score"] - result["blue_score"],
            "has_epa":     True,
        }
        pre_epas = match.get("pre_epas") or {}

        for color in ["red", "blue"]:
            for position, team in enumerate(match["alliances"][color]["team_keys"], start=1):
                team = str(team)
                slot = f"{color}{position}"
                past = history.setdefault(team, {"start_epa": None, "played": 0, "rp": 0, "rp_matches": 0})
                epa = pre_epas.get(team) or {}
                if epa.get("epa") is None:
                    row["has_epa"] = False

                row[slot] = int(team)
                for field, name in EPA_FIELDS.items():
                    row[f"{slot}_{name}"] = epa.get(field)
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
            alliance = match["alliances"][color]
            surrogates = {str(team) for team in alliance["surrogate_team_keys"]}
            dqs = {str(team) for team in alliance["dq_team_keys"]}
            rp = match_rp(match, color)
            for team in map(str, alliance["team_keys"]):
                past = history[team]
                past["played"] += 1
                if team in surrogates:
                    continue
                past["rp"] += 0 if team in dqs else rp
                past["rp_matches"] += 1
    return rows


def zscore_by_season(df):
    """
    (value - season mean) / season std for every feature and the margin. Returns the z-scored table and the
    {season: {feature: {"mean", "std"}}} it used. A feature's stats pool all six slots, so every team in every
    match of the season counts, and a team's z-score doesn't depend on its driver station.
    """
    df = df.copy()
    feature_columns = [f"{slot}_{feature}" for slot in SLOTS for feature in FEATURES]
    df[feature_columns] = df[feature_columns].astype(float)   # matches_played arrives as int
    norms = {}
    for season, group in df.groupby("season"):
        season_norms = norms[str(season)] = {}
        for feature in FEATURES:
            columns = [f"{slot}_{feature}" for slot in SLOTS]
            values = group[columns].to_numpy(dtype=float)
            mean, std = float(np.nanmean(values)), float(np.nanstd(values)) or 1.0
            df.loc[group.index, columns] = (values - mean) / std
            season_norms[feature] = {"mean": mean, "std": std}
        margin = group["margin"].to_numpy(dtype=float)
        mean, std = float(margin.mean()), float(margin.std())
        df.loc[group.index, "margin_z"] = (margin - mean) / std
        season_norms["margin"] = {"mean": mean, "std": std}

    # A team's first match has no RP yet. 0 is the season average, and matches_played tells the net why.
    rp_columns = [f"{slot}_rp_per_match" for slot in SLOTS]
    df[rp_columns] = df[rp_columns].fillna(0.0)
    return df, norms


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    rows = []
    for year in SEASONS:
        events = {e["key"]: e for e in fetch_season("events", year) if e["type"] in OFFICIAL_EVENT_TYPES}
        by_event = defaultdict(list)
        for match in fetch_season("matches", year, elim="false"):
            if match["event"] in events:
                by_event[match["event"]].append(match)

        year_rows = [row for event in sorted(by_event) for row in event_rows(event, by_event[event])]
        rows += year_rows

        # Statbotics' own qual count per event catches a page that went missing
        counts = Counter(row["event"] for row in year_rows)
        short = sorted(key for key, e in events.items() if counts[key] < (e.get("qual_matches") or 0))
        print(f"Statbotics {year}: {len(year_rows)} played quals at {len(counts)}/{len(events)} official events"
              + (f"; {len(short)} events have fewer than Statbotics' qual count: {', '.join(short[:5])}"
                 if short else ""))

    df = pd.DataFrame(rows)
    played = len(df)
    no_epa = ~df["has_epa"]
    ties = df["winner"] == "tie"
    df = df[~no_epa & ~ties]
    print(f"\n{played} played qual matches. Dropped {int(no_epa.sum())} missing a Statbotics EPA "
          f"and {int((ties & ~no_epa).sum())} ties.")

    df["red_won"] = (df["winner"] == "red").astype(int)
    df["week"] = df["week"].astype(int)
    df, norms = zscore_by_season(df)

    columns = ["match_key", "season", "event", "week",
               *[column for slot in SLOTS for column in [slot, *(f"{slot}_{feature}" for feature in FEATURES)]],
               "red_won", "margin_z"]
    # Rows were built in play order within each event, and a stable sort keeps that (qm2 before qm10)
    df = df[columns].sort_values(["season", "week"], kind="stable").reset_index(drop=True)

    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
    df.to_parquet(OUTPUT, index=False)
    NORMS.write_text(json.dumps(norms, indent=2))
    print(f"Wrote {OUTPUT} ({len(df)} matches, {len(columns)} columns) and {NORMS}\n")

    summary = df.groupby("season").agg(matches=("red_won", "size"), red_won=("red_won", "mean"))
    summary["red_won"] = (summary["red_won"] * 100).round(1).astype(str) + "%"
    print(summary.to_string())
    print(f"All seasons: {len(df)} matches, red won {df['red_won'].mean():.1%}")


if __name__ == "__main__":
    main()
