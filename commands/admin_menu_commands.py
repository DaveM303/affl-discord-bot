"""/adminmenu - one admin menu for running the league: the season's
progression (match simulation, fixture, rounds, starting and ending
seasons) and the offseason's draft, free agency and trade period controls.

It only shows the actions that fit where the league is right now (a status
block at the top says where that is). Each action runs the code of what
used to be its own slash command - /matchsimulation, /startseason,
/tradeperiod... (MENU_ONLY_COMMANDS). Those are still defined in their cogs
but taken off Discord's command list before syncing (see bot.py), so this
menu is the only way in. Commands that take options ask for them first (a
short form, or a dropdown of drafts).

Every interaction with the menu re-checks admin permission itself: the
season commands normally rely on SeasonCommands.interaction_check for that,
which doesn't run when their code is called from here.
"""
import discord
from discord.ext import commands
from discord import app_commands
import aiosqlite
from config import DB_PATH
from utils import is_admin_user, DEFAULT_OFFSEASON_WEEKS, get_current_season, get_team_emoji_str

# The commands this menu replaces - kept in their cogs (run_command calls
# their code) but never registered with Discord.
MENU_ONLY_COMMANDS = ("matchsimulation", "generatefixture", "setround", "endseason",
                      "startseason", "createcustomdraft", "editdraft", "livedraft", "freeagencyperiod",
                      "tradeperiod", "pendingtrades")

FA_STATUS_LABELS ={"resign": "Free re-sign period", "bidding": "Bidding period", "matching": "Matching period",
                    "completed": "✅ Completed"}


def _find_command(bot, name):
    """The loaded slash command called `name` (searching every cog)."""
    for cog in bot.cogs.values():
        for command in cog.get_app_commands():
            if command.name == name:
                return command
    return None


async def run_command(interaction: discord.Interaction, name, **options):
    """Runs slash command /name's own code for this interaction, with these
    options, exactly as if it had been typed."""
    command = _find_command(interaction.client, name)
    if command is None:
        await interaction.response.send_message(f"❌ /{name} isn't loaded.", ephemeral=True)
        return
    await command.callback(command.binding, interaction, **options)


async def _fetch_state(db):
    """Where the league is, for the menu: season, free agency, trade period, drafts."""
    cursor = await db.execute(
        """SELECT season_number, current_round, regular_rounds, status FROM seasons
           ORDER BY CASE status WHEN 'active' THEN 1 WHEN 'offseason' THEN 2 ELSE 3 END, season_number DESC
           LIMIT 1""")
    season = await cursor.fetchone()

    from commands.free_agency_commands import get_fa_period_for_season
    season_number = await get_current_season(db)
    fa_status = None
    if season_number is not None:
        fa_status, _ = await get_fa_period_for_season(db, season_number)

    cursor = await db.execute("SELECT setting_value FROM settings WHERE setting_key = 'trade_period_active'")
    row = await cursor.fetchone()
    trade_open = bool(row and row[0] == "1")

    cursor = await db.execute(
        "SELECT draft_name, status FROM drafts WHERE status IN ('current', 'in_progress') ORDER BY draft_id DESC")
    live_drafts = await cursor.fetchall()
    # The current season's National Draft - named after the season, and
    # stored against the season after it (see ensure_future_seasons_exist).
    national_draft = None
    if season_number is not None:
        cursor = await db.execute("SELECT draft_name, status FROM drafts WHERE season_number = ?",
                                  (season_number + 1,))
        national_draft = await cursor.fetchone()
    # Custom drafts (season_number 0) not yet completed.
    cursor = await db.execute(
        "SELECT draft_name, status FROM drafts WHERE season_number = 0 AND status != 'completed' ORDER BY draft_id")
    custom_drafts = await cursor.fetchall()
    cursor = await db.execute(
        "SELECT COUNT(*) FROM players p JOIN teams t ON p.team_id = t.team_id WHERE t.team_name = 'Draft Pool'")
    draft_pool = (await cursor.fetchone())[0]

    # Free agency at a glance: free agents (players whose contract ends
    # this season, still on a club), bids placed, winning bids.
    fa_counts = {"free_agents": 0, "bids": 0, "winning_bids": 0}
    if season_number is not None:
        cursor = await db.execute(
            """SELECT COUNT(*) FROM players p JOIN teams t ON p.team_id = t.team_id
               WHERE p.contract_expiry = ? AND t.team_name != 'Draft Pool'""", (season_number,))
        fa_counts["free_agents"] = (await cursor.fetchone())[0]
        cursor = await db.execute(
            "SELECT status, COUNT(*) FROM free_agency_bids WHERE season_number = ? GROUP BY status", (season_number,))
        bid_counts = dict(await cursor.fetchall())
        fa_counts["bids"] = bid_counts.get("active", 0)
        fa_counts["winning_bids"] = bid_counts.get("winning", 0)
    # This trade period's offers by status (the trades table is cleared
    # when a period closes): pending = an active offer, accepted = waiting
    # on mod approval.
    cursor = await db.execute("SELECT status, COUNT(*) FROM trades GROUP BY status")
    trade_counts = dict(await cursor.fetchall())
    # The fixture that matters right now: this season's, or in the
    # offseason the coming season's. (season_number, games saved) - None
    # before there's any season.
    fixture = None
    if season is not None:
        fixture_season = season[0] if season[3] == "active" else season[0] + 1
        cursor = await db.execute(
            """SELECT COUNT(m.match_id) FROM seasons s LEFT JOIN matches m ON m.season_id = s.season_id
               WHERE s.season_number = ?""", (fixture_season,))
        fixture = (fixture_season, (await cursor.fetchone())[0])
    # This offseason's preseason: (season_number, players it changed - 0
    # if it hasn't run), or None outside the offseason.
    from commands.preseason import offseason_season, preseason_applied
    offseason = await offseason_season(db)
    preseason = (offseason[0], await preseason_applied(db, offseason[0])) if offseason else None
    return {"season": season, "fa_status": fa_status, "trade_open": trade_open, "fixture": fixture,
            "preseason": preseason,
            "live_drafts": live_drafts, "national_draft": national_draft, "custom_drafts": custom_drafts,
            "draft_pool": draft_pool, "fa_counts": fa_counts,
            "awaiting_approval": trade_counts.get("accepted", 0), "trade_counts": trade_counts}


