"""The Fixture Editor - /adminmenu → Fixtures → Fixture Editor. Hand edits
to a season's saved fixture, one round at a time: add, edit and remove
matches.

What can be changed:
  - A match that's been played is locked, and so is every match in a round
    whose lineups have been announced (the current round once lineups are
    locked - a live or batch simulation only ever runs then) or that's
    already been passed. Locked matches are listed but can't be picked.
  - Regular-season matches: teams (with a Swap Home/Away button), timeslot,
    ground, name, round (Move Round), or remove it. A new match can be added
    to any open regular round.
  - Finals matches: timeslot and ground only - their teams and week come
    from the ladder (see finals_bracket).

Play order: everything that lists or simulates a round's matches goes by
match_id (see fixture_commands' module docstring), so after any change that
can affect it (a timeslot, a new match, a move) the round's unplayed
matches are re-sorted into timeslot order - their details are rewritten
across the round's existing match_ids, earliest timeslot on the lowest id,
and finals_bracket's links follow them (see reorder_round).

Each round also lists warnings that don't block anything: a team playing
twice, teams without a game, and two matches at one ground at overlapping
times (fixture_generator.slots_overlap)."""
import aiosqlite
import discord

import fixture_generator as fg
from config import DB_PATH
from utils import is_admin_user, build_team_options, add_page_buttons

TIMEOUT_SECONDS = 1800
NO_TIMESLOT = "none"
NO_GROUND = "none"


def slot_key(timeslot):
    """Play-order sort key for a timeslot name - a match with none (or an
    unrecognised one) goes after the round's timed matches."""
    try:
        return (0,) + fg.timeslot_order(timeslot)
    except (AttributeError, ValueError):
        return (1, 0, 0)


async def fetch_editor_seasons(db):
    """Seasons whose fixture can be edited: active or future, with a
    fixture saved. [(season_id, season_number, status)], earliest first."""
    cursor = await db.execute(
        """SELECT s.season_id, s.season_number, s.status FROM seasons s
           WHERE s.status IN ('active', 'future')
             AND EXISTS (SELECT 1 FROM matches m WHERE m.season_id = s.season_id)
           ORDER BY s.season_number""")
    return await cursor.fetchall()


async def reorder_round(db, season_id, round_number):
    """Re-sorts a round's unplayed matches into timeslot order across their
    existing match_ids (lowest id = earliest timeslot), moving finals_bracket
    links along with them. Returns {old match_id: new match_id}."""
    cursor = await db.execute(
        """SELECT match_id, home_team_id, away_team_id, timeslot, match_name, ground FROM matches
           WHERE season_id = ? AND round_number = ? AND simulated = 0 ORDER BY match_id""",
        (season_id, round_number))
    rows = await cursor.fetchall()
    ids = [row[0] for row in rows]
    ordered = sorted(rows, key=lambda row: (slot_key(row[3]), row[0]))
    mapping = {row[0]: new_id for new_id, row in zip(ids, ordered)}
    for new_id, row in zip(ids, ordered):
        if row[0] != new_id:
            await db.execute(
                """UPDATE matches SET home_team_id = ?, away_team_id = ?, timeslot = ?, match_name = ?, ground = ?
                   WHERE match_id = ?""",
                (*row[1:], new_id))
    if any(old != new for old, new in mapping.items()) and ids:
        placeholders = ",".join("?" * len(ids))
        cursor = await db.execute(
            f"SELECT bracket_id, match_id FROM finals_bracket WHERE season_id = ? AND match_id IN ({placeholders})",
            (season_id, *ids))
        for bracket_id, match_id in await cursor.fetchall():
            await db.execute("UPDATE finals_bracket SET match_id = ? WHERE bracket_id = ?",
                             (mapping[match_id], bracket_id))
    return mapping


class Match:
    def __init__(self, row):
        (self.match_id, self.round_number, self.home, self.away, self.timeslot, self.name, self.ground,
         self.simulated, self.home_score, self.away_score, self.ground_short) = row


