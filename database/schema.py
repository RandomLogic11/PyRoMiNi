"""Database schema definition and initialization for Ishmael.

Defines DDL statements for players, mobs, damage_records, and strikes tables.
"""

from database.connection import get_db_connection

CREATE_PLAYERS_TABLE = """
CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pid TEXT,
    player_name TEXT NOT NULL UNIQUE,
    role TEXT DEFAULT 'Member',
    level INTEGER DEFAULT 0,
    player_class TEXT DEFAULT 'Unknown',
    last_login TEXT DEFAULT '',
    avatar_url TEXT DEFAULT '',
    discord_id TEXT,
    is_alt INTEGER DEFAULT 0,
    in_guild INTEGER DEFAULT 1,
    departed_at TIMESTAMP,
    attack INTEGER DEFAULT 0,
    defense INTEGER DEFAULT 0,
    stamina INTEGER DEFAULT 0,
    stats_updated_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

CREATE_MOBS_TABLE = """
CREATE TABLE IF NOT EXISTS mobs (
    mob_id TEXT PRIMARY KEY,
    mob_name TEXT NOT NULL,
    battle_url TEXT NOT NULL,
    dungeon_type TEXT DEFAULT 'ND',
    max_hp INTEGER DEFAULT 0,
    is_dead INTEGER DEFAULT 0,
    killer_name TEXT DEFAULT '',
    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

CREATE_DAMAGE_RECORDS_TABLE = """
CREATE TABLE IF NOT EXISTS damage_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mob_id TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    damage INTEGER NOT NULL,
    recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (mob_id) REFERENCES mobs (mob_id) ON DELETE CASCADE,
    FOREIGN KEY (player_id) REFERENCES players (id) ON DELETE CASCADE,
    UNIQUE(mob_id, player_id) ON CONFLICT REPLACE
);
"""

CREATE_STRIKES_TABLE = """
CREATE TABLE IF NOT EXISTS strikes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    issued_by TEXT DEFAULT 'Admin',
    issued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    strike_type TEXT DEFAULT 'minor',
    multiplier INTEGER DEFAULT 1,
    FOREIGN KEY (player_id) REFERENCES players (id) ON DELETE CASCADE
);
"""


CREATE_GUILD_APPLICATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS guild_applications (
    app_id TEXT PRIMARY KEY,
    pid TEXT NOT NULL,
    player_name TEXT NOT NULL,
    message TEXT DEFAULT '',
    avatar_url TEXT DEFAULT '',
    applied_at TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    announced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

CREATE_SYSTEM_METADATA_TABLE = """
CREATE TABLE IF NOT EXISTS system_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


CREATE_ND_STRIKES_TABLE = """
CREATE TABLE IF NOT EXISTS nd_strikes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    player_name TEXT NOT NULL,
    pid TEXT,
    discord_id TEXT,
    strike_type TEXT DEFAULT 'minor',
    multiplier INTEGER DEFAULT 1,
    fine_amount_m REAL DEFAULT 0,
    fine_amount_gold INTEGER DEFAULT 0,
    is_paid INTEGER DEFAULT 0,
    paid_at TIMESTAMP,
    paid_amount INTEGER DEFAULT 0,
    reason TEXT NOT NULL,
    issued_by TEXT DEFAULT 'System',
    announcement_msg_id TEXT,
    announced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (player_id) REFERENCES players (id) ON DELETE CASCADE
);
"""

CREATE_HD_STRIKES_TABLE = """
CREATE TABLE IF NOT EXISTS hd_strikes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    player_name TEXT NOT NULL,
    pid TEXT,
    discord_id TEXT,
    strike_type TEXT DEFAULT 'minor',
    multiplier INTEGER DEFAULT 1,
    fine_amount_m REAL DEFAULT 0,
    fine_amount_gold INTEGER DEFAULT 0,
    is_paid INTEGER DEFAULT 0,
    paid_at TIMESTAMP,
    paid_amount INTEGER DEFAULT 0,
    reason TEXT NOT NULL,
    issued_by TEXT DEFAULT 'System',
    announcement_msg_id TEXT,
    announced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (player_id) REFERENCES players (id) ON DELETE CASCADE
);
"""

CREATE_CD_STRIKES_TABLE = """
CREATE TABLE IF NOT EXISTS cd_strikes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    player_name TEXT NOT NULL,
    pid TEXT,
    discord_id TEXT,
    strike_type TEXT DEFAULT 'minor',
    multiplier INTEGER DEFAULT 1,
    fine_amount_m REAL DEFAULT 0,
    fine_amount_gold INTEGER DEFAULT 0,
    is_paid INTEGER DEFAULT 0,
    paid_at TIMESTAMP,
    paid_amount INTEGER DEFAULT 0,
    reason TEXT NOT NULL,
    issued_by TEXT DEFAULT 'System',
    announcement_msg_id TEXT,
    announced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (player_id) REFERENCES players (id) ON DELETE CASCADE
);
"""

CREATE_DAILY_FINE_SUMMARIES_TABLE = """
CREATE TABLE IF NOT EXISTS daily_fine_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    discord_id TEXT NOT NULL,
    summary_date TEXT NOT NULL,
    total_base_fine_m REAL NOT NULL,
    total_base_fine_gold INTEGER DEFAULT 0,
    current_multiplier INTEGER DEFAULT 1,
    current_fine_m REAL NOT NULL,
    current_fine_gold INTEGER DEFAULT 0,
    due_at TIMESTAMP NOT NULL,
    is_paid INTEGER DEFAULT 0,
    paid_at TIMESTAMP,
    fines_msg_id TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(discord_id, summary_date)
);
"""

CREATE_TREASURY_DONATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS treasury_donations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_timestamp TEXT NOT NULL,
    pid TEXT NOT NULL,
    player_name TEXT NOT NULL,
    amount INTEGER NOT NULL,
    used_amount INTEGER NOT NULL DEFAULT 0,
    remaining_amount INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(pid, tx_timestamp, amount)
);
"""

