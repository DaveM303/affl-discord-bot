import discord
from discord.ext import commands
from discord import app_commands
import aiosqlite
import json
from config import DB_PATH
from utils import is_admin_user, get_team_emoji, get_team_emoji_str, build_team_options
# Aliased - PendingTradesView has its own method called add_page_buttons.
from utils import add_page_buttons as add_standard_page_buttons, add_share_button
from commands.lineup_commands import clear_departed_players_from_lineups

# Canonical embed color per trade state, used by build_trade_embed() so every
# trade-detail embed renders consistently regardless of which flow built it
TRADE_COLOR_OFFERED = discord.Color.gold()      # new offer / awaiting response
TRADE_COLOR_PENDING_APPROVAL = discord.Color.orange()  # awaiting moderator approval
TRADE_COLOR_APPROVED = discord.Color.green()    # accepted / approved
TRADE_COLOR_REJECTED = discord.Color.red()      # declined / vetoed
TRADE_COLOR_WITHDRAWN = discord.Color.dark_gray()  # cancelled by the offering team

# Trades a button click is acting on right now - see claim_trade.
_TRADES_IN_PROGRESS = set()

# What claim_trade says when a trade has moved on from the status a button
# needs, keyed by the status it's in now.
_TRADE_STATUS_TEXT = {
    'pending': "is still waiting for a response",
    'accepted': "has already been accepted and is awaiting approval",
    'declined': "has already been declined",
    'approved': "has already been approved",
    'vetoed': "has already been vetoed",
    'withdrawn': "was withdrawn",
    'countered': "was replaced by a counter-offer",
    'expired': "has expired",
    'voided': "was voided - something in it has changed clubs since it was offered",
}