class Editor:
    """One season's fixture as the editor sees it, loaded fresh after every change."""

    def __init__(self, bot, ctx, seasons, season_row, matches):
        self.bot = bot
        self.ctx = ctx  # fixture_commands.FixtureContext - teams, grounds, display helpers
        self.seasons = seasons
        self.status, self.current_round, self.lineups_locked, self.regular_rounds, self.total_rounds = season_row
        self.matches = matches

    @property
    def season_id(self):
        return self.ctx.season_id

    @property
    def rounds(self):
        """Every regular round, plus the finals weeks that have matches."""
        return sorted(set(range(1, self.regular_rounds + 1)) | {m.round_number for m in self.matches})

    def round_name(self, round_number):
        from commands.season_commands import get_round_name
        return get_round_name(round_number, self.regular_rounds)

    def is_finals(self, round_number):
        return round_number > self.regular_rounds

    def round_open(self, round_number):
        """Whether this round's unplayed matches can still change: not yet
        reached, or the current round before its lineups are announced."""
        if self.status != "active":
            return True
        return round_number > self.current_round or (round_number == self.current_round and not self.lineups_locked)

    def locked(self, match):
        return bool(match.simulated) or not self.round_open(match.round_number)

    def round_matches(self, round_number):
        return sorted((m for m in self.matches if m.round_number == round_number), key=lambda m: m.match_id)

    def match(self, match_id):
        return next((m for m in self.matches if m.match_id == match_id), None)

    def home_ground(self, team_id):
        """The team's home ground's name, or None if it has none."""
        return self.ctx.ground_name(self.ctx.home_ground(team_id))

    def default_round(self):
        """Where the editor opens: the first open round, else round 1."""
        return next((r for r in self.rounds if self.round_open(r) and not self.is_finals(r)), self.rounds[0])

    def match_line(self, match):
        """The timeslot in a fixed-width code span (so every line's team
        emojis start in the same place, as in the Fixture Generator's
        preview), the game, its ground and name, then ✅ score or 🔒."""
        slot = fg.short_timeslot(match.timeslot) if slot_key(match.timeslot)[0] == 0 else "No timeslot"
        line = f"`{slot:<13}` {self.ctx.game_display(match.home, match.away)}"
        line += f" · {match.ground_short}" if match.ground else " · no ground"
        if match.name:
            line += f" · **{match.name}**"
        if match.simulated:
            line += f" · ✅ {match.home_score}-{match.away_score}"
        elif self.locked(match):
            line += " · 🔒"
        return line

    def warnings(self, round_number):
        """Problems worth a look in a regular round - none of them block."""
        if self.is_finals(round_number):
            return []
        games = self.round_matches(round_number)
        warnings = []
        counts = {}
        for m in games:
            for team in (m.home, m.away):
                counts[team] = counts.get(team, 0) + 1
        twice = [team for team, count in counts.items() if count > 1]
        if twice:
            warnings.append("Playing more than once: " + " ".join(self.ctx.team_display(t) for t in twice))
        missing = [team_id for team_id, _, _ in self.ctx.teams if team_id not in counts]
        if missing and games:
            warnings.append("No game: " + " ".join(self.ctx.team_display(t) for t in missing))
        for i, a in enumerate(games):
            for b in games[i + 1:]:
                if (a.ground and a.ground == b.ground and slot_key(a.timeslot)[0] == 0
                        and slot_key(b.timeslot)[0] == 0 and fg.slots_overlap(a.timeslot, b.timeslot)):
                    warnings.append(f"Ground clash at {a.ground_short}: {self.ctx.game_display(a.home, a.away)} "
                                    f"({a.timeslot}) and {self.ctx.game_display(b.home, b.away)} ({b.timeslot})")
        return warnings