CREATE_COLOSSEUM_LFG_TABLE = """
CREATE TABLE IF NOT EXISTS colosseum_lfg (
    discord_id TEXT PRIMARY KEY,
    player_name TEXT NOT NULL,
    level INTEGER DEFAULT 0,
    base_class TEXT DEFAULT 'Unknown',
    adv_class TEXT NOT NULL,
    joined_at INTEGER NOT NULL
);
"""

CREATE_COLOSSEUM_TEAMS_TABLE = """
CREATE TABLE IF NOT EXISTS colosseum_teams (
    team_id TEXT PRIMARY KEY,
    team_name TEXT NOT NULL,
    leader_discord_id TEXT NOT NULL,
    leader_name TEXT NOT NULL,
    leader_level INTEGER DEFAULT 0,
    leader_adv_class TEXT NOT NULL,
    thread_id TEXT,
    message_id TEXT,
    channel_id TEXT NOT NULL,
    max_members INTEGER DEFAULT 5,
    created_at INTEGER NOT NULL
);
"""

CREATE_COLOSSEUM_TEAM_MEMBERS_TABLE = """
CREATE TABLE IF NOT EXISTS colosseum_team_members (
    team_id TEXT NOT NULL,
    discord_id TEXT NOT NULL,
    player_name TEXT NOT NULL,
    level INTEGER DEFAULT 0,
    adv_class TEXT NOT NULL,
    is_leader INTEGER DEFAULT 0,
    joined_at INTEGER NOT NULL,
    PRIMARY KEY (team_id, discord_id),
    FOREIGN KEY (team_id) REFERENCES colosseum_teams (team_id) ON DELETE CASCADE
);
"""

