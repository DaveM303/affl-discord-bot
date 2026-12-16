import discord
from discord.ext import commands
import aiosqlite
from config import DISCORD_BOT_TOKEN, GUILD_ID, DB_PATH
from utils import ensure_fixture_schema, ensure_draft_pick_schema, ensure_season_schema

# Bot setup
intents = discord.Intents.default()
intents.members = True

# Every command is a slash command, so there's no prefix help to offer
# (discord.py would otherwise answer "!help" with an empty command list).
# when_mentioned rather than a "!" prefix: there are no prefix commands, and
# it's the one prefix discord.py doesn't warn about without the message
# content intent (which the bot doesn't need, so doesn't request).
bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents, help_command=None)

# Initialize database
from commands.free_agency_commands import BID_CONFIRMATIONS_TABLE_SQL


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        # Create Players table
        await db.execute('''
            CREATE TABLE IF NOT EXISTS players (
                player_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                position TEXT NOT NULL,
                overall_rating INTEGER,
                age INTEGER,
                team_id INTEGER,
                contract_expiry INTEGER,
                FOREIGN KEY (team_id) REFERENCES teams(team_id),
                FOREIGN KEY (contract_expiry) REFERENCES seasons(season_number)
            )
        ''')
        
        # Create Teams table
        await db.execute('''
            CREATE TABLE IF NOT EXISTS teams (
                team_id INTEGER PRIMARY KEY AUTOINCREMENT,
                team_name TEXT NOT NULL UNIQUE,
                role_id TEXT,
                emoji_id TEXT,
                channel_id TEXT
            )
        ''')

        # Create Settings table for global bot settings
        await db.execute('''
            CREATE TABLE IF NOT EXISTS settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT
            )
        ''')
        
        # Create Seasons table
        await db.execute('''
            CREATE TABLE IF NOT EXISTS seasons (
                season_id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_number INTEGER NOT NULL UNIQUE,
                current_round INTEGER DEFAULT 0,
                regular_rounds INTEGER DEFAULT 24,
                total_rounds INTEGER DEFAULT 29,
                status TEXT DEFAULT 'offseason'
            )
        ''')
        
        # Create Matches table
        await db.execute('''
            CREATE TABLE IF NOT EXISTS matches (
                match_id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_id INTEGER,
                round_number INTEGER,
                home_team_id INTEGER,
                away_team_id INTEGER,
                home_score INTEGER DEFAULT 0,
                away_score INTEGER DEFAULT 0,
                simulated BOOLEAN DEFAULT 0,
                FOREIGN KEY (season_id) REFERENCES seasons(season_id),
                FOREIGN KEY (home_team_id) REFERENCES teams(team_id),
                FOREIGN KEY (away_team_id) REFERENCES teams(team_id)
            )
        ''')
        
        # Create Drafts table
        await db.execute('''
            CREATE TABLE IF NOT EXISTS drafts (
                draft_id INTEGER PRIMARY KEY AUTOINCREMENT,
                draft_name TEXT UNIQUE NOT NULL,
                season_number INTEGER NOT NULL,
                status TEXT DEFAULT 'future',
                rounds INTEGER DEFAULT 4,
                rookie_contract_years INTEGER DEFAULT 3,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ladder_set_at TIMESTAMP NULL,
                started_at TIMESTAMP NULL,
                completed_at TIMESTAMP NULL,
                current_pick_number INTEGER DEFAULT 0,
                FOREIGN KEY (season_number) REFERENCES seasons(season_number)
            )
        ''')

        # Create Draft Picks table
        await db.execute('''
            CREATE TABLE IF NOT EXISTS draft_picks (
                pick_id INTEGER PRIMARY KEY AUTOINCREMENT,
                draft_id INTEGER NOT NULL,
                draft_name TEXT NOT NULL,
                season_number INTEGER NOT NULL,
                round_number INTEGER,
                pick_number INTEGER,
                pick_origin TEXT,
                original_team_id INTEGER,
                current_team_id INTEGER,
                player_selected_id INTEGER,
                passed INTEGER DEFAULT 0,
                picked_at TIMESTAMP NULL,
                FOREIGN KEY (draft_id) REFERENCES drafts(draft_id),
                FOREIGN KEY (season_number) REFERENCES seasons(season_number),
                FOREIGN KEY (original_team_id) REFERENCES teams(team_id),
                FOREIGN KEY (current_team_id) REFERENCES teams(team_id),
                FOREIGN KEY (player_selected_id) REFERENCES players(player_id)
            )
        ''')
        
        # Create Lineups table
        await db.execute('''
            CREATE TABLE IF NOT EXISTS lineups (
                lineup_id INTEGER PRIMARY KEY AUTOINCREMENT,
                team_id INTEGER,
                player_id INTEGER,
                slot_number INTEGER,
                position_name TEXT,
                UNIQUE(team_id, slot_number),
                UNIQUE(team_id, position_name),
                FOREIGN KEY (team_id) REFERENCES teams(team_id),
                FOREIGN KEY (player_id) REFERENCES players(player_id)
            )
        ''')

        # Scratch teams: named, reusable lineups for /scratchmatch's
        # custom_teams option (draft-scouting exhibition matches - mixing in
        # undrafted prospects to see how they perform). Deliberately just a
        # name + a lineup, nothing else - no scratch match/stats tables,
        # since results are ephemeral and never persisted (see the
        # scratch-match feature design discussion). Never a row in `teams`,
        # so it's structurally invisible to the ladder, /awards,
        # /matchcentre and career games-played, all of which
        # only filter real data by season_id/team_name with no "is this
        # real" flag to hook into.
        await db.execute('''
            CREATE TABLE IF NOT EXISTS scratch_teams (
                scratch_team_id INTEGER PRIMARY KEY AUTOINCREMENT,
                team_name TEXT NOT NULL UNIQUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        await db.execute('''
            CREATE TABLE IF NOT EXISTS scratch_team_players (
                scratch_team_id INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                slot_number INTEGER NOT NULL,
                position_name TEXT NOT NULL,
                UNIQUE(scratch_team_id, slot_number),
                UNIQUE(scratch_team_id, position_name),
                UNIQUE(scratch_team_id, player_id),
                FOREIGN KEY (scratch_team_id) REFERENCES scratch_teams(scratch_team_id),
                FOREIGN KEY (player_id) REFERENCES players(player_id)
            )
        ''')

        # Create Trades table
        await db.execute('''
            CREATE TABLE IF NOT EXISTS trades (
                trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
                initiating_team_id INTEGER NOT NULL,
                receiving_team_id INTEGER NOT NULL,
                initiating_players TEXT,
                receiving_players TEXT,
                initiating_picks TEXT,
                receiving_picks TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                responded_at TIMESTAMP,
                approved_at TIMESTAMP,
                created_by_user_id TEXT,
                responded_by_user_id TEXT,
                approved_by_user_id TEXT,
                original_trade_id INTEGER,
                FOREIGN KEY (initiating_team_id) REFERENCES teams(team_id),
                FOREIGN KEY (receiving_team_id) REFERENCES teams(team_id),
                FOREIGN KEY (original_trade_id) REFERENCES trades(trade_id)
            )
        ''')

        # Create Injuries table. recovery_rounds/return_round are nullable -
        # NULL means "recovery time not yet determined" (a natural in-match
        # injury's actual length isn't rolled until the round it happened in
        # is fully over - see advance_to_next_round - so it reads as TBC in
        # the interim, matching the real "assessment takes time" framing).
        # /addinjury still fills both in immediately since there's no round
        # in progress to wait on for an admin-entered injury.
        await db.execute('''
            CREATE TABLE IF NOT EXISTS injuries (
                injury_id INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id INTEGER NOT NULL,
                injury_type TEXT NOT NULL,
                injury_round INTEGER NOT NULL,
                recovery_rounds INTEGER,
                return_round INTEGER,
                status TEXT DEFAULT 'injured',
                FOREIGN KEY (player_id) REFERENCES players(player_id)
            )
        ''')

        # Create Suspensions table. games_remaining is the source of truth
        # for whether a player is still out - unlike injuries (flat weeks),
        # suspensions only tick down on rounds the player's team actually
        # plays (see advance_to_next_round), so a bye round doesn't count
        # and a suspension can carry unchanged across the offseason into
        # next season. games_missed/games_remaining are nullable - NULL
        # means "suspension length not yet determined" (a natural in-match
        # report's actual sanction isn't rolled until the round it happened
        # in is fully over - see advance_to_next_round's
        # _roll_pending_report_suspensions - so it reads as TBC in the
        # interim, same reasoning as injuries.recovery_rounds/return_round).
        # /addsuspension still fills both in immediately since there's no
        # round in progress to wait on for an admin-entered suspension.
        await db.execute('''
            CREATE TABLE IF NOT EXISTS suspensions (
                suspension_id INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id INTEGER NOT NULL,
                suspension_reason TEXT NOT NULL,
                suspension_round INTEGER NOT NULL,
                games_missed INTEGER,
                games_remaining INTEGER,
                status TEXT DEFAULT 'suspended',
                FOREIGN KEY (player_id) REFERENCES players(player_id)
            )
        ''')

        # Create Starting Lineups table (for saved lineup presets)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS starting_lineups (
                team_id INTEGER PRIMARY KEY,
                lineup_data TEXT NOT NULL,
                last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (team_id) REFERENCES teams(team_id)
            )
        ''')

        # Create Ladder Positions table (for draft order)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS ladder_positions (
                ladder_id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_id INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                FOREIGN KEY (season_id) REFERENCES seasons(season_id),
                FOREIGN KEY (team_id) REFERENCES teams(team_id),
                UNIQUE(season_id, team_id),
                UNIQUE(season_id, position)
            )
        ''')

        # Create Finals Bracket table (tracks each finals week's slots - who's
        # playing, and once simulated, which match row holds the result -
        # see finals_bracket.py for the bracket-generation logic that reads
        # this back round to round)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS finals_bracket (
                bracket_id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_id INTEGER NOT NULL,
                round_number INTEGER NOT NULL,
                slot_code TEXT NOT NULL,
                home_team_id INTEGER,
                away_team_id INTEGER,
                match_id INTEGER,
                FOREIGN KEY (season_id) REFERENCES seasons(season_id),
                FOREIGN KEY (match_id) REFERENCES matches(match_id),
                UNIQUE(season_id, slot_code)
            )
        ''')

        # Create Draft Value Index table (points value for each draft pick)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS draft_value_index (
                pick_number INTEGER PRIMARY KEY,
                points_value INTEGER NOT NULL
            )
        ''')

        # Create Player Match Stats table (one row per player per simulated
        # match - the durable per-match record; also doubles as the
        # historical "who played round N" lookup, replacing the old
        # submitted_lineups snapshot table)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS player_match_stats (
                stat_id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                disposals INTEGER DEFAULT 0,
                goals INTEGER DEFAULT 0,
                behinds INTEGER DEFAULT 0,
                marks INTEGER DEFAULT 0,
                tackles INTEGER DEFAULT 0,
                spoils INTEGER DEFAULT 0,
                hitouts INTEGER DEFAULT 0,
                rebound_50s INTEGER DEFAULT 0,
                intercept_marks INTEGER DEFAULT 0,
                clearances INTEGER DEFAULT 0,
                score_involvements INTEGER DEFAULT 0,
                position_name TEXT,
                brownlow_votes INTEGER DEFAULT 0,
                best_fairest_votes INTEGER DEFAULT 0,
                FOREIGN KEY (match_id) REFERENCES matches(match_id),
                FOREIGN KEY (player_id) REFERENCES players(player_id),
                FOREIGN KEY (team_id) REFERENCES teams(team_id),
                UNIQUE(match_id, player_id)
            )
        ''')

        # Create Contract Config table (age-based contract lengths for free agents)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS contract_config (
                config_id INTEGER PRIMARY KEY AUTOINCREMENT,
                min_age INTEGER NOT NULL,
                max_age INTEGER,
                contract_years INTEGER NOT NULL,
                UNIQUE(min_age, max_age)
            )
        ''')

        # Insert default contract config
        await db.execute('''
            INSERT OR IGNORE INTO contract_config (min_age, max_age, contract_years) VALUES
            (0, 20, 3),
            (21, 23, 5),
            (24, 26, 4),
            (27, 30, 3),
            (31, 99, 2)
        ''')

        # Insert default draft value index (AFL-style points system)
        # First round picks have highest value, diminishing returns after that
        await db.execute('''
            INSERT OR IGNORE INTO draft_value_index (pick_number, points_value) VALUES
            (1, 3000), (2, 2517), (3, 2234), (4, 2034), (5, 1878),
            (6, 1751), (7, 1644), (8, 1551), (9, 1469), (10, 1395),
            (11, 1329), (12, 1268), (13, 1212), (14, 1161), (15, 1112),
            (16, 1067), (17, 1025), (18, 985), (19, 948), (20, 912),
            (21, 878), (22, 845), (23, 815), (24, 785), (25, 756),
            (26, 729), (27, 703), (28, 677), (29, 653), (30, 629),
            (31, 606), (32, 584), (33, 563), (34, 542), (35, 522),
            (36, 502), (37, 483), (38, 465), (39, 446), (40, 429),
            (41, 412), (42, 395), (43, 378), (44, 362), (45, 347),
            (46, 331), (47, 316), (48, 302), (49, 287), (50, 273),
            (51, 259), (52, 246), (53, 233), (54, 220), (55, 207),
            (56, 194), (57, 182), (58, 170), (59, 158), (60, 146),
            (61, 135), (62, 123), (63, 112), (64, 101), (65, 90),
            (66, 80), (67, 69), (68, 59), (69, 49), (70, 39),
            (71, 29), (72, 19), (73, 9), (74, 9), (75, 9),
            (76, 9), (77, 9), (78, 9), (79, 9), (80, 9),
            (81, 9), (82, 9), (83, 9), (84, 9), (85, 9),
            (86, 9), (87, 9), (88, 9), (89, 9), (90, 9)
        ''')

        # Create Compensation Chart table (free agency compensation bands)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS compensation_chart (
                chart_id INTEGER PRIMARY KEY AUTOINCREMENT,
                min_age INTEGER NOT NULL,
                max_age INTEGER,
                min_ovr INTEGER NOT NULL,
                max_ovr INTEGER,
                compensation_band INTEGER NOT NULL,
                UNIQUE(min_age, max_age, min_ovr, max_ovr)
            )
        ''')

        # Create Free Agency Bids table
        # (The free agency period itself lives in the settings table:
        #  fa_period_status / fa_period_season / fa_period_auction_points)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS free_agency_bids (
                bid_id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_number INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                bid_amount INTEGER NOT NULL,
                status TEXT DEFAULT 'active',
                placed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (season_number) REFERENCES seasons(season_number),
                FOREIGN KEY (team_id) REFERENCES teams(team_id),
                FOREIGN KEY (player_id) REFERENCES players(player_id),
                UNIQUE(season_number, team_id, player_id)
            )
        ''')

        # Teams that have confirmed (locked in) their bids this bidding
        # period - see free_agency_commands.AuctionsMenuView.
        await db.execute(BID_CONFIRMATIONS_TABLE_SQL)

        # Create Free Agency Results table (for tracking winning bids and matches)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS free_agency_results (
                result_id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_number INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                original_team_id INTEGER NOT NULL,
                winning_team_id INTEGER,
                winning_bid INTEGER,
                matched BOOLEAN DEFAULT 0,
                confirmed_at TIMESTAMP,
                compensation_band INTEGER,
                compensation_pick_id INTEGER,
                FOREIGN KEY (season_number) REFERENCES seasons(season_number),
                FOREIGN KEY (player_id) REFERENCES players(player_id),
                FOREIGN KEY (original_team_id) REFERENCES teams(team_id),
                FOREIGN KEY (winning_team_id) REFERENCES teams(team_id),
                FOREIGN KEY (compensation_pick_id) REFERENCES draft_picks(pick_id),
                UNIQUE(season_number, player_id)
            )
        ''')
        cursor = await db.execute("PRAGMA table_info(free_agency_results)")
        if 'confirmed_at' not in [column[1] for column in await cursor.fetchall()]:
            await db.execute("ALTER TABLE free_agency_results ADD COLUMN confirmed_at TIMESTAMP")
            print("Added 'confirmed_at' column to free_agency_results table")

        # Free re-sign selections (one row per player a team picks to
        # re-sign for free; confirmed once the team locks them in)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS free_agency_resigns (
                resign_id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_number INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                confirmed BOOLEAN DEFAULT 0,
                confirmed_at TIMESTAMP,
                FOREIGN KEY (season_number) REFERENCES seasons(season_number),
                FOREIGN KEY (team_id) REFERENCES teams(team_id),
                FOREIGN KEY (player_id) REFERENCES players(player_id),
                UNIQUE(season_number, team_id, player_id)
            )
        ''')

        # Create Draft Pool team if it doesn't exist
        cursor = await db.execute("SELECT team_id FROM teams WHERE team_name = 'Draft Pool'")
        if not await cursor.fetchone():
            await db.execute(
                """INSERT INTO teams (team_name, role_id, channel_id, emoji_id)
                   VALUES ('Draft Pool', NULL, NULL, NULL)"""
            )
            print("Created 'Draft Pool' team")

        # Upcoming drafts' picks used to be made for every teams row, the
        # Draft Pool included - remove those unused picks (renumbering any
        # draft where one had already been given a place in the order).
        cursor = await db.execute(
            """SELECT dp.pick_id, dp.draft_id, dp.pick_number FROM draft_picks dp
               JOIN teams t ON t.team_id = dp.current_team_id
               WHERE t.team_name = 'Draft Pool' AND dp.player_selected_id IS NULL""")
        pool_picks = await cursor.fetchall()
        if pool_picks:
            await db.executemany("DELETE FROM draft_picks WHERE pick_id = ?", [(row[0],) for row in pool_picks])
            for draft_id in {row[1] for row in pool_picks if row[2] is not None}:
                cursor = await db.execute(
                    "SELECT pick_id FROM draft_picks WHERE draft_id = ? AND pick_number IS NOT NULL ORDER BY pick_number",
                    (draft_id,))
                for number, (pick_id,) in enumerate(await cursor.fetchall(), start=1):
                    await db.execute("UPDATE draft_picks SET pick_number = ? WHERE pick_id = ?", (number, pick_id))
            print(f"Removed {len(pool_picks)} draft pick(s) given to the Draft Pool")

        # Add plays_like column to players table if it doesn't exist
        cursor = await db.execute("PRAGMA table_info(players)")
        columns = await cursor.fetchall()
        column_names = [column[1] for column in columns]

        if 'plays_like' not in column_names:
            await db.execute("ALTER TABLE players ADD COLUMN plays_like TEXT")
            print("Added 'plays_like' column to players table")
        # son_of: whose son a player is ("Gary Ablett"), shown with their
        # draft pick. Replaced plays_like, which nothing reads any more (its
        # old values are left in place).
        if 'son_of' not in column_names:
            await db.execute("ALTER TABLE players ADD COLUMN son_of TEXT")
            print("Added 'son_of' column to players table")

        # established_cap: the most a player who was already in the league
        # when player development began can grow to - set by the first
        # preseason, NULL for everyone else (see player_development.py).
        if 'established_cap' not in column_names:
            await db.execute("ALTER TABLE players ADD COLUMN established_cap INTEGER")
            print("Added 'established_cap' column to players table")
        # Trial versions of player development (never used in a real
        # league) left a 'potential', 'grade' or 'ceiling' column, and a
        # preseason_changes table without 'old_cap'.
        for old_column in ('potential', 'grade', 'ceiling'):
            if old_column in column_names:
                await db.execute(f"ALTER TABLE players DROP COLUMN {old_column}")
                print(f"Removed '{old_column}' column from players table")
        cursor = await db.execute("PRAGMA table_info(preseason_changes)")
        preseason_columns = [c[1] for c in await cursor.fetchall()]
        if preseason_columns and 'old_cap' not in preseason_columns:
            await db.execute("DROP TABLE preseason_changes")

        # Each preseason's changes, one row per player - what the preseason
        # undo restores, and a record of every player's development.
        await db.execute('''
            CREATE TABLE IF NOT EXISTS preseason_changes (
                change_id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_number INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                team_id INTEGER,
                old_ovr INTEGER,
                new_ovr INTEGER,
                old_cap INTEGER,
                new_cap INTEGER,
                games INTEGER,
                luck REAL,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (player_id) REFERENCES players(player_id)
            )
        ''')

        # father_son_club_id: the club a father-son prospect is tied to
        if 'father_son_club_id' not in column_names:
            await db.execute("ALTER TABLE players ADD COLUMN father_son_club_id INTEGER REFERENCES teams(team_id)")
            print("Added 'father_son_club_id' column to players table")

        # birth_year: what player ages are worked out from each season.
        # Players already in the database get one from their current age
        # (Season 1's year comes from /config's season_1_year, 2016 if unset).
        if 'birth_year' not in column_names:
            await db.execute("ALTER TABLE players ADD COLUMN birth_year INTEGER")
            cursor = await db.execute("SELECT MAX(season_number) FROM seasons")
            current_season = (await cursor.fetchone())[0]
            if current_season:
                cursor = await db.execute("SELECT setting_value FROM settings WHERE setting_key = 'season_1_year'")
                row = await cursor.fetchone()
                season_1_year = int(row[0]) if row and row[0] else 2016
                await db.execute("UPDATE players SET birth_year = ? - age WHERE age IS NOT NULL",
                                 (season_1_year + current_season - 1,))
            print("Added 'birth_year' column to players table")

        # Add lineups_locked column to seasons table if it doesn't exist -
        # single league-wide flag (not per-team) since /matchsimulation's
        # Announce Lineups button locks every team at once and its Advance
        # to Next Round button unlocks them all together.
        cursor = await db.execute("PRAGMA table_info(seasons)")
        columns = await cursor.fetchall()
        column_names = [column[1] for column in columns]

        if 'lineups_locked' not in column_names:
            await db.execute("ALTER TABLE seasons ADD COLUMN lineups_locked INTEGER DEFAULT 0")
            print("Added 'lineups_locked' column to seasons table")

        # seasons.round_name was a stored copy of get_round_name(current_round,
        # regular_rounds) - the label is now worked out live wherever it's shown, so
        # drop the column from older databases.
        if 'round_name' in column_names:
            await db.execute("ALTER TABLE seasons DROP COLUMN round_name")
            print("Dropped 'round_name' column from seasons table")

        # Add lineup_confirmed column to teams table if it doesn't exist -
        # set by the Submit Lineup button in /teamlineup, cleared each round
        # when lineups_locked resets, checked by /matchsimulation's Announce
        # Lineups button before locking the round in.
        cursor = await db.execute("PRAGMA table_info(teams)")
        columns = await cursor.fetchall()
        column_names = [column[1] for column in columns]

        if 'lineup_confirmed' not in column_names:
            await db.execute("ALTER TABLE teams ADD COLUMN lineup_confirmed INTEGER DEFAULT 0")
            print("Added 'lineup_confirmed' column to teams table")

        # Add color/color_secondary columns to teams table if they don't
        # exist - 6-digit hex strings (no leading '#', e.g. "1E5C3A"), set
        # via /updateteam's primary_color/secondary_color params. Used in
        # the auto-posted ladder image (post_ladder): color fills the
        # team's cell background, color_secondary is the team name text
        # color drawn on top of it.
        if 'color' not in column_names:
            await db.execute("ALTER TABLE teams ADD COLUMN color TEXT")
            print("Added 'color' column to teams table")

        if 'color_secondary' not in column_names:
            await db.execute("ALTER TABLE teams ADD COLUMN color_secondary TEXT")
            print("Added 'color_secondary' column to teams table")

        # Add emoji_id column to scratch_teams table if it doesn't exist -
        # same stored shape as teams.emoji_id (a custom emoji's numeric ID
        # as TEXT, resolved via get_team_emoji_str), set via Manage Scratch
        # Teams' "Set Emoji" button. Needed so a scratch team's live-feed
        # events can be identified by emoji like a real team's, instead of
        # falling back to a bracketed name tag.
        cursor = await db.execute("PRAGMA table_info(scratch_teams)")
        columns = await cursor.fetchall()
        column_names = [column[1] for column in columns]

        if 'emoji_id' not in column_names:
            await db.execute("ALTER TABLE scratch_teams ADD COLUMN emoji_id TEXT")
            print("Added 'emoji_id' column to scratch_teams table")

        # Rebound 50s, intercept marks, clearances and score involvements
        # (match_sim.ROLE_STATS) - matches played before they existed keep 0.
        cursor = await db.execute("PRAGMA table_info(player_match_stats)")
        pms_columns = [column[1] for column in await cursor.fetchall()]
        for column in ("rebound_50s", "intercept_marks", "clearances", "score_involvements"):
            if column not in pms_columns:
                await db.execute(f"ALTER TABLE player_match_stats ADD COLUMN {column} INTEGER DEFAULT 0")
                print(f"Added '{column}' column to player_match_stats table")
        # The slot each player started the match in (LBP, C, INT3...) - for
        # the Match Centre's lineups. Matches played before it existed keep NULL.
        if 'position_name' not in pms_columns:
            await db.execute("ALTER TABLE player_match_stats ADD COLUMN position_name TEXT")
            print("Added 'position_name' column to player_match_stats table")

        # Fixture tables/columns for /generatefixture - see utils.ensure_fixture_schema.
        await ensure_fixture_schema(db)
        # draft_picks.pick_type - see utils.ensure_draft_pick_schema.
        await ensure_draft_pick_schema(db)
        # seasons.offseason_weeks - see utils.ensure_season_schema.
        await ensure_season_schema(db)

        await db.commit()
        print("Database initialized successfully!")

@bot.event
async def on_ready():
    print(f'{bot.user} has connected to Discord!')
    await init_db()
    
    # Load command modules
    await bot.load_extension('commands.player_commands')
    await bot.load_extension('commands.admin_commands')
    await bot.load_extension('commands.lineup_commands')
    await bot.load_extension('commands.season_commands')
    await bot.load_extension('commands.injury_commands')
    await bot.load_extension('commands.suspension_commands')
    await bot.load_extension('commands.trade_commands')
    await bot.load_extension('commands.draft_commands')
    await bot.load_extension('commands.free_agency_commands')
    await bot.load_extension('commands.match_commands')
    await bot.load_extension('commands.stats_commands')
    await bot.load_extension('commands.awards_commands')
    await bot.load_extension('commands.fixture_commands')
    await bot.load_extension('commands.admin_menu_commands')

    # The commands /adminmenu replaced stay in their cogs (the menu runs
    # their code) but are taken off Discord's command list.
    from commands.admin_menu_commands import MENU_ONLY_COMMANDS
    for name in MENU_ONLY_COMMANDS:
        bot.tree.remove_command(name)

    try:
        if GUILD_ID:
            # Sync to specific guild (faster for development)
            guild = discord.Object(id=GUILD_ID)
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            print(f"Synced {len(synced)} command(s) to guild {GUILD_ID}")
        else:
            # Sync globally (slower, can take up to 1 hour)
            synced = await bot.tree.sync()
            print(f"Synced {len(synced)} command(s) globally")
    except Exception as e:
        print(f"Error syncing commands: {e}")

# Run the bot
if __name__ == "__main__":
    bot.run(DISCORD_BOT_TOKEN)