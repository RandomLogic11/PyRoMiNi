"""Automated Scheduler for Ishmael Guild Management System.

Schedules:
- 11:45 AM IST: Automated HD MINIs Scan & Discord Strike Announcement with Member Pings.
- 9:45 PM IST: Automated HD Final Boss Scan & Discord Strike Announcement with Member Pings.
- 12:00 AM IST: Automated Daily Dungeon Reset.
"""

import logging
from typing import Any, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from database import (
    FEATURE_APPLICATIONS_SCAN,
    FEATURE_STRIKE_SYSTEM,
    clear_daily_dungeon_data,
    get_db_connection,
    is_system_feature_enabled,
)

_scheduler: Optional[BackgroundScheduler] = None
_bot_ref: Any = None


def set_bot_reference(bot: Any) -> None:
    """Stores reference to active Discord Bot instance for scheduled announcements."""
    global _bot_ref
    _bot_ref = bot


def ensure_daily_reset_catchup(db_path: str, logger: logging.Logger) -> None:
    """Pre-job safeguard: checks if 12:00 AM IST has passed without a reset and purges stale data immediately."""
    try:
        from database import check_and_run_startup_catchup_reset, get_db_connection
        with get_db_connection(db_path) as conn:
            check_and_run_startup_catchup_reset(conn, logger)
    except Exception as reset_chk_err:
        logger.warning("Daily catch-up reset check note: %s", reset_chk_err)