CREATE_COLOSSEUM_CONFIG_TABLE = """
CREATE TABLE IF NOT EXISTS colosseum_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def init_db(db_path: str) -> None:
    """Initialize database tables if they do not already exist.

    Args:
        db_path: Path to SQLite database file.
    """
    with get_db_connection(db_path) as conn:
        conn.execute(CREATE_PLAYERS_TABLE)
        conn.execute(CREATE_MOBS_TABLE)
        conn.execute(CREATE_DAMAGE_RECORDS_TABLE)
        conn.execute(CREATE_STRIKES_TABLE)
        conn.execute(CREATE_ND_STRIKES_TABLE)
        conn.execute(CREATE_HD_STRIKES_TABLE)
        conn.execute(CREATE_CD_STRIKES_TABLE)
        conn.execute(CREATE_DAILY_FINE_SUMMARIES_TABLE)
        conn.execute(CREATE_TREASURY_DONATIONS_TABLE)
        conn.execute(CREATE_GUILD_APPLICATIONS_TABLE)
        conn.execute(CREATE_SYSTEM_METADATA_TABLE)
        conn.execute(CREATE_COLOSSEUM_LFG_TABLE)
        conn.execute(CREATE_COLOSSEUM_TEAMS_TABLE)
        conn.execute(CREATE_COLOSSEUM_TEAM_MEMBERS_TABLE)
        conn.execute(CREATE_COLOSSEUM_CONFIG_TABLE)

        # Ensure colosseum teams default capacity is 5
        try:
            conn.execute("UPDATE colosseum_teams SET max_members = 5 WHERE max_members = 3;")
        except Exception:
            pass

        # Migration helper for existing databases missing new columns
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(players);")
        existing_player_cols = {row["name"] for row in cursor.fetchall()}

        new_player_columns = [
            ("pid", "TEXT"),
            ("role", "TEXT DEFAULT 'Member'"),
            ("level", "INTEGER DEFAULT 0"),
            ("player_class", "TEXT DEFAULT 'Unknown'"),
            ("last_login", "TEXT DEFAULT ''"),
            ("is_alt", "INTEGER DEFAULT 0"),
            ("avatar_url", "TEXT DEFAULT ''"),
            ("in_guild", "INTEGER DEFAULT 1"),
            ("departed_at", "TIMESTAMP"),
            ("attack", "INTEGER DEFAULT 0"),
            ("defense", "INTEGER DEFAULT 0"),
            ("stamina", "INTEGER DEFAULT 0"),
            ("stats_updated_at", "TIMESTAMP"),
        ]

        for col_name, col_def in new_player_columns:
            if col_name not in existing_player_cols:
                cursor.execute(f"ALTER TABLE players ADD COLUMN {col_name} {col_def};")

        conn.execute("""
        CREATE TABLE IF NOT EXISTS roster_departures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pid TEXT,
            player_name TEXT NOT NULL,
            discord_id TEXT,
            level INTEGER DEFAULT 0,
            player_class TEXT DEFAULT 'Unknown',
            role TEXT DEFAULT 'Member',
            departure_type TEXT DEFAULT 'INGAME',
            announced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(player_name, departure_type)
        );
        """)

        cursor.execute("PRAGMA table_info(mobs);")
        existing_mob_cols = {row["name"] for row in cursor.fetchall()}
        if "dungeon_type" not in existing_mob_cols:
            cursor.execute("ALTER TABLE mobs ADD COLUMN dungeon_type TEXT DEFAULT 'ND';")
        if "max_hp" not in existing_mob_cols:
            cursor.execute("ALTER TABLE mobs ADD COLUMN max_hp INTEGER DEFAULT 0;")
        if "is_dead" not in existing_mob_cols:
            cursor.execute("ALTER TABLE mobs ADD COLUMN is_dead INTEGER DEFAULT 0;")
        if "killer_name" not in existing_mob_cols:
            cursor.execute("ALTER TABLE mobs ADD COLUMN killer_name TEXT DEFAULT '';")

        cursor.execute("PRAGMA table_info(strikes);")
        existing_strike_cols = {row["name"] for row in cursor.fetchall()}
        if "strike_type" not in existing_strike_cols:
            cursor.execute("ALTER TABLE strikes ADD COLUMN strike_type TEXT DEFAULT 'minor';")
        if "multiplier" not in existing_strike_cols:
            cursor.execute("ALTER TABLE strikes ADD COLUMN multiplier INTEGER DEFAULT 1;")

        # Migrations for fine_amount_gold across dungeon strike tables
        for tbl in ("nd_strikes", "hd_strikes", "cd_strikes"):
            cursor.execute(f"PRAGMA table_info({tbl});")
            cols = {row["name"] for row in cursor.fetchall()}
            if "fine_amount_gold" not in cols:
                cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN fine_amount_gold INTEGER DEFAULT 0;")

        cursor.execute("PRAGMA table_info(daily_fine_summaries);")
        summary_cols = {row["name"] for row in cursor.fetchall()}
        if "total_base_fine_gold" not in summary_cols:
            cursor.execute("ALTER TABLE daily_fine_summaries ADD COLUMN total_base_fine_gold INTEGER DEFAULT 0;")
        if "current_fine_gold" not in summary_cols:
            cursor.execute("ALTER TABLE daily_fine_summaries ADD COLUMN current_fine_gold INTEGER DEFAULT 0;")
