"""Player development - how a player's OVR changes each preseason. Pure
logic, no discord.py or database (same separation as match_sim.py and
fixture_generator.py): the preseason (commands/preseason.py) and the
balance tool (sim_preseason.py) both call develop().

The age curve copies the league's manual OVR changes from the Season 7-9
offseasons (BASE_GROWTH and DECLINE give their average change at each age,
games boost included), and the yearly spread matches theirs too - except
for when decline starts. Those seasons had some 27-29 year olds dropping;
here each player has their own decline start age (decline_start), spread
over a few years from NO_DROP_BEFORE_AGE, and from it they follow the
manual changes' decline, counted from their first year of it.
As with the manual changes, a player's OVR doesn't affect how much they
change - only the 99 limit does.

There's no hidden rating deciding how good a player becomes: a player's
draft OVR does most of that, because everyone grows at much the same rate,
with a little luck each year.

Each preseason a player:
  - before their decline start age grows: BASE_GROWTH[age] (a lot when
    young, nothing from about 29), a bit more for having played games
    (GAMES_BOOST), plus or minus their luck for the year (GROWTH_SD), so
    there are no huge one-year jumps but careers still differ. They never
    go down;
  - from it declines: DECLINE[year of decline], with a little randomness
    (NOISE_SD) and the odd slump.

Players already in the league when this began (ESTABLISHED_CAP) are the
one exception: each has a cap, estimated from their age and OVR
(established_cap) - so the many mid-20s players there when it started
don't all rise and then fall together.

The numbers are tuned with sim_preseason.py (see that file).
"""
import math
import random

MAX_OVR = 99
MIN_OVR = 40

# --- development ----------------------------------------------------------------

# OVR gained a year by a player with average luck and no games played, by
# the age they turn for the coming season. Set so that, with the games
# boost a typical player of that age gets, the average matches the Season
# 7-9 manual changes (by offseason age, lightly smoothed: 19 +2.41,
# 20 +2.10, 21 +2.10, 22 +1.97, 23 +1.80, 24 +1.59, 25 +0.95, 26 +0.82,
# 27 +0.15).
BASE_GROWTH = {20: 2.32, 21: 2.01, 22: 1.94, 23: 1.67, 24: 1.66, 25: 1.44, 26: 0.86, 27: 0.73, 28: 0.15}
# Planned for later (from LATE_GROWTH_FROM_SEASON's preseason): growth
# tapering off later in a career - the chance of improving at all about
# 88% at 25 (offseason age), 85% at 26, then 50% at 27, 25% at 28 and 10% at
# 29 - with 19-24 year olds growing about 0.2 a year less to keep a
# career's total the same. Held back for now: with the league's current big
# mid-20s group it would push many of them into the high 90s at once.
LATE_BASE_GROWTH = {20: 2.11, 21: 1.8, 22: 1.73, 23: 1.46, 24: 1.45, 25: 1.23, 26: 1.17, 27: 1.05, 28: 0.5,
                    29: 0.25, 30: 0.1}
# The season (the one a preseason's OVRs are for) from which
# LATE_BASE_GROWTH replaces BASE_GROWTH (None = never). Season 17: by then
# the mid-20s group of Season 11 is about 30, so it doesn't add to their
# rise into the high 90s.
LATE_GROWTH_FROM_SEASON = 17
# Extra growth for games played last season: the growth is multiplied by
# 1 + GAMES_BOOST * (share of the season's games played).
GAMES_BOOST = {19: 0.30, 20: 0.30, 21: 0.30, 22: 0.30, 23: 0.30, 24: 0.15, 25: 0.15, 26: 0.15, 27: 0.15}
# Below this age (the age turned) a player's OVR never goes down: they grow
# or hold. It's the earliest decline start age (DECLINE_START).
NO_DROP_BEFORE_AGE = 31
# When each player's decline starts (the age turned) and the share of
# players starting then - so it's spread over a few years rather than
# everyone at once. Fixed per player for their whole career
# (decline_start). By offseason age: 45% start at 30, 80% have by 31, 97% by
# 32, everyone by 33.
DECLINE_START = {31: 0.45, 32: 0.35, 33: 0.17, 34: 0.03}
# A year's luck adds to or takes from that year's growth: GROWTH_SD is
# how far it typically strays (in OVR, before rounding - scaled down when
# the growth itself is under 1, so a player expected to grow 0.2 doesn't
# swing either way). MOMENTUM is how much of last year's luck carries into
# this year's (0 = none, 1 = all - the manual changes had none).
GROWTH_SD = 0.6
MOMENTUM = 0.0
# OVR lost a year to age, not counting slumps, by year of decline (1 = the
# first year, at the player's decline start age); later years use the last
# value. Seasons 7-9's decline from its first year (by offseason age there:
# 29 -1.71, 30 -2.22, 31 -2.56, 32 -2.97, 33 -3.22, 34 -3.64; extended).
DECLINE = [1.63, 2.14, 2.48, 2.89, 3.14, 3.56, 3.92, 4.4]
# Once declining: a little randomness either way around the
# decline, so some veterans hold on for a year and others drop sharply,
# and the odd slump.
NOISE_SD = 0.5
SLUMP_CHANCE = 0.04
SLUMP_LOSS = (1, 3)