def run_daily_reset_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed at 12:00 AM IST to clear daily dungeon data and refresh guild roster levels."""
    logger.info("⏰ [12:00 AM IST Scheduler] Starting automated daily dungeon reset...")
    try:
        with get_db_connection(db_path) as conn:
            purged_count = clear_daily_dungeon_data(conn)
            cursor = conn.cursor()
            import zoneinfo
            from datetime import datetime
            today_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
            cursor.execute(
                """
                INSERT INTO system_metadata (key, value, updated_at)
                VALUES ('last_daily_reset_date', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP;
                """,
                (today_ist,),
            )
            conn.commit()
        logger.info(
            "✅ [12:00 AM IST Scheduler] Daily reset completed! Purged %d records.",
            purged_count,
        )

        # Refresh all 200 members' levels, classes, and roles
        try:
            from auth import GuildSession
            from core import load_config
            from crawler import crawl_guild_roster

            config = load_config()
            with GuildSession(config, logger) as session:
                crawl_guild_roster(session, db_path, logger)
            logger.info("✅ [12:00 AM IST Scheduler] Refreshed guild roster and player levels in SQLite.")
        except Exception as roster_err:
            logger.warning("⚠️ [12:00 AM IST Scheduler] Roster level sync note: %s", roster_err)

        # Reset daily FFA tracking states
        try:
            from crawler.ffa_monitor import reset_ffa_tracker_state
            reset_ffa_tracker_state(db_path)
            logger.info("✅ [12:00 AM IST Scheduler] Reset daily FFA tracker states.")
        except Exception as ffa_err:
            logger.warning("⚠️ [12:00 AM IST Scheduler] FFA tracker reset note: %s", ffa_err)

    except Exception as err:
        logger.error("❌ [12:00 AM IST Scheduler] Daily reset job failed: %s", err)



def _get_bot_loop() -> Optional[Any]:
    """Safely retrieves the running event loop from the bot reference."""
    if not _bot_ref:
        return None
    return getattr(_bot_ref, "loop", None) or getattr(_bot_ref, "event_loop", None)


def _skip_if_feature_disabled(
    db_path: str,
    feature_key: str,
    job_label: str,
    logger: logging.Logger,
) -> bool:
    """Returns True and logs when a toggleable system feature is turned off."""
    if is_system_feature_enabled(db_path, feature_key, default=True):
        return False
    logger.info("⏸️ [%s] Skipped because '%s' is toggled OFF.", job_label, feature_key)
    return True


def run_nd_gribbs_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed 10m before ND FFA: checks ND Gribbs (10M cap)."""
    if _skip_if_feature_disabled(db_path, FEATURE_STRIKE_SYSTEM, "ND Gribbs Strike Check", logger):
        return
    ensure_daily_reset_catchup(db_path, logger)
    logger.info("⏰ Triggering Automated ND Gribbs Strike Scan (10M Cap)...")
    try:
        from strike.nd_evaluator import run_nd_gribbs_evaluation

        count, embed, strike_ids = run_nd_gribbs_evaluation(session=None, db_path=db_path, logger=logger)
        if count == 0 and "Evaluation Skipped" in (embed.description or ""):
            return
        loop = _get_bot_loop()
        if _bot_ref and hasattr(_bot_ref, "dispatch_strike_announcement") and loop:
            import asyncio
            fut = asyncio.run_coroutine_threadsafe(
                _bot_ref.dispatch_strike_announcement(embed, "ND", strike_ids),
                loop,
            )
            fut.result(timeout=15)
    except Exception as err:
        logger.error("❌ ND Gribbs strike job failed: %s", err)


def run_hd_minis_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed 10m before HD MINIs FFA: checks HD MINIs (7B cap)."""
    if _skip_if_feature_disabled(db_path, FEATURE_STRIKE_SYSTEM, "HD MINIs Strike Check", logger):
        return
    ensure_daily_reset_catchup(db_path, logger)
    logger.info("⏰ Triggering Automated HD MINIs Strike Scan (7B Cap)...")
    try:
        from strike.hd_evaluator import run_hd_minis_evaluation

        count, embed, strike_ids = run_hd_minis_evaluation(session=None, db_path=db_path, logger=logger, force=True)
        if count == 0 and "Evaluation Skipped" in (embed.description or ""):
            return
        loop = _get_bot_loop()
        if _bot_ref and hasattr(_bot_ref, "dispatch_strike_announcement") and loop:
            import asyncio
            fut = asyncio.run_coroutine_threadsafe(
                _bot_ref.dispatch_strike_announcement(embed, "HD", strike_ids),
                loop,
            )
            fut.result(timeout=15)
    except Exception as err:
        logger.error("❌ HD MINIs strike job failed: %s", err)


def run_hd_boss_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed 10m before HDB FFA: checks HDB (7B cap)."""
    if _skip_if_feature_disabled(db_path, FEATURE_STRIKE_SYSTEM, "HDB Strike Check", logger):
        return
    ensure_daily_reset_catchup(db_path, logger)
    logger.info("⏰ Triggering Automated HDB Strike Scan (7B Cap)...")
    try:
        from strike.hd_evaluator import run_hd_boss_evaluation

        count, embed, strike_ids = run_hd_boss_evaluation(session=None, db_path=db_path, logger=logger, force=True)
        if count == 0 and "Evaluation Skipped" in (embed.description or ""):
            return
        loop = _get_bot_loop()
        if _bot_ref and hasattr(_bot_ref, "dispatch_strike_announcement") and loop:
            import asyncio
            fut = asyncio.run_coroutine_threadsafe(
                _bot_ref.dispatch_strike_announcement(embed, "HD", strike_ids),
                loop,
            )
            fut.result(timeout=15)
    except Exception as err:
        logger.error("❌ HDB strike job failed: %s", err)


def run_cd_boss_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed 10m before CDB FFA: checks CDB (1.5B cap)."""
    if _skip_if_feature_disabled(db_path, FEATURE_STRIKE_SYSTEM, "CDB Strike Check", logger):
        return
    ensure_daily_reset_catchup(db_path, logger)
    logger.info("⏰ Triggering Automated CDB Strike Scan (1.5B Cap)...")
    try:
        from strike.cd_evaluator import run_cd_boss_evaluation

        count, embed, strike_ids = run_cd_boss_evaluation(session=None, db_path=db_path, logger=logger)
        if count == 0 and "Evaluation Skipped" in (embed.description or ""):
            return
        loop = _get_bot_loop()
        if _bot_ref and hasattr(_bot_ref, "dispatch_strike_announcement") and loop:
            import asyncio
            fut = asyncio.run_coroutine_threadsafe(
                _bot_ref.dispatch_strike_announcement(embed, "CD", strike_ids),
                loop,
            )
            fut.result(timeout=15)
    except Exception as err:
        logger.error("❌ CDB strike job failed: %s", err)


def run_nd_pre6pm_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed at 5:55 PM IST for ND Pre-6:00 PM scan and auto-announcement."""
    if _skip_if_feature_disabled(db_path, FEATURE_STRIKE_SYSTEM, "5:55 PM IST ND Pre-6 PM", logger):
        return
    from datetime import datetime
    import zoneinfo

    now_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata"))
    if now_ist.hour >= 18:
        logger.warning(
            "⏰ [5:55 PM IST Scheduler] Aborting ND Pre-6 PM scan: Current time (%02d:%02d IST) is past 6:00 PM window cutoff.",
            now_ist.hour,
            now_ist.minute,
        )
        return

    ensure_daily_reset_catchup(db_path, logger)
    logger.info("⏰ [5:55 PM IST Scheduler] Triggering Automated ND Pre-6:00 PM Strike Scan...")
    try:
        from strike.nd_evaluator import run_nd_pre6pm_evaluation

        count, embed, strike_ids = run_nd_pre6pm_evaluation(session=None, db_path=db_path, logger=logger)
        if count == 0 and "Evaluation Skipped" in (embed.description or ""):
            logger.info("ℹ️ [5:55 PM IST Scheduler] ND Pre-6 PM evaluation skipped by guard.")
            return

        logger.info("✅ [5:55 PM IST Scheduler] ND Pre-6 PM scan complete! %d offender(s).", count)

        loop = _get_bot_loop()
        if _bot_ref and hasattr(_bot_ref, "dispatch_strike_announcement") and loop:
            import asyncio

            fut = asyncio.run_coroutine_threadsafe(
                _bot_ref.dispatch_strike_announcement(embed, "ND", strike_ids),
                loop,
            )
            fut.result(timeout=10)
            logger.info("✅ Successfully dispatched ND Pre-6 PM strike announcement embed to Discord channel!")
        else:
            logger.warning("⚠️ Could not dispatch ND Pre-6 PM strike embed: bot reference or event loop is missing.")
    except Exception as err:
        logger.error("❌ [5:55 PM IST Scheduler] ND Pre-6 PM auto-scan job failed: %s", err)


def run_nd_pre9pm_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed at 8:50 PM IST for ND Pre-9:00 PM (Pre-FFA) scan and auto-announcement."""
    if _skip_if_feature_disabled(db_path, FEATURE_STRIKE_SYSTEM, "8:50 PM IST ND Pre-9 PM", logger):
        return
    from datetime import datetime
    import zoneinfo

    now_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata"))
    if now_ist.hour >= 21:
        logger.warning(
            "⏰ [8:50 PM IST Scheduler] Aborting ND Pre-9 PM scan: Current time (%02d:%02d IST) is past 9:00 PM FFA threshold.",
            now_ist.hour,
            now_ist.minute,
        )
        return

    ensure_daily_reset_catchup(db_path, logger)
    logger.info("⏰ [8:50 PM IST Scheduler] Triggering Automated ND Pre-9:00 PM Strike Scan...")
    try:
        from strike.nd_evaluator import run_nd_pre9pm_evaluation

        count, embed, strike_ids = run_nd_pre9pm_evaluation(session=None, db_path=db_path, logger=logger)
        if count == 0 and "Evaluation Skipped" in (embed.description or ""):
            logger.info("ℹ️ [8:50 PM IST Scheduler] ND Pre-9 PM evaluation skipped by guard.")
            return

        logger.info("✅ [8:50 PM IST Scheduler] ND Pre-9 PM scan complete! %d offender(s).", count)

        loop = _get_bot_loop()
        if _bot_ref and hasattr(_bot_ref, "dispatch_strike_announcement") and loop:
            import asyncio

            fut = asyncio.run_coroutine_threadsafe(
                _bot_ref.dispatch_strike_announcement(embed, "ND", strike_ids),
                loop,
            )
            fut.result(timeout=10)
            logger.info("✅ Successfully dispatched ND Pre-9 PM strike announcement embed to Discord channel!")
        else:
            logger.warning("⚠️ Could not dispatch ND Pre-9 PM strike embed: bot reference or event loop is missing.")
    except Exception as err:
        logger.error("❌ [8:50 PM IST Scheduler] ND Pre-9 PM auto-scan job failed: %s", err)


def run_cd_pvp_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """CD PvP match limit strike evaluation is currently disabled per guild rules."""
    logger.info("⏰ [3:55 PM IST Scheduler] CD PvP match cap evaluation is currently disabled per guild leadership instructions.")
    return


def run_daily_fine_consolidation_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed at 11:30 PM IST to consolidate daily fines and post in #fines."""
    if _skip_if_feature_disabled(db_path, FEATURE_STRIKE_SYSTEM, "11:30 PM IST Fine Consolidation", logger):
        return
    logger.info("⏰ [11:30 PM IST Scheduler] Triggering Automated Daily Fine Consolidation...")
    try:
        from core import load_config
        from strike.fine_manager import run_daily_fine_consolidation

        loop = _get_bot_loop()
        if _bot_ref and loop:
            import asyncio
            config = load_config()
            fut = asyncio.run_coroutine_threadsafe(
                run_daily_fine_consolidation(_bot_ref, config, logger),
                loop,
            )
            res = fut.result(timeout=60)
            logger.info("✅ [11:30 PM IST Scheduler] Daily Fine Consolidation complete: %s", res)
        else:
            logger.warning("⚠️ Could not run fine consolidation: bot reference or event loop is missing.")
    except Exception as err:
        logger.error("❌ [11:30 PM IST Scheduler] Daily fine consolidation failed: %s", err)


def run_fine_escalation_monitor_job(db_path: str, logger: logging.Logger) -> None:
    """Hourly monitor task checking for overdue fines to apply escalation."""
    if _skip_if_feature_disabled(db_path, FEATURE_STRIKE_SYSTEM, "Fine Escalation Monitor", logger):
        return
    try:
        from core import load_config
        from strike.fine_manager import check_and_escalate_overdue_fines

        loop = _get_bot_loop()
        if _bot_ref and loop:
            import asyncio
            config = load_config()
            fut = asyncio.run_coroutine_threadsafe(
                check_and_escalate_overdue_fines(_bot_ref, config, logger),
                loop,
            )
            fut.result(timeout=60)
    except Exception as err:
        logger.error("❌ [Fine Escalation Monitor] Job failed: %s", err)




def run_applications_scan_job(db_path: str, logger: logging.Logger) -> None:
    """Scheduled task executed every 5 minutes to scan for new guild applications.
    If applicant has 'SPIRITZ' in message, auto-accepts them in-game and notifies officers.
    Otherwise dispatches manual interactive Accept/Reject card to #applications.
    """
    if _skip_if_feature_disabled(db_path, FEATURE_APPLICATIONS_SCAN, "Guild Applications Scanner", logger):
        return
    try:
        from auth import GuildSession
        from core import load_config
        from crawler.applications import crawl_guild_applications, submit_application_action
        from crawler import crawl_guild_roster
        from database import get_db_connection, save_guild_application, update_application_status

        config = load_config()
        with GuildSession(config, logger) as session:
            apps = crawl_guild_applications(session, logger)

        if not apps:
            return

        loop = _get_bot_loop()
        accepted_any = False

        with get_db_connection(db_path) as conn:
            for a in apps:
                msg_upper = (a.message or "").upper()
                if "SPIRITZ" in msg_upper:
                    logger.info("🔑 SPIRITZ detected in application #%s (%s)! Auto-accepting in-game...", a.app_id, a.player_name)
                    with GuildSession(config, logger) as session:
                        submit_application_action(session, a.app_id, "accept", logger)

                    is_new = save_guild_application(
                        conn,
                        app_id=a.app_id,
                        pid=a.pid,
                        player_name=a.player_name,
                        message=a.message,
                        avatar_url=a.avatar_url,
                        applied_at=a.applied_at,
                    )
                    update_application_status(conn, a.app_id, "accepted")
                    accepted_any = True

                    if _bot_ref and hasattr(_bot_ref, "dispatch_auto_accepted_application") and loop:
                        import asyncio
                        fut = asyncio.run_coroutine_threadsafe(
                            _bot_ref.dispatch_auto_accepted_application(a),
                            loop,
                        )
                        try:
                            fut.result(timeout=10)
                        except Exception as d_err:
                            logger.error("Failed to dispatch auto-accepted application embed: %s", d_err)
                else:
                    is_new = save_guild_application(
                        conn,
                        app_id=a.app_id,
                        pid=a.pid,
                        player_name=a.player_name,
                        message=a.message,
                        avatar_url=a.avatar_url,
                        applied_at=a.applied_at,
                    )
                    if is_new and _bot_ref and hasattr(_bot_ref, "dispatch_application_announcement") and loop:
                        import asyncio
                        fut = asyncio.run_coroutine_threadsafe(
                            _bot_ref.dispatch_application_announcement(a),
                            loop,
                        )
                        try:
                            fut.result(timeout=10)
                        except Exception as d_err:
                            logger.error("Failed to dispatch manual application card: %s", d_err)

        if accepted_any:
            logger.info("🔄 Running immediate roster sync following auto-accepted member...")
            try:
                with GuildSession(config, logger) as session:
                    crawl_guild_roster(session, db_path, logger)
            except Exception as sync_err:
                logger.warning("Roster sync note after auto-accept: %s", sync_err)

    except Exception as err:
        logger.error("❌ [Applications Scheduler] Auto-scan job failed: %s", err)




def run_nd_mobs_ffa_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """9:00 PM IST: ND Mobs FFA Announcement."""
    from crawler.ffa_monitor import run_nd_mobs_ffa_job
    run_nd_mobs_ffa_job(_bot_ref, db_path, logger)


def run_hd_minis_ffa_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """12:00 PM IST: HD MINIs FFA Announcement."""
    from crawler.ffa_monitor import run_hd_minis_ffa_job
    run_hd_minis_ffa_job(_bot_ref, db_path, logger)


def run_hd_boss_ffa_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """10:00 PM IST: HD Boss FFA Announcement."""
    from crawler.ffa_monitor import run_hd_boss_ffa_job
    run_hd_boss_ffa_job(_bot_ref, db_path, logger)


def run_cd_pve_ffa_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """4:00 PM IST: CD PvE Sections FFA Announcement."""
    from crawler.ffa_monitor import run_cd_pve_ffa_job
    run_cd_pve_ffa_job(_bot_ref, db_path, logger)


def run_cd_boss_ffa_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """11:00 PM IST: CD Boss FFA Announcement."""
    from crawler.ffa_monitor import run_cd_boss_ffa_job
    run_cd_boss_ffa_job(_bot_ref, db_path, logger)


def run_ffa_hourly_monitor_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """Hourly monitor checking uncleared mobs/nodes and sending re-pings or boss spawn alerts."""
    ensure_daily_reset_catchup(db_path, logger)
    from crawler.ffa_monitor import run_dungeon_ffa_hourly_monitor_job
    run_dungeon_ffa_hourly_monitor_job(_bot_ref, db_path, logger)


def run_cd_boss_30m_check_scheduled_job(db_path: str, logger: logging.Logger) -> None:
    """30-minute monitor checking if CD Node 14 (Boss) has unlocked after PvE cleared."""
    from crawler.ffa_monitor import run_cd_boss_spawn_30m_monitor_job
    run_cd_boss_spawn_30m_monitor_job(_bot_ref, db_path, logger)


WEEKLY_OPEN_SCHEDULE_IST = {
    0: (6, 0),    # Mon: 6:00 AM
    1: (10, 0),   # Tue: 10:00 AM
    2: (14, 0),   # Wed: 2:00 PM
    3: (18, 0),   # Thu: 6:00 PM
    4: (22, 0),   # Fri: 10:00 PM
    5: (20, 30),  # Sat: 8:30 PM
    6: (17, 30),  # Sun: 5:30 PM (Fast Run: ND Gribbs only, no CD/HD)
}
_APSCHEDULER_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _offset_day_time(weekday_idx: int, open_hour: int, open_min: int, delta_minutes: int) -> tuple[str, int, int]:
    """Computes (apscheduler_day_of_week, hour, minute) after adding delta_minutes in IST."""
    from datetime import datetime, timedelta
    base = datetime(2026, 12, 7 + weekday_idx, open_hour, open_min)  # 2026-12-07 is Monday
    target = base + timedelta(minutes=delta_minutes)
    return _APSCHEDULER_DAYS[target.weekday()], target.hour, target.minute


def schedule_exception_dungeon_jobs(
    dungeon_type: str,
    open_dt_ist: Any,
    db_path: str,
    logger: logging.Logger,
) -> None:
    """Schedules one-shot DateTrigger strike & FFA jobs when an officer runs `/dungeons open` manually."""
    if not _scheduler or not _scheduler.running:
        return
    from datetime import timedelta
    from apscheduler.triggers.date import DateTrigger

    dt = dungeon_type.upper()
    stamp = int(open_dt_ist.timestamp())
    if dt == "ND":
        _scheduler.add_job(run_nd_gribbs_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=5, minutes=50)), args=[db_path, logger], id=f"exc_nd_strike_{stamp}", replace_existing=True)
        _scheduler.add_job(run_nd_mobs_ffa_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=6)), args=[db_path, logger], id=f"exc_nd_ffa_{stamp}", replace_existing=True)
    elif dt == "HD":
        _scheduler.add_job(run_hd_minis_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=5, minutes=50)), args=[db_path, logger], id=f"exc_hd_minis_strike_{stamp}", replace_existing=True)
        _scheduler.add_job(run_hd_minis_ffa_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=6)), args=[db_path, logger], id=f"exc_hd_minis_ffa_{stamp}", replace_existing=True)
        _scheduler.add_job(run_hd_boss_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=11, minutes=50)), args=[db_path, logger], id=f"exc_hdb_strike_{stamp}", replace_existing=True)
        _scheduler.add_job(run_hd_boss_ffa_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=12)), args=[db_path, logger], id=f"exc_hdb_ffa_{stamp}", replace_existing=True)
    elif dt == "CD":
        _scheduler.add_job(run_cd_pve_ffa_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=3)), args=[db_path, logger], id=f"exc_cd_pve_ffa_{stamp}", replace_existing=True)
        _scheduler.add_job(run_cd_boss_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=11, minutes=50)), args=[db_path, logger], id=f"exc_cdb_strike_{stamp}", replace_existing=True)
        _scheduler.add_job(run_cd_boss_ffa_scheduled_job, DateTrigger(run_date=open_dt_ist + timedelta(hours=12)), args=[db_path, logger], id=f"exc_cdb_ffa_{stamp}", replace_existing=True)