async def load_editor(bot, season_id=None):
    """The Editor for this season (default: the earliest editable one), or
    None if no season has a fixture that can be edited."""
    from commands.fixture_commands import load_context
    async with aiosqlite.connect(DB_PATH) as db:
        seasons = await fetch_editor_seasons(db)
        if not seasons:
            return None
        if season_id not in [s[0] for s in seasons]:
            season_id = seasons[0][0]
        ctx = await load_context(db, season_id, bot)
        cursor = await db.execute(
            "SELECT status, current_round, lineups_locked, regular_rounds, total_rounds FROM seasons WHERE season_id = ?",
            (season_id,))
        season_row = await cursor.fetchone()
        cursor = await db.execute(
            """SELECT m.match_id, m.round_number, m.home_team_id, m.away_team_id, m.timeslot, m.match_name,
                      m.ground, m.simulated, m.home_score, m.away_score, COALESCE(NULLIF(g.abbreviation, ''), m.ground)
               FROM matches m LEFT JOIN grounds g ON g.name = m.ground COLLATE NOCASE
               WHERE m.season_id = ? ORDER BY m.round_number, m.match_id""",
            (season_id,))
        matches = [Match(row) for row in await cursor.fetchall()]
    return Editor(bot, ctx, seasons, season_row, matches)


NO_EDITABLE_FIXTURE_MESSAGE = ("❌ There's no fixture to edit - only an active or upcoming season's saved fixture "
                               "can be edited. Make one with the Fixture Generator first.")


async def build_fixture_editor(bot, on_back):
    """The editor's round screen, or None if there's nothing to edit.
    on_back(interaction) leaves the editor (the admin menu's Fixtures)."""
    editor = await load_editor(bot)
    if editor is None:
        return None
    return RoundView(editor, editor.default_round(), on_back)


# --- dropdowns shared by the add and edit screens ------------------------------

def timeslot_options(selected):
    options = [discord.SelectOption(label="No timeslot", value=NO_TIMESLOT, default=selected is None)]
    for day in fg.DAYS:
        for time_of_day in fg.TIMES_OF_DAY:
            name = f"{day} {time_of_day}"
            options.append(discord.SelectOption(label=name, value=name, default=selected == name))
    return options[:25]


def ground_options(editor, selected):
    names = [name for _, name, _, _ in editor.ctx.grounds]
    if selected and selected not in names:
        names.insert(0, selected)  # a ground that's since been removed from Stadium Settings
    options = [discord.SelectOption(label="No ground", value=NO_GROUND, default=not selected)]
    options += [discord.SelectOption(label=name[:100], value=name[:100], default=name == selected) for name in names]
    return options[:25]


class _Select(discord.ui.Select):
    """A dropdown that hands its picked value to on_pick(interaction, value)."""

    def __init__(self, placeholder, options, row, on_pick, disabled=False):
        super().__init__(placeholder=placeholder, options=options, row=row, disabled=disabled)
        self.on_pick = on_pick

    async def callback(self, interaction):
        await self.on_pick(interaction, self.values[0])


class _AdminView(discord.ui.View):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if await is_admin_user(interaction):
            return True
        await interaction.response.send_message("❌ You don't have permission to use this menu.", ephemeral=True)
        return False

    def button(self, label, style, row, callback, disabled=False):
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
        button.callback = callback
        self.add_item(button)


class _NumberModal(discord.ui.Modal):
    def __init__(self, title, label, default, on_number):
        super().__init__(title=title)
        self.number = discord.ui.TextInput(label=label, default=str(default), max_length=3)
        self.add_item(self.number)
        self.on_number = on_number

    async def on_submit(self, interaction):
        try:
            value = int(self.number.value.strip())
        except ValueError:
            await interaction.response.send_message("❌ That needs to be a whole number.", ephemeral=True)
            return
        await self.on_number(interaction, value)