class AdminMenuView(discord.ui.View):
    """The menu itself - the main menu (league status, a button into each
    area's submenu, and Start/End Season) or one submenu, rebuilt from the
    league's state each time it's drawn (see build)."""

    def __init__(self):
        super().__init__(timeout=1800)
        self.state = None
        self.fa_choices = []
        # None = the main menu; else "fixtures", "draft", "free_agency", "trade" or "preseason"
        self.section = None
        # emoji (or name) of each team yet to confirm its re-signs (re-sign
        # period), its bids (bidding period) or its matches (matching period)
        self.awaiting_confirmation = []
        # The interaction whose response IS this menu's message - kept so an
        # action (which replies with its own message) can redraw the menu
        # once it's done (see redraw). Discord lets it edit for 15 minutes.
        self.menu_interaction = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if await is_admin_user(interaction):
            return True
        await interaction.response.send_message("❌ You don't have permission to use this menu.", ephemeral=True)
        return False

    async def build(self, interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            self.state = await _fetch_state(db)
        fa_cog = interaction.client.get_cog("FreeAgencyCommands")
        self.fa_choices = await fa_cog.period_action_autocomplete(interaction, "") if fa_cog else []
        self.awaiting_confirmation = []
        fetchers = {"resign": "unconfirmed_resign_teams", "bidding": "unconfirmed_bid_teams",
                    "matching": "unconfirmed_match_teams"}
        if fa_cog and self.state["fa_status"] in fetchers:
            async with aiosqlite.connect(DB_PATH) as db:
                season_number = await get_current_season(db)
                teams = await getattr(fa_cog, fetchers[self.state["fa_status"]])(db, season_number)
            self.awaiting_confirmation = [get_team_emoji_str(interaction.client, emoji_id) or name
                                          for _, name, emoji_id in teams]
        self._add_components()
        return self.create_embed()

    # --- what's showing -----------------------------------------------------

    @property
    def phase(self):
        season = self.state["season"]
        return season[3] if season else None

    def _season_line(self):
        from commands.season_commands import get_round_name
        season = self.state["season"]
        if season is None:
            return "No season yet - start one with **Start Season**."
        number, current_round, regular_rounds, status = season
        if status == "active":
            return f"Season {number} - 🟢 **{get_round_name(current_round, regular_rounds)}**"
        if status == "offseason":
            return f"Season {number} - 🔵 **Offseason**"
        return f"Season {number} - ⚫ Complete"

    def _fa_line(self, detail=False):
        """detail: also list the teams yet to confirm their re-signs, bids
        or matches (the free agency submenu only)."""
        status = self.state["fa_status"]
        line = FA_STATUS_LABELS.get(status, "Not running")
        what = {"resign": "re-signs", "bidding": "bids", "matching": "matches"}.get(status)
        if detail and what:
            line += (f"\n**Yet to confirm {what}:** " + " ".join(self.awaiting_confirmation)
                     if self.awaiting_confirmation else f"\n✅ Every team has confirmed its {what}")
        return line

    def _fa_lines(self):
        """The Free Agency submenu: status (and who's yet to confirm), then
        the phase's numbers - free agents (until it's completed), bids
        placed while bidding, winning bids while matching."""
        status = self.state["fa_status"]
        counts = self.state["fa_counts"]
        lines = [f"**Free agency:** {self._fa_line(detail=True)}", ""]
        if status != "completed":
            lines.append(f"**Free agents:** {counts['free_agents']}")
        if status == "bidding":
            lines.append(f"**Bids placed:** {counts['bids']}")
        elif status == "matching":
            lines.append(f"**Winning bids:** {counts['winning_bids']}")
        return lines if lines[-1] else lines[:-1]

    def _draft_lines(self):
        """The Draft submenu: the current season's National Draft and its
        status, any custom draft not yet completed, and the draft pool."""
        labels = {"future": "Upcoming", "current": "Upcoming", "in_progress": "🟢 In progress",
                  "completed": "✅ Completed"}
        drafts = ([self.state["national_draft"]] if self.state["national_draft"] else []) + self.state["custom_drafts"]
        lines = [f"**{name}** - {labels.get(status, status)}" for name, status in drafts] or ["No drafts"]
        lines += ["", f"**Players in draft pool:** {self.state['draft_pool']}"]
        return lines

    def _fixture_line(self):
        """Whether the current season (or, in the offseason, the coming
        one) has a fixture saved."""
        fixture = self.state["fixture"]
        if fixture is None:
            return "**Fixture:** no season yet"
        number, games = fixture
        if games:
            return f"**Fixture:** ✅ Season {number}'s fixture is saved ({games} games)"
        return f"**Fixture:** ⚠️ No fixture yet for Season {number} - make one with the Fixture Generator"

    def _preseason_line(self):
        preseason = self.state["preseason"]
        if preseason is None:
            return "Only runs in the offseason"
        number, changed = preseason
        if changed:
            return f"✅ Done for this offseason ({changed} players)"
        return "⏳ Not run yet this offseason"

    def _trade_line(self):
        line = "🟢 Open" if self.state["trade_open"] else "Closed"
        if self.state["awaiting_approval"]:
            line += f" - {self.state['awaiting_approval']} awaiting approval"
        return line

    def create_embed(self):
        title, lines = {
            None: ("🛠️ Admin Menu", [f"**Season:** {self._season_line()}"]
                   + ([] if self.phase == "active" else [f"**Free agency:** {self._fa_line()}"])
                   + ([f"**Trade period:** {self._trade_line()}"] if self.state["trade_open"] else [])
                   + ([] if self.phase == "active" else [f"**Preseason:** {self._preseason_line()}"])),
            "preseason": ("🛠️ Admin Menu - Preseason", [
                f"**Preseason:** {self._preseason_line()}", "",
                "Every player's OVR changes to simulate their development over the offseason - young players "
                "grow (faster for having played games, with a little luck), and older players "
                "decline. Run once each offseason: preview it first, then apply. It can be undone until "
                "the season starts.",
            ]),
            "fixtures": ("🛠️ Admin Menu - Fixtures", [f"**Season:** {self._season_line()}", self._fixture_line()]),
            "draft": ("🛠️ Admin Menu - Draft", self._draft_lines()),
            "free_agency": ("🛠️ Admin Menu - Free Agency", self._fa_lines()),
            "trade": ("🛠️ Admin Menu - Trade Period", [
                f"**Trade period:** {'🟢 Open' if self.state['trade_open'] else 'Closed'}",
                f"**Trades pending mod approval:** {self.state['trade_counts'].get('accepted', 0)}",
                "",
                f"**Active offers:** {self.state['trade_counts'].get('pending', 0)}",
                f"**Approved trades:** {self.state['trade_counts'].get('approved', 0)}",
                f"**Declined offers:** {self.state['trade_counts'].get('declined', 0)}",
            ]),
        }[self.section]
        embed = discord.Embed(title=title, color=discord.Color.dark_gold(), description="\n".join(lines))
        return embed

    def _button(self, label, row, callback, style=discord.ButtonStyle.secondary):
        button = discord.ui.Button(label=label, style=style, row=row)
        button.callback = callback
        self.add_item(button)

    def _add_components(self):
        self.clear_items()
        primary = discord.ButtonStyle.primary
        danger = discord.ButtonStyle.danger
        success = discord.ButtonStyle.success

        if self.section is None:
            # The main menu: a way into each area, plus starting/ending the
            # season. Match simulation only runs in a season, free agency
            # only in the offseason.
            if self.phase == "active":
                self._button("🏉 Match Simulation", 0, self._match_simulation, primary)
            self._button("📅 Fixtures", 0, self._open("fixtures"), primary)
            if self.phase != "active":
                self._button("💰 Free Agency", 0, self._open("free_agency"), primary)
            self._button("🔁 Trade Period", 0, self._open("trade"), primary)
            self._button("📝 Draft", 0, self._open("draft"), primary)
            if self.phase != "active":
                self._button("🏋️ Preseason", 0, self._open("preseason"), primary)
            if self.phase == "active":
                self._button("🏁 End Season", 1, self._end_season, danger)
            else:
                self._button("🟢 Start Season", 1, self._start_season, success)
            self._button("🔄 Refresh", 1, self._reload)
            return

        if self.section == "fixtures":
            self._button("📅 Fixture Generator", 0, self._generate_fixture)
            self._button("✏️ Fixture Editor", 0, self._fixture_editor)
            self._button("🏟️ Stadium Settings", 0, self._stadium_settings)
        elif self.section == "draft":
            self._button("➕ Create Custom Draft", 0, self._create_draft)
            self._button("✏️ Edit Draft", 0, self._edit_draft)
            if self.state["live_drafts"]:
                self._button("🎙️ Start Live Draft", 0, self._live_draft, primary)
        elif self.section == "free_agency":
            # A button for each next step /freeagencyperiod offers right now -
            # except Check Status, which this menu's status line replaces.
            for choice in self.fa_choices:
                if choice.value == "check_status":
                    continue
                style = (success if choice.value.startswith("start")
                         else danger if choice.value.startswith("end") else discord.ButtonStyle.secondary)
                self._button(choice.name[:80], 0, self._make_fa_callback(choice.value), style)
        elif self.section == "preseason":
            preseason = self.state["preseason"]
            if preseason is not None and not preseason[1]:
                self._button("▶️ Run Preseason", 0, self._preseason_preview, success)
            if preseason is not None and preseason[1]:
                self._button("↩️ Undo Preseason", 0, self._preseason_undo, danger)
        elif self.section == "trade":
            if self.state["trade_open"]:
                self._button("🔒 Close Trade Period", 0, self._trade_end, danger)
                pending = self.state["trade_counts"].get("accepted", 0)
                self._button(f"📋 Pending Trades ({pending})" if pending else "📋 Pending Trades", 0,
                             self._pending_trades)
                self._button("📨 Resend Trade Notification", 0, self._trade_resend)
            else:
                self._button("🔓 Open Trade Period", 0, self._trade_start, success)

        self._button("◀ Main Menu", 1, self._open(None))
        self._button("🔄 Refresh", 1, self._reload)

    def _open(self, section):
        async def callback(interaction: discord.Interaction):
            self.section = section
            await self._reload(interaction)
        return callback

    async def _reload(self, interaction: discord.Interaction):
        embed = await self.build(interaction)
        await interaction.response.edit_message(embed=embed, view=self)
        self.menu_interaction = interaction

    async def redraw(self):
        """Redraws the menu from the league's current state - called once an
        action finishes, so its status and buttons show what changed. Does
        nothing if the menu is too old for Discord to let it be edited."""
        if self.menu_interaction is None:
            return
        try:
            embed = await self.build(self.menu_interaction)
            await self.menu_interaction.edit_original_response(embed=embed, view=self)
        except discord.HTTPException:
            pass

    async def _run(self, interaction, name, **options):
        """Runs /name for this interaction, then redraws the menu."""
        await run_command(interaction, name, **options)
        await self.redraw()

    # --- actions with no options --------------------------------------------

    async def _match_simulation(self, interaction):
        """Swaps this menu's message over to the match simulation panel
        (which has its own way back to the main menu)."""
        cog = interaction.client.get_cog("MatchCommands")
        panel = await cog.build_match_simulation_panel(menu=self) if cog else None
        if panel is None:
            await interaction.response.send_message("❌ No active season!", ephemeral=True)
            return
        embed, view = panel
        await interaction.response.edit_message(embed=embed, view=view)
        view.panel_interaction = interaction

    async def _generate_fixture(self, interaction):
        """Turns this message into the fixture generator, whose Back button
        returns to the Fixtures submenu."""
        from commands.fixture_commands import build_fixture_menu, menu_embed, NO_FIXTURE_SEASON_MESSAGE
        view = await build_fixture_menu(interaction.client, on_back=self._reload)
        if view is None:
            await interaction.response.send_message(NO_FIXTURE_SEASON_MESSAGE, ephemeral=True)
            return
        await interaction.response.edit_message(embed=menu_embed(view.ctx), view=view)
        self.menu_interaction = interaction

    async def _preseason_preview(self, interaction):
        """Works out the preseason and shows it in this message - nothing is
        saved until Apply (see _PreseasonPreviewView)."""
        from commands.preseason import plan_preseason
        async with aiosqlite.connect(DB_PATH) as db:
            plan = await plan_preseason(db)
        if plan is None:
            await interaction.response.send_message("❌ The preseason only runs in the offseason.", ephemeral=True)
            return
        view = _PreseasonPreviewView(self, plan)
        await interaction.response.edit_message(embed=view.embed(interaction.client), view=view)
        self.menu_interaction = interaction

    async def _preseason_undo(self, interaction):
        preseason = self.state["preseason"]
        embed = discord.Embed(
            title="↩️ Undo Preseason?",
            description=(f"Every player's OVR goes back to how it was before this offseason's "
                         f"preseason ({preseason[1]} players). The lists already sent to team channels stay "
                         "there - you'd want to let coaches know.\n\nYou can run the preseason again after."),
            color=discord.Color.red())
        await interaction.response.edit_message(embed=embed, view=_PreseasonUndoView(self))
        self.menu_interaction = interaction

    async def _stadium_settings(self, interaction):
        """Turns this message into Stadium Settings, whose Back button
        returns to the Fixtures submenu."""
        from commands.fixture_commands import build_stadium_settings
        view = await build_stadium_settings(interaction.client, on_back=self._reload)
        if view is None:
            await interaction.response.send_message("❌ Start a season first.", ephemeral=True)
            return
        await interaction.response.edit_message(embed=view.embed(), view=view)
        self.menu_interaction = interaction

    async def _fixture_editor(self, interaction):
        """Turns this message into the fixture editor, whose Back button
        returns to the Fixtures submenu."""
        from commands.fixture_editor import build_fixture_editor, NO_EDITABLE_FIXTURE_MESSAGE
        view = await build_fixture_editor(interaction.client, on_back=self._reload)
        if view is None:
            await interaction.response.send_message(NO_EDITABLE_FIXTURE_MESSAGE, ephemeral=True)
            return
        await interaction.response.edit_message(embed=view.embed(), view=view)
        self.menu_interaction = interaction

    async def _pending_trades(self, interaction):
        """Turns this message into the pending-trades list, whose Back button
        returns to the Trade Period submenu."""
        from commands.trade_commands import PendingTradesView
        view = PendingTradesView(interaction.client, interaction.guild,
                                 interaction.client.get_cog("TradeCommands"), on_back=self._reload)
        embed = await view.create_page_embed()
        await view.add_page_buttons()
        await interaction.response.edit_message(embed=embed, view=view)
        self.menu_interaction = interaction

    async def _trade_start(self, interaction):
        await self._run(interaction, "tradeperiod", action="start")

    async def _trade_end(self, interaction):
        await self._run(interaction, "tradeperiod", action="end")

    def _make_fa_callback(self, action):
        async def callback(interaction):
            if action == "start_resign":
                await self._start_resign(interaction)
            else:
                await self._run(interaction, "freeagencyperiod", action=action)
        return callback

    async def _start_resign(self, interaction):
        """Starts the free re-sign period and refreshes this menu instead of
        posting the confirmation - only a problem (an error, or teams whose
        notification couldn't be posted) is shown."""
        await interaction.response.defer()
        messages = []

        async def collect(text):
            messages.append(text)
        await interaction.client.get_cog("FreeAgencyCommands").start_resign_period(interaction, send=collect)
        self.menu_interaction = interaction  # deferred, so its response is still the menu
        await self.redraw()
        for text in messages:
            if text.startswith("✅"):
                # The confirmation itself is dropped; only its "Not notified"
                # list (teams whose post couldn't be sent) is worth showing.
                if "⚠️" not in text:
                    continue
                text = "⚠️" + text.split("⚠️", 1)[1].split("Once all teams", 1)[0].rstrip()
            await interaction.followup.send(text, ephemeral=True)

    # --- actions that ask for options first ----------------------------------

    # --- starting and ending a season: a confirmation first ------------------
    # Neither asks for a length any more - the season's rounds and the
    # offseason before it are set in Fixtures -> Fixture Generator -> Season
    # Length, and these just show what's been set.

    async def _end_season(self, interaction):
        text, unfinished = await _end_season_summary()
        await interaction.response.send_message(text, ephemeral=True, view=_ConfirmView(
            self, "endseason", "End Season Anyway" if unfinished else "End Season", discord.ButtonStyle.danger,
            "Cancelled - the season is still running."))

    async def _start_season(self, interaction):
        await interaction.response.send_message(await _start_season_summary(), ephemeral=True, view=_ConfirmView(
            self, "startseason", "Start Season", discord.ButtonStyle.success, "Cancelled."))

    async def _create_draft(self, interaction):
        await interaction.response.send_modal(_OptionsModal(self,
            "Create Custom Draft", "createcustomdraft", [
                ("draft_name", "Draft name", None, True, str),
                ("rounds", "Rounds", "4", True),
                ("rookie_contract_years", "Rookie contract (years)", "3", True),
            ]))

    async def _trade_resend(self, interaction):
        await interaction.response.send_modal(_OptionsModal(self,
            "Resend Trade Notification", "tradeperiod",
            [("trade_id", "Trade ID", None, True)], fixed={"action": "resend"}))

    async def _edit_draft(self, interaction):
        """Swaps the Draft submenu's buttons for a dropdown of drafts (and
        Back); picking one turns this message into the draft editor, whose
        own Back button returns here."""
        async with aiosqlite.connect(DB_PATH) as db:
            names = [row[0] for row in await (await db.execute(
                "SELECT draft_name FROM drafts ORDER BY draft_id DESC")).fetchall()]
        if not names:
            await interaction.response.send_message("❌ No drafts yet - create one first.", ephemeral=True)
            return
        await interaction.response.edit_message(view=_InMenuDraftPickView(self, names, self._open_draft_editor))
        self.menu_interaction = interaction

    async def _open_draft_editor(self, interaction, draft_name):
        from commands.draft_commands import build_edit_draft_view
        view = await build_edit_draft_view(interaction.client, draft_name, on_back=self._reload)
        if view is None:
            await interaction.response.send_message(f"❌ Draft '{draft_name}' not found!", ephemeral=True)
            return
        await interaction.response.edit_message(embed=view.create_embed(), view=view)
        self.menu_interaction = interaction

    async def _live_draft(self, interaction):
        """Swaps the Draft submenu's buttons for a dropdown of the drafts
        ready to run (and Back); picking one posts its control panel."""
        async with aiosqlite.connect(DB_PATH) as db:
            names = [row[0] for row in await (await db.execute(
                "SELECT draft_name FROM drafts WHERE status IN ('current', 'in_progress') ORDER BY draft_id DESC"
            )).fetchall()]
        if not names:
            await interaction.response.send_message("❌ No draft is ready to run.", ephemeral=True)
            return
        await interaction.response.edit_message(view=_InMenuDraftPickView(self, names, self._start_live_draft))
        self.menu_interaction = interaction

    async def _start_live_draft(self, interaction, draft_name):
        # /livedraft defers this pick (so its response is still this
        # message) and replies privately; the menu then goes back to the
        # Draft submenu.
        await run_command(interaction, "livedraft", draft_name=draft_name)
        self.menu_interaction = interaction
        await self.redraw()


LENGTH_HINT = "*Set in Fixtures → Fixture Generator → 📏 Season Length.*"


async def _end_season_summary():
    """(End Season's confirmation text, whether the season is unfinished) -
    unfinished meaning its current round isn't its last, or a fixtured
    match is unplayed."""
    from commands.season_commands import get_round_name
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """SELECT season_id, season_number, current_round, regular_rounds, total_rounds, offseason_weeks
               FROM seasons WHERE status = 'active' LIMIT 1""")
        season = await cursor.fetchone()
        if not season:
            return "❌ No active season to end!", False
        season_id, season_number, current_round, regular_rounds, total_rounds, weeks = season
        cursor = await db.execute("SELECT COUNT(*) FROM matches WHERE season_id = ? AND simulated = 0", (season_id,))
        unplayed = (await cursor.fetchone())[0]
    weeks = weeks if weeks is not None else DEFAULT_OFFSEASON_WEEKS
    lines = [f"**End Season {season_number}?**", f"Offseason: **{weeks} weeks**", LENGTH_HINT]
    unfinished = current_round < total_rounds or unplayed > 0
    if unfinished:
        warning = (f"⚠️ **Not all of Season {season_number}'s games have been played** - it's only up to "
                   f"**{get_round_name(current_round, regular_rounds)}**")
        if unplayed:
            warning += f", with {unplayed} fixtured match{'es' if unplayed != 1 else ''} still unplayed"
        lines.insert(1, warning + ".")
    return "\n".join(lines), unfinished


