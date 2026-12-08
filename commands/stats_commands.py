import discord
from discord.ext import commands
from discord import app_commands
import aiosqlite
from config import DB_PATH
from match_sim import fantasy_points_sql
from utils import (get_team_emoji_str, build_team_options, fetch_teams_for_dropdown, add_page_buttons,
                   fetch_stat_seasons, add_season_select, add_share_button)

# Core box-score stats only - brownlow_votes/best_fairest_votes are
# deliberately excluded from the leaderboard dropdown (those already have
# their own dedicated views via sim_season.py's --brownlow/--bestfairest
# tooling and post_season_summaries' B&F top 10 - a season leaderboard
# sorted by raw vote count would be redundant with those).
STAT_LABELS = {
    "fantasy_points": "Fantasy Points",
    "disposals": "Disposals", "goals": "Goals",
    "marks": "Marks", "tackles": "Tackles", "spoils": "Spoils", "hitouts": "Hitouts",
    "clearances": "Clearances", "score_involvements": "Score Involvements",
    "rebound_50s": "Rebound 50s", "intercept_marks": "Intercept Marks",
}
LEADERBOARD_PLAYERS_PER_PAGE = 15


class StatsCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _resolve_active_season(self, db):
        """Same shape as MatchCommands._resolve_season(db, None) - that
        method lives on a different cog and isn't a shared utility, so
        it's reimplemented here rather than reaching into MatchCommands.

        Scoped to status IN ('active', 'offseason'), active preferred -
        same convention as resolve_profile_season (player_commands.py), so
        /statsmenu keeps showing the season that just finished throughout
        the offseason instead of reporting "No active season!"."""
        cursor = await db.execute(
            """SELECT season_id, season_number FROM seasons
               WHERE status IN ('active', 'offseason')
               ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END
               LIMIT 1"""
        )
        return await cursor.fetchone()

    @app_commands.command(name="statsmenu", description="View player season stat leaderboards")
    async def stats_menu(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            season = await self._resolve_active_season(db)
            if not season:
                await interaction.response.send_message("❌ No active season!", ephemeral=True)
                return
            season_id, season_number = season

            cursor = await db.execute(
                "SELECT team_id, team_name, emoji_id FROM teams WHERE team_name != 'Draft Pool' ORDER BY team_name"
            )
            all_teams = await cursor.fetchall()

            view = StatsMenuView(self.bot, season_id, season_number, all_teams)
            await view.refresh(db)

        await interaction.response.send_message(embed=view.create_embed(), view=view, ephemeral=True)


async def _fetch_season_stat_totals(db, season_id, team_id=None):
    """Returns a list of dicts, one per player who recorded at least one
    stat line in this season (filtered to team_id if given), with summed
    totals for every STAT_LABELS key plus games played. Grouped/filtered by
    pms.team_id (the team a player played FOR in each match), not
    players.team_id - same reasoning as post_season_summaries' goalkicker
    query, so a since-traded player's earlier-season stats stay with the
    team they were earned for. Averages are derived from these totals at
    render time (total / games) rather than a separate query."""
    query = f"""SELECT pms.player_id, p.name, p.overall_rating, pms.team_id, t.team_name, t.emoji_id,
                      SUM(pms.disposals), SUM(pms.goals), SUM(pms.behinds),
                      SUM(pms.marks), SUM(pms.tackles), SUM(pms.spoils), SUM(pms.hitouts),
                      SUM(pms.clearances), SUM(pms.score_involvements), SUM(pms.rebound_50s),
                      SUM(pms.intercept_marks), SUM({fantasy_points_sql("pms.")}), COUNT(*)
               FROM player_match_stats pms
               JOIN matches m ON pms.match_id = m.match_id
               JOIN players p ON pms.player_id = p.player_id
               JOIN teams t ON pms.team_id = t.team_id
               WHERE m.season_id = ?"""
    params = [season_id]
    if team_id is not None:
        query += " AND pms.team_id = ?"
        params.append(team_id)
    query += " GROUP BY pms.player_id, pms.team_id"

    cursor = await db.execute(query, params)
    rows = await cursor.fetchall()

    totals = []
    for (player_id, name, overall_rating, row_team_id, team_name, emoji_id, disposals, goals, behinds, marks, tackles,
         spoils, hitouts, clearances, score_involvements, rebound_50s, intercept_marks, fantasy_points,
         games) in rows:
        totals.append({
            "player_id": player_id, "name": name, "overall_rating": overall_rating, "team_id": row_team_id,
            "team_name": team_name, "emoji_id": emoji_id, "games": games,
            "disposals": disposals, "goals": goals, "behinds": behinds,
            "marks": marks, "tackles": tackles, "spoils": spoils, "hitouts": hitouts,
            "clearances": clearances or 0, "score_involvements": score_involvements or 0,
            "rebound_50s": rebound_50s or 0, "intercept_marks": intercept_marks or 0,
            "fantasy_points": fantasy_points or 0,
        })
    return totals


def _stat_value(p, stat_key, mode):
    """Raw total or per-game average for one stat, per the leaderboard's
    total/average toggle. Averages round to 1 decimal place - enough
    precision to differentiate players without implying false accuracy."""
    total = p[stat_key]
    if mode == "total":
        return total
    return round(total / p["games"], 1) if p["games"] else 0.0


class StatsMenuView(discord.ui.View):
    """Main menu: top 5 goalkickers + disposal winners, league-wide (no
    team filter here - that only applies once inside a specific stat
    leaderboard, see _StatLeaderboardView), and a stat dropdown to open a
    full leaderboard. Mirrors MatchCentreView's shape (match_commands.py) -
    re-fetches self.totals from the DB on refresh() rather than
    re-querying per render, same reasoning as that view's own self.matches
    cache."""
    def __init__(self, bot, season_id, season_number, all_teams):
        super().__init__(timeout=1800)
        self.bot = bot
        self.season_id = season_id
        self.season_number = season_number
        self.all_teams = all_teams
        self.totals = []
        self.seasons = None  # fetch_stat_seasons rows, for the season dropdown - loaded by refresh()

    async def refresh(self, db):
        self.totals = await _fetch_season_stat_totals(db, self.season_id)
        if self.seasons is None:
            self.seasons = await fetch_stat_seasons(db)
        self.update_components()

    def update_components(self):
        self.clear_items()
        self.add_item(_StatLeaderboardSelect(self))
        add_season_select(self, self.seasons or [], self.season_id, self.season_number,
                          self._switch_season, row=1)
        add_share_button(self, row=2)

    async def _switch_season(self, interaction: discord.Interaction, season_id, season_number):
        self.season_id = season_id
        self.season_number = season_number
        async with aiosqlite.connect(DB_PATH) as db:
            await self.refresh(db)
        await interaction.response.edit_message(embed=self.create_embed(), view=self)

    def create_embed(self):
        embed = discord.Embed(
            title=f"Player Stats - Season {self.season_number}",
            color=discord.Color.blurple(),
        )

        top_goals = sorted((p for p in self.totals if p["goals"] > 0), key=lambda p: -p["goals"])[:5]
        top_disposals = sorted((p for p in self.totals if p["disposals"] > 0), key=lambda p: -p["disposals"])[:5]

        if top_goals:
            embed.add_field(
                name="Leading Goalkickers",
                value="\n".join(
                    f"{get_team_emoji_str(self.bot, p['emoji_id'])}{p['name']} ({p['overall_rating']}) - **{p['goals']}**"
                    for p in top_goals
                ),
                inline=True,
            )
        if top_disposals:
            embed.add_field(
                name="Disposal Winners",
                value="\n".join(
                    f"{get_team_emoji_str(self.bot, p['emoji_id'])}{p['name']} ({p['overall_rating']}) - **{p['disposals']}**"
                    for p in top_disposals
                ),
                inline=True,
            )
        if not top_goals and not top_disposals:
            embed.description = "No stats recorded yet this season."

        return embed


class _StatLeaderboardSelect(discord.ui.Select):
    def __init__(self, parent_view: StatsMenuView):
        self.parent_view = parent_view
        options = [discord.SelectOption(label=label, value=key) for key, label in STAT_LABELS.items()]
        super().__init__(placeholder="View a stat leaderboard...", options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        leaderboard_view = _StatLeaderboardView(self.parent_view, self.values[0])
        await interaction.response.edit_message(embed=leaderboard_view.create_embed(), view=leaderboard_view)


class _StatLeaderboardView(discord.ui.View):
    """Full leaderboard for one stat, paginated with the standard page
    buttons (utils.add_page_buttons).

    Owns its own stat dropdown, team-filter dropdown, and total/average
    toggle so a user can pivot between stats/teams/modes without ever
    returning to the main menu - each of those callbacks stays on THIS
    view (re-fetching self.totals as needed) rather than bouncing back
    to StatsMenuView. self.parent_view is kept only for the "Main menu"
    button and to read season_id/season_number/all_teams."""
    def __init__(self, parent_view: StatsMenuView, stat_key, team_id=None, team_name=None, mode="total"):
        super().__init__(timeout=1800)
        self.parent_view = parent_view
        self.stat_key = stat_key
        self.team_id = team_id
        self.team_name = team_name
        self.mode = mode  # "total" or "average"
        self.page = 0
        self.totals = parent_view.totals if team_id is None else None
        self.update_components()

    def _ranked(self):
        if self.stat_key == "goals" and self.mode == "total":
            # Goals ties broken by behinds only meaningful as raw totals -
            # once averaged, behinds-per-game is a much noisier tiebreak
            # than just falling through to name order, so skip it there.
            return sorted(
                (p for p in self.totals if p["goals"] > 0 or p["behinds"] > 0),
                key=lambda p: (-p["goals"], -p["behinds"])
            )
        return sorted(
            (p for p in self.totals if p[self.stat_key] > 0),
            key=lambda p: -_stat_value(p, self.stat_key, self.mode)
        )

    def _total_pages(self, ranked):
        return max(1, -(-len(ranked) // LEADERBOARD_PLAYERS_PER_PAGE))

    def create_embed(self):
        ranked = self._ranked()
        total_pages = self._total_pages(ranked)
        start = self.page * LEADERBOARD_PLAYERS_PER_PAGE
        page_players = ranked[start:start + LEADERBOARD_PLAYERS_PER_PAGE]

        mode_label = "Total" if self.mode == "total" else "Average"
        filter_note = f" - {self.team_name}" if self.team_id else ""
        embed = discord.Embed(
            title=f"{STAT_LABELS[self.stat_key]} Leaderboard ({mode_label}) - Season {self.parent_view.season_number}{filter_note}",
            color=discord.Color.blurple(),
        )

        if not page_players:
            embed.description = "No players have recorded this stat yet."
            return embed

        lines = []
        for i, p in enumerate(page_players, start=start + 1):
            emoji = get_team_emoji_str(self.parent_view.bot, p["emoji_id"]) if not self.team_id else ""
            if self.stat_key == "goals" and self.mode == "total":
                value = f"{p['goals']}.{p['behinds']}"
            else:
                value = _stat_value(p, self.stat_key, self.mode)
            lines.append(f"{i}. {emoji}{p['name']} ({p['overall_rating']}) - **{value}**")

        field_name = "Rankings"
        if total_pages > 1:
            field_name += f" (Page {self.page + 1}/{total_pages})"
        embed.add_field(name=field_name, value="\n".join(lines), inline=False)
        return embed

    def update_components(self):
        self.clear_items()
        self.add_item(_LeaderboardStatSelect(self))
        self.add_item(_LeaderboardTeamFilterSelect(self))

        total_pages = self._total_pages(self._ranked())

        add_page_buttons(self, self.page, total_pages, self._go_to_page)

        # Toggle button labeled with the mode it switches TO.
        mode_button = discord.ui.Button(
            label="Show Average" if self.mode == "total" else "Show Total",
            style=discord.ButtonStyle.secondary,
        )
        mode_button.callback = self._toggle_mode
        self.add_item(mode_button)

        back_button = discord.ui.Button(label="Main menu", style=discord.ButtonStyle.secondary)
        back_button.callback = self._back
        self.add_item(back_button)
        add_share_button(self)

    async def _go_to_page(self, interaction: discord.Interaction, page):
        self.page = page
        self.update_components()
        await interaction.response.edit_message(embed=self.create_embed(), view=self)

    async def _toggle_mode(self, interaction: discord.Interaction):
        self.mode = "average" if self.mode == "total" else "total"
        self.page = 0
        self.update_components()
        await interaction.response.edit_message(embed=self.create_embed(), view=self)

    async def _back(self, interaction: discord.Interaction):
        self.parent_view.update_components()
        await interaction.response.edit_message(embed=self.parent_view.create_embed(), view=self.parent_view)


class _LeaderboardStatSelect(discord.ui.Select):
    def __init__(self, parent_view: _StatLeaderboardView):
        self.parent_view = parent_view
        options = [
            discord.SelectOption(label=label, value=key, default=(key == parent_view.stat_key))
            for key, label in STAT_LABELS.items()
        ]
        super().__init__(placeholder="View a stat leaderboard...", options=options)

    async def callback(self, interaction: discord.Interaction):
        self.parent_view.stat_key = self.values[0]
        self.parent_view.page = 0
        self.parent_view.update_components()
        await interaction.response.edit_message(embed=self.parent_view.create_embed(), view=self.parent_view)


class _LeaderboardTeamFilterSelect(discord.ui.Select):
    def __init__(self, parent_view: _StatLeaderboardView):
        self.parent_view = parent_view
        options = build_team_options(
            parent_view.parent_view.bot,
            parent_view.parent_view.all_teams,
            selected=parent_view.team_id,
            extra_options=[discord.SelectOption(
                label="All teams", value="all", default=(parent_view.team_id is None)
            )],
        )
        super().__init__(placeholder="Filter by team...", options=options)

    async def callback(self, interaction: discord.Interaction):
        selected = self.values[0]
        if selected == "all":
            self.parent_view.team_id = None
            self.parent_view.team_name = None
        else:
            team_id = int(selected)
            self.parent_view.team_id = team_id
            self.parent_view.team_name = next(
                (row[1] for row in self.parent_view.parent_view.all_teams if row[0] == team_id), None
            )
        self.parent_view.page = 0

        async with aiosqlite.connect(DB_PATH) as db:
            self.parent_view.totals = await _fetch_season_stat_totals(db, self.parent_view.parent_view.season_id, self.parent_view.team_id)

        self.parent_view.update_components()
        await interaction.response.edit_message(embed=self.parent_view.create_embed(), view=self.parent_view)


async def setup(bot):
    await bot.add_cog(StatsCommands(bot))
