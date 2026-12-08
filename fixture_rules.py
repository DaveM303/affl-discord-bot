"""Where every game is played - each team's home ground, the league's
ground rules and the finals grounds, written out by team and ground name.
The fixture generator applies the rules (fixture_generator.assign_grounds,
via fixture_commands.build_fixture) and finals use the finals grounds
(utils.finals_ground_name); edit this file to change any of it. Every team
and ground named here must exist with exactly that name (capitals don't
matter) - otherwise generating a fixture stops with an error saying which
name it couldn't find.

The grounds themselves (name, abbreviation, capacity, state) are set in
/adminmenu -> Fixtures -> Stadium Settings. Finals don't use the ground
rules below, only the finals grounds (and crowd_draw, for prime time).

The rules, in the order they're applied - an earlier one always wins:
  1. A marquee game pinned to a ground is played there.
  2. Forced double-ups are at the home team's home ground (interstate
     derbies - see the fixture generator's Forced Double-Ups).
  3. MATCHUP_GROUNDS: big Vic clubs play each other at the MCG.
  4. GEELONG_MCG: Geelong hosts Collingwood at the MCG, then its home
     games against the big Vic clubs that finished highest last season,
     up to MAX_GAMES MCG home games in all.
  5. Every other game starts at the home team's home ground.
  6. HOME_GAMES_AT: a team plays at least this many home games at a
     ground, counting games already there from the rules above; any it
     still needs are moved from its home ground, against the listed kind
     of opponent only.
  7. AWAY_GAMES_AT: each of these teams plays at least this many away
     games at a ground. A fixture where one doesn't is thrown out and
     another is generated.
"""

MCG = "Melbourne Cricket Ground"
MARVEL = "Marvel Stadium"

# --- home grounds --------------------------------------------------------------

# Every team's main home ground - where its home games are played unless a
# rule below says otherwise.
HOME_GROUNDS = {
    "Adelaide Crows": "Adelaide Oval",
    "Brisbane Lions": "Gabba",
    "Carlton": MARVEL,
    "Collingwood": MCG,
    "Darwin Crocodiles": "Sacred Land Stadium",
    "Essendon": MARVEL,
    "Fremantle": "Optus Stadium",
    "GWS Giants": "ENGIE Stadium",
    "Geelong Cats": "GMHBA Stadium",
    "Gold Coast Suns": "People First Stadium",
    "Hawthorn": MCG,
    "Melbourne": MCG,
    "North Melbourne": MARVEL,
    "Port Adelaide": "Adelaide Oval",
    "Richmond": MCG,
    "St Kilda": MARVEL,
    "Sydney Swans": "Sydney Cricket Ground",
    "Tasmanian Devils": "Macquarie Point Stadium",
    "West Coast Eagles": "Optus Stadium",
    "Western Bulldogs": MARVEL,
}

# --- finals grounds ------------------------------------------------------------

GRAND_FINAL_GROUND = MCG
# A final is played at its host's state finals ground, if the host's home
# ground's state (set on the ground in Stadium Settings) has one here -
# otherwise at the host's home ground.
STATE_FINALS_GROUNDS = {
    "VIC": MCG,
}

# --- teams ---------------------------------------------------------------------

BIG_VIC = ["Essendon", "Carlton", "Richmond", "Collingwood", "Hawthorn", "Melbourne"]
SMALL_VIC = ["North Melbourne", "St Kilda", "Western Bulldogs"]
GEELONG = "Geelong Cats"
VIC = BIG_VIC + SMALL_VIC + [GEELONG]
# Teams whose home ground is the MCG.
MCG_TENANTS = [team for team, ground in HOME_GROUNDS.items() if ground == MCG]

# Opponent groups a rule can name. "interstate" is every team not in VIC.
INTERSTATE = "interstate"
LOW_DRAWING = "low drawing"  # interstate teams plus SMALL_VIC

# --- rules ----------------------------------------------------------------------

