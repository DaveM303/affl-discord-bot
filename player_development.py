"""Player development - how a player's OVR changes each preseason. Pure
logic, no discord.py or database (same separation as match_sim.py and
fixture_generator.py): the preseason (commands/preseason.py) and the
balance tool (sim_preseason.py) both call develop().

There's no hidden rating deciding how good a player becomes: a player's
draft OVR does most of that, because everyone grows at much the same rate
(with a little luck), so a draftee's peak ends up around their draft OVR +
12-13. Only the highest-rated draftees get near 99, without any cap
stopping anyone - just growth slowing over the last few points
(HEADROOM_FROM).

Each preseason a player:
  - under NO_DROP_BEFORE_AGE grows: BASE_GROWTH[age] (a lot when young,
    nothing from about 29), a bit more for having played games
    (GAMES_BOOST), times their LUCK for the year - a small spread
    (LUCK_SPREAD), partly carried over from last year (MOMENTUM), so
    there are no huge one-year jumps but careers still differ. They never
    go down;
  - from NO_DROP_BEFORE_AGE holds or declines: DECLINE[age] a year, with a
    little randomness (NOISE_SD) and the odd slump.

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

# OVR gained a year by a player with average luck, by the age they turn for
# the coming season.
BASE_GROWTH = {19: 1.9, 20: 1.8, 21: 1.6, 22: 1.6, 23: 1.55, 24: 1.5, 25: 1.45, 26: 1.25, 27: 0.95, 28: 0.2}
# Growth slows from this OVR, down to nothing at MAX_OVR.
HEADROOM_FROM = 96
# Extra growth for games played last season: the growth is multiplied by
# 1 + GAMES_BOOST * (share of the season's games played).
GAMES_BOOST = {19: 0.30, 20: 0.30, 21: 0.30, 22: 0.30, 23: 0.30, 24: 0.15, 25: 0.15, 26: 0.15, 27: 0.15}
# Below this age (the age turned) a player's OVR never goes down: they grow
# or hold. From it on they hold or decline.
NO_DROP_BEFORE_AGE = 30
# A year's luck multiplies that year's growth: LUCK_SPREAD sets how far it
# strays from 1 (a lognormal, averaging 1), MOMENTUM how much of last
# year's luck carries into this year's (0 = none, 1 = all).
LUCK_SPREAD = 0.25
MOMENTUM = 0.2
# OVR lost a year to age, from NO_DROP_BEFORE_AGE (by the age turned).
# Ages past the table use its last value.
DECLINE = {30: 0.4, 31: 1.3, 32: 1.6, 33: 1.9, 34: 3.0, 35: 4.0, 36: 5.0}
# From NO_DROP_BEFORE_AGE: a little randomness either way around the
# decline, so some veterans hold on for a year and others drop sharply,
# and the odd slump.
NOISE_SD = 0.8
SLUMP_CHANCE = 0.04
SLUMP_LOSS = (1, 3)

# --- players already in the league when this began ---------------------------------

# Whether they get a cap (established_cap). Draftees never do.
ESTABLISHED_CAP = True
# For established_cap: the share of the season an established player is
# assumed to play, and the share of an average player's remaining growth
# their cap allows.
TYPICAL_GAMES = 0.5
ESTIMATE_SHARE_YOUNG = 1.3    # at ESTIMATE_YOUNG_AGE and under
ESTIMATE_SHARE_OLD = 0.5      # at ESTIMATE_OLD_AGE and over (in between, in proportion)
ESTIMATE_YOUNG_AGE = 21
ESTIMATE_OLD_AGE = 24


def base_growth(age):
    return BASE_GROWTH.get(age, BASE_GROWTH[min(BASE_GROWTH)] if age < min(BASE_GROWTH) else 0.0)


def headroom(ovr):
    """1 below HEADROOM_FROM, falling to 0 at MAX_OVR."""
    return max(0.0, min(1.0, (MAX_OVR - ovr) / (MAX_OVR - HEADROOM_FROM)))


def decline(age):
    if age < NO_DROP_BEFORE_AGE:
        return 0.0
    return DECLINE.get(age, DECLINE[max(DECLINE)])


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


def develop(age, ovr, games_share=0.0, last_luck=0.0, rng=None, cap=None):
    """One preseason for one player. age: the age they turn for the coming
    season. games_share: 0-1, how much of last season they played.
    last_luck: the luck develop() returned for them last preseason (0 for
    none). cap: an established player's cap (established_cap), else None.
    Returns (new_ovr, luck) - keep luck for next year's last_luck."""
    rng = rng or random.Random()
    if age < NO_DROP_BEFORE_AGE:
        luck = MOMENTUM * last_luck + math.sqrt(1 - MOMENTUM ** 2) * rng.gauss(0, 1)
        change = base_growth(age) * headroom(ovr) \
            * (1 + GAMES_BOOST.get(age, 0.0) * max(0.0, min(1.0, games_share))) \
            * math.exp(LUCK_SPREAD * luck - LUCK_SPREAD ** 2 / 2)
    else:
        luck = 0.0
        change = -decline(age) + rng.gauss(0, NOISE_SD)
        if rng.random() < SLUMP_CHANCE:
            change -= rng.randint(*SLUMP_LOSS)
    top = MAX_OVR if cap is None else max(ovr, cap)
    # Rounded up or down at random in proportion (0.4 rounds up 40% of the
    # time), so small yearly changes still add up over a career.
    whole = int(change // 1) + (1 if rng.random() < change % 1 else 0)
    return max(MIN_OVR, min(top, ovr + whole)), round(luck, 3)