class _GoToRoundModal(discord.ui.Modal):
    """Go to Round...: a round number, or a finals week's abbreviation (WC,
    QE, SF, PF, GF - see season_commands.parse_round_input)."""

    def __init__(self, round_view):
        from commands.season_commands import ROUND_INPUT_LABEL, round_input_text
        super().__init__(title="Go to Round")
        self.round_view = round_view
        self.round = discord.ui.TextInput(
            label=ROUND_INPUT_LABEL, max_length=40,
            default=round_input_text(round_view.round_number, round_view.editor.regular_rounds))
        self.add_item(self.round)

    async def on_submit(self, interaction):
        from commands.season_commands import parse_round_input
        editor = self.round_view.editor
        text = self.round.value.strip()
        target = parse_round_input(text, editor.regular_rounds)
        if target not in editor.rounds:
            await interaction.response.send_message(
                f"❌ Season {editor.ctx.season_number} has no fixture for \"{text}\".", ephemeral=True)
            return
        await self.round_view.show(interaction, target)


# --- a round ----------------------------------------------------------------------

class RoundView(_AdminView):
    """One round's matches in play order, a dropdown to edit one, and Add Match."""

    def __init__(self, editor, round_number, on_back):
        super().__init__(timeout=TIMEOUT_SECONDS)
        self.editor = editor
        self.round_number = round_number if round_number in editor.rounds else editor.default_round()
        self.on_back = on_back

        editable = [m for m in editor.round_matches(self.round_number) if not editor.locked(m)]
        if editable:
            options = [discord.SelectOption(
                label=f"{editor.ctx.game_text(m.home, m.away)}"[:100],
                description=(m.timeslot or "No timeslot")[:100], value=str(m.match_id)) for m in editable[:25]]
            self.add_item(_Select("Pick a match to edit...", options, 0, self._pick_match))
        else:
            self.add_item(_Select("No matches here can be edited", [discord.SelectOption(label="-", value="-")],
                                  0, self._pick_match, disabled=True))

        rounds = editor.rounds
        add_page_buttons(self, rounds.index(self.round_number), len(rounds), self._go_to_page, row=1,
                         count_label="Round")

        if len(editor.seasons) > 1:
            options = [discord.SelectOption(label=f"Season {number}", description=status.capitalize(),
                                            value=str(season_id), default=season_id == editor.season_id)
                       for season_id, number, status in editor.seasons[:25]]
            self.add_item(_Select("Season...", options, 2, self._pick_season))

        can_add = editor.round_open(self.round_number) and not editor.is_finals(self.round_number)
        self.button("➕ Add Match", discord.ButtonStyle.success, 3, self._add, disabled=not can_add)
        self.button("Go to Round...", discord.ButtonStyle.secondary, 3, self._go_to)
        self.button("◀ Back", discord.ButtonStyle.secondary, 3, self._back)

    def embed(self, note=None):
        editor, r = self.editor, self.round_number
        lines = [editor.match_line(m) for m in editor.round_matches(r)] or ["*No matches*"]
        if editor.is_finals(r):
            status = "Finals - only a match's timeslot and ground can be changed."
        elif not editor.round_open(r):
            status = "🔒 Locked - this round's lineups are announced, or it's already been played."
        else:
            status = "Pick a match to edit it, or add one."
        description = "\n".join(([note, ""] if note else []) + [status, ""] + lines)
        warnings = editor.warnings(r)
        if warnings:
            description += "\n\n" + "\n".join(f"⚠️ {w}" for w in warnings)
        return discord.Embed(title=f"Fixture Editor - Season {editor.ctx.season_number} · {editor.round_name(r)}",
                             description=description[:4096], color=discord.Color.blurple())

    async def show(self, interaction, round_number=None, note=None, season_id=None):
        """Reloads and redraws the round screen."""
        editor = await load_editor(self.editor.bot, season_id or self.editor.season_id)
        if editor is None:
            await interaction.response.edit_message(content=NO_EDITABLE_FIXTURE_MESSAGE, embed=None, view=None)
            return
        view = RoundView(editor, round_number or self.round_number, self.on_back)
        await interaction.response.edit_message(embed=view.embed(note), view=view)

    async def _go_to_page(self, interaction, page):
        await self.show(interaction, self.editor.rounds[page])

    async def _pick_season(self, interaction, value):
        editor = await load_editor(self.editor.bot, int(value))
        view = RoundView(editor, editor.default_round(), self.on_back)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    async def _go_to(self, interaction):
        await interaction.response.send_modal(_GoToRoundModal(self))

    async def _pick_match(self, interaction, value):
        if value == "-":
            return
        editor = await load_editor(self.editor.bot, self.editor.season_id)
        match = editor.match(int(value))
        if match is None or editor.locked(match):
            view = RoundView(editor, self.round_number, self.on_back)
            await interaction.response.edit_message(
                embed=view.embed("🔒 That match can't be changed any more."), view=view)
            return
        view = MatchView(self, editor, match)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    async def _add(self, interaction):
        view = AddMatchView(self)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    async def _back(self, interaction):
        self.stop()
        await self.on_back(interaction)


