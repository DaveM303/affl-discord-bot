"""Balance tool for player development (player_development.py) - not part
of the bot. Takes the database's current players and runs simulated
offseasons, each one:
  1. a preseason for every listed player (develop()), with games played
     from the real last season for the first year, and after that from
     team selection (each team's best 22 by OVR play most games, the next
     few some, the rest none);
  2. everyone a year older;
  3. a national draft of 18-year-olds (--draft-size players, OVRs around
     --draft-ovr), shared between the teams. Like the bot, draftees don't
     develop in the preseason of the offseason they're drafted in - they
     next develop the offseason after their first season;
  4. each team delists its lowest-rated players to stay at its list size.
Then it prints:
  - year by year, the league's average OVR and how many players sit at
    90+, 95+ and 99 - which should stay steady, not drift up or down;
  - the average OVR change by age (their age before the preseason, like a
    manual offseason's numbers);
  - simulated draftees' peak OVR by their draft OVR, and how many of the
    99s came from draftees under 80.

    python sim_preseason.py              # 10 seasons, test database, random seed
    python sim_preseason.py --seasons 40 --seed 3 --draft-size 85 --draft-ovr 75
"""
import argparse
import collections
import random
import sqlite3
import statistics

import player_development as pd

DRAFT_OVR_SD = 4.5
DRAFT_OVR_SPREAD = 9   # draftees' OVRs are kept within this of the average
REGULARS = 22     # per team, play most games
FRINGE = 10       # per team after them, play a few