async def claim_trade(trade_id, required_status):
    """Lets one click at a time act on a trade, and only while it's still in
    required_status ('pending' to accept/decline, 'accepted' to approve/
    veto). Without this, a double-click - or a click on an old message's
    button - ran a whole accept/approve/veto twice: a second set of
    notifications, a second post to the moderators, or the trade itself
    executed twice. Returns None if the caller may go ahead (it must then
    call release_trade(trade_id) when done, even on error), else a message
    saying why not.

    The id is reserved before the status is read, so a second click
    arriving mid-check is turned away rather than also passing it."""
    if trade_id in _TRADES_IN_PROGRESS:
        return "⏳ This trade is already being processed."
    _TRADES_IN_PROGRESS.add(trade_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT status FROM trades WHERE trade_id = ?", (trade_id,))
        row = await cursor.fetchone()
    if row is None or row[0] != required_status:
        _TRADES_IN_PROGRESS.discard(trade_id)
        if row is None:
            return "❌ Trade not found!"
        return f"❌ This trade {_TRADE_STATUS_TEXT.get(row[0], f'is {row[0]}')}."
    return None


def release_trade(trade_id):
    _TRADES_IN_PROGRESS.discard(trade_id)

class TradeCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def is_admin(self, interaction: discord.Interaction) -> bool:
        """Check if user has admin permissions"""
        return await is_admin_user(interaction)

    async def get_bot_logs_channel(self, db):
        """Get the bot logs channel from settings"""
        cursor = await db.execute(
            "SELECT setting_value FROM settings WHERE setting_key = 'bot_logs_channel_id'"
        )
        result = await cursor.fetchone()
        if result and result[0]:
            try:
                return self.bot.get_channel(int(result[0]))
            except Exception:
                return None
        return None

    def format_pick_display(self, pick_number, season_number, round_number, emoji_id, current_season):
        """
        Format pick display based on whether it's a current or future pick.

        Args:
            pick_number: The pick number (NULL for future picks)
            season_number: The season this pick belongs to
            round_number: The round number (1-4)
            emoji_id: The emoji ID for the original team
            current_season: The current active season number

        Returns:
            Formatted string like "Pick #5" or "S10 1st (🦅)"
        """
        if pick_number is not None:
            # Current draft with ladder set - use pick number
            return f"Pick #{pick_number}"
        else:
            # Future draft - format as "Future 1st ([emoji] S10)"
            # Draft for Season N is named "Season N-1 National Draft", so use season_number - 1
            round_suffix = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th"}.get(round_number, f"{round_number}th")
            emoji_str = get_team_emoji_str(self.bot, emoji_id)
            return f"Future {round_suffix} ({emoji_str}S{season_number - 1})"

    async def void_stale_trades(self, approved_trade_id, player_ids, pick_ids):
        """Called once a trade has been approved and executed (or, with
        approved_trade_id None, once draft picks have been used or spent in
        a live draft - see draft_commands.void_trades_for_picks): voids
        every other open offer (pending, or accepted and awaiting approval)
        that shares a player or pick with it AND can no longer go ahead -
        some player isn't with the team offering him any more, or some pick
        has changed hands, been used, or no longer exists. Offers that still
        work (e.g. the new club offering the same player on) are left alone.
        Both teams in each voided offer are told what happened. Best-effort
        - whatever caused it is already committed, so this never raises."""
        moved_players, moved_picks = set(player_ids), set(pick_ids)
        if not moved_players and not moved_picks:
            return
        voided = []  # (trade_id, init_team_id, recv_team_id, players/picks json x4, reasons)
        try:
            async with aiosqlite.connect(DB_PATH) as db:
                cursor = await db.execute(
                    """SELECT trade_id, initiating_team_id, receiving_team_id, initiating_players,
                              receiving_players, initiating_picks, receiving_picks, status
                       FROM trades WHERE status IN ('pending', 'accepted') AND trade_id != ?""",
                    (approved_trade_id or 0,)
                )
                open_trades = await cursor.fetchall()

                for (trade_id, init_team_id, recv_team_id, init_players_json, recv_players_json,
                     init_picks_json, recv_picks_json, status) in open_trades:
                    sides = (
                        (init_team_id, json.loads(init_players_json or "[]"), json.loads(init_picks_json or "[]")),
                        (recv_team_id, json.loads(recv_players_json or "[]"), json.loads(recv_picks_json or "[]")),
                    )
                    if not any(moved_players & set(players) or moved_picks & set(picks) for _, players, picks in sides):
                        continue

                    reasons = []
                    for team_id, players, picks in sides:
                        for player_id in players:
                            cursor = await db.execute(
                                """SELECT p.name, p.team_id, t.team_name FROM players p
                                   LEFT JOIN teams t ON p.team_id = t.team_id WHERE p.player_id = ?""",
                                (player_id,)
                            )
                            row = await cursor.fetchone()
                            if row is None:
                                reasons.append("A player in it is no longer in the league")
                            elif row[1] != team_id:
                                reasons.append(f"**{row[0]}** has since moved to "
                                               + (f"**{row[2]}**" if row[2] else "the delisted list"))
                        for pick_id in picks:
                            cursor = await db.execute(
                                """SELECT dp.current_team_id, dp.player_selected_id, dp.passed, t.team_name
                                   FROM draft_picks dp LEFT JOIN teams t ON dp.current_team_id = t.team_id
                                   WHERE dp.pick_id = ?""",
                                (pick_id,)
                            )
                            row = await cursor.fetchone()
                            shown = (await self.format_picks_for_display(db, json.dumps([pick_id])) or ["A pick"])[0]
                            if row is None:
                                reasons.append(f"{shown} no longer exists")
                            elif row[1] is not None or row[2]:
                                reasons.append(f"{shown} has been used")
                            elif row[0] != team_id:
                                reasons.append(f"{shown} now belongs to **{row[3]}**")

                    if reasons:
                        cursor = await db.execute(
                            "UPDATE trades SET status = 'voided' WHERE trade_id = ? AND status = ?",
                            (trade_id, status)
                        )
                        if cursor.rowcount:
                            voided.append((trade_id, init_team_id, recv_team_id, init_players_json,
                                           recv_players_json, init_picks_json, recv_picks_json, reasons))
                await db.commit()

                for (trade_id, init_team_id, recv_team_id, init_players_json, recv_players_json,
                     init_picks_json, recv_picks_json, reasons) in voided:
                    teams = {}
                    for team_id in (init_team_id, recv_team_id):
                        cursor = await db.execute(
                            "SELECT channel_id, emoji_id FROM teams WHERE team_id = ?", (team_id,)
                        )
                        teams[team_id] = await cursor.fetchone() or (None, None)

                    async def items(players_json, picks_json):
                        found = list(await self.format_picks_for_display(db, picks_json)) if picks_json else []
                        players = json.loads(players_json or "[]")
                        if players:
                            placeholders = ','.join('?' * len(players))
                            cursor = await db.execute(
                                f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                                players
                            )
                            found += [f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()]
                        return found

                    init_emoji_str = get_team_emoji_str(self.bot, teams[init_team_id][1])
                    recv_emoji_str = get_team_emoji_str(self.bot, teams[recv_team_id][1])
                    embed = self.build_trade_embed(
                        title="Trade offer voided",
                        color=TRADE_COLOR_WITHDRAWN,
                        init_emoji_str=init_emoji_str,
                        recv_emoji_str=recv_emoji_str,
                        init_items=await items(init_players_json, init_picks_json),
                        recv_items=await items(recv_players_json, recv_picks_json),
                        trade_id=trade_id,
                        description="This offer can no longer go ahead:\n" + "\n".join(f"• {r}" for r in reasons),
                    )
                    for team_id in (init_team_id, recv_team_id):
                        channel_id = teams[team_id][0]
                        channel = self.bot.get_channel(int(channel_id)) if channel_id else None
                        if channel:
                            try:
                                await channel.send(embed=embed)
                            except Exception as e:
                                print(f"Failed to notify a team of voided trade {trade_id}: {e}")

                if voided:
                    log_channel = await self.get_bot_logs_channel(db)
                    if log_channel:
                        ids = ", ".join(str(v[0]) for v in voided)
                        await log_channel.send(
                            f"Voided {len(voided)} out-of-date trade offer(s) "
                            + (f"after trade {approved_trade_id} was approved" if approved_trade_id
                               else "after draft picks in them were used")
                            + f" (Trade ID: {ids})"
                        )
        except Exception as e:
            print(f"Failed to void out-of-date trades after trade {approved_trade_id}: {e}")

    async def format_picks_for_display(self, db, pick_ids_json):
        """
        Fetch pick details from database and format them for display in embeds.

        Args:
            db: Database connection
            pick_ids_json: JSON string of pick IDs

        Returns:
            List of formatted pick display strings
        """
        if not pick_ids_json:
            return []

        pick_ids = json.loads(pick_ids_json)
        if not pick_ids:
            return []

        # Get current active season
        cursor = await db.execute(
            "SELECT season_number FROM seasons WHERE status = 'active' LIMIT 1"
        )
        result = await cursor.fetchone()
        current_season = result[0] if result else 999

        formatted_picks = []
        for pick_id in pick_ids:
            cursor = await db.execute(
                """SELECT dp.pick_number, dp.season_number, dp.round_number, t.emoji_id
                   FROM draft_picks dp
                   JOIN teams t ON dp.original_team_id = t.team_id
                   WHERE dp.pick_id = ?""",
                (pick_id,)
            )
            result = await cursor.fetchone()
            if result:
                pick_number, season_number, round_number, emoji_id = result
                pick_display = self.format_pick_display(
                    pick_number, season_number, round_number, emoji_id, current_season
                )
                formatted_picks.append(f"{pick_display}")

        return formatted_picks

    def build_trade_embed(self, title, color, init_emoji_str, recv_emoji_str,
                           init_items, recv_items, trade_id,
                           description=None, footer_prefix=None, footer_suffix=None):
        """
        Build the two-sided "who receives what" embed shared by every trade-detail
        view (offer, incoming/outgoing, mod approval, accepted/declined/vetoed, etc).

        Args:
            title: Embed title
            color: discord.Color - use one of the TRADE_COLOR_* constants
            init_emoji_str/recv_emoji_str: Pre-formatted team emoji strings (with
                trailing space), as returned by utils.get_team_emoji_str
            init_items/recv_items: Lists of formatted strings (players/picks) each
                side receives
            trade_id: Trade ID, shown in the footer
            description: Optional embed description
            footer_prefix: Optional text before "Trade ID: ...", e.g. "Offer 1 of 3 • "
            footer_suffix: Optional text appended to the footer after the trade ID,
                e.g. " • If the buttons stop working: /adminmenu → ..."

        Returns:
            discord.Embed
        """
        embed = discord.Embed(title=title, color=color)
        if description:
            embed.description = description

        embed.add_field(
            name=f"**{recv_emoji_str}RECEIVE:**",
            value="\n".join(init_items) if init_items else "*Nothing*",
            inline=True
        )
        embed.add_field(
            name=f"**{init_emoji_str}RECEIVE:**",
            value="\n".join(recv_items) if recv_items else "*Nothing*",
            inline=True
        )

        footer = f"Trade ID: {trade_id}"
        if footer_prefix:
            footer = footer_prefix + footer
        if footer_suffix:
            footer += footer_suffix
        embed.set_footer(text=footer)

        return embed

    async def get_user_team(self, user_id, guild):
        """Get the team associated with a user based on their role"""
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("SELECT team_id, team_name, role_id FROM teams WHERE role_id IS NOT NULL")
            teams = await cursor.fetchall()

        user = guild.get_member(user_id)
        if not user:
            return None, None

        for team_id, team_name, role_id in teams:
            role = guild.get_role(int(role_id))
            if role and role in user.roles:
                return team_id, team_name

        return None, None

    @app_commands.command(name="tradeperiod", description="[ADMIN] Start or end the trade period, or resend a trade notification")
    @app_commands.describe(
        action="Action to perform",
        trade_id="Trade ID (required for resend action)"
    )
    @app_commands.choices(action=[
        app_commands.Choice(name="Start", value="start"),
        app_commands.Choice(name="End", value="end"),
        app_commands.Choice(name="Resend notification", value="resend"),
    ])
    async def trade_period(self, interaction: discord.Interaction, action: str, trade_id: int = None):
        if not await self.is_admin(interaction):
            await interaction.response.send_message(
                "❌ You need admin permissions to use this command.",
                ephemeral=True
            )
            return

        async with aiosqlite.connect(DB_PATH) as db:
            if action == "start":
                await db.execute(
                    "INSERT OR REPLACE INTO settings (setting_key, setting_value) VALUES (?, ?)",
                    ("trade_period_active", "1")
                )
                await db.commit()
                await interaction.response.send_message("✅ **Trade period has been opened!** Coaches can now submit trade offers.", ephemeral=True)

            elif action == "end":
                # Trades awaiting moderator approval aren't resolved yet - warn before
                # force-vetoing them and wiping the trades table
                cursor = await db.execute("SELECT COUNT(*) FROM trades WHERE status = 'accepted'")
                accepted_count = (await cursor.fetchone())[0]

                if accepted_count > 0:
                    view = ConfirmEndTradePeriodView(self)
                    await interaction.response.send_message(
                        f"⚠️ **{accepted_count} trade{'s' if accepted_count != 1 else ''} still awaiting moderator approval.**\n\n"
                        f"Closing the trade period now will **auto-veto** {'these' if accepted_count != 1 else 'it'} "
                        f"(no players/picks will move) and permanently delete all trade history for this period.\n\n"
                        f"Proceed anyway?",
                        view=view,
                        ephemeral=True
                    )
                    return

                await self.close_trade_period(interaction, db)

            elif action == "resend":
                # Validate trade_id parameter
                if trade_id is None:
                    await interaction.response.send_message("❌ Trade ID is required for resend action!", ephemeral=True)
                    return

                # Get trade info
                cursor = await db.execute(
                    """SELECT t.status, t.initiating_team_id, t.receiving_team_id,
                              t.initiating_players, t.receiving_players, t.initiating_picks, t.receiving_picks,
                              it.team_name as init_team_name, it.emoji_id as init_emoji_id,
                              rt.team_name as recv_team_name, rt.emoji_id as recv_emoji_id, rt.channel_id as recv_channel_id
                       FROM trades t
                       JOIN teams it ON t.initiating_team_id = it.team_id
                       JOIN teams rt ON t.receiving_team_id = rt.team_id
                       WHERE t.trade_id = ?""",
                    (trade_id,)
                )
                trade_data = await cursor.fetchone()

                if not trade_data:
                    await interaction.response.send_message(f"❌ Trade ID {trade_id} not found!", ephemeral=True)
                    return

                (status, init_team_id, recv_team_id, init_players_json, recv_players_json,
                 init_picks_json, recv_picks_json, init_team_name, init_emoji_id,
                 recv_team_name, recv_emoji_id, recv_channel_id) = trade_data

                # Check if trade is active (pending)
                if status != "pending":
                    await interaction.response.send_message(
                        f"❌ Trade ID {trade_id} is not active (status: {status})! Only pending trades can be resent.",
                        ephemeral=True
                    )
                    return

                await interaction.response.defer(ephemeral=True)

                # Get current season for pick formatting
                cursor = await db.execute("SELECT MAX(season_number) FROM seasons")
                current_season_result = await cursor.fetchone()
                current_season = current_season_result[0] if current_season_result and current_season_result[0] else 1

                # Parse trade items
                init_players = json.loads(init_players_json) if init_players_json else []
                recv_players = json.loads(recv_players_json) if recv_players_json else []
                init_picks = json.loads(init_picks_json) if init_picks_json else []
                recv_picks = json.loads(recv_picks_json) if recv_picks_json else []

                # Build trade notification embed
                if recv_channel_id:
                    channel = self.bot.get_channel(int(recv_channel_id))
                    if channel:
                        # Get emojis
                        init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
                        recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

                        # Build what each team receives
                        offering_items = []
                        receiving_items = []

                        # Add initiating picks
                        if init_picks:
                            for pick_id in init_picks:
                                cursor = await db.execute(
                                    """SELECT pick_id, draft_name, pick_number, pick_origin, season_number, round_number,
                                              t.emoji_id
                                       FROM draft_picks dp
                                       LEFT JOIN teams t ON dp.original_team_id = t.team_id
                                       WHERE dp.pick_id = ?""",
                                    (pick_id,)
                                )
                                pick = await cursor.fetchone()
                                if pick:
                                    _, draft_name, pick_number, pick_origin, season_number, round_number, emoji_id = pick
                                    pick_display = self.format_pick_display(
                                        pick_number, season_number, round_number, emoji_id, current_season
                                    )
                                    offering_items.append(f"{pick_display}")

                        # Add initiating players
                        if init_players:
                            for player_id in init_players:
                                cursor = await db.execute(
                                    "SELECT player_id, name, position, overall_rating, age FROM players WHERE player_id = ?",
                                    (player_id,)
                                )
                                player = await cursor.fetchone()
                                if player:
                                    _, name, pos, ovr, age = player
                                    offering_items.append(f"{name} ({pos}, {age}, {ovr})")

                        # Add receiving picks
                        if recv_picks:
                            for pick_id in recv_picks:
                                cursor = await db.execute(
                                    """SELECT pick_id, draft_name, pick_number, pick_origin, season_number, round_number,
                                              t.emoji_id
                                       FROM draft_picks dp
                                       LEFT JOIN teams t ON dp.original_team_id = t.team_id
                                       WHERE dp.pick_id = ?""",
                                    (pick_id,)
                                )
                                pick = await cursor.fetchone()
                                if pick:
                                    _, draft_name, pick_number, pick_origin, season_number, round_number, emoji_id = pick
                                    pick_display = self.format_pick_display(
                                        pick_number, season_number, round_number, emoji_id, current_season
                                    )
                                    receiving_items.append(f"{pick_display}")

                        # Add receiving players
                        if recv_players:
                            for player_id in recv_players:
                                cursor = await db.execute(
                                    "SELECT player_id, name, position, overall_rating, age FROM players WHERE player_id = ?",
                                    (player_id,)
                                )
                                player = await cursor.fetchone()
                                if player:
                                    _, name, pos, ovr, age = player
                                    receiving_items.append(f"{name} ({pos}, {age}, {ovr})")

                        embed = self.build_trade_embed(
                            title=f"{init_emoji_str}**{init_team_name}** have sent you a trade offer!",
                            color=TRADE_COLOR_OFFERED,
                            init_emoji_str=init_emoji_str,
                            recv_emoji_str=recv_emoji_str,
                            init_items=offering_items,
                            recv_items=receiving_items,
                            trade_id=trade_id,
                            footer_suffix=" • Use /tradehub if the button stops working"
                        )

                        # Add response buttons
                        view = TradeResponseView(trade_id, self.bot)

                        # Send trade notification
                        await channel.send(embed=embed, view=view)
                        await interaction.followup.send(f"✅ Trade notification for Trade ID {trade_id} has been resent to {recv_emoji_str}**{recv_team_name}**!", ephemeral=True)
                    else:
                        await interaction.followup.send(f"❌ Could not find channel for {recv_team_name}!", ephemeral=True)
                else:
                    await interaction.followup.send(f"❌ No channel configured for {recv_team_name}!", ephemeral=True)

    async def close_trade_period(self, interaction: discord.Interaction, db=None):
        """Close the trade period: expire pending offers, auto-veto anything still
        awaiting moderator approval (notifying both teams), then clear all trade
        history for the period - nothing in the bot reads a completed trade again
        once it's resolved, so there's no reason to keep it around."""
        own_connection = db is None
        if own_connection:
            db = await aiosqlite.connect(DB_PATH)

        try:
            await db.execute(
                "INSERT OR REPLACE INTO settings (setting_key, setting_value) VALUES (?, ?)",
                ("trade_period_active", "0")
            )

            # Mark all still-pending trade offers as expired
            await db.execute(
                "UPDATE trades SET status = 'expired' WHERE status = 'pending'"
            )

            # Force-veto any trade still awaiting moderator approval, notifying both
            # teams the same way a manual veto does
            cursor = await db.execute(
                """SELECT trade_id, initiating_team_id, receiving_team_id,
                          initiating_players, receiving_players, initiating_picks, receiving_picks
                   FROM trades WHERE status = 'accepted'"""
            )
            accepted_trades = await cursor.fetchall()

            for (trade_id, init_team_id, recv_team_id, init_players_json,
                 recv_players_json, init_picks_json, recv_picks_json) in accepted_trades:
                await db.execute(
                    "UPDATE trades SET status = 'vetoed' WHERE trade_id = ?",
                    (trade_id,)
                )

                try:
                    cursor = await db.execute(
                        "SELECT channel_id, team_name, emoji_id FROM teams WHERE team_id = ?",
                        (init_team_id,)
                    )
                    init_team = await cursor.fetchone()
                    cursor = await db.execute(
                        "SELECT channel_id, team_name, emoji_id FROM teams WHERE team_id = ?",
                        (recv_team_id,)
                    )
                    recv_team = await cursor.fetchone()

                    if init_team and recv_team:
                        init_channel_id, init_team_name, init_emoji_id = init_team
                        recv_channel_id, recv_team_name, recv_emoji_id = recv_team

                        init_players = json.loads(init_players_json) if init_players_json else []
                        recv_players = json.loads(recv_players_json) if recv_players_json else []

                        init_items = []
                        recv_items = []

                        if init_picks_json:
                            init_items.extend(await self.format_picks_for_display(db, init_picks_json))
                        if init_players:
                            placeholders = ','.join('?' * len(init_players))
                            cursor = await db.execute(
                                f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                                init_players
                            )
                            init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

                        if recv_picks_json:
                            recv_items.extend(await self.format_picks_for_display(db, recv_picks_json))
                        if recv_players:
                            placeholders = ','.join('?' * len(recv_players))
                            cursor = await db.execute(
                                f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                                recv_players
                            )
                            recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

                        recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)
                        init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)

                        embed = self.build_trade_embed(
                            title="Trade auto-vetoed: trade period closed before moderator review",
                            color=TRADE_COLOR_REJECTED,
                            init_emoji_str=init_emoji_str,
                            recv_emoji_str=recv_emoji_str,
                            init_items=init_items,
                            recv_items=recv_items,
                            trade_id=trade_id
                        )

                        for channel_id in (init_channel_id, recv_channel_id):
                            if channel_id:
                                channel = self.bot.get_channel(int(channel_id))
                                if channel:
                                    await channel.send(embed=embed)
                except Exception as e:
                    print(f"Failed to notify teams of auto-vetoed trade {trade_id}: {e}")

            # Nothing in the bot reads a trade again once it's no longer pending/accepted -
            # clear the table entirely rather than accumulating dead history
            await db.execute("DELETE FROM trades")

            await db.commit()

            message = "✅ **Trade period has been closed!** Coaches can no longer submit trade offers. All pending trade offers have been marked as expired."
            if accepted_trades:
                message += f"\n⚠️ {len(accepted_trades)} trade{'s' if len(accepted_trades) != 1 else ''} awaiting moderator approval {'were' if len(accepted_trades) != 1 else 'was'} auto-vetoed."

            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        finally:
            if own_connection:
                await db.close()

    @app_commands.command(name="tradehub", description="Make trade offers and manage your team's trades")
    async def trade_hub(self, interaction: discord.Interaction):
        # Get user's team
        team_id, team_name = await self.get_user_team(interaction.user.id, interaction.guild)
        if not team_id:
            await interaction.response.send_message(
                "❌ You don't have a team role!",
                ephemeral=True
            )
            return

        # Create trade menu
        view = TradeMenuView(team_id, team_name, self.bot, interaction.guild, self)
        embed = await view.create_main_embed()
        view.add_main_buttons()

        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="pendingtrades", description="[ADMIN] View all trades pending moderator approval")
    async def pending_trades(self, interaction: discord.Interaction):
        # Check if user is admin
        if not await self.is_admin(interaction):
            await interaction.response.send_message("❌ Only administrators can use this command!", ephemeral=True)
            return

        # Create pending trades view
        view = PendingTradesView(self.bot, interaction.guild, self)
        embed = await view.create_page_embed()
        await view.add_page_buttons()

        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class TradeMenuView(discord.ui.View):
    """Central hub for viewing and managing trades"""
    def __init__(self, team_id, team_name, bot, guild, parent_cog, specific_trade_id=None):
        super().__init__(timeout=600)
        self.team_id = team_id
        self.team_name = team_name
        self.bot = bot
        self.guild = guild
        self.parent_cog = parent_cog  # Reference to TradeCommands cog
        self.current_view = "main"  # Track current view: "main", "incoming", "outgoing", "approval"
        self.incoming_page = 0  # Current page for incoming offers
        self.outgoing_page = 0  # Current page for outgoing offers
        self.approval_page = 0  # Current page for approval trades
        self.incoming_trades = []  # List of incoming trade IDs
        self.outgoing_trades = []  # List of outgoing trade IDs
        self.approval_trades = []  # List of approval trade IDs
        self.specific_trade_id = specific_trade_id  # If opening to a specific trade

        # If opening to specific trade, set up the view
        if specific_trade_id:
            self.current_view = "incoming"

    async def update_view(self, interaction: discord.Interaction):
        """Update the message with current view"""
        self.clear_items()

        if self.current_view == "main":
            embed = await self.create_main_embed()
            self.add_main_buttons()
        elif self.current_view == "incoming":
            embed = await self.create_incoming_page_embed()
            await self.add_incoming_page_buttons()
        elif self.current_view == "outgoing":
            embed = await self.create_outgoing_page_embed()
            await self.add_outgoing_page_buttons()
        elif self.current_view == "approval":
            embed = await self.create_approval_page_embed()
            await self.add_approval_page_buttons()

        # Some callers (e.g. accept/decline) already send a response earlier in the
        # same callback before refreshing the view, so fall back to editing the
        # original response instead of the (already-used) interaction response.
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=self)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    def add_main_buttons(self):
        """Add buttons for main view"""
        make_offer = discord.ui.Button(label="📤 Create Trade Offer", style=discord.ButtonStyle.success, row=0)
        make_offer.callback = self.make_offer_callback
        self.add_item(make_offer)

        view_incoming = discord.ui.Button(label="Incoming Offers", style=discord.ButtonStyle.primary, row=0)
        view_incoming.callback = self.view_incoming_callback
        self.add_item(view_incoming)

        view_outgoing = discord.ui.Button(label="Outgoing Offers", style=discord.ButtonStyle.primary, row=0)
        view_outgoing.callback = self.view_outgoing_callback
        self.add_item(view_outgoing)

        view_approval = discord.ui.Button(label="Pending Mod Approval", style=discord.ButtonStyle.primary, row=0)
        view_approval.callback = self.view_approval_callback
        self.add_item(view_approval)

        refresh = discord.ui.Button(label="Refresh", style=discord.ButtonStyle.secondary, row=1)
        refresh.callback = self.refresh_callback
        self.add_item(refresh)


    async def make_offer_callback(self, interaction: discord.Interaction):
        """Create Trade Offer: pick the team to trade with (in this message),
        then build the offer (TradeOfferView) - replaces /tradeoffer."""
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("SELECT setting_value FROM settings WHERE setting_key = 'trade_period_active'")
            row = await cursor.fetchone()
            if not row or row[0] != "1":
                await interaction.response.send_message("❌ The trade period is not currently active!", ephemeral=True)
                return
            cursor = await db.execute(
                "SELECT team_id, team_name, emoji_id FROM teams WHERE team_id != ? AND team_name != 'Draft Pool' "
                "ORDER BY team_name", (self.team_id,))
            teams = await cursor.fetchall()
        view = _TradePartnerView(self, teams)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    async def open_offer(self, interaction: discord.Interaction, receiving_team_id):
        """Opens the offer builder for a trade with this team, in this message."""
        view = TradeOfferView(self.team_id, self.team_name, interaction.user.id, self.bot, self.guild,
                              self.parent_cog, receiving_team_id=receiving_team_id, hub=self)
        await view.initialize()
        await interaction.response.edit_message(content=None, embed=view.create_embed(), view=view)

    async def back_to_main(self, interaction: discord.Interaction):
        """Back to the hub's main screen (from Create Trade Offer)."""
        self.current_view = "main"
        self.clear_items()
        embed = await self.create_main_embed()
        self.add_main_buttons()
        if interaction.response.is_done():
            await interaction.edit_original_response(content=None, embed=embed, view=self)
        else:
            await interaction.response.edit_message(content=None, embed=embed, view=self)

    async def view_incoming_callback(self, interaction: discord.Interaction):
        self.current_view = "incoming"
        await self.update_view(interaction)

    async def view_outgoing_callback(self, interaction: discord.Interaction):
        self.current_view = "outgoing"
        await self.update_view(interaction)

    async def view_approval_callback(self, interaction: discord.Interaction):
        self.current_view = "approval"
        await self.update_view(interaction)

    async def back_callback(self, interaction: discord.Interaction):
        self.current_view = "main"
        await self.update_view(interaction)

    async def refresh_callback(self, interaction: discord.Interaction):
        await self.update_view(interaction)

    async def create_main_embed(self):
        """Create the main trade menu embed"""
        embed = discord.Embed(
            title="📊 Trade Hub",
            description="━━━━━━━━━━━━━━━━━━",
            color=discord.Color.blue()
        )

        async with aiosqlite.connect(DB_PATH) as db:
            # Get incoming pending count
            cursor = await db.execute(
                """SELECT COUNT(*) FROM trades
                   WHERE receiving_team_id = ? AND status = 'pending'""",
                (self.team_id,)
            )
            incoming_pending = (await cursor.fetchone())[0] or 0

            # Get outgoing pending count
            cursor = await db.execute(
                """SELECT COUNT(*) FROM trades
                   WHERE initiating_team_id = ? AND status = 'pending'""",
                (self.team_id,)
            )
            outgoing_pending = (await cursor.fetchone())[0] or 0

            # Get awaiting mod approval count (accepted from either side)
            cursor = await db.execute(
                """SELECT COUNT(*) FROM trades
                   WHERE (receiving_team_id = ? OR initiating_team_id = ?) AND status = 'accepted'""",
                (self.team_id, self.team_id)
            )
            awaiting_approval = (await cursor.fetchone())[0] or 0

        # Add summary
        summary = f"**Incoming Offers:** {incoming_pending} 🟡"
        summary += f"\n**Outgoing Offers:** {outgoing_pending} 🟡"
        summary += f"\n**Pending Mod Approval:** {awaiting_approval} 🟢"

        embed.add_field(name="Overview", value=summary, inline=False)

        return embed

    async def create_incoming_page_embed(self):
        """Create embed for single incoming offer (paginated)"""
        async with aiosqlite.connect(DB_PATH) as db:
            # Get all pending incoming trades
            cursor = await db.execute(
                """SELECT tr.trade_id
                   FROM trades tr
                   WHERE tr.receiving_team_id = ? AND tr.status = 'pending'
                   ORDER BY tr.created_at DESC""",
                (self.team_id,)
            )
            self.incoming_trades = [row[0] for row in await cursor.fetchall()]

            if not self.incoming_trades:
                embed = discord.Embed(
                    title="📥 Incoming Trade Offers",
                    description="📭 You have no pending incoming trade offers.",
                    color=discord.Color.blue()
                )
                return embed

            # If specific trade ID is set, find its index
            if self.specific_trade_id and self.specific_trade_id in self.incoming_trades:
                self.incoming_page = self.incoming_trades.index(self.specific_trade_id)
                self.specific_trade_id = None  # Clear it after using

            # Ensure page is within bounds
            if self.incoming_page >= len(self.incoming_trades):
                self.incoming_page = 0

            # Get current trade
            current_trade_id = self.incoming_trades[self.incoming_page]

            cursor = await db.execute(
                """SELECT tr.trade_id, t1.team_name, t1.emoji_id, t2.emoji_id, tr.initiating_players, tr.receiving_players,
                          tr.initiating_picks, tr.receiving_picks
                   FROM trades tr
                   JOIN teams t1 ON tr.initiating_team_id = t1.team_id
                   JOIN teams t2 ON tr.receiving_team_id = t2.team_id
                   WHERE tr.trade_id = ?""",
                (current_trade_id,)
            )
            trade_data = await cursor.fetchone()

            if not trade_data:
                embed = discord.Embed(
                    title="📥 Incoming Trade Offers",
                    description="❌ Trade not found.",
                    color=discord.Color.red()
                )
                return embed

            trade_id, team_name, team_emoji_id, your_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = trade_data

            # Get emojis
            team_emoji_str = get_team_emoji_str(self.bot, team_emoji_id)
            your_emoji_str = get_team_emoji_str(self.bot, your_emoji_id)

            # Build what each team receives (picks + players)
            init_players = json.loads(init_players_json) if init_players_json else []
            recv_players = json.loads(recv_players_json) if recv_players_json else []
            init_picks = json.loads(init_picks_json) if init_picks_json else []
            recv_picks = json.loads(recv_picks_json) if recv_picks_json else []

            init_items = []
            recv_items = []

            # Add picks they're offering
            if init_picks_json:
                formatted_picks = await self.parent_cog.format_picks_for_display(db, init_picks_json)
                init_items.extend(formatted_picks)

            # Add players they're offering
            if init_players:
                placeholders = ','.join('?' * len(init_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    init_players
                )
                init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Add picks you're offering
            if recv_picks_json:
                formatted_picks = await self.parent_cog.format_picks_for_display(db, recv_picks_json)
                recv_items.extend(formatted_picks)

            # Add players you're offering
            if recv_players:
                placeholders = ','.join('?' * len(recv_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    recv_players
                )
                recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            embed = self.parent_cog.build_trade_embed(
                title=f"{team_emoji_str}**{team_name}** have sent you a trade offer!",
                color=TRADE_COLOR_OFFERED,
                init_emoji_str=team_emoji_str,
                recv_emoji_str=your_emoji_str,
                init_items=init_items,
                recv_items=recv_items,
                trade_id=current_trade_id,
                footer_prefix=f"Offer {self.incoming_page + 1} of {len(self.incoming_trades)} • "
            )

        return embed

    async def create_outgoing_page_embed(self):
        """Create embed for single outgoing offer (paginated)"""
        async with aiosqlite.connect(DB_PATH) as db:
            # Get all pending outgoing trades
            cursor = await db.execute(
                """SELECT tr.trade_id
                   FROM trades tr
                   WHERE tr.initiating_team_id = ? AND tr.status = 'pending'
                   ORDER BY tr.created_at DESC""",
                (self.team_id,)
            )
            self.outgoing_trades = [row[0] for row in await cursor.fetchall()]

            if not self.outgoing_trades:
                embed = discord.Embed(
                    title="📤 Outgoing Trade Offers",
                    description="📭 You have no pending outgoing trade offers.",
                    color=discord.Color.orange()
                )
                return embed

            # Ensure page is within bounds
            if self.outgoing_page >= len(self.outgoing_trades):
                self.outgoing_page = 0

            # Get current trade
            current_trade_id = self.outgoing_trades[self.outgoing_page]

            cursor = await db.execute(
                """SELECT tr.trade_id, t1.emoji_id, t2.team_name, t2.emoji_id, tr.initiating_players, tr.receiving_players,
                          tr.initiating_picks, tr.receiving_picks
                   FROM trades tr
                   JOIN teams t1 ON tr.initiating_team_id = t1.team_id
                   JOIN teams t2 ON tr.receiving_team_id = t2.team_id
                   WHERE tr.trade_id = ?""",
                (current_trade_id,)
            )
            trade_data = await cursor.fetchone()

            if not trade_data:
                embed = discord.Embed(
                    title="📤 Outgoing Trade Offers",
                    description="❌ Trade not found.",
                    color=discord.Color.red()
                )
                return embed

            _, your_emoji_id, team_name, team_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = trade_data

            # Get emojis
            team_emoji_str = get_team_emoji_str(self.bot, team_emoji_id)
            your_emoji_str = get_team_emoji_str(self.bot, your_emoji_id)

            # Build what each team receives (picks + players)
            init_players = json.loads(init_players_json) if init_players_json else []
            recv_players = json.loads(recv_players_json) if recv_players_json else []
            init_picks = json.loads(init_picks_json) if init_picks_json else []
            recv_picks = json.loads(recv_picks_json) if recv_picks_json else []

            init_items = []
            recv_items = []

            # Add picks you're offering
            if init_picks_json:
                formatted_picks = await self.parent_cog.format_picks_for_display(db, init_picks_json)
                init_items.extend(formatted_picks)

            # Add players you're offering
            if init_players:
                placeholders = ','.join('?' * len(init_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    init_players
                )
                init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Add picks they're offering
            if recv_picks_json:
                formatted_picks = await self.parent_cog.format_picks_for_display(db, recv_picks_json)
                recv_items.extend(formatted_picks)

            # Add players they're offering
            if recv_players:
                placeholders = ','.join('?' * len(recv_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    recv_players
                )
                recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            embed = self.parent_cog.build_trade_embed(
                title=f"📤 Trade Offer to {team_emoji_str}**{team_name}**",
                color=TRADE_COLOR_OFFERED,
                init_emoji_str=your_emoji_str,
                recv_emoji_str=team_emoji_str,
                init_items=init_items,
                recv_items=recv_items,
                trade_id=current_trade_id,
                footer_prefix=f"Offer {self.outgoing_page + 1} of {len(self.outgoing_trades)} • "
            )

        return embed

    async def create_approval_page_embed(self):
        """Create embed for single approval trade (paginated)"""
        async with aiosqlite.connect(DB_PATH) as db:
            # Get all trades awaiting approval (accepted by both teams)
            cursor = await db.execute(
                """SELECT tr.trade_id
                   FROM trades tr
                   WHERE (tr.initiating_team_id = ? OR tr.receiving_team_id = ?) AND tr.status = 'accepted'
                   ORDER BY tr.responded_at DESC""",
                (self.team_id, self.team_id)
            )
            self.approval_trades = [row[0] for row in await cursor.fetchall()]

            if not self.approval_trades:
                embed = discord.Embed(
                    title="⚖️ Pending Mod Approval",
                    description="📭 You have no trades pending moderator approval.",
                    color=discord.Color.blue()
                )
                return embed

            # Ensure page is within bounds
            if self.approval_page >= len(self.approval_trades):
                self.approval_page = 0

            # Get current trade
            current_trade_id = self.approval_trades[self.approval_page]

            cursor = await db.execute(
                """SELECT tr.trade_id, t1.team_name, t1.emoji_id, t2.team_name, t2.emoji_id,
                          tr.initiating_players, tr.receiving_players, tr.initiating_picks, tr.receiving_picks
                   FROM trades tr
                   JOIN teams t1 ON tr.initiating_team_id = t1.team_id
                   JOIN teams t2 ON tr.receiving_team_id = t2.team_id
                   WHERE tr.trade_id = ?""",
                (current_trade_id,)
            )
            trade_data = await cursor.fetchone()

            if not trade_data:
                embed = discord.Embed(
                    title="⚖️ Pending Mod Approval",
                    description="❌ Trade not found.",
                    color=discord.Color.red()
                )
                return embed

            trade_id, init_team_name, init_emoji_id, recv_team_name, recv_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = trade_data

            # Get emojis
            init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
            recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

            # Build what each team receives (picks + players)
            init_players = json.loads(init_players_json) if init_players_json else []
            recv_players = json.loads(recv_players_json) if recv_players_json else []
            init_picks = json.loads(init_picks_json) if init_picks_json else []
            recv_picks = json.loads(recv_picks_json) if recv_picks_json else []

            init_items = []
            recv_items = []

            # Add picks initiating team is offering
            if init_picks_json:
                formatted_picks = await self.parent_cog.format_picks_for_display(db, init_picks_json)
                init_items.extend(formatted_picks)

            # Add players initiating team is offering
            if init_players:
                placeholders = ','.join('?' * len(init_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    init_players
                )
                init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Add picks receiving team is offering
            if recv_picks_json:
                formatted_picks = await self.parent_cog.format_picks_for_display(db, recv_picks_json)
                recv_items.extend(formatted_picks)

            # Add players receiving team is offering
            if recv_players:
                placeholders = ','.join('?' * len(recv_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    recv_players
                )
                recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            embed = self.parent_cog.build_trade_embed(
                title="⚖️ Trade Pending Mod Approval",
                color=TRADE_COLOR_PENDING_APPROVAL,
                init_emoji_str=init_emoji_str,
                recv_emoji_str=recv_emoji_str,
                init_items=init_items,
                recv_items=recv_items,
                trade_id=trade_id,
                footer_prefix=f"Trade {self.approval_page + 1} of {len(self.approval_trades)} • "
            )

        return embed

    async def add_incoming_page_buttons(self):
        """Add buttons for incoming offers page view"""
        # Navigation buttons
        add_standard_page_buttons(self, self.incoming_page, len(self.incoming_trades), self._go_to_incoming, row=0,
                                  count_label="Offer")

        # Action buttons
        if self.incoming_trades:
            accept_btn = discord.ui.Button(label="Accept", style=discord.ButtonStyle.green, row=1)
            accept_btn.callback = self.accept_incoming_callback
            self.add_item(accept_btn)

            decline_btn = discord.ui.Button(label="Decline", style=discord.ButtonStyle.red, row=1)
            decline_btn.callback = self.decline_incoming_callback
            self.add_item(decline_btn)

            counter_btn = discord.ui.Button(label="Send Counter Offer", style=discord.ButtonStyle.blurple, row=1)
            counter_btn.callback = self.counter_incoming_callback
            self.add_item(counter_btn)

        # Back button
        back_btn = discord.ui.Button(label="← Back to Main Menu", style=discord.ButtonStyle.secondary, row=2)
        back_btn.callback = self.back_callback
        self.add_item(back_btn)
        if self.incoming_trades:
            add_share_button(self, row=2)

    async def add_outgoing_page_buttons(self):
        """Add buttons for outgoing offers page view"""
        # Navigation buttons
        add_standard_page_buttons(self, self.outgoing_page, len(self.outgoing_trades), self._go_to_outgoing, row=0,
                                  count_label="Offer")

        # Withdraw button
        if self.outgoing_trades:
            withdraw_btn = discord.ui.Button(label="Withdraw Offer", style=discord.ButtonStyle.danger, row=1)
            withdraw_btn.callback = self.withdraw_outgoing_callback
            self.add_item(withdraw_btn)

        # Back button
        back_btn = discord.ui.Button(label="← Back to Main Menu", style=discord.ButtonStyle.secondary, row=2)
        back_btn.callback = self.back_callback
        self.add_item(back_btn)
        if self.outgoing_trades:
            add_share_button(self, row=2)

    async def add_approval_page_buttons(self):
        """Add buttons for approval page view"""
        # Navigation buttons
        add_standard_page_buttons(self, self.approval_page, len(self.approval_trades), self._go_to_approval, row=0,
                                  count_label="Trade")

        # Back button
        back_btn = discord.ui.Button(label="← Back to Main Menu", style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self.back_callback
        self.add_item(back_btn)
        if self.approval_trades:
            add_share_button(self, row=1)

    async def _go_to_incoming(self, interaction: discord.Interaction, page):
        self.incoming_page = page
        await self.update_view(interaction)

    async def _go_to_outgoing(self, interaction: discord.Interaction, page):
        self.outgoing_page = page
        await self.update_view(interaction)

    async def _go_to_approval(self, interaction: discord.Interaction, page):
        self.approval_page = page
        await self.update_view(interaction)

    async def accept_incoming_callback(self, interaction: discord.Interaction):
        """Accept the current incoming trade offer"""
        if not self.incoming_trades:
            await interaction.response.send_message("❌ No trade to accept!", ephemeral=True)
            return

        trade_id = self.incoming_trades[self.incoming_page]
        problem = await claim_trade(trade_id, 'pending')
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        try:
            await self._accept_incoming(interaction, trade_id)
        finally:
            release_trade(trade_id)

    async def _accept_incoming(self, interaction: discord.Interaction, trade_id):
        # Get trade and team info for notification
        async with aiosqlite.connect(DB_PATH) as db:
            # Get trade details
            cursor = await db.execute(
                """SELECT t.initiating_team_id, t1.team_name, t1.channel_id, t1.emoji_id, t2.emoji_id,
                          t.initiating_players, t.receiving_players, t.initiating_picks, t.receiving_picks
                   FROM trades t
                   JOIN teams t1 ON t.initiating_team_id = t1.team_id
                   JOIN teams t2 ON t.receiving_team_id = t2.team_id
                   WHERE t.trade_id = ?""",
                (trade_id,)
            )
            trade_info = await cursor.fetchone()

            if trade_info:
                initiating_team_id, initiating_team_name, channel_id, init_emoji_id, recv_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = trade_info

                # Build trade details
                init_items = []
                recv_items = []

                # Get picks
                if init_picks_json:
                    formatted_picks = await self.parent_cog.format_picks_for_display(db, init_picks_json)
                    init_items.extend(formatted_picks)

                if recv_picks_json:
                    formatted_picks = await self.parent_cog.format_picks_for_display(db, recv_picks_json)
                    recv_items.extend(formatted_picks)

                # Get players
                init_players = json.loads(init_players_json) if init_players_json else []
                recv_players = json.loads(recv_players_json) if recv_players_json else []

                if init_players:
                    placeholders = ','.join('?' * len(init_players))
                    cursor = await db.execute(
                        f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                        init_players
                    )
                    init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

                if recv_players:
                    placeholders = ','.join('?' * len(recv_players))
                    cursor = await db.execute(
                        f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                        recv_players
                    )
                    recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Update trade status
            await db.execute(
                """UPDATE trades SET status = 'accepted', responded_at = CURRENT_TIMESTAMP,
                   responded_by_user_id = ? WHERE trade_id = ?""",
                (str(interaction.user.id), trade_id)
            )
            await db.commit()

            # Log to bot logs channel
            log_channel = await self.bot.get_cog('TradeCommands').get_bot_logs_channel(db)
            if log_channel:
                init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
                recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

                log_message = f"{recv_emoji_str}has accepted {init_emoji_str}'s trade offer (Trade ID: {trade_id}) - {interaction.user.mention}"
                await log_channel.send(log_message)

        await interaction.response.send_message("✅ Trade accepted! Sent to moderators for approval.", ephemeral=True)

        # Notify the team that proposed the trade
        if trade_info and channel_id:
            channel = self.bot.get_channel(int(channel_id))
            if channel:
                # Get emojis
                init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
                recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

                embed = self.parent_cog.build_trade_embed(
                    title=f"✅ {recv_emoji_str}**{self.team_name}** have accepted your trade offer!",
                    color=TRADE_COLOR_PENDING_APPROVAL,
                    init_emoji_str=init_emoji_str,
                    recv_emoji_str=recv_emoji_str,
                    init_items=init_items,
                    recv_items=recv_items,
                    trade_id=trade_id,
                    description="*Awaiting moderator approval*"
                )

                await channel.send(embed=embed)

        # Send to moderators for approval
        response_view = TradeResponseView(trade_id, self.bot)
        await response_view.send_to_moderators(interaction)

        # Refresh view (will show next trade or go back to main)
        self.incoming_trades.pop(self.incoming_page)
        if self.incoming_page >= len(self.incoming_trades) and self.incoming_page > 0:
            self.incoming_page -= 1

        if not self.incoming_trades:
            self.current_view = "main"

        await self.update_view(interaction)

    async def decline_incoming_callback(self, interaction: discord.Interaction):
        """Decline the current incoming trade offer"""
        if not self.incoming_trades:
            await interaction.response.send_message("❌ No trade to decline!", ephemeral=True)
            return

        trade_id = self.incoming_trades[self.incoming_page]
        problem = await claim_trade(trade_id, 'pending')
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        try:
            await self._decline_incoming(interaction, trade_id)
        finally:
            release_trade(trade_id)

    async def _decline_incoming(self, interaction: discord.Interaction, trade_id):
        # Get trade and team info for notification
        async with aiosqlite.connect(DB_PATH) as db:
            # Get trade details
            cursor = await db.execute(
                """SELECT t.initiating_team_id, t1.team_name, t1.channel_id, t1.emoji_id, t2.emoji_id,
                          t.initiating_players, t.receiving_players, t.initiating_picks, t.receiving_picks
                   FROM trades t
                   JOIN teams t1 ON t.initiating_team_id = t1.team_id
                   JOIN teams t2 ON t.receiving_team_id = t2.team_id
                   WHERE t.trade_id = ?""",
                (trade_id,)
            )
            trade_info = await cursor.fetchone()

            if trade_info:
                initiating_team_id, initiating_team_name, channel_id, init_emoji_id, recv_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = trade_info

                # Build trade details
                init_items = []
                recv_items = []

                # Get picks
                if init_picks_json:
                    formatted_picks = await self.parent_cog.format_picks_for_display(db, init_picks_json)
                    init_items.extend(formatted_picks)

                if recv_picks_json:
                    formatted_picks = await self.parent_cog.format_picks_for_display(db, recv_picks_json)
                    recv_items.extend(formatted_picks)

                # Get players
                init_players = json.loads(init_players_json) if init_players_json else []
                recv_players = json.loads(recv_players_json) if recv_players_json else []

                if init_players:
                    placeholders = ','.join('?' * len(init_players))
                    cursor = await db.execute(
                        f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                        init_players
                    )
                    init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

                if recv_players:
                    placeholders = ','.join('?' * len(recv_players))
                    cursor = await db.execute(
                        f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                        recv_players
                    )
                    recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Update status
            await db.execute(
                """UPDATE trades SET status = 'declined', responded_at = CURRENT_TIMESTAMP,
                   responded_by_user_id = ? WHERE trade_id = ?""",
                (str(interaction.user.id), trade_id)
            )
            await db.commit()

            # Log to bot logs channel
            log_channel = await self.bot.get_cog('TradeCommands').get_bot_logs_channel(db)
            if log_channel:
                init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
                recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

                log_message = f"{recv_emoji_str}has declined {init_emoji_str}'s trade offer (Trade ID: {trade_id}) - {interaction.user.mention}"
                await log_channel.send(log_message)

        await interaction.response.send_message("✅ Trade declined.", ephemeral=True)

        # Notify the team that proposed the trade
        if trade_info and channel_id:
            channel = self.bot.get_channel(int(channel_id))
            if channel:
                # Get emojis
                init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
                recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

                embed = self.parent_cog.build_trade_embed(
                    title=f"❌ {recv_emoji_str}**{self.team_name}** have declined your trade offer!",
                    color=TRADE_COLOR_REJECTED,
                    init_emoji_str=init_emoji_str,
                    recv_emoji_str=recv_emoji_str,
                    init_items=init_items,
                    recv_items=recv_items,
                    trade_id=trade_id
                )

                await channel.send(embed=embed)

        # Refresh view
        self.incoming_trades.pop(self.incoming_page)
        if self.incoming_page >= len(self.incoming_trades) and self.incoming_page > 0:
            self.incoming_page -= 1

        if not self.incoming_trades:
            self.current_view = "main"

        await self.update_view(interaction)

    async def counter_incoming_callback(self, interaction: discord.Interaction):
        """Send counter offer for the current incoming trade"""
        if not self.incoming_trades:
            await interaction.response.send_message("❌ No trade to counter!", ephemeral=True)
            return

        trade_id = self.incoming_trades[self.incoming_page]

        # Get trade details and open counter offer view
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                """SELECT receiving_team_id, initiating_team_id, initiating_players, receiving_players,
                          initiating_picks, receiving_picks
                   FROM trades WHERE trade_id = ?""",
                (trade_id,)
            )
            result = await cursor.fetchone()

            if not result:
                await interaction.response.send_message("❌ Trade not found!", ephemeral=True)
                return

            receiving_team_id, initiating_team_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = result

            cursor = await db.execute(
                "SELECT team_name FROM teams WHERE team_id = ?",
                (receiving_team_id,)
            )
            team_result = await cursor.fetchone()

        # Open trade offer view as counter offer (original trade will be cancelled when counter is sent)
        from commands.trade_commands import TradeOfferView
        view = TradeOfferView(
            receiving_team_id,
            team_result[0],
            interaction.user.id,
            self.bot,
            self.guild,
            self.parent_cog,  # Pass parent_cog from TradeMenuView
            is_counter_offer=True,
            original_trade_id=trade_id,
            receiving_team_id=initiating_team_id
        )

        # Swap the players and picks
        view.initiating_players = json.loads(recv_players_json) if recv_players_json else []
        view.receiving_players = json.loads(init_players_json) if init_players_json else []
        view.initiating_picks = json.loads(recv_picks_json) if recv_picks_json else []
        view.receiving_picks = json.loads(init_picks_json) if init_picks_json else []

        await view.initialize()
        embed = view.create_embed()

        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def withdraw_outgoing_callback(self, interaction: discord.Interaction):
        """Withdraw the current outgoing trade offer"""
        if not self.outgoing_trades:
            await interaction.response.send_message("❌ No trade to withdraw!", ephemeral=True)
            return

        trade_id = self.outgoing_trades[self.outgoing_page]

        async with aiosqlite.connect(DB_PATH) as db:
            # Get trade details for notification
            cursor = await db.execute(
                """SELECT t.initiating_team_id, t1.team_name, t2.channel_id, t1.emoji_id, t2.emoji_id,
                          t.initiating_players, t.receiving_players, t.initiating_picks, t.receiving_picks
                   FROM trades t
                   JOIN teams t1 ON t.initiating_team_id = t1.team_id
                   JOIN teams t2 ON t.receiving_team_id = t2.team_id
                   WHERE t.trade_id = ?""",
                (trade_id,)
            )
            trade_info = await cursor.fetchone()

            await db.execute(
                "UPDATE trades SET status = 'withdrawn' WHERE trade_id = ?",
                (trade_id,)
            )
            await db.commit()

            # Log to bot logs channel
            if trade_info:
                initiating_team_id, init_team_name, recv_channel_id, init_emoji_id, recv_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = trade_info

                log_channel = await self.bot.get_cog('TradeCommands').get_bot_logs_channel(db)
                if log_channel:
                    init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
                    recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

                    log_message = f"{init_emoji_str}has withdrawn their trade offer to {recv_emoji_str}(Trade ID: {trade_id}) - {interaction.user.mention}"
                    await log_channel.send(log_message)

        # Notify the receiving team
        if trade_info:
            initiating_team_id, init_team_name, recv_channel_id, init_emoji_id, recv_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = trade_info

            if recv_channel_id:
                channel = self.bot.get_channel(int(recv_channel_id))
                if channel:
                    # Get emojis
                    init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
                    recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

                    # Build trade details
                    init_items = []
                    recv_items = []

                    async with aiosqlite.connect(DB_PATH) as db:
                        # Get picks
                        if init_picks_json:
                            formatted_picks = await self.parent_cog.format_picks_for_display(db, init_picks_json)
                            init_items.extend(formatted_picks)

                        if recv_picks_json:
                            formatted_picks = await self.parent_cog.format_picks_for_display(db, recv_picks_json)
                            recv_items.extend(formatted_picks)

                        # Get players
                        init_players = json.loads(init_players_json) if init_players_json else []
                        recv_players = json.loads(recv_players_json) if recv_players_json else []

                        if init_players:
                            placeholders = ','.join('?' * len(init_players))
                            cursor = await db.execute(
                                f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                                init_players
                            )
                            init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

                        if recv_players:
                            placeholders = ','.join('?' * len(recv_players))
                            cursor = await db.execute(
                                f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                                recv_players
                            )
                            recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

                    embed = self.parent_cog.build_trade_embed(
                        title=f"↩️ {init_emoji_str}**{init_team_name}** have withdrawn their trade offer!",
                        color=TRADE_COLOR_WITHDRAWN,
                        init_emoji_str=init_emoji_str,
                        recv_emoji_str=recv_emoji_str,
                        init_items=init_items,
                        recv_items=recv_items,
                        trade_id=trade_id
                    )

                    await channel.send(embed=embed)

        await interaction.response.send_message("✅ Trade offer withdrawn.", ephemeral=True)

        # Refresh view
        self.outgoing_trades.pop(self.outgoing_page)
        if self.outgoing_page >= len(self.outgoing_trades) and self.outgoing_page > 0:
            self.outgoing_page -= 1

        if not self.outgoing_trades:
            self.current_view = "main"

        await self.update_view(interaction)


class PendingTradesView(discord.ui.View):
    """View for admins to review trades pending approval. on_back(interaction):
    if given, a Back button calls it - /adminmenu uses it to return to its
    Trade Period submenu."""
    def __init__(self, bot, guild, parent_cog, on_back=None):
        super().__init__(timeout=600)
        self.bot = bot
        self.on_back = on_back
        self.guild = guild
        self.parent_cog = parent_cog
        self.current_page = 0
        self.pending_trades = []

    async def create_page_embed(self):
        """Create embed for single pending trade (paginated)"""
        async with aiosqlite.connect(DB_PATH) as db:
            # Get all trades pending moderator approval (status = 'accepted')
            cursor = await db.execute(
                """SELECT tr.trade_id
                   FROM trades tr
                   WHERE tr.status = 'accepted'
                   ORDER BY tr.responded_at DESC""",
            )
            self.pending_trades = [row[0] for row in await cursor.fetchall()]

            if not self.pending_trades:
                embed = discord.Embed(
                    title="⚖️ Pending Trades",
                    description="📭 There are no trades pending moderator approval.",
                    color=discord.Color.blue()
                )
                return embed

            # Ensure page is within bounds
            if self.current_page >= len(self.pending_trades):
                self.current_page = 0

            # Get current trade
            current_trade_id = self.pending_trades[self.current_page]

            cursor = await db.execute(
                """SELECT tr.trade_id, t1.team_name, t1.emoji_id, t2.team_name, t2.emoji_id,
                          tr.initiating_players, tr.receiving_players, tr.initiating_picks, tr.receiving_picks
                   FROM trades tr
                   JOIN teams t1 ON tr.initiating_team_id = t1.team_id
                   JOIN teams t2 ON tr.receiving_team_id = t2.team_id
                   WHERE tr.trade_id = ?""",
                (current_trade_id,)
            )
            trade_data = await cursor.fetchone()

            if not trade_data:
                embed = discord.Embed(
                    title="⚖️ Pending Trades",
                    description="❌ Trade not found.",
                    color=discord.Color.red()
                )
                return embed

            trade_id, init_team_name, init_emoji_id, recv_team_name, recv_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = trade_data

            # Get emojis
            init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
            recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

            # Build what each team receives (picks + players)
            init_players = json.loads(init_players_json) if init_players_json else []
            recv_players = json.loads(recv_players_json) if recv_players_json else []
            init_picks = json.loads(init_picks_json) if init_picks_json else []
            recv_picks = json.loads(recv_picks_json) if recv_picks_json else []

            init_items = []
            recv_items = []

            # Add picks initiating team is offering
            if init_picks_json:
                formatted_picks = await self.parent_cog.format_picks_for_display(db, init_picks_json)
                init_items.extend(formatted_picks)

            # Add players initiating team is offering
            if init_players:
                placeholders = ','.join('?' * len(init_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    init_players
                )
                init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Add picks receiving team is offering
            if recv_picks_json:
                formatted_picks = await self.parent_cog.format_picks_for_display(db, recv_picks_json)
                recv_items.extend(formatted_picks)

            # Add players receiving team is offering
            if recv_players:
                placeholders = ','.join('?' * len(recv_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    recv_players
                )
                recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            embed = self.parent_cog.build_trade_embed(
                title="⚖️ Trade Pending Mod Approval",
                color=TRADE_COLOR_PENDING_APPROVAL,
                init_emoji_str=init_emoji_str,
                recv_emoji_str=recv_emoji_str,
                init_items=init_items,
                recv_items=recv_items,
                trade_id=trade_id,
                footer_prefix=f"Trade {self.current_page + 1} of {len(self.pending_trades)} • "
            )

        return embed

    async def add_page_buttons(self):
        """Add buttons for pending trades page view"""
        # Navigation buttons
        add_standard_page_buttons(self, self.current_page, len(self.pending_trades), self._go_to_page, row=0,
                                  count_label="Trade")

        # Action buttons
        if self.pending_trades:
            approve_btn = discord.ui.Button(label="Approve", style=discord.ButtonStyle.green, row=1)
            approve_btn.callback = self.approve_callback
            self.add_item(approve_btn)

            veto_btn = discord.ui.Button(label="Veto", style=discord.ButtonStyle.red, row=1)
            veto_btn.callback = self.veto_callback
            self.add_item(veto_btn)

        # Refresh button
        refresh_btn = discord.ui.Button(label="Refresh", style=discord.ButtonStyle.secondary, row=2)
        refresh_btn.callback = self.refresh_callback
        self.add_item(refresh_btn)

        if self.on_back is not None:
            back_btn = discord.ui.Button(label="◀ Back", style=discord.ButtonStyle.secondary, row=2)
            back_btn.callback = self._back
            self.add_item(back_btn)

    async def _back(self, interaction: discord.Interaction):
        self.stop()
        await self.on_back(interaction)

    async def update_view(self, interaction: discord.Interaction):
        """Update the message with current view"""
        self.clear_items()
        embed = await self.create_page_embed()
        await self.add_page_buttons()
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=self)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    async def _go_to_page(self, interaction: discord.Interaction, page):
        self.current_page = page
        await self.update_view(interaction)

    async def refresh_callback(self, interaction: discord.Interaction):
        # Reset to page 0 after refresh to avoid index issues
        self.current_page = 0
        await self.update_view(interaction)

    async def approve_callback(self, interaction: discord.Interaction):
        """Approve the current trade"""
        if not self.pending_trades:
            await interaction.response.send_message("❌ No trade to approve!", ephemeral=True)
            return

        trade_id = self.pending_trades[self.current_page]

        # Use the existing ModeratorApprovalView's execute_trade logic
        approval_view = ModeratorApprovalView(trade_id, self.bot)
        if not await approval_view.execute_trade(interaction):
            return

        # Remove from list and update view
        self.pending_trades.pop(self.current_page)
        if self.current_page >= len(self.pending_trades) and self.current_page > 0:
            self.current_page -= 1

        # Update the view
        self.clear_items()
        embed = await self.create_page_embed()
        await self.add_page_buttons()
        await interaction.edit_original_response(embed=embed, view=self)

    async def veto_callback(self, interaction: discord.Interaction):
        """Veto the current trade"""
        if not self.pending_trades:
            await interaction.response.send_message("❌ No trade to veto!", ephemeral=True)
            return

        trade_id = self.pending_trades[self.current_page]

        # Use the existing ModeratorApprovalView's veto logic
        approval_view = ModeratorApprovalView(trade_id, self.bot)
        if not await approval_view.veto_trade_action(interaction):
            return

        # Remove from list and update view
        self.pending_trades.pop(self.current_page)
        if self.current_page >= len(self.pending_trades) and self.current_page > 0:
            self.current_page -= 1

        # Update the view
        self.clear_items()
        embed = await self.create_page_embed()
        await self.add_page_buttons()
        await interaction.edit_original_response(embed=embed, view=self)


class _TradePartnerView(discord.ui.View):
    """Create Trade Offer's first step: a dropdown of the other teams, plus
    Back to the hub."""
    def __init__(self, hub, teams):
        super().__init__(timeout=600)
        self.hub = hub
        select = discord.ui.Select(placeholder="Choose a team to trade with...", row=0,
                                   options=build_team_options(hub.bot, teams))
        select.callback = self._picked
        self.select = select
        self.add_item(select)
        back = discord.ui.Button(label="← Back to Hub", style=discord.ButtonStyle.secondary, row=1)
        back.callback = self._back
        self.add_item(back)

    def embed(self):
        return discord.Embed(title="📤 Create Trade Offer", description="Pick the team you want to trade with.",
                             color=discord.Color.blue())

    async def _picked(self, interaction: discord.Interaction):
        self.stop()
        await self.hub.open_offer(interaction, int(self.select.values[0]))

    async def _back(self, interaction: discord.Interaction):
        self.stop()
        await self.hub.back_to_main(interaction)


class _BackToHubView(discord.ui.View):
    """A lone "← Back to Hub" button, under a sent trade offer."""
    def __init__(self, hub):
        super().__init__(timeout=600)
        self.hub = hub

    @discord.ui.button(label="← Back to Hub", style=discord.ButtonStyle.secondary)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await self.hub.back_to_main(interaction)


class TradeOfferView(discord.ui.View):
    """Streamlined trade offer interface - everything updates in one message"""
    def __init__(self, initiating_team_id, initiating_team_name, user_id, bot, guild, parent_cog, is_counter_offer=False, original_trade_id=None, receiving_team_id=None, hub=None):
        super().__init__(timeout=600)
        self.initiating_team_id = initiating_team_id
        self.initiating_team_name = initiating_team_name
        self.user_id = user_id
        self.bot = bot
        self.guild = guild
        self.parent_cog = parent_cog  # Reference to TradeCommands cog for helper methods
        self.is_counter_offer = is_counter_offer
        self.original_trade_id = original_trade_id
        self.receiving_team_id = receiving_team_id
        # The /tradehub this offer was opened from (Create Trade Offer), if
        # any - Cancel and a sent offer then lead back to it.
        self.hub = hub
        self.receiving_team_name = None
        self.initiating_emoji = None
        self.receiving_emoji = None
        self.initiating_emoji_obj = None
        self.receiving_emoji_obj = None
        self.initiating_players = []  # List of player IDs
        self.receiving_players = []   # List of player IDs
        self.initiating_picks = []    # List of pick IDs
        self.receiving_picks = []     # List of pick IDs
        self.initiating_roster = []
        self.receiving_roster = []
        self.initiating_draft_picks = []  # List of available draft picks
        self.receiving_draft_picks = []   # List of available draft picks
        self.initiating_page = 0  # Current page for initiating team roster
        self.receiving_page = 0   # Current page for receiving team roster
        self.current_season = None  # Will be set in initialize()

    def get_emoji(self, emoji_id, as_string=False):
        """Get emoji from ID

        Args:
            emoji_id: The emoji ID to fetch
            as_string: If True, returns emoji as string (for embeds). If False, returns emoji object (for select menus)
        """
        if as_string:
            return get_team_emoji_str(self.bot, emoji_id, trailing_space=False) or None
        return get_team_emoji(self.bot, emoji_id)

    async def initialize(self):
        """Load initial data"""
        async with aiosqlite.connect(DB_PATH) as db:
            # Get initiating team info (with emoji)
            cursor = await db.execute(
                "SELECT emoji_id FROM teams WHERE team_id = ?",
                (self.initiating_team_id,)
            )
            result = await cursor.fetchone()
            if result:
                self.initiating_emoji = self.get_emoji(result[0], as_string=True)
                self.initiating_emoji_obj = self.get_emoji(result[0], as_string=False)

            # Get initiating team roster (include age, order by OVR desc)
            cursor = await db.execute(
                "SELECT player_id, name, position, overall_rating, age FROM players WHERE team_id = ? ORDER BY overall_rating DESC",
                (self.initiating_team_id,)
            )
            self.initiating_roster = await cursor.fetchall()

            # Get current active season number
            cursor = await db.execute(
                "SELECT season_number FROM seasons WHERE status = 'active' LIMIT 1"
            )
            active_season_result = await cursor.fetchone()
            self.current_season = active_season_result[0] if active_season_result else 999

            # Get initiating team's draft picks (only available picks - no player selected)
            # Include season_number, round_number, and team emoji for display
            # Filter to current season + 2 years max
            cursor = await db.execute(
                """SELECT dp.pick_id, dp.draft_name, dp.pick_number, dp.pick_origin,
                          dp.season_number, dp.round_number, t.emoji_id
                   FROM draft_picks dp
                   JOIN teams t ON dp.original_team_id = t.team_id
                   LEFT JOIN seasons s ON dp.season_number = s.season_number
                   WHERE dp.current_team_id = ?
                     AND dp.player_selected_id IS NULL
                     AND COALESCE(dp.passed, 0) = 0
                     AND dp.draft_id NOT IN (SELECT draft_id FROM drafts WHERE status = 'completed')
                     AND (dp.season_number IS NULL OR dp.season_number <= ?)
                   ORDER BY dp.season_number ASC NULLS FIRST,
                            dp.pick_number ASC NULLS LAST,
                            dp.round_number ASC""",
                (self.initiating_team_id, self.current_season + 2)
            )
            self.initiating_draft_picks = await cursor.fetchall()

            # If receiving team is set, get their roster and name
            if self.receiving_team_id:
                cursor = await db.execute(
                    "SELECT team_name, emoji_id FROM teams WHERE team_id = ?",
                    (self.receiving_team_id,)
                )
                result = await cursor.fetchone()
                if result:
                    self.receiving_team_name = result[0]
                    self.receiving_emoji = self.get_emoji(result[1], as_string=True)
                    self.receiving_emoji_obj = self.get_emoji(result[1], as_string=False)

                cursor = await db.execute(
                    "SELECT player_id, name, position, overall_rating, age FROM players WHERE team_id = ? ORDER BY overall_rating DESC",
                    (self.receiving_team_id,)
                )
                self.receiving_roster = await cursor.fetchall()

                # Get receiving team's draft picks (only available picks - no player selected)
                cursor = await db.execute(
                    """SELECT dp.pick_id, dp.draft_name, dp.pick_number, dp.pick_origin,
                              dp.season_number, dp.round_number, t.emoji_id
                       FROM draft_picks dp
                       JOIN teams t ON dp.original_team_id = t.team_id
                       LEFT JOIN seasons s ON dp.season_number = s.season_number
                       WHERE dp.current_team_id = ?
                         AND dp.player_selected_id IS NULL
                         AND COALESCE(dp.passed, 0) = 0
                         AND dp.draft_id NOT IN (SELECT draft_id FROM drafts WHERE status = 'completed')
                         AND (dp.season_number IS NULL OR dp.season_number <= ?)
                       ORDER BY dp.season_number ASC NULLS FIRST,
                                dp.pick_number ASC NULLS LAST,
                                dp.round_number ASC""",
                    (self.receiving_team_id, self.current_season + 2)
                )
                self.receiving_draft_picks = await cursor.fetchall()

        # Add components
        self.add_components()

    def add_components(self):
        """Add all UI components"""
        self.clear_items()

        current_row = 0

        # Combined picks+players dropdown for initiating team
        if self.initiating_roster or self.initiating_draft_picks:
            offering_select = OfferingPlayerSelect(self, row=current_row)
            self.add_item(offering_select)
            current_row += 1

            # Pagination button for initiating team if needed
            total_items = len(self.initiating_draft_picks) + len(self.initiating_roster)
            if total_items > 25:
                # Calculate total pages (25 items per page)
                total_pages = (total_items - 1) // 25 + 1

                add_standard_page_buttons(self, self.initiating_page, total_pages, self._go_to_initiating_page,
                                          row=current_row)
                current_row += 1

        # Combined picks+players dropdown for receiving team
        if self.receiving_team_id and (self.receiving_roster or self.receiving_draft_picks):
            receiving_select = ReceivingPlayerSelect(self, row=current_row)
            self.add_item(receiving_select)
            current_row += 1

            # Pagination button for receiving team if needed
            total_items = len(self.receiving_draft_picks) + len(self.receiving_roster)
            if total_items > 25:
                # Calculate total pages (25 items per page)
                total_pages = (total_items - 1) // 25 + 1

                add_standard_page_buttons(self, self.receiving_page, total_pages, self._go_to_receiving_page,
                                          row=current_row)
                current_row += 1

        # Action buttons (last row)
        clear_btn = discord.ui.Button(label="Clear All", style=discord.ButtonStyle.secondary, row=current_row)
        clear_btn.callback = self.clear_callback
        self.add_item(clear_btn)

        send_btn = discord.ui.Button(label="Send Offer", style=discord.ButtonStyle.success, row=current_row)
        send_btn.callback = self.send_callback
        self.add_item(send_btn)

        cancel_btn = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.danger, row=current_row)
        cancel_btn.callback = self.cancel_callback
        self.add_item(cancel_btn)

    def create_embed(self):
        """Create the trade offer embed"""
        embed = discord.Embed(
            title=":arrows_clockwise: Create Trade Offer" if not self.is_counter_offer else ":arrows_clockwise: Create Counter Offer",
            color=discord.Color.blue()
        )

        # Build what each team is offering
        offering_items = []
        receiving_items = []

        # Add draft picks first (at top)
        if self.initiating_picks:
            for pick_id in self.initiating_picks:
                pick = next((p for p in self.initiating_draft_picks if p[0] == pick_id), None)
                if pick:
                    _, draft_name, pick_number, pick_origin, season_number, round_number, emoji_id = pick
                    pick_display = self.parent_cog.format_pick_display(
                        pick_number, season_number, round_number, emoji_id, self.current_season
                    )
                    offering_items.append(f"{pick_display}")

        # Add players
        if self.initiating_players:
            for player_id in self.initiating_players:
                player = next((p for p in self.initiating_roster if p[0] == player_id), None)
                if player:
                    _, name, pos, ovr, age = player
                    offering_items.append(f"{name} ({pos}, {age}, {ovr})")

        # Add receiving draft picks first (at top)
        if self.receiving_picks:
            for pick_id in self.receiving_picks:
                pick = next((p for p in self.receiving_draft_picks if p[0] == pick_id), None)
                if pick:
                    _, draft_name, pick_number, pick_origin, season_number, round_number, emoji_id = pick
                    pick_display = self.parent_cog.format_pick_display(
                        pick_number, season_number, round_number, emoji_id, self.current_season
                    )
                    receiving_items.append(f"{pick_display}")

        # Add receiving players
        if self.receiving_players:
            for player_id in self.receiving_players:
                player = next((p for p in self.receiving_roster if p[0] == player_id), None)
                if player:
                    _, name, pos, ovr, age = player
                    receiving_items.append(f"{name} ({pos}, {age}, {ovr})")

        # Show what each team receives (emoji only, or "Select team" if not selected)
        receiving_field_name = self.receiving_emoji if self.receiving_emoji else "Select team"
        initiating_field_name = self.initiating_emoji if self.initiating_emoji else self.initiating_team_name

        embed.add_field(
            name=f"**{receiving_field_name} RECEIVE:**",
            value="\n".join(offering_items) if offering_items else "*Nothing selected*",
            inline=True
        )

        embed.add_field(
            name=f"**{initiating_field_name} RECEIVE:**",
            value="\n".join(receiving_items) if receiving_items else "*Nothing selected*",
            inline=True
        )

        return embed

    async def update_view(self, interaction: discord.Interaction):
        """Update the view after changes"""
        # Refresh rosters if team changed
        if self.receiving_team_id and not self.receiving_roster:
            async with aiosqlite.connect(DB_PATH) as db:
                cursor = await db.execute(
                    "SELECT player_id, name, position, overall_rating, age FROM players WHERE team_id = ? ORDER BY overall_rating DESC",
                    (self.receiving_team_id,)
                )
                self.receiving_roster = await cursor.fetchall()

        self.add_components()
        embed = self.create_embed()
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=self)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    async def _go_to_initiating_page(self, interaction: discord.Interaction, page):
        self.initiating_page = page
        await self.update_view(interaction)

    async def _go_to_receiving_page(self, interaction: discord.Interaction, page):
        self.receiving_page = page
        await self.update_view(interaction)

    async def clear_callback(self, interaction: discord.Interaction):
        """Clear all selections"""
        self.initiating_players = []
        self.receiving_players = []
        self.initiating_picks = []
        self.receiving_picks = []
        await self.update_view(interaction)

    async def cancel_callback(self, interaction: discord.Interaction):
        """Cancel the trade offer - back to the hub if it was opened from one."""
        self.stop()
        if self.hub is not None:
            await self.hub.back_to_main(interaction)
            return
        await interaction.response.edit_message(content="Trade offer cancelled.", embed=None, view=None)

    async def send_callback(self, interaction: discord.Interaction):
        """Send the trade offer"""
        # Validate
        if not self.receiving_team_id:
            await interaction.response.send_message("❌ Please select a team to trade with!", ephemeral=True)
            return

        if not self.initiating_players and not self.receiving_players and not self.initiating_picks and not self.receiving_picks:
            await interaction.response.send_message("❌ Please add at least one player or pick to the trade!", ephemeral=True)
            return

        # Guard against double-sending. Everything below (saving, posting to
        # the other team's channel, logging) used to run BEFORE the click was
        # answered, with Send Offer still live the whole time - a second
        # click in that window sent the offer twice, and if it all took over
        # Discord's 3 seconds the first click showed "interaction failed"
        # despite working, inviting another click. The builder also stayed
        # on screen afterwards with a live Send Offer button. Now the flag
        # stops a near-simultaneous click (set before any await, so a second
        # click always sees it), and the builder is swapped for "Sending..."
        # with no buttons straight away.
        if getattr(self, "sending", False):
            await interaction.response.send_message("⏳ This offer is already being sent.", ephemeral=True)
            return
        self.sending = True
        self.stop()
        await interaction.response.edit_message(content="⏳ Sending trade offer...", embed=self.create_embed(), view=None)

        # Store trade in database
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                """INSERT INTO trades (initiating_team_id, receiving_team_id, initiating_players,
                                      receiving_players, initiating_picks, receiving_picks, status, created_by_user_id, original_trade_id)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    self.initiating_team_id,
                    self.receiving_team_id,
                    json.dumps(self.initiating_players),
                    json.dumps(self.receiving_players),
                    json.dumps(self.initiating_picks),
                    json.dumps(self.receiving_picks),
                    str(self.user_id),
                    self.original_trade_id
                )
            )
            trade_id = cursor.lastrowid

            # Get receiving team info
            cursor = await db.execute(
                "SELECT channel_id, role_id FROM teams WHERE team_id = ?",
                (self.receiving_team_id,)
            )
            result = await cursor.fetchone()
            receiving_channel_id, receiving_role_id = result

            await db.commit()

        # Send to receiving team channel
        if receiving_channel_id:
            channel = self.bot.get_channel(int(receiving_channel_id))
            if channel:
                # Create title with emoji and team name
                initiating_emoji_str = f"{self.initiating_emoji} " if self.initiating_emoji else ""
                if not self.is_counter_offer:
                    title = f"{initiating_emoji_str}**{self.initiating_team_name}** have sent you a trade offer!"
                else:
                    title = f"{initiating_emoji_str}**{self.initiating_team_name}** have sent you a counter-offer!"

                # Build what each team receives (picks + players)
                offering_items = []
                receiving_items = []

                # Add initiating picks
                if self.initiating_picks:
                    for pick_id in self.initiating_picks:
                        pick = next((p for p in self.initiating_draft_picks if p[0] == pick_id), None)
                        if pick:
                            _, draft_name, pick_number, pick_origin, season_number, round_number, emoji_id = pick
                            pick_display = self.parent_cog.format_pick_display(
                                pick_number, season_number, round_number, emoji_id, self.current_season
                            )
                            offering_items.append(f"{pick_display}")

                # Add initiating players
                if self.initiating_players:
                    for player_id in self.initiating_players:
                        player = next((p for p in self.initiating_roster if p[0] == player_id), None)
                        if player:
                            _, name, pos, ovr, age = player
                            offering_items.append(f"{name} ({pos}, {age}, {ovr})")

                # Add receiving picks
                if self.receiving_picks:
                    for pick_id in self.receiving_picks:
                        pick = next((p for p in self.receiving_draft_picks if p[0] == pick_id), None)
                        if pick:
                            _, draft_name, pick_number, pick_origin, season_number, round_number, emoji_id = pick
                            pick_display = self.parent_cog.format_pick_display(
                                pick_number, season_number, round_number, emoji_id, self.current_season
                            )
                            receiving_items.append(f"{pick_display}")

                # Add receiving players
                if self.receiving_players:
                    for player_id in self.receiving_players:
                        player = next((p for p in self.receiving_roster if p[0] == player_id), None)
                        if player:
                            _, name, pos, ovr, age = player
                            receiving_items.append(f"{name} ({pos}, {age}, {ovr})")

                receiving_emoji_str = f"{self.receiving_emoji} " if self.receiving_emoji else ""

                embed = self.parent_cog.build_trade_embed(
                    title=title,
                    color=TRADE_COLOR_OFFERED,
                    init_emoji_str=initiating_emoji_str,
                    recv_emoji_str=receiving_emoji_str,
                    init_items=offering_items,
                    recv_items=receiving_items,
                    trade_id=trade_id,
                    footer_suffix=" • Use /tradehub if the button stops working"
                )

                # Add response buttons
                view = TradeResponseView(trade_id, self.bot)

                # Send trade offer (no role restriction - visible to everyone in channel)
                await channel.send(embed=embed, view=view)

        # Cancel original trade if this is a counter-offer
        if self.is_counter_offer and self.original_trade_id:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE trades SET status = 'countered' WHERE trade_id = ?",
                    (self.original_trade_id,)
                )
                await db.commit()

        # Log to bot logs channel
        async with aiosqlite.connect(DB_PATH) as db:
            log_channel = await self.parent_cog.get_bot_logs_channel(db)
            if log_channel:
                initiating_emoji_str = f"{self.initiating_emoji} " if self.initiating_emoji else ""
                receiving_emoji_str = f"{self.receiving_emoji} " if self.receiving_emoji else ""

                action_type = "counter-offer" if self.is_counter_offer else "trade offer"
                log_message = f"{initiating_emoji_str}sent {receiving_emoji_str}a {action_type} (Trade ID: {trade_id}) - {interaction.user.mention}"
                await log_channel.send(log_message)

        await interaction.edit_original_response(
            content="✅ **Trade offer sent!**", embed=self.create_embed(),
            view=_BackToHubView(self.hub) if self.hub is not None else None)


class OfferingPlayerSelect(discord.ui.Select):
    """Select menu for choosing players AND picks to offer (combined)"""
    def __init__(self, parent_view, row=0):
        self.parent_view = parent_view

        options = []

        # Calculate pagination accounting for picks
        total_picks = len(parent_view.initiating_draft_picks)
        total_players = len(parent_view.initiating_roster)
        items_per_page = 25

        # Calculate how many picks and players to show on this page
        page_start = parent_view.initiating_page * items_per_page
        page_end = page_start + items_per_page

        # Add draft picks that fall within this page
        pick_start = max(0, page_start)
        pick_end = min(total_picks, page_end)

        for idx in range(pick_start, pick_end):
            pick_id, draft_name, pick_number, pick_origin, season_number, round_number, emoji_id = parent_view.initiating_draft_picks[idx]
            # Format pick display and get emoji for SelectOption
            if pick_number is not None:
                # Current draft with ladder set
                pick_label = f"Pick #{pick_number}"
                pick_emoji = None
                pick_description = None  # No description for picks
            else:
                # Future draft - format as "Future 1st (S10)" using previous season number
                # Draft for Season N is named "Season N-1 National Draft", so use season_number - 1
                round_suffix = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th"}.get(round_number, f"{round_number}th")
                pick_label = f"Future {round_suffix} (S{season_number - 1})"
                pick_description = None  # No description for picks
                pick_emoji = get_team_emoji(parent_view.bot, emoji_id)

            options.append(
                discord.SelectOption(
                    label=pick_label,
                    description=pick_description,
                    value=f"pick_{pick_id}",
                    emoji=pick_emoji,
                    default=(pick_id in parent_view.initiating_picks)
                )
            )

        # Add players after picks
        available_player_slots = items_per_page - len(options)
        player_start = max(0, page_start - total_picks)
        player_end = player_start + available_player_slots
        page_players = parent_view.initiating_roster[player_start:player_end]

        # Add players
        for player_id, name, pos, ovr, age in page_players:
            options.append(
                discord.SelectOption(
                    label=f"{name} ({pos}, {age}, {ovr})",
                    value=f"player_{player_id}",
                    default=(player_id in parent_view.initiating_players)
                )
            )

        super().__init__(
            placeholder=f"{parent_view.initiating_team_name} sends...",
            options=options,
            min_values=0,
            max_values=len(options),
            row=row
        )

    async def callback(self, interaction: discord.Interaction):
        # Parse current page selections - separate picks from players
        current_picks = []
        current_players = []
        for value in self.values:
            if value.startswith("pick_"):
                current_picks.append(int(value.replace("pick_", "")))
            elif value.startswith("player_"):
                current_players.append(int(value.replace("player_", "")))

        # Calculate what's visible on this page
        total_picks = len(self.parent_view.initiating_draft_picks)
        items_per_page = 25
        page_start = self.parent_view.initiating_page * items_per_page
        page_end = page_start + items_per_page

        # Get pick IDs visible on this page
        pick_start = max(0, page_start)
        pick_end = min(total_picks, page_end)
        page_pick_ids = [self.parent_view.initiating_draft_picks[i][0] for i in range(pick_start, pick_end)]

        # Get player IDs visible on this page
        available_player_slots = items_per_page - len(page_pick_ids)
        player_start = max(0, page_start - total_picks)
        player_end = player_start + available_player_slots
        page_player_ids = [p[0] for p in self.parent_view.initiating_roster[player_start:player_end]]

        # Remove old selections from this page, keep selections from other pages
        self.parent_view.initiating_picks = [p for p in self.parent_view.initiating_picks if p not in page_pick_ids]
        self.parent_view.initiating_players = [p for p in self.parent_view.initiating_players if p not in page_player_ids]

        # Add new selections from this page
        self.parent_view.initiating_picks.extend(current_picks)
        self.parent_view.initiating_players.extend(current_players)

        await self.parent_view.update_view(interaction)


class ReceivingPlayerSelect(discord.ui.Select):
    """Select menu for choosing players AND picks to receive (combined)"""
    def __init__(self, parent_view, row=1):
        self.parent_view = parent_view

        options = []

        # Calculate pagination accounting for picks
        total_picks = len(parent_view.receiving_draft_picks)
        total_players = len(parent_view.receiving_roster)
        items_per_page = 25

        # Calculate how many picks and players to show on this page
        page_start = parent_view.receiving_page * items_per_page
        page_end = page_start + items_per_page

        # Add draft picks that fall within this page
        pick_start = max(0, page_start)
        pick_end = min(total_picks, page_end)

        for idx in range(pick_start, pick_end):
            pick_id, draft_name, pick_number, pick_origin, season_number, round_number, emoji_id = parent_view.receiving_draft_picks[idx]
            # Format pick display and get emoji for SelectOption
            if pick_number is not None:
                # Current draft with ladder set
                pick_label = f"Pick #{pick_number}"
                pick_emoji = None
                pick_description = None  # No description for picks
            else:
                # Future draft - format as "Future 1st (S10)" using previous season number
                # Draft for Season N is named "Season N-1 National Draft", so use season_number - 1
                round_suffix = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th"}.get(round_number, f"{round_number}th")
                pick_label = f"Future {round_suffix} (S{season_number - 1})"
                pick_description = None  # No description for picks
                pick_emoji = get_team_emoji(parent_view.bot, emoji_id)

            options.append(
                discord.SelectOption(
                    label=pick_label,
                    description=pick_description,
                    value=f"pick_{pick_id}",
                    emoji=pick_emoji,
                    default=(pick_id in parent_view.receiving_picks)
                )
            )

        # Add players after picks
        available_player_slots = items_per_page - len(options)
        player_start = max(0, page_start - total_picks)
        player_end = player_start + available_player_slots
        page_players = parent_view.receiving_roster[player_start:player_end]

        # Add players
        for player_id, name, pos, ovr, age in page_players:
            options.append(
                discord.SelectOption(
                    label=f"{name} ({pos}, {age}, {ovr})",
                    value=f"player_{player_id}",
                    default=(player_id in parent_view.receiving_players)
                )
            )

        super().__init__(
            placeholder=f"{parent_view.receiving_team_name} sends...",
            options=options,
            min_values=0,
            max_values=len(options),
            row=row
        )

    async def callback(self, interaction: discord.Interaction):
        # Parse current page selections - separate picks from players
        current_picks = []
        current_players = []
        for value in self.values:
            if value.startswith("pick_"):
                current_picks.append(int(value.replace("pick_", "")))
            elif value.startswith("player_"):
                current_players.append(int(value.replace("player_", "")))

        # Calculate what's visible on this page
        total_picks = len(self.parent_view.receiving_draft_picks)
        items_per_page = 25
        page_start = self.parent_view.receiving_page * items_per_page
        page_end = page_start + items_per_page

        # Get pick IDs visible on this page
        pick_start = max(0, page_start)
        pick_end = min(total_picks, page_end)
        page_pick_ids = [self.parent_view.receiving_draft_picks[i][0] for i in range(pick_start, pick_end)]

        # Get player IDs visible on this page
        available_player_slots = items_per_page - len(page_pick_ids)
        player_start = max(0, page_start - total_picks)
        player_end = player_start + available_player_slots
        page_player_ids = [p[0] for p in self.parent_view.receiving_roster[player_start:player_end]]

        # Remove old selections from this page, keep selections from other pages
        self.parent_view.receiving_picks = [p for p in self.parent_view.receiving_picks if p not in page_pick_ids]
        self.parent_view.receiving_players = [p for p in self.parent_view.receiving_players if p not in page_player_ids]

        # Add new selections from this page
        self.parent_view.receiving_picks.extend(current_picks)
        self.parent_view.receiving_players.extend(current_players)

        await self.parent_view.update_view(interaction)


class TradeResponseView(discord.ui.View):
    """View for responding to trade offers"""
    def __init__(self, trade_id, bot):
        super().__init__(timeout=None)  # No timeout for trade responses
        self.trade_id = trade_id
        self.bot = bot

    @discord.ui.button(label="Respond to Offer", style=discord.ButtonStyle.primary)
    async def respond_trade(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Check if user is admin
        parent_cog = self.bot.get_cog('TradeCommands')
        is_admin = await parent_cog.is_admin(interaction) if parent_cog else False

        # Verify user has the team role and get team info
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                """SELECT receiving_team_id, status
                   FROM trades WHERE trade_id = ?""",
                (self.trade_id,)
            )
            result = await cursor.fetchone()

            if not result:
                await interaction.response.send_message("❌ Trade not found!", ephemeral=True)
                return

            receiving_team_id, status = result

            if status != 'pending':
                await interaction.response.send_message("❌ This trade is no longer active!", ephemeral=True)
                return

            # Get team name and role ID for validation
            cursor = await db.execute(
                "SELECT team_name, role_id FROM teams WHERE team_id = ?",
                (receiving_team_id,)
            )
            team_result = await cursor.fetchone()

            if not team_result:
                await interaction.response.send_message("❌ Team not found!", ephemeral=True)
                return

            team_name, role_id = team_result

        # Verify the user belongs to the receiving team (unless they're admin)
        if not is_admin:
            if role_id:
                user_role_ids = [role.id for role in interaction.user.roles]
                if int(role_id) not in user_role_ids:
                    await interaction.response.send_message(
                        "❌ You can only respond to trade offers sent to your team!",
                        ephemeral=True
                    )
                    return
            else:
                await interaction.response.send_message("❌ Team role not configured!", ephemeral=True)
                return

        # Open trade menu to this specific offer
        # Get parent_cog from bot
        parent_cog = self.bot.get_cog('TradeCommands')
        view = TradeMenuView(receiving_team_id, team_name, self.bot, interaction.guild, parent_cog, specific_trade_id=self.trade_id)
        embed = await view.create_incoming_page_embed()
        await view.add_incoming_page_buttons()

        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def send_to_moderators(self, interaction: discord.Interaction):
        """Send accepted trade to moderators for approval"""
        # Get parent_cog for helper methods
        parent_cog = self.bot.get_cog('TradeCommands')

        async with aiosqlite.connect(DB_PATH) as db:
            # Get trade approval channel
            cursor = await db.execute(
                "SELECT setting_value FROM settings WHERE setting_key = 'trade_approval_channel_id'"
            )
            result = await cursor.fetchone()

            if not result or not result[0]:
                return  # No approval channel set

            approval_channel_id = int(result[0])

            # Get trade details
            cursor = await db.execute(
                """SELECT t.initiating_team_id, t.receiving_team_id, t.initiating_players, t.receiving_players,
                          t.initiating_picks, t.receiving_picks,
                          t1.team_name, t1.emoji_id, t2.team_name, t2.emoji_id
                   FROM trades t
                   JOIN teams t1 ON t.initiating_team_id = t1.team_id
                   JOIN teams t2 ON t.receiving_team_id = t2.team_id
                   WHERE t.trade_id = ?""",
                (self.trade_id,)
            )
            trade_result = await cursor.fetchone()

            if not trade_result:
                return

            _, _, initiating_players_json, receiving_players_json, initiating_picks_json, receiving_picks_json, init_team_name, init_emoji_id, recv_team_name, recv_emoji_id = trade_result

            # Get emojis
            init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
            recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

            # Build what each team receives (picks + players)
            initiating_items = []
            receiving_items = []

            # Get picks in initiating offer
            if initiating_picks_json:
                formatted_picks = await parent_cog.format_picks_for_display(db, initiating_picks_json)
                initiating_items.extend(formatted_picks)

            # Get players in initiating offer
            if initiating_players_json:
                initiating_players = json.loads(initiating_players_json)
                if initiating_players:
                    placeholders = ','.join('?' * len(initiating_players))
                    cursor = await db.execute(
                        f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                        initiating_players
                    )
                    initiating_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Get picks in receiving offer
            if receiving_picks_json:
                formatted_picks = await parent_cog.format_picks_for_display(db, receiving_picks_json)
                receiving_items.extend(formatted_picks)

            # Get players in receiving offer
            if receiving_players_json:
                receiving_players = json.loads(receiving_players_json)
                if receiving_players:
                    placeholders = ','.join('?' * len(receiving_players))
                    cursor = await db.execute(
                        f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                        receiving_players
                    )
                    receiving_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

        # Send to approval channel
        channel = self.bot.get_channel(approval_channel_id)
        if channel:
            embed = parent_cog.build_trade_embed(
                title="⚖️ Trade Pending Mod Approval",
                color=TRADE_COLOR_PENDING_APPROVAL,
                init_emoji_str=init_emoji_str,
                recv_emoji_str=recv_emoji_str,
                init_items=initiating_items,
                recv_items=receiving_items,
                trade_id=self.trade_id,
                footer_suffix=" • If the buttons stop working: /adminmenu → Trade Period → Pending Trades"
            )

            view = RespondToTradeView(self.trade_id, self.bot)
            await channel.send(embed=embed, view=view)


class RespondToTradeView(discord.ui.View):
    """Simple view with just a 'Respond to Trade' button"""
    def __init__(self, trade_id, bot):
        super().__init__(timeout=None)
        self.trade_id = trade_id
        self.bot = bot

    @discord.ui.button(label="Respond to Trade", style=discord.ButtonStyle.blurple, custom_id="respond_to_trade")
    async def respond_to_trade(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Create pending trades view and navigate to this specific trade
        parent_cog = self.bot.get_cog('TradeCommands')
        view = PendingTradesView(self.bot, interaction.guild, parent_cog)

        # Load all pending trades
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                """SELECT tr.trade_id
                   FROM trades tr
                   WHERE tr.status = 'accepted'
                   ORDER BY tr.responded_at DESC""",
            )
            view.pending_trades = [row[0] for row in await cursor.fetchall()]

        # Find the index of this trade
        if self.trade_id in view.pending_trades:
            view.current_page = view.pending_trades.index(self.trade_id)
        else:
            # Trade no longer pending - say what happened to it, with a way
            # into the trades that still are.
            async with aiosqlite.connect(DB_PATH) as db:
                cursor = await db.execute("SELECT status FROM trades WHERE trade_id = ?", (self.trade_id,))
                row = await cursor.fetchone()
            what = _TRADE_STATUS_TEXT.get(row[0], f"is {row[0]}") if row else "no longer exists"
            await interaction.response.send_message(f"❌ This trade {what}.", view=_ViewPendingTradesView(self.bot),
                                                    ephemeral=True)
            return

        # Create the embed and buttons
        embed = await view.create_page_embed()
        await view.add_page_buttons()

        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class _ViewPendingTradesView(discord.ui.View):
    """The button under 'this trade has already been approved/vetoed': turns
    that message into the list of trades still pending approval."""
    def __init__(self, bot):
        super().__init__(timeout=600)
        self.bot = bot

    @discord.ui.button(label="View Pending Trades", emoji="📋", style=discord.ButtonStyle.blurple)
    async def view_pending(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = PendingTradesView(self.bot, interaction.guild, self.bot.get_cog('TradeCommands'))
        embed = await view.create_page_embed()
        await view.add_page_buttons()
        await interaction.response.edit_message(content=None, embed=embed, view=view)


class ModeratorApprovalView(discord.ui.View):
    """View for moderator approval/veto"""
    def __init__(self, trade_id, bot):
        super().__init__(timeout=None)
        self.trade_id = trade_id
        self.bot = bot

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.green, custom_id="approve_trade")
    async def approve_trade(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Check if user is admin
        parent_cog = self.bot.get_cog('TradeCommands')
        is_admin = await parent_cog.is_admin(interaction) if parent_cog else False

        if not is_admin:
            await interaction.response.send_message("❌ Only moderators can approve trades!", ephemeral=True)
            return

        # Execute the trade
        await self.execute_trade(interaction)

    @discord.ui.button(label="Veto", style=discord.ButtonStyle.red, custom_id="veto_trade")
    async def veto_trade(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Check if user is admin
        parent_cog = self.bot.get_cog('TradeCommands')
        is_admin = await parent_cog.is_admin(interaction) if parent_cog else False

        if not is_admin:
            await interaction.response.send_message("❌ Only moderators can veto trades!", ephemeral=True)
            return

        await self.veto_trade_action(interaction)

    async def veto_trade_action(self, interaction: discord.Interaction):
        """Veto this trade. Callable directly (e.g. from PendingTradesView) without the button's own permission check.
        Returns False (having told the user why) if the trade can't be vetoed
        - already approved/vetoed, or another click is handling it."""
        problem = await claim_trade(self.trade_id, 'accepted')
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return False
        try:
            await self._veto_trade(interaction)
        finally:
            release_trade(self.trade_id)
        return True

    async def _veto_trade(self, interaction: discord.Interaction):
        # Get parent_cog for helper methods
        parent_cog = self.bot.get_cog('TradeCommands')

        # Update trade status
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """UPDATE trades SET status = 'vetoed', approved_by_user_id = ?
                   WHERE trade_id = ?""",
                (str(interaction.user.id), self.trade_id)
            )

            # Get team info and trade details
            cursor = await db.execute(
                """SELECT t1.channel_id, t1.team_name, t1.emoji_id, t2.channel_id, t2.team_name, t2.emoji_id,
                          tr.initiating_players, tr.receiving_players, tr.initiating_picks, tr.receiving_picks
                   FROM trades tr
                   JOIN teams t1 ON tr.initiating_team_id = t1.team_id
                   JOIN teams t2 ON tr.receiving_team_id = t2.team_id
                   WHERE tr.trade_id = ?""",
                (self.trade_id,)
            )
            result = await cursor.fetchone()

            # Store team info outside the if block for logging
            init_channel_id = recv_channel_id = init_team_name = recv_team_name = None
            init_emoji_id = recv_emoji_id = init_players_json = recv_players_json = None
            init_picks_json = recv_picks_json = None

            if result:
                init_channel_id, init_team_name, init_emoji_id, recv_channel_id, recv_team_name, recv_emoji_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = result

                # Get picks and players
                initiating_players = json.loads(init_players_json) if init_players_json else []
                receiving_players = json.loads(recv_players_json) if recv_players_json else []

                init_items = []
                recv_items = []

                # Get pick details for initiating team
                if init_picks_json:
                    formatted_picks = await parent_cog.format_picks_for_display(db, init_picks_json)
                    init_items.extend(formatted_picks)

                # Get player details for initiating team
                if initiating_players:
                    placeholders = ','.join('?' * len(initiating_players))
                    cursor = await db.execute(
                        f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                        initiating_players
                    )
                    init_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

                # Get pick details for receiving team
                if recv_picks_json:
                    formatted_picks = await parent_cog.format_picks_for_display(db, recv_picks_json)
                    recv_items.extend(formatted_picks)

                # Get player details for receiving team
                if receiving_players:
                    placeholders = ','.join('?' * len(receiving_players))
                    cursor = await db.execute(
                        f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                        receiving_players
                    )
                    recv_items.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            await db.commit()

            # Log to bot logs channel
            if result:
                log_channel = await parent_cog.get_bot_logs_channel(db)
                if log_channel:
                    init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
                    recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

                    log_message = f"Admin vetoed trade between {init_emoji_str}and {recv_emoji_str}(Trade ID: {self.trade_id}) - {interaction.user.mention}"
                    await log_channel.send(log_message)

        if result:
            # Get emojis
            init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
            recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

            # Notify both teams - same embed content, just a different "who was
            # trading with whom" title and destination channel per team
            for channel_id, other_team_name in ((init_channel_id, recv_team_name), (recv_channel_id, init_team_name)):
                if channel_id:
                    channel = self.bot.get_channel(int(channel_id))
                    if channel:
                        embed = parent_cog.build_trade_embed(
                            title=f"Your trade with **{other_team_name}** was vetoed by the league commission.",
                            color=TRADE_COLOR_REJECTED,
                            init_emoji_str=init_emoji_str,
                            recv_emoji_str=recv_emoji_str,
                            init_items=init_items,
                            recv_items=recv_items,
                            trade_id=self.trade_id
                        )
                        await channel.send(embed=embed)

        # Disable buttons
        for item in self.children:
            item.disabled = True

        await interaction.response.edit_message(view=self)
        await interaction.followup.send("✅ Trade vetoed and teams notified.", ephemeral=True)

    async def execute_trade(self, interaction: discord.Interaction):
        """Execute the approved trade. Returns False (having told the user
        why) if it can't be - already approved/vetoed, or another click is
        handling it."""
        # Defer immediately: this does multiple DB queries and Discord API calls
        # (log channel, team channels) before responding, which can easily exceed
        # the 3-second window Discord allows for an initial interaction response.
        if not interaction.response.is_done():
            await interaction.response.defer()

        problem = await claim_trade(self.trade_id, 'accepted')
        if problem:
            await interaction.followup.send(problem, ephemeral=True)
            return False
        try:
            await self._execute_trade(interaction)
        finally:
            release_trade(self.trade_id)
        return True

    async def _execute_trade(self, interaction: discord.Interaction):
        # Get parent_cog for helper methods
        parent_cog = self.bot.get_cog('TradeCommands')

        async with aiosqlite.connect(DB_PATH) as db:
            # Get trade details
            cursor = await db.execute(
                """SELECT initiating_team_id, receiving_team_id, initiating_players, receiving_players,
                          initiating_picks, receiving_picks
                   FROM trades WHERE trade_id = ?""",
                (self.trade_id,)
            )
            result = await cursor.fetchone()

            if not result:
                await interaction.followup.send("❌ Trade not found!", ephemeral=True)
                return

            init_team_id, recv_team_id, init_players_json, recv_players_json, init_picks_json, recv_picks_json = result

            # Parse player and pick lists
            init_players = json.loads(init_players_json) if init_players_json else []
            recv_players = json.loads(recv_players_json) if recv_players_json else []
            init_picks = json.loads(init_picks_json) if init_picks_json else []
            recv_picks = json.loads(recv_picks_json) if recv_picks_json else []

            # Validate that all players are on the correct teams before executing trade
            if init_players:
                placeholders = ','.join('?' * len(init_players))
                cursor = await db.execute(
                    f"SELECT player_id FROM players WHERE player_id IN ({placeholders}) AND team_id = ?",
                    init_players + [init_team_id]
                )
                valid_init_players = [row[0] for row in await cursor.fetchall()]
                if len(valid_init_players) != len(init_players):
                    await interaction.followup.send(
                        "❌ Trade cannot be executed: Some players from the initiating team are no longer on that team!",
                        ephemeral=True
                    )
                    return

            if recv_players:
                placeholders = ','.join('?' * len(recv_players))
                cursor = await db.execute(
                    f"SELECT player_id FROM players WHERE player_id IN ({placeholders}) AND team_id = ?",
                    recv_players + [recv_team_id]
                )
                valid_recv_players = [row[0] for row in await cursor.fetchall()]
                if len(valid_recv_players) != len(recv_players):
                    await interaction.followup.send(
                        "❌ Trade cannot be executed: Some players from the receiving team are no longer on that team!",
                        ephemeral=True
                    )
                    return

            # Validate that picks haven't been used already
            if init_picks:
                placeholders = ','.join('?' * len(init_picks))
                cursor = await db.execute(
                    f"SELECT pick_id FROM draft_picks WHERE pick_id IN ({placeholders}) AND current_team_id = ? AND player_selected_id IS NULL "
                    "AND COALESCE(passed, 0) = 0 AND draft_id NOT IN (SELECT draft_id FROM drafts WHERE status = 'completed')",
                    init_picks + [init_team_id]
                )
                valid_init_picks = [row[0] for row in await cursor.fetchall()]
                if len(valid_init_picks) != len(init_picks):
                    await interaction.followup.send(
                        "❌ Trade cannot be executed: Some picks from the initiating team have been used or are no longer owned by them!",
                        ephemeral=True
                    )
                    return

            if recv_picks:
                placeholders = ','.join('?' * len(recv_picks))
                cursor = await db.execute(
                    f"SELECT pick_id FROM draft_picks WHERE pick_id IN ({placeholders}) AND current_team_id = ? AND player_selected_id IS NULL "
                    "AND COALESCE(passed, 0) = 0 AND draft_id NOT IN (SELECT draft_id FROM drafts WHERE status = 'completed')",
                    recv_picks + [recv_team_id]
                )
                valid_recv_picks = [row[0] for row in await cursor.fetchall()]
                if len(valid_recv_picks) != len(recv_picks):
                    await interaction.followup.send(
                        "❌ Trade cannot be executed: Some picks from the receiving team have been used or are no longer owned by them!",
                        ephemeral=True
                    )
                    return

            # Transfer players
            if init_players:
                placeholders = ','.join('?' * len(init_players))
                await db.execute(
                    f"UPDATE players SET team_id = ? WHERE player_id IN ({placeholders})",
                    [recv_team_id] + init_players
                )
                # Remove from the old team's lineups - they no longer play for them
                await clear_departed_players_from_lineups(db, init_players, init_team_id)

            if recv_players:
                placeholders = ','.join('?' * len(recv_players))
                await db.execute(
                    f"UPDATE players SET team_id = ? WHERE player_id IN ({placeholders})",
                    [init_team_id] + recv_players
                )
                # Remove from the old team's lineups - they no longer play for them
                await clear_departed_players_from_lineups(db, recv_players, recv_team_id)

            # Transfer draft picks
            if init_picks:
                placeholders = ','.join('?' * len(init_picks))
                await db.execute(
                    f"UPDATE draft_picks SET current_team_id = ? WHERE pick_id IN ({placeholders})",
                    [recv_team_id] + init_picks
                )

            if recv_picks:
                placeholders = ','.join('?' * len(recv_picks))
                await db.execute(
                    f"UPDATE draft_picks SET current_team_id = ? WHERE pick_id IN ({placeholders})",
                    [init_team_id] + recv_picks
                )

            # Update trade status
            await db.execute(
                """UPDATE trades SET status = 'approved', approved_at = CURRENT_TIMESTAMP,
                   approved_by_user_id = ? WHERE trade_id = ?""",
                (str(interaction.user.id), self.trade_id)
            )

            # Get team and player info for notifications
            cursor = await db.execute(
                """SELECT t1.team_name, t1.channel_id, t1.emoji_id, t2.team_name, t2.channel_id, t2.emoji_id
                   FROM teams t1
                   JOIN teams t2 ON t2.team_id = ?
                   WHERE t1.team_id = ?""",
                (recv_team_id, init_team_id)
            )
            team_info = await cursor.fetchone()

            # Build what each team receives (picks + players)
            init_receiving = []
            recv_receiving = []

            # Get picks that initiating team receives
            if recv_picks_json:
                formatted_picks = await parent_cog.format_picks_for_display(db, recv_picks_json)
                init_receiving.extend(formatted_picks)

            # Get players that initiating team receives
            if recv_players:
                placeholders = ','.join('?' * len(recv_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    recv_players
                )
                init_receiving.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Get picks that receiving team receives
            if init_picks_json:
                formatted_picks = await parent_cog.format_picks_for_display(db, init_picks_json)
                recv_receiving.extend(formatted_picks)

            # Get players that receiving team receives
            if init_players:
                placeholders = ','.join('?' * len(init_players))
                cursor = await db.execute(
                    f"SELECT name, position, overall_rating, age FROM players WHERE player_id IN ({placeholders})",
                    init_players
                )
                recv_receiving.extend([f"{name} ({pos}, {age}, {ovr})" for name, pos, ovr, age in await cursor.fetchall()])

            # Get trade log channel
            cursor = await db.execute(
                "SELECT setting_value FROM settings WHERE setting_key = 'trade_log_channel_id'"
            )
            log_result = await cursor.fetchone()

            await db.commit()

            # Log to bot logs channel (best-effort - the trade above already succeeded)
            try:
                if team_info:
                    bot_log_channel = await parent_cog.get_bot_logs_channel(db)
                    if bot_log_channel:
                        log_init_team_name, log_init_channel_id, log_init_emoji_id, log_recv_team_name, log_recv_channel_id, log_recv_emoji_id = team_info
                        init_emoji_str = get_team_emoji_str(self.bot, log_init_emoji_id)
                        recv_emoji_str = get_team_emoji_str(self.bot, log_recv_emoji_id)

                        log_message = f"Admin approved trade between {init_emoji_str}and {recv_emoji_str}(Trade ID: {self.trade_id}) - {interaction.user.mention}"
                        await bot_log_channel.send(log_message)
            except Exception as e:
                print(f"Failed to log trade approval to bot logs channel: {e}")

        if not team_info:
            await interaction.followup.send("❌ Team info not found!", ephemeral=True)
            return

        _, init_channel_id, init_emoji_id, _, recv_channel_id, recv_emoji_id = team_info

        # Get emojis
        init_emoji = get_team_emoji(self.bot, init_emoji_id)
        recv_emoji = get_team_emoji(self.bot, recv_emoji_id)
        init_emoji_str = get_team_emoji_str(self.bot, init_emoji_id)
        recv_emoji_str = get_team_emoji_str(self.bot, recv_emoji_id)

        # Create trade announcement embed
        # Note: init_receiving/recv_receiving already mean "what that team receives"
        # (opposite of build_trade_embed's init_items/recv_items, which pair with the
        # OTHER team's emoji) - swap which side is passed as init/recv so the emoji
        # label still lines up with the correct content.
        embed = parent_cog.build_trade_embed(
            title="Trade approved!",
            color=TRADE_COLOR_APPROVED,
            init_emoji_str=recv_emoji_str,
            recv_emoji_str=init_emoji_str,
            init_items=init_receiving,
            recv_items=recv_receiving,
            trade_id=self.trade_id
        )

        # Announcements below are best-effort - the trade itself is already committed,
        # so a failed send here must not be reported as the trade approval failing.
        try:
            # Send to trade log channel
            if log_result and log_result[0]:
                log_channel = self.bot.get_channel(int(log_result[0]))
                if log_channel:
                    message = await log_channel.send(embed=embed)
                    # React with team emojis
                    if init_emoji:
                        await message.add_reaction(init_emoji)
                    if recv_emoji:
                        await message.add_reaction(recv_emoji)

            # Send to both team channels
            for channel_id in [init_channel_id, recv_channel_id]:
                if channel_id:
                    channel = self.bot.get_channel(int(channel_id))
                    if channel:
                        await channel.send(embed=embed)
        except Exception as e:
            print(f"Failed to send trade approval announcement: {e}")

        # Any other offer that included these players or picks, and so can no
        # longer go ahead, is voided now rather than lingering until someone
        # tries to approve it.
        await parent_cog.void_stale_trades(self.trade_id, init_players + recv_players, init_picks + recv_picks)

        # If one of the traded picks is on the clock in a live draft, it moves
        # to its new owner there and then.
        draft_cog = self.bot.get_cog('DraftCommands')
        if draft_cog and (init_picks or recv_picks):
            try:
                await draft_cog.announce_traded_live_picks(init_picks + recv_picks)
            except Exception as e:
                print(f"Failed to move a traded on-the-clock pick: {e}")

        # Disable buttons
        for item in self.children:
            item.disabled = True

        await interaction.edit_original_response(content="✅ Trade approved and executed!", view=self)


class ConfirmEndTradePeriodView(discord.ui.View):
    """Confirmation prompt shown when closing the trade period would auto-veto
    trades still awaiting moderator approval"""
    def __init__(self, trade_cog):
        super().__init__(timeout=120)
        self.trade_cog = trade_cog

    @discord.ui.button(label="Close Trade Period", style=discord.ButtonStyle.danger)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        await self.trade_cog.close_trade_period(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="❌ Cancelled. Trade period remains open.", view=self)


async def setup(bot):
    await bot.add_cog(TradeCommands(bot))
