"""The preseason - once each offseason, every player's OVR changes to
simulate their development (player_development.py). Run from /adminmenu ->
Preseason (commands/admin_menu_commands.py), which previews a plan
(plan_preseason), applies exactly that plan (apply_plan), and can undo it
for the rest of the offseason (undo_preseason).

Who develops: every player on a team, except new draftees - anyone still
in the Draft Pool, or picked in this offseason's national draft (the one
for the coming season) - who keep their draft OVR for their first season,
whether the preseason is run before or after the draft. Delisted players
(no team) don't develop.

Each player develops at the age they turn for the coming season (their
age + 1 - ages themselves update at /startseason), with games played in
the season just finished counting towards their growth. Their luck is
stored (preseason_changes.luck) for player_development.MOMENTUM, which
carries it into the next preseason (currently 0 - no carry-over).

The very first preseason also gives every player already in the league
(not new draftees) a cap - players.established_cap, from
player_development.established_cap - so the many mid-20s players there
when development began don't all rise and then fall together. Nobody
after that gets one.

Every change is saved to preseason_changes - what an undo restores - and
each team's channel is sent the list of its players and how their OVR
changed.
"""
import random

import discord

import player_development as pd
from utils import get_team_emoji_str

DRAFT_POOL = "Draft Pool"


async def offseason_season(db):
    """(season_number, regular_rounds) of the season whose offseason it is,
    or None outside the offseason."""
    cursor = await db.execute(
        "SELECT season_number, regular_rounds FROM seasons WHERE status = 'offseason' "
        "ORDER BY season_number DESC LIMIT 1")
    return await cursor.fetchone()


async def preseason_applied(db, season_number):
    """How many players this offseason's preseason changed - 0 if it hasn't run."""
    cursor = await db.execute("SELECT COUNT(*) FROM preseason_changes WHERE season_number = ?", (season_number,))
    return (await cursor.fetchone())[0]


class PreseasonPlan:
    """One preseason's worked-out changes, not yet saved. changes: dicts of
    player_id, name, position, team_id, team_name, emoji_id, age (the age
    they turn), games, old/new ovr, old/new cap (established_cap - new is
    only different on the very first preseason), luck (for next
    preseason), and draftee (a new draftee - not developed)."""

    def __init__(self, season_number, changes):
        self.season_number = season_number
        self.changes = changes

    def listed(self):
        return [c for c in self.changes if c["team_name"] != DRAFT_POOL]

    def summary_lines(self, bot):
        listed = self.listed()
        if not listed:
            return ["No players to develop."]

        def stats(key):
            values = [c[key] for c in listed]
            return (sum(values) / len(values), sum(v >= 90 for v in values), sum(v >= 95 for v in values),
                    sum(v >= 99 for v in values))

        before, after = stats("old"), stats("new")
        lines = [
            f"**{len(listed)} listed players** (plus {len(self.changes) - len(listed)} in the Draft Pool)",
            f"Average OVR: **{before[0]:.1f} → {after[0]:.1f}**",
            f"90+: **{before[1]} → {after[1]}** · 95+: **{before[2]} → {after[2]}** · 99: **{before[3]} → {after[3]}**",
        ]
        capped = sum(c["old_cap"] is None and c["new_cap"] is not None for c in self.changes)
        if capped:
            lines.append(f"First preseason: {capped} players already in the league get a cap on their growth "
                         "(so today's big mid-20s group doesn't all rise and fall together)")
        draftees = sum(c["draftee"] for c in self.changes)
        if draftees:
            lines.append(f"{draftees} new draftees keep their draft OVR (they don't develop in their first preseason)")
        developed = [c for c in listed if not c["draftee"]]
        lines += [
            "",
            "**Average change by age:**",
        ]
        for label, low, high in (("21 and under", 0, 21), ("22-25", 22, 25), ("26-30", 26, 30), ("31+", 31, 99)):
            group = [c["new"] - c["old"] for c in developed if low <= c["age"] <= high]
            if group:
                lines.append(f"• {label}: {sum(group) / len(group):+.1f} ({len(group)} players)")

        def line(c):
            team = get_team_emoji_str(bot, c["emoji_id"]) or f"{c['team_name']} "
            delta = c["new"] - c["old"]
            change = f"{c['old']} → {c['new']} (**{delta:+d}**)" if delta else f"{c['new']} (=)"
            return f"• {team}{c['name']} - {c['age']}yo, {change}"

        ranked = sorted(developed, key=lambda c: c["new"] - c["old"])
        lines += ["", "**Biggest risers:**"] + [line(c) for c in reversed(ranked[-5:])]
        lines += ["", "**Biggest fallers:**"] + [line(c) for c in ranked[:5]]
        return lines