# --- one match ----------------------------------------------------------------------

class MatchView(_AdminView):
    """Edit one match - every change saves straight away. Finals matches
    only get the timeslot and ground dropdowns."""

    def __init__(self, round_view, editor, match):
        super().__init__(timeout=TIMEOUT_SECONDS)
        self.round_view = round_view
        self.editor = editor
        self.match = match
        finals = editor.is_finals(match.round_number)
        teams = editor.ctx.teams
        row = 0
        if not finals:
            self.add_item(_Select("Home team...", build_team_options(editor.bot, teams, selected=match.home),
                                  0, self._pick_home))
            self.add_item(_Select("Away team...", build_team_options(editor.bot, teams, selected=match.away),
                                  1, self._pick_away))
            row = 2
        self.add_item(_Select("Timeslot...", timeslot_options(match.timeslot), row, self._pick_timeslot))
        self.add_item(_Select("Ground...", ground_options(editor, match.ground), row + 1, self._pick_ground,
                              disabled=not editor.ctx.grounds and not match.ground))
        buttons_row = row + 2
        if not finals:
            self.button("⇄ Swap Home/Away", discord.ButtonStyle.secondary, buttons_row, self._swap)
            self.button("Move Round...", discord.ButtonStyle.primary, buttons_row, self._move)
            self.button("Rename...", discord.ButtonStyle.primary, buttons_row, self._rename)
            self.button("Remove", discord.ButtonStyle.danger, buttons_row, self._remove)
        self.button("◀ Back", discord.ButtonStyle.secondary, buttons_row, self._back)

    def embed(self, note=None):
        editor, m = self.editor, self.match
        lines = ([note, ""] if note else []) + [
            f"**{editor.ctx.game_display(m.home, m.away)}**",
            f"**Round:** {editor.round_name(m.round_number)}",
            f"**Timeslot:** {m.timeslot or 'None'}",
            f"**Ground:** {m.ground or 'None'}",
        ]
        if not editor.is_finals(m.round_number):
            lines.append(f"**Name:** {m.name or 'None'}")
            lines += ["", "Changes save as soon as you pick them. Changing the home team also moves the game "
                          "to their home ground (if they have one) - pick another ground after if needed."]
        else:
            lines += ["", "A finals match's teams and week come from the ladder - only its timeslot and ground "
                          "can be changed."]
        return discord.Embed(title="Fixture Editor - Edit Match", description="\n".join(lines),
                             color=discord.Color.blurple())

    async def _save(self, interaction, note, reorder_rounds=(), **fields):
        """Saves these columns on the match (unless it's been locked since),
        re-sorts any rounds whose order may have changed, and redraws."""
        editor = await load_editor(self.editor.bot, self.editor.season_id)
        current = editor.match(self.match.match_id)
        if current is None or editor.locked(current):
            view = RoundView(editor, self.match.round_number, self.round_view.on_back)
            await interaction.response.edit_message(
                embed=view.embed("🔒 That match can't be changed any more - nothing was saved."), view=view)
            return
        match_id = self.match.match_id
        async with aiosqlite.connect(DB_PATH) as db:
            if fields:
                columns = ", ".join(f"{column} = ?" for column in fields)
                await db.execute(f"UPDATE matches SET {columns} WHERE match_id = ?", (*fields.values(), match_id))
            for round_number in reorder_rounds:
                mapping = await reorder_round(db, editor.season_id, round_number)
                match_id = mapping.get(match_id, match_id)
            await db.commit()
        await self.redraw(interaction, match_id, note)

    async def redraw(self, interaction, match_id, note=None):
        editor = await load_editor(self.editor.bot, self.editor.season_id)
        match = editor.match(match_id)
        view = MatchView(self.round_view, editor, match)
        await interaction.response.edit_message(embed=view.embed(note), view=view)

    def _with_home(self, home, away):
        """Fields for new teams - the ground follows a new home team to its home ground."""
        fields = {"home_team_id": home, "away_team_id": away}
        if home != self.match.home and self.editor.home_ground(home):
            fields["ground"] = self.editor.home_ground(home)
        return fields

    async def _pick_home(self, interaction, value):
        home = int(value)
        away = self.match.home if home == self.match.away else self.match.away  # picking the away team swaps
        await self._save(interaction, "✅ Saved.", **self._with_home(home, away))

    async def _pick_away(self, interaction, value):
        away = int(value)
        home = self.match.away if away == self.match.home else self.match.home
        await self._save(interaction, "✅ Saved.", **self._with_home(home, away))

    async def _swap(self, interaction):
        await self._save(interaction, "✅ Swapped home and away.", **self._with_home(self.match.away, self.match.home))

    async def _pick_timeslot(self, interaction, value):
        await self._save(interaction, "✅ Saved.", reorder_rounds=(self.match.round_number,),
                         timeslot=None if value == NO_TIMESLOT else value)

    async def _pick_ground(self, interaction, value):
        await self._save(interaction, "✅ Saved.", ground=None if value == NO_GROUND else value)

    async def _move(self, interaction):
        editor = self.editor

        async def move(modal_interaction, number):
            if not 1 <= number <= editor.regular_rounds:
                await modal_interaction.response.send_message(
                    f"❌ Pick a regular-season round (1-{editor.regular_rounds}).", ephemeral=True)
                return
            if not editor.round_open(number):
                await modal_interaction.response.send_message(
                    f"❌ Round {number} is locked - its lineups are announced or it's been played.", ephemeral=True)
                return
            if number == self.match.round_number:
                await modal_interaction.response.send_message("❌ It's already in that round.", ephemeral=True)
                return
            await self._save(modal_interaction, f"✅ Moved to Round {number}.",
                             reorder_rounds=(self.match.round_number, number), round_number=number)
        await interaction.response.send_modal(
            _NumberModal("Move Match", "Move to round", self.match.round_number, move))

    async def _rename(self, interaction):
        from commands.fixture_commands import NameModal

        async def rename(modal_interaction, name):
            await self._save(modal_interaction, "✅ Renamed." if name else "✅ Name removed.", match_name=name or None)
        await interaction.response.send_modal(NameModal(
            "Rename Match", "Name (optional)", rename, default=self.match.name, required=False,
            placeholder="e.g. Anzac Day Clash - leave blank for none"))

    async def _remove(self, interaction):
        editor = await load_editor(self.editor.bot, self.editor.season_id)
        current = editor.match(self.match.match_id)
        if current is None or editor.locked(current):
            note = "🔒 That match can't be changed any more - nothing was removed."
        else:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("DELETE FROM matches WHERE match_id = ?", (current.match_id,))
                await db.commit()
            note = f"✅ Removed {editor.ctx.game_display(current.home, current.away)}."
        await self.round_view.show(interaction, self.match.round_number, note)

    async def _back(self, interaction):
        await self.round_view.show(interaction, self.match.round_number)