def load(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    season = c.execute("SELECT season_number, regular_rounds FROM seasons WHERE status IN ('active', 'offseason') "
                       "ORDER BY status LIMIT 1").fetchone()
    players = []
    for pid, age, ovr, team in c.execute(
            """SELECT p.player_id, p.age, p.overall_rating, t.team_name FROM players p JOIN teams t USING (team_id)
               WHERE p.overall_rating IS NOT NULL AND p.age IS NOT NULL"""):
        players.append({"id": pid, "age": age, "ovr": ovr, "team": team})
    games = dict(c.execute(
        """SELECT pms.player_id, COUNT(*) FROM player_match_stats pms JOIN matches m USING (match_id)
           JOIN seasons s USING (season_id) WHERE s.season_number = ? GROUP BY pms.player_id""", (season[0],)))
    return players, games, season[1] or 24


def snapshot(listed):
    ovrs = [p["ovr"] for p in listed]
    return (statistics.mean(ovrs), sum(o >= 90 for o in ovrs), sum(o >= 95 for o in ovrs), sum(o >= 99 for o in ovrs))


def run(db, seasons, seed, draft_size, draft_ovr, quiet=False):
    """Runs the simulation; returns (yearly snapshots, change by age,
    simulated draftees' peaks as (draft OVR, peak) pairs). Prints as it
    goes unless quiet."""
    rng = random.Random(seed)
    out = (lambda *a: None) if quiet else print

    players, real_games, rounds = load(db)
    for p in players:
        p["cap"] = None if p["team"] == "Draft Pool" else pd.established_cap(p["age"], p["ovr"])
        p["luck"] = 0.0
        # The current Draft Pool is this offseason's draft class: no
        # development in year one.
        p["skip"] = p["team"] == "Draft Pool"
    pool = [p for p in players if p["team"] == "Draft Pool"]
    listed = [p for p in players if p["team"] != "Draft Pool"]
    teams = sorted({p["team"] for p in listed})
    list_size = collections.Counter(p["team"] for p in listed)
    # The current Draft Pool is year one's draft class.
    for i, p in enumerate(pool):
        p["team"] = teams[i % len(teams)]
    listed += pool

    out(f"{len(listed)} players, {len(teams)} teams, draft {draft_size}/yr averaging {draft_ovr}, seed {seed}")
    out("year   avg   90+  95+  99")
    snaps = [snapshot(listed)]
    out(f"start {snaps[0][0]:5.1f} " + " ".join(f"{n:>4}" for n in snaps[0][1:]))
    changes = collections.defaultdict(list)   # age before the preseason -> OVR changes
    peaks = {}                                 # simulated draftee id -> [draft OVR, peak]
    next_id = max(p["id"] for p in players) + 1
    for year in range(1, seasons + 1):
        # games played last season
        if year == 1:
            share = {p["id"]: min(1.0, real_games.get(p["id"], 0) / rounds) for p in listed}
        else:
            share = {}
            for team in teams:
                ranked = sorted((p for p in listed if p["team"] == team), key=lambda p: -p["ovr"])
                for i, p in enumerate(ranked):
                    share[p["id"]] = (rng.uniform(0.75, 1.0) if i < REGULARS
                                      else rng.uniform(0.0, 0.4) if i < REGULARS + FRINGE else 0.0)
        for p in listed:
            if p.pop("skip", False):
                p["age"] += 1
                continue
            new, p["luck"] = pd.develop(p["age"] + 1, p["ovr"], share.get(p["id"], 0.0), p["luck"], rng, p["cap"],
                                        pd.decline_start(p["id"]))
            changes[p["age"]].append(new - p["ovr"])
            p["ovr"] = new
            p["age"] += 1
            if p["id"] in peaks:
                peaks[p["id"]][1] = max(peaks[p["id"]][1], new)
        # draft
        low, high = draft_ovr - DRAFT_OVR_SPREAD, draft_ovr + DRAFT_OVR_SPREAD
        for i in range(draft_size):
            ovr = int(max(low, min(high, round(rng.gauss(draft_ovr, DRAFT_OVR_SD)))))
            # Drafted at 18, after this offseason's preseason (so it's the
            # one they skip) - 19 by the next.
            listed.append({"id": next_id, "age": 19, "ovr": ovr, "team": teams[i % len(teams)],
                           "cap": None, "luck": 0.0})
            peaks[next_id] = [ovr, ovr]
            next_id += 1
        # delist down to list size: lowest OVR first, oldest first among ties
        kept = []
        for team in teams:
            ranked = sorted((p for p in listed if p["team"] == team), key=lambda p: (-p["ovr"], p["age"]))
            kept += ranked[:list_size[team]]
        kept_ids = {p["id"] for p in kept}
        for p in listed:
            if p["id"] not in kept_ids:
                peaks.pop(p["id"], None)   # only count draftees who stayed listed
        listed = kept
        snaps.append(snapshot(listed))
        avg, n90, n95, n99 = snaps[-1]
        out(f"{year:>4}  {avg:5.1f} {n90:>4} {n95:>4} {n99:>4}")
    return snaps, changes, list(peaks.values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="affl_bot_test.db")
    parser.add_argument("--seasons", type=int, default=10)
    parser.add_argument("--seed", type=int, help="repeat an earlier run (default: a new random one)")
    parser.add_argument("--draft-size", type=int, default=85)
    parser.add_argument("--draft-ovr", type=float, default=75)
    args = parser.parse_args()
    seed = args.seed if args.seed is not None else random.randrange(1_000_000)
    _, changes, peaks = run(args.db, args.seasons, seed, args.draft_size, args.draft_ovr)

    print("\naverage OVR change by age (age before the preseason):")
    for age in sorted(changes):
        if 18 <= age <= 35 and len(changes[age]) >= 10:
            values = changes[age]
            print(f"  {age}: {statistics.mean(values):+.2f}  ({sum(v < 0 for v in values) / len(values):.0%} drop)")
    print("\nsimulated draftees still listed - peak OVR so far by draft OVR (bottom 10% / median / top 10%):")
    by_draft = collections.defaultdict(list)
    for draft, peak in peaks:
        by_draft[draft].append(peak)
    for draft in sorted(by_draft):
        values = sorted(by_draft[draft])
        if len(values) >= 10:
            print(f"  {draft}: {values[len(values) // 10]} / {values[len(values) // 2]} / "
                  f"{values[len(values) * 9 // 10]}  ({len(values)} players, {sum(v >= 99 for v in values)} reached 99)")
    reached = [d for d, peak in peaks if peak >= 99]
    if reached:
        print(f"99s from draftees under 80: {sum(d < 80 for d in reached)} of {len(reached)}")


if __name__ == "__main__":
    main()
