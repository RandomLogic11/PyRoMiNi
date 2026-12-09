"""Guild Management System (Ishmael) - Entry point.

Initializes application configuration, diagnostic logging, HTTP transport,
pure HTML parsing pipeline (Phase 3), SQLite persistence layer (Phase 4),
Discord Bot Interface (Phase 5), Live Session Crawler (Phase 6), and Strike System (Phase 7).
"""

import os
from pathlib import Path
import ssl
import sys

try:
    import certifi
    ca_file = certifi.where()
    os.environ["SSL_CERT_FILE"] = ca_file
    os.environ["REQUESTS_CA_BUNDLE"] = ca_file
    ssl._create_default_https_context = lambda: ssl.create_default_context(cafile=ca_file)
except Exception:
    pass



from auth import AuthError, GuildSession
from core import ConfigError, load_config, setup_logging
from crawler import crawl_dungeon_instance, crawl_guild_roster
from database import (
    clear_daily_dungeon_data,
    get_db_connection,
    get_player_by_discord_id,
    get_top_players_by_total_damage,
    init_db,
    link_discord_id,
)
from discord_bot import create_bot, run_bot
from strike import issue_member_strike, list_member_strikes, revoke_member_strike


def acquire_instance_lock():
    """Ensures only a single instance of PyRo runs simultaneously on the host."""
    lock_file = Path("data/pyro.lock")
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_file, "a+")
    try:
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except (OSError, IOError):
        print("\n❌ Startup Aborted: Another instance of PyRo is already running on this machine!\n", file=sys.stderr)
        sys.exit(0)


def main() -> None:
    """Main application execution flow."""
    _instance_lock = acquire_instance_lock()
    # 1. Load and validate configuration (fail-fast)
    try:
        config = load_config(config_path="config.yaml", env_path=".env")
    except ConfigError as err:
        print(f"\n❌ Startup Failed: {err}\n", file=sys.stderr)
        sys.exit(1)

    # 2. Initialize dual logging (console + rotating file)
    logger = setup_logging(log_config=config.logging, app_name=config.app.name)

    logger.info(
        "=== Starting %s v%s [Environment: %s] ===",
        config.app.name,
        config.app.version,
        config.app.env,
    )
    logger.info("Core module initialized successfully. Logging to '%s'.", config.logging.log_file_path)

    # 3. Initialize HTTP Session (Phase 2 Auth Module)
    try:
        with GuildSession(config=config, logger=logger) as session:
            logger.info(
                "HTTP Transport initialized (Base URL: '%s', Timeout: %ds, User-Agent: '%s').",
                session.base_url,
                config.http.timeout_seconds,
                config.http.user_agent,
            )
    except AuthError as err:
        logger.error("HTTP Session Error: %s", err)

    # 4. Initialize Database Schema & Start 12:00 AM IST Scheduler
    logger.info("--- Initializing Database Schema (%s) ---", config.database.db_path)
    init_db(config.database.db_path)
    logger.info("Database schema initialized successfully.")

    with get_db_connection(config.database.db_path) as conn:
        from database import check_and_run_startup_catchup_reset, purge_all_strikes_and_fines
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM system_metadata WHERE key = 'revival_clean_slate_20261018';")
        row = cursor.fetchone()
        if not row:
            purged = purge_all_strikes_and_fines(conn)
            cursor.execute("INSERT OR REPLACE INTO system_metadata (key, value) VALUES ('revival_clean_slate_20261018', 'done');")
            conn.commit()
            logger.info("🧹 [Clean Slate] Waived & purged all historical strikes and fines on startup: %s", purged)

        check_and_run_startup_catchup_reset(conn, logger=logger)

    from scheduler import start_daily_scheduler
    start_daily_scheduler(config.database.db_path, logger)



    # 5. Run Initial Crawler Sync ONLY if database is empty (Fresh Setup)
    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) as cnt FROM players;")
        player_count = cursor.fetchone()["cnt"]

    # 6. Startup Guild Roster Crawl: Sync members, levels, and classes
    logger.info("--- Startup Guild Roster Crawl: Refreshing member levels & classes ---")
    import threading

    def bg_startup_roster_sync() -> None:
        try:
            with GuildSession(config=config, logger=logger) as session:
                roster_members = crawl_guild_roster(session, config.database.db_path, logger)
                logger.info("✅ Startup roster sync complete: %d members updated in SQLite.", len(roster_members))
        except Exception as err:
            logger.warning("Startup roster sync note: %s", err)

    threading.Thread(target=bg_startup_roster_sync, daemon=True).start()


    # 7. Initialize & Run Discord Bot Immediately (Phase 5 Discord Bot Module)
    logger.info("--- Phase 5: Initializing Discord Bot Module ---")
    bot = create_bot(config, logger)
    from scheduler import set_bot_reference
    set_bot_reference(bot)


    if config.discord.token and config.discord.token != "your_discord_bot_token_here":
        logger.info("Connecting live Discord bot to Gateway using DISCORD_BOT_TOKEN...")
        run_bot(config, logger)

    else:
        logger.info(
            "ℹ️ DISCORD_BOT_TOKEN is not set in .env. "
            "To connect live bot, edit '.env' and set your token: DISCORD_BOT_TOKEN=your_token"
        )



if __name__ == "__main__":
    main()