async def _start_season_summary():
    """Start Season's confirmation text: the season about to start, its
    length, the offseason before it and whether it has a fixture yet."""
    from commands.season_commands import DEFAULT_SEASON_ROUNDS
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT season_number FROM seasons WHERE status = 'offseason' ORDER BY season_number DESC LIMIT 1")
        offseason = await cursor.fetchone()
        if not offseason:
            return f"**Start Season 1?**\nRegular season: **{DEFAULT_SEASON_ROUNDS} rounds**"
        number = offseason[0] + 1
        cursor = await db.execute("SELECT season_id, regular_rounds FROM seasons WHERE season_number = ?", (number,))
        row = await cursor.fetchone()
        rounds, games = DEFAULT_SEASON_ROUNDS, 0
        if row:
            rounds = row[1] or DEFAULT_SEASON_ROUNDS
            cursor = await db.execute("SELECT COUNT(*) FROM matches WHERE season_id = ?", (row[0],))
            games = (await cursor.fetchone())[0]
        from commands.preseason import preseason_applied
        developed = await preseason_applied(db, offseason[0])
    fixture = (f"✅ generated ({games} games)" if games
               else "⚠️ **none yet** - generate one first in Fixtures → Fixture Generator")
    preseason = ("✅ done" if developed
                 else "⚠️ **not run** - players won't develop this offseason (Preseason, on the main menu)")
    return "\n".join([f"**Start Season {number}?**", f"Regular season: **{rounds} rounds**",
                      f"Fixture: {fixture}", f"Preseason: {preseason}", LENGTH_HINT])