def start_daily_scheduler(db_path: str, logger: logging.Logger) -> BackgroundScheduler:
    """Start background scheduler with IST daily reset, weekly HAVOC dungeon FFA & pre-FFA strike checks."""
    global _scheduler
    if _scheduler and _scheduler.running:
        logger.info("Daily scheduler is already running.")
        return _scheduler

    _scheduler = BackgroundScheduler(
        daemon=True,
        job_defaults={
            "coalesce": True,
            "misfire_grace_time": 3600 * 4,
        },
    )

    # 1. Daily Reset at 12:00 AM IST
    _scheduler.add_job(
        func=run_daily_reset_job,
        trigger=CronTrigger(hour=0, minute=0, second=0, timezone="Asia/Kolkata"),
        args=[db_path, logger],
        id="daily_dungeon_reset_ist",
        name="Automated Daily Reset (12:00 AM IST)",
        misfire_grace_time=3600 * 6,
        coalesce=True,
        replace_existing=True,
    )

    # 2. Weekly Dynamic HAVOC Dungeon FFA & Strike Schedule (IST)
    for wday, (open_h, open_m) in WEEKLY_OPEN_SCHEDULE_IST.items():
        day_tag = _APSCHEDULER_DAYS[wday]
        if wday == 6:
            # Sunday Fast Run: ONLY ND Gribbs strike (-10m) & FFA (+6h); skip HD & CD
            s_day, s_h, s_m = _offset_day_time(wday, open_h, open_m, 5 * 60 + 50)
            _scheduler.add_job(
                func=run_nd_gribbs_scheduled_job,
                trigger=CronTrigger(day_of_week=s_day, hour=s_h, minute=s_m, second=0, timezone="Asia/Kolkata"),
                args=[db_path, logger],
                id=f"havoc_{day_tag}_nd_gribbs_strike",
                name=f"ND Gribbs Strike Check ({day_tag} open +5h50m)",
                replace_existing=True,
            )
            f_day, f_h, f_m = _offset_day_time(wday, open_h, open_m, 6 * 60)
            _scheduler.add_job(
                func=run_nd_mobs_ffa_scheduled_job,
                trigger=CronTrigger(day_of_week=f_day, hour=f_h, minute=f_m, second=0, timezone="Asia/Kolkata"),
                args=[db_path, logger],
                id=f"havoc_{day_tag}_nd_ffa",
                name=f"ND Gribbs FFA ({day_tag} open +6h)",
                replace_existing=True,
            )
            continue

        # Mon-Sat: CD PvE FFA (+3h)
        cd3_day, cd3_h, cd3_m = _offset_day_time(wday, open_h, open_m, 3 * 60)
        _scheduler.add_job(
            func=run_cd_pve_ffa_scheduled_job,
            trigger=CronTrigger(day_of_week=cd3_day, hour=cd3_h, minute=cd3_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_cd_pve_ffa",
            name=f"CD PvE FFA ({day_tag} open +3h)",
            replace_existing=True,
        )

        # Mon-Sat: ND Gribbs & HD Minis Strike Checks (+5h50m = 10m before FFA)
        s6_day, s6_h, s6_m = _offset_day_time(wday, open_h, open_m, 5 * 60 + 50)
        _scheduler.add_job(
            func=run_nd_gribbs_scheduled_job,
            trigger=CronTrigger(day_of_week=s6_day, hour=s6_h, minute=s6_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_nd_gribbs_strike",
            name=f"ND Gribbs Strike Check ({day_tag} open +5h50m)",
            replace_existing=True,
        )
        _scheduler.add_job(
            func=run_hd_minis_scheduled_job,
            trigger=CronTrigger(day_of_week=s6_day, hour=s6_h, minute=s6_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_hd_minis_strike",
            name=f"HD Minis Strike Check ({day_tag} open +5h50m)",
            replace_existing=True,
        )

        # Mon-Sat: ND Gribbs & HD Minis FFA (+6h)
        f6_day, f6_h, f6_m = _offset_day_time(wday, open_h, open_m, 6 * 60)
        _scheduler.add_job(
            func=run_nd_mobs_ffa_scheduled_job,
            trigger=CronTrigger(day_of_week=f6_day, hour=f6_h, minute=f6_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_nd_ffa",
            name=f"ND Gribbs FFA ({day_tag} open +6h)",
            replace_existing=True,
        )
        _scheduler.add_job(
            func=run_hd_minis_ffa_scheduled_job,
            trigger=CronTrigger(day_of_week=f6_day, hour=f6_h, minute=f6_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_hd_minis_ffa",
            name=f"HD Minis FFA ({day_tag} open +6h)",
            replace_existing=True,
        )

        # Mon-Sat: HDB & CDB Strike Checks (+11h50m = 10m before FFA)
        s12_day, s12_h, s12_m = _offset_day_time(wday, open_h, open_m, 11 * 60 + 50)
        _scheduler.add_job(
            func=run_hd_boss_scheduled_job,
            trigger=CronTrigger(day_of_week=s12_day, hour=s12_h, minute=s12_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_hdb_strike",
            name=f"HDB Strike Check ({day_tag} open +11h50m)",
            replace_existing=True,
        )
        _scheduler.add_job(
            func=run_cd_boss_scheduled_job,
            trigger=CronTrigger(day_of_week=s12_day, hour=s12_h, minute=s12_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_cdb_strike",
            name=f"CDB Strike Check ({day_tag} open +11h50m)",
            replace_existing=True,
        )

        # Mon-Sat: HDB & CDB FFA (+12h)
        f12_day, f12_h, f12_m = _offset_day_time(wday, open_h, open_m, 12 * 60)
        _scheduler.add_job(
            func=run_hd_boss_ffa_scheduled_job,
            trigger=CronTrigger(day_of_week=f12_day, hour=f12_h, minute=f12_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_hdb_ffa",
            name=f"HDB FFA ({day_tag} open +12h)",
            replace_existing=True,
        )
        _scheduler.add_job(
            func=run_cd_boss_ffa_scheduled_job,
            trigger=CronTrigger(day_of_week=f12_day, hour=f12_h, minute=f12_m, second=0, timezone="Asia/Kolkata"),
            args=[db_path, logger],
            id=f"havoc_{day_tag}_cdb_ffa",
            name=f"CDB FFA ({day_tag} open +12h)",
            replace_existing=True,
        )

    # 3. Every 10 minutes: Check for HDB & CDB spawns
    from crawler.ffa_monitor import run_boss_spawn_10m_monitor_job, run_dungeon_open_2m_monitor_job
    _scheduler.add_job(
        func=lambda: run_boss_spawn_10m_monitor_job(_bot_ref, db_path, logger),
        trigger=IntervalTrigger(minutes=10),
        id="havoc_boss_spawn_10m_monitor",
        name="HDB & CDB Spawn Monitor (Every 10m)",
        replace_existing=True,
    )

    # 4. Every 2 minutes (from daily open time): Auto-ping opened dungeons
    from datetime import datetime as _dt, timedelta as _td
    _scheduler.add_job(
        func=lambda: run_dungeon_open_2m_monitor_job(_bot_ref, db_path, logger),
        trigger=IntervalTrigger(minutes=2),
        next_run_time=_dt.now() + _td(seconds=20),
        id="havoc_dungeon_open_2m_monitor",
        name="Dungeon Open Auto-Ping Monitor (Every 2m)",
        replace_existing=True,
    )

    _scheduler.start()
    logger.info("⏰ HAVOC IST Scheduler started! (Daily Reset + Weekly Dungeon FFA & Pre-FFA Strike Checks active)")
    return _scheduler


def stop_daily_scheduler(logger: logging.Logger) -> None:
    """Stop the background scheduler cleanly."""
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Daily scheduler stopped.")
        _scheduler = None