# 3. (home teams, away teams, ground): a game whose home team is in the
#    first list and away team in the second is played at the ground.
MATCHUP_GROUNDS = [
    (BIG_VIC, BIG_VIC, MCG),
]

# 4. Geelong at the MCG: Collingwood always, then the big Vic clubs in
#    last season's ladder order (random order if there's no ladder).
GEELONG_MCG = {
    "team": GEELONG,
    "ground": MCG,
    "always": ["Collingwood"],
    "then_best_of": BIG_VIC,
    "max_games": 3,
}

# 6. (team, ground, at least this many home games, against which opponents)
HOME_GAMES_AT = [
    ("Essendon", MCG, 5, INTERSTATE),
    ("Carlton", MCG, 4, INTERSTATE),
    *[(team, MARVEL, 1, INTERSTATE) for team in MCG_TENANTS],
    ("GWS Giants", "Corroboree Group Oval", 3, LOW_DRAWING),
    ("Melbourne", "TIO Traeger Park", 1, LOW_DRAWING),
    ("West Coast Eagles", "Hands Oval", 1, LOW_DRAWING),
    ("Fremantle", "Hands Oval", 1, LOW_DRAWING),
]

# 7. (teams, ground, at least this many away games there)
AWAY_GAMES_AT = [
    (INTERSTATE, MCG, 1),
]

# --- lookups --------------------------------------------------------------------

def home_ground(team_name):
    """The team's home ground's name, or None (capitals ignored)."""
    return next((g for t, g in HOME_GROUNDS.items() if t.lower() == team_name.lower()), None)


def ground_names():
    """Every ground this file names, for Stadium Settings' "Used by"."""
    names = set(HOME_GROUNDS.values()) | set(STATE_FINALS_GROUNDS.values()) | {GRAND_FINAL_GROUND}
    names |= {g for _, _, g in MATCHUP_GROUNDS} | {GEELONG_MCG["ground"]}
    names |= {g for _, g, _, _ in HOME_GAMES_AT} | {g for _, g, _ in AWAY_GAMES_AT}
    return names


# --- finals --------------------------------------------------------------------

# How big a crowd a team draws, 1-3 - only used to give the biggest finals
# the prime-time slots (fixture_generator.finals_timeslots).
def crowd_draw(team_name):
    if team_name in BIG_VIC:
        return 3
    return 2 if team_name in VIC else 1


# --- plain-English summary (shown in Stadium Settings) ----------------------

def describe():
    """The rules as short lines for an embed."""
    lines = [
        f"• Big Vic clubs ({', '.join(BIG_VIC)}) play each other at the {MCG}.",
        f"• {GEELONG} hosts {', '.join(GEELONG_MCG['always'])} at the {GEELONG_MCG['ground']}, plus its home "
        f"games against last season's best big Vic clubs - {GEELONG_MCG['max_games']} MCG home games at most.",
        "• Forced double-ups (interstate derbies) are at the home team's home ground.",
    ]
    # Teams sharing the same ground, count and opponents go on one line.
    merged = {}
    for team, ground, games, opponents in HOME_GAMES_AT:
        merged.setdefault((ground, games, opponents), []).append(team)
    for (ground, games, opponents), teams in merged.items():
        lines.append(f"• {', '.join(teams)}: at least {games} home game{'s' if games != 1 else ''} at "
                     f"{ground}{' each' if len(teams) > 1 else ''} (any extra against {opponents} teams).")
    for teams, ground, games in AWAY_GAMES_AT:
        lines.append(f"• Every {teams} team plays at least {games} away game{'s' if games != 1 else ''} "
                     f"at the {ground}.")
    finals = ", ".join(f"{state} finals at the {ground}" for state, ground in sorted(STATE_FINALS_GROUNDS.items()))
    lines.append(f"• Finals: {finals}; others at the host's home ground. Grand Final at the {GRAND_FINAL_GROUND}.")
    lines.append(f"\n*Low drawing = interstate teams plus {', '.join(SMALL_VIC)}. "
                 "Home grounds and rules are set in fixture_rules.py.*")
    return lines