# --- adding a match ----------------------------------------------------------------

class AddMatchView(_AdminView):
    """Pick the teams, timeslot and ground for a new match in the round.
    The ground follows the home team's home ground until one is picked."""

    def __init__(self, round_view, home=None, away=None, timeslot=None, ground=None, ground_picked=False, note=None):
        super().__init__(timeout=TIMEOUT_SECONDS)
        self.round_view = round_view
        self.editor = editor = round_view.editor
        self.home, self.away, self.timeslot, self.ground = home, away, timeslot, ground
        self.ground_picked = ground_picked
        self.note = note
        teams = editor.ctx.teams
        self.add_item(_Select("Home team...", build_team_options(editor.bot, teams, selected=home), 0, self._pick_home))
        self.add_item(_Select("Away team...", build_team_options(editor.bot, teams, selected=away), 1, self._pick_away))
        self.add_item(_Select("Timeslot...", timeslot_options(timeslot), 2, self._pick_timeslot))
        self.add_item(_Select("Ground...", ground_options(editor, ground), 3, self._pick_ground,
                              disabled=not editor.ctx.grounds))
        ready = home is not None and away is not None and home != away
        self.button("Add Match", discord.ButtonStyle.success, 4, self._add, disabled=not ready)
        self.button("Cancel", discord.ButtonStyle.secondary, 4, self._cancel)

    def embed(self):
        editor = self.editor
        game = (editor.ctx.game_display(self.home, self.away) if self.home and self.away
                else "*Pick the home and away teams*")
        lines = ([self.note, ""] if self.note else []) + [
            f"**{game}**",
            f"**Round:** {editor.round_name(self.round_view.round_number)}",
            f"**Timeslot:** {self.timeslot or 'None'}",
            f"**Ground:** {self.ground or 'None'}",
        ]
        return discord.Embed(title="Fixture Editor - Add Match", description="\n".join(lines),
                             color=discord.Color.green())

    async def _redraw(self, interaction, note=None):
        view = AddMatchView(self.round_view, self.home, self.away, self.timeslot, self.ground, self.ground_picked,
                            note)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    async def _pick_home(self, interaction, value):
        self.home = int(value)
        if not self.ground_picked:
            self.ground = self.editor.home_ground(self.home)
        await self._redraw(interaction, ":exclamation: Pick two different teams." if self.home == self.away else None)

    async def _pick_away(self, interaction, value):
        self.away = int(value)
        await self._redraw(interaction, ":exclamation: Pick two different teams." if self.home == self.away else None)

    async def _pick_timeslot(self, interaction, value):
        self.timeslot = None if value == NO_TIMESLOT else value
        await self._redraw(interaction)

    async def _pick_ground(self, interaction, value):
        self.ground = None if value == NO_GROUND else value
        self.ground_picked = True
        await self._redraw(interaction)

    async def _add(self, interaction):
        editor = await load_editor(self.editor.bot, self.editor.season_id)
        r = self.round_view.round_number
        if not editor.round_open(r) or editor.is_finals(r):
            await self.round_view.show(interaction, r, "🔒 This round is locked now - nothing was added.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """INSERT INTO matches (season_id, round_number, home_team_id, away_team_id,
                                        home_score, away_score, simulated, timeslot, match_name, ground)
                   VALUES (?, ?, ?, ?, 0, 0, 0, ?, NULL, ?)""",
                (editor.season_id, r, self.home, self.away, self.timeslot, self.ground))
            await reorder_round(db, editor.season_id, r)
            await db.commit()
        await self.round_view.show(interaction, r, f"✅ Added {editor.ctx.game_display(self.home, self.away)}.")

    async def _cancel(self, interaction):
        await self.round_view.show(interaction, self.round_view.round_number)