async def plan_preseason(db, rng=None):
    """Works out this offseason's preseason without saving anything. None
    outside the offseason."""
    rng = rng or random.Random()
    season = await offseason_season(db)
    if season is None:
        return None
    season_number, regular_rounds = season
    cursor = await db.execute("SELECT player_id, luck FROM preseason_changes WHERE season_number = ?",
                              (season_number - 1,))
    last_luck = {player_id: luck for player_id, luck in await cursor.fetchall() if luck is not None}
    cursor = await db.execute(
        """SELECT pms.player_id, COUNT(*) FROM player_match_stats pms
           JOIN matches m ON m.match_id = pms.match_id
           JOIN seasons s ON s.season_id = m.season_id
           WHERE s.season_number = ? GROUP BY pms.player_id""", (season_number,))
    games = dict(await cursor.fetchall())
    # This offseason's national draft is the one for the coming season.
    cursor = await db.execute(
        """SELECT dp.player_selected_id FROM draft_picks dp JOIN drafts d ON d.draft_id = dp.draft_id
           WHERE d.season_number = ? AND dp.player_selected_id IS NOT NULL""", (season_number + 1,))
    drafted = {row[0] for row in await cursor.fetchall()}
    cursor = await db.execute("SELECT COUNT(*) FROM preseason_changes")
    first_ever = (await cursor.fetchone())[0] == 0
    cursor = await db.execute(
        """SELECT p.player_id, p.name, p.position, p.age, p.overall_rating, p.established_cap,
                  t.team_id, t.team_name, t.emoji_id
           FROM players p JOIN teams t ON t.team_id = p.team_id
           WHERE p.overall_rating IS NOT NULL AND p.age IS NOT NULL
           ORDER BY t.team_name, p.name""")
    changes = []
    for player_id, name, position, age, ovr, cap, team_id, team_name, emoji_id in await cursor.fetchall():
        draftee = team_name == DRAFT_POOL or player_id in drafted
        new_cap = cap
        if cap is None and first_ever and not draftee:
            new_cap = pd.established_cap(age, ovr)
        played = games.get(player_id, 0)
        if draftee:
            new_ovr, luck = ovr, 0.0
        else:
            new_ovr, luck = pd.develop(age + 1, ovr, played / max(regular_rounds or 1, 1),
                                       last_luck.get(player_id, 0.0), rng, new_cap,
                                       pd.decline_start(player_id), season_number + 1)
        changes.append({
            "player_id": player_id, "name": name, "position": position, "team_id": team_id,
            "team_name": team_name, "emoji_id": emoji_id, "age": age + 1, "games": played,
            "old": ovr, "new": new_ovr, "old_cap": cap, "new_cap": new_cap, "luck": luck,
            "draftee": draftee,
        })
    return PreseasonPlan(season_number, changes)