class _ConfirmView(discord.ui.View):
    """Confirm / Cancel for a big step (starting or ending a season). Confirm
    runs /command_name; the menu then redraws."""

    def __init__(self, menu, command_name, label, style, cancelled_text):
        super().__init__(timeout=300)
        self.menu = menu
        self.command_name = command_name
        self.cancelled_text = cancelled_text
        confirm = discord.ui.Button(label=label, style=style)
        confirm.callback = self._confirm
        self.add_item(confirm)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel.callback = self._cancel
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await is_admin_user(interaction)

    async def _confirm(self, interaction: discord.Interaction):
        self.stop()
        # The command defers this click, so its response is still this
        # confirmation - whose buttons are then taken away.
        await self.menu._run(interaction, self.command_name)
        try:
            await interaction.edit_original_response(view=None)
        except discord.HTTPException:
            pass

    async def _cancel(self, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(content=self.cancelled_text, view=None)


class _OptionsModal(discord.ui.Modal):
    """Asks for a command's options, then runs it. fields: (option name,
    label, default, required[, type]) - type is int unless given; a blank
    optional field is left out so the command's own default applies.
    fixed: options always passed as-is."""

    def __init__(self, menu, title, command_name, fields, fixed=None):
        super().__init__(title=title)
        self.menu = menu
        self.command_name = command_name
        self.fixed = fixed or {}
        self.fields = []
        for field in fields:
            name, label, default, required = field[:4]
            kind = field[4] if len(field) > 4 else int
            text = discord.ui.TextInput(label=label, default=default, required=required, max_length=100)
            self.add_item(text)
            self.fields.append((name, kind, text))

    async def on_submit(self, interaction: discord.Interaction):
        options = dict(self.fixed)
        for name, kind, text in self.fields:
            value = text.value.strip()
            if not value:
                continue
            try:
                options[name] = kind(value)
            except ValueError:
                await interaction.response.send_message(f"❌ **{text.label}** must be a whole number.", ephemeral=True)
                return
        await self.menu._run(interaction, self.command_name, **options)


class _PreseasonPreviewView(discord.ui.View):
    """The preseason worked out but not saved: a summary, then Apply (saves
    exactly this, and sends each team its list), Re-roll (a fresh one) or
    Back."""

    def __init__(self, menu, plan):
        super().__init__(timeout=1800)
        self.menu = menu
        self.plan = plan
        for label, style, callback in (("✅ Apply Preseason", discord.ButtonStyle.success, self._apply),
                                       ("🎲 Re-roll", discord.ButtonStyle.primary, self._reroll),
                                       ("◀ Back", discord.ButtonStyle.secondary, self._back)):
            button = discord.ui.Button(label=label, style=style)
            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await is_admin_user(interaction)

    def embed(self, bot):
        return discord.Embed(
            title=f"🏋️ Preseason Preview - before Season {self.plan.season_number + 1}",
            description="\n".join(self.plan.summary_lines(bot))[:4096]
            + "\n\n*Nothing is saved until you press Apply. Re-roll for a different result.*",
            color=discord.Color.teal())

    async def _apply(self, interaction: discord.Interaction):
        from commands.preseason import apply_plan, post_team_changes
        self.stop()
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        async with aiosqlite.connect(DB_PATH) as db:
            applied = await apply_plan(db, self.plan)
            posted = await post_team_changes(interaction.client, db, self.plan.season_number) if applied else 0
        self.menu.menu_interaction = interaction
        await self.menu.redraw()
        if applied:
            await interaction.followup.send(
                f"✅ Preseason applied - {sum(not c['draftee'] for c in self.plan.changes)} players developed. Each team's list was "
                f"sent to {posted} team channel{'s' if posted != 1 else ''}.", ephemeral=True)
        else:
            await interaction.followup.send("❌ This offseason's preseason has already been applied.", ephemeral=True)

    async def _reroll(self, interaction: discord.Interaction):
        from commands.preseason import plan_preseason
        async with aiosqlite.connect(DB_PATH) as db:
            plan = await plan_preseason(db)
        if plan is None:
            await interaction.response.send_message("❌ The preseason only runs in the offseason.", ephemeral=True)
            return
        self.stop()
        view = _PreseasonPreviewView(self.menu, plan)
        await interaction.response.edit_message(embed=view.embed(interaction.client), view=view)

    async def _back(self, interaction: discord.Interaction):
        self.stop()
        await self.menu._reload(interaction)


class _PreseasonUndoView(discord.ui.View):
    def __init__(self, menu):
        super().__init__(timeout=300)
        self.menu = menu

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await is_admin_user(interaction)

    @discord.ui.button(label="Undo Preseason", style=discord.ButtonStyle.danger)
    async def undo(self, interaction: discord.Interaction, button: discord.ui.Button):
        from commands.preseason import offseason_season, undo_preseason
        self.stop()
        async with aiosqlite.connect(DB_PATH) as db:
            season = await offseason_season(db)
            restored = await undo_preseason(db, season[0]) if season else 0
        await self.menu._reload(interaction)
        await interaction.followup.send(f"↩️ Preseason undone - {restored} players restored.", ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await self.menu._reload(interaction)


class _InMenuDraftPickView(discord.ui.View):
    """The menu's own message showing a dropdown of drafts, plus Back to
    the submenu. on_pick(interaction, draft_name) takes it from there."""

    def __init__(self, menu, names, on_pick):
        super().__init__(timeout=1800)
        self.menu = menu
        self.on_pick = on_pick
        self.select = discord.ui.Select(placeholder="Choose a draft...", row=0,
                                        options=[discord.SelectOption(label=name[:100], value=name)
                                                 for name in names[:25]])
        self.select.callback = self._picked
        self.add_item(self.select)
        back = discord.ui.Button(label="◀ Back", style=discord.ButtonStyle.secondary, row=1)
        back.callback = self._back
        self.add_item(back)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await is_admin_user(interaction)

    async def _picked(self, interaction: discord.Interaction):
        self.stop()
        await self.on_pick(interaction, self.select.values[0])

    async def _back(self, interaction: discord.Interaction):
        self.stop()
        await self.menu._reload(interaction)


class AdminMenuCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="adminmenu", description="[ADMIN] Run the league - season progression, match simulation, drafts, free agency and trades")
    async def admin_menu(self, interaction: discord.Interaction):
        if not await is_admin_user(interaction):
            await interaction.response.send_message("❌ You don't have permission to use this command.", ephemeral=True)
            return
        view = AdminMenuView()
        embed = await view.build(interaction)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        view.menu_interaction = interaction


async def setup(bot):
    await bot.add_cog(AdminMenuCommands(bot))