# --- players already in the league when this began ---------------------------------

# Whether they get a cap (established_cap). Draftees never do. Off: with the
# Season 7-9 curve the growth of the league's big mid-20s group is mild
# enough to leave alone, and a cap would hold back clubs with many players
# that age.
ESTABLISHED_CAP = False
# For established_cap: the share of the season an established player is
# assumed to play, and the share of an average player's remaining growth
# their cap allows.
TYPICAL_GAMES = 0.5
ESTIMATE_SHARE_YOUNG = 1.3    # at ESTIMATE_YOUNG_AGE and under
ESTIMATE_SHARE_OLD = 0.5      # at ESTIMATE_OLD_AGE and over (in between, in proportion)
ESTIMATE_YOUNG_AGE = 21
ESTIMATE_OLD_AGE = 24


def growth_table(season=None):
    """BASE_GROWTH, or LATE_BASE_GROWTH from LATE_GROWTH_FROM_SEASON on.
    season: the season the OVRs are for (None = BASE_GROWTH)."""
    if LATE_GROWTH_FROM_SEASON is not None and season is not None and season >= LATE_GROWTH_FROM_SEASON:
        return LATE_BASE_GROWTH
    return BASE_GROWTH


def base_growth(age, season=None):
    table = growth_table(season)
    return table.get(age, table[min(table)] if age < min(table) else 0.0)


def decline_start(player_key):
    """A player's decline start age (the age turned), drawn from
    DECLINE_START but always the same for the same player_key (their
    player_id), so it holds for their whole career, through re-rolls."""
    roll = random.Random(f"decline-start-{player_key}").random()
    for age in sorted(DECLINE_START):
        roll -= DECLINE_START[age]
        if roll < 0:
            return age
    return max(DECLINE_START)


# The decline start used when develop() isn't given one - the most common.
TYPICAL_DECLINE_START = max(DECLINE_START, key=DECLINE_START.get)


def decline(age, start=None):
    """OVR lost turning age, for a player whose decline starts at start."""
    start = TYPICAL_DECLINE_START if start is None else start
    if age < start:
        return 0.0
    return DECLINE[min(age - start, len(DECLINE) - 1)]


def established_cap(age, ovr):
    """The cap for a player already in the league when this began: their OVR
    plus what an average player their age still grows (more for the
    youngest, less from their mid-20s). None if ESTABLISHED_CAP is off.
    age: their current age."""
    if not ESTABLISHED_CAP:
        return None
    remaining = sum(base_growth(a) * (1 + GAMES_BOOST.get(a, 0.0) * TYPICAL_GAMES)
                    for a in range(age + 1, NO_DROP_BEFORE_AGE))
    t = max(0.0, min(1.0, (age - ESTIMATE_YOUNG_AGE) / (ESTIMATE_OLD_AGE - ESTIMATE_YOUNG_AGE)))
    share = ESTIMATE_SHARE_YOUNG + t * (ESTIMATE_SHARE_OLD - ESTIMATE_SHARE_YOUNG)
    return min(MAX_OVR, ovr + round(remaining * share))


def develop(age, ovr, games_share=0.0, last_luck=0.0, rng=None, cap=None, start=None, season=None):
    """One preseason for one player. age: the age they turn for the coming
    season. games_share: 0-1, how much of last season they played.
    last_luck: the luck develop() returned for them last preseason (0 for
    none). cap: an established player's cap (established_cap), else None.
    start: their decline start age (decline_start(player_id)); None for
    TYPICAL_DECLINE_START. season: the season the new OVRs are for
    (decides growth_table).
    Returns (new_ovr, luck) - keep luck for next year's last_luck."""
    rng = rng or random.Random()
    start = TYPICAL_DECLINE_START if start is None else start
    if age < start:
        luck = MOMENTUM * last_luck + math.sqrt(1 - MOMENTUM ** 2) * rng.gauss(0, 1)
        growth = base_growth(age, season) \
            * (1 + GAMES_BOOST.get(age, 0.0) * max(0.0, min(1.0, games_share)))
        change = max(0.0, growth + GROWTH_SD * min(1.0, growth) * luck)
    else:
        luck = 0.0
        change = -decline(age, start) + rng.gauss(0, NOISE_SD)
        if rng.random() < SLUMP_CHANCE:
            change -= rng.randint(*SLUMP_LOSS)
    top = MAX_OVR if cap is None else max(ovr, cap)
    # Rounded up or down at random in proportion (0.4 rounds up 40% of the
    # time), so small yearly changes still add up over a career.
    whole = int(change // 1) + (1 if rng.random() < change % 1 else 0)
    return max(MIN_OVR, min(top, ovr + whole)), round(luck, 3)