async def apply_plan(db, plan):
    """Saves a plan: the new OVRs (and caps), and the history rows an
    undo restores from. Refuses (returns False) if this offseason's
    preseason has already been applied."""
    if await preseason_applied(db, plan.season_number):
        return False
    for c in plan.changes:
        await db.execute("UPDATE players SET overall_rating = ?, established_cap = ? WHERE player_id = ?",
                         (c["new"], c["new_cap"], c["player_id"]))
    await db.executemany(
        """INSERT INTO preseason_changes (season_number, player_id, team_id, old_ovr, new_ovr,
                                          old_cap, new_cap, games, luck)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(plan.season_number, c["player_id"], c["team_id"], c["old"], c["new"], c["old_cap"],
          c["new_cap"], c["games"], c["luck"]) for c in plan.changes])
    await db.commit()
    return True


async def undo_preseason(db, season_number):
    """Puts every player this offseason's preseason changed back how they
    were (OVR, and cap). Returns how many were restored."""
    cursor = await db.execute(
        "SELECT player_id, old_ovr, old_cap FROM preseason_changes WHERE season_number = ?",
        (season_number,))
    rows = await cursor.fetchall()
    for player_id, old_ovr, old_cap in rows:
        await db.execute("UPDATE players SET overall_rating = ?, established_cap = ? WHERE player_id = ?",
                         (old_ovr, old_cap, player_id))
    await db.execute("DELETE FROM preseason_changes WHERE season_number = ?", (season_number,))
    await db.commit()
    return len(rows)


def team_changes_embed(bot, team_name, emoji_id, rows, next_season):
    """A team's preseason list, highest new OVR first, laid out like
    /matchcentre's stat table: name, age, and OVR change each in their own
    code span (utils.code_cells) so they line up, names right-aligned and
    the column as wide as the team's longest name. The OVR and its change
    share a span - three a player keeps even a 46-player list well under
    Discord's formatting limit (see the note under utils.STAT_TABLE_LEGEND).
    rows: (name, position, age, old, new)."""
    from utils import code_cells

    rows = sorted(rows, key=lambda r: (-r[4], -r[3], r[0]))
    width = max([len(r[0]) for r in rows] + [len("Player")])
    lines = [code_cells([f"{'Player':>{width}}", "Age", f"{'OVR':<11}"])]
    for name, _position, age, old, new in rows:
        delta = new - old
        # "97 → 99  +2" or "     93   =" - the new OVR always in the same column
        change = f"{old:>2} → {new:>2} {delta:+3d}" if delta else f"{new:>7}   ="
        lines.append(code_cells([f"{name:>{width}}", f"{age:>3}", change]))

    emoji = get_team_emoji_str(bot, emoji_id)
    embed = discord.Embed(title=f"{emoji}Preseason - Player Development", color=discord.Color.teal())
    embed.description = "\n".join(lines)[:4096] if rows else "No players."
    return embed.set_footer(text=f"{team_name} · {len(rows)} players · OVRs for Season {next_season}")


async def post_team_changes(bot, db, season_number):
    """Sends each team's channel its list (team_changes_embed). Returns how
    many teams it was posted to."""
    cursor = await db.execute(
        """SELECT t.team_id, t.team_name, t.emoji_id, t.channel_id, p.name, p.position, p.age,
                  pc.old_ovr, pc.new_ovr
           FROM preseason_changes pc
           JOIN players p ON p.player_id = pc.player_id
           JOIN teams t ON t.team_id = pc.team_id
           WHERE pc.season_number = ? AND t.team_name != ?""", (season_number, DRAFT_POOL))
    teams = {}
    for team_id, team_name, emoji_id, channel_id, name, position, age, old, new in await cursor.fetchall():
        teams.setdefault(team_id, (team_name, emoji_id, channel_id, []))[3].append((name, position, age, old, new))
    posted = 0
    for team_name, emoji_id, channel_id, rows in teams.values():
        channel = bot.get_channel(int(channel_id)) if channel_id else None
        if channel is None:
            continue
        try:
            await channel.send(embed=team_changes_embed(bot, team_name, emoji_id, rows, season_number + 1))
            posted += 1
        except discord.HTTPException as e:
            print(f"Couldn't post {team_name}'s preseason list: {e}")
    return posted

