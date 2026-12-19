"""Hard Dungeon (HD) Timed Evaluator and Discord Auto-Announcements.

Rules:
- Hard Dungeon (HD) contains 5 mobs total:
  - Mobs 1 to 4 (MINIs / Normal Mobs): Damage Cap = 2.5 Billion (2,500,000,000 pts).
  - Mob 5 (Final Boss / HDB): Damage Cap = 3.5 Billion (3,500,000,000 pts).

Punishments:
- Veterans (>= 3k): 1 Minor Strike per incident with multiplier. Fine: 5M Gold * multiplier.
- Members (< 3k): Warning.
"""

from collections import defaultdict
from datetime import datetime
import logging
from typing import Any, Dict, List, Optional, Tuple
import zoneinfo

import discord

from auth import GuildSession
from core import load_config
from database import get_db_connection, record_dungeon_strike

NORMAL_MOB_CAP = 7_000_000_000  # 7 Billion (HAVOC: all 5 HD bosses = 7B)
BOSS_MOB_CAP = 7_000_000_000    # 7 Billion (HAVOC: all 5 HD bosses = 7B)
HD_IMAGE_URL = "https://demonicscans.org/images/dungeons/dng_54a980d81882ecbd.webp"
CHAOS_RED_COLOR = 0xDC2626
CLEAN_GREEN_COLOR = 0x2ECC71


def _format_offender_line(idx: int, discord_id: str, player_name: str, pid: str) -> str:
    """Formats offender line: Discord mention if linked, hyperlinked IGN if unlinked (no dmg brackets)."""
    pad = f"[{idx:02d}]"
    clean_did = str(discord_id or "").strip()
    if clean_did and clean_did.isdigit():
        return f"`{pad}`  <@{clean_did}>"
    clean_pid = str(pid or "").strip()
    if clean_pid and clean_pid.isdigit():
        return f"`{pad}`  [**{player_name}**](https://demonicscans.org/player.php?pid={clean_pid})"
    return f"`{pad}`  **{player_name}**"


def add_chunked_embed_fields(embed: discord.Embed, base_name: str, lines: List[str]) -> None:
    """Splits lines into chunks so no field value exceeds Discord's 1024 character limit."""
    if not lines:
        return

    current_chunk = []
    current_len = 0
    chunk_idx = 1

    for line in lines:
        line_len = len(line) + 1
        if current_len + line_len > 1000 and current_chunk:
            field_name = base_name if chunk_idx == 1 else f"{base_name} (Part {chunk_idx})"
            embed.add_field(name=field_name, value="\n".join(current_chunk), inline=False)
            current_chunk = [line]
            current_len = line_len
            chunk_idx += 1
        else:
            current_chunk.append(line)
            current_len += line_len

    if current_chunk:
        field_name = base_name if chunk_idx == 1 else f"{base_name} (Part {chunk_idx})"
        embed.add_field(name=field_name, value="\n".join(current_chunk), inline=False)


def _ensure_live_hd_crawl(session: Optional[GuildSession], db_path: str, logger: logging.Logger) -> str:
    """Crawls and persists the active HD instance before running evaluation. Returns hd_id or empty string."""
    from crawler import crawl_dungeon_instance, get_active_dungeon_instance_ids

    def _crawl(s: GuildSession) -> str:
        active_ids = get_active_dungeon_instance_ids(s, logger)
        hd_id = active_ids.get("HD", "").strip()
        if not hd_id:
            logger.error("❌ Could not find an active or today's ended Hard Dungeon (HD) instance on guild_dungeon.php.")
            return ""

        logger.info("🎯 Crawling Live Active Hard Dungeon (HD) Instance ID: %s", hd_id)
        # Purge stale HD data first so older days' mobs cannot conflict
        with get_db_connection(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM damage_records WHERE mob_id IN (SELECT mob_id FROM mobs WHERE dungeon_type = 'HD');")
            cursor.execute("DELETE FROM mobs WHERE dungeon_type = 'HD';")
            conn.commit()

        crawl_dungeon_instance(s, hd_id, db_path, logger, dungeon_type="HD")
        return hd_id

    if session:
        try:
            return _crawl(session)
        except Exception as err:
            logger.error("Live HD crawl error: %s", err)
            return ""
    else:
        try:
            config = load_config()
            with GuildSession(config, logger) as live_session:
                return _crawl(live_session)
        except Exception as err:
            logger.error("Live HD crawl initialization error: %s", err)
            return ""


def run_hd_minis_evaluation(
    session: Optional[GuildSession],
    db_path: str,
    logger: logging.Logger,
    force: bool = True,
) -> Tuple[int, discord.Embed, List[int]]:
    """Evaluates the 4 Normal Mobs (MINIs) in Hard Dungeon (HD) 10m before FFA."""
    logger.info("Executing Live HD MINIs (4 Normal Mobs, 7B Cap) Strike Evaluation...")
    hd_id = _ensure_live_hd_crawl(session, db_path, logger)
    if not hd_id:
        logger.warning("Aborting HD MINIs evaluation: DemonicScans.org was unreachable.")
        embed = discord.Embed(
            title="🔥 Hard Dungeon MINIs — Cap Report",
            description="⚠️ **Evaluation Skipped:** Unable to fetch live Hard Dungeon data from `demonicscans.org`.",
            color=CHAOS_RED_COLOR,
        )
        embed.set_thumbnail(url=HD_IMAGE_URL)
        embed.set_footer(text="HAVOC • Agents of Chaos • HD Strike Tracker")
        return 0, embed, []

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()

        # Query HD mini-bosses (exclude Khaal / HDB)
        cursor.execute(
            "SELECT mob_id, mob_name FROM mobs WHERE dungeon_type = 'HD' AND LOWER(mob_name) NOT LIKE '%khaal%' ORDER BY mob_id ASC;"
        )
        all_mobs = cursor.fetchall()

        mini_mobs = all_mobs[:4] if len(all_mobs) >= 4 else all_mobs
        mini_mob_ids = [m["mob_id"] for m in mini_mobs]

        if not mini_mob_ids:
            logger.warning("No HD MINIs found in database.")
            embed = discord.Embed(title="🔴 Hard Dungeon MINIs — Strike Report", description="No HD MINIs data available.", color=0xE74C3C)
            embed.set_thumbnail(url=HD_IMAGE_URL)
            embed.set_footer(text="Ishmael HD Strike Tracker • Total Offenders: 0")
            return 0, embed, []

        placeholders = ",".join("?" for _ in mini_mob_ids)
        query = f"""
            SELECT 
                p.id as player_id,
                p.player_name,
                p.pid,
                COALESCE(p.level, 0) as level,
                COALESCE(p.discord_id, '') as discord_id,
                m.mob_id,
                m.mob_name,
                dr.damage
            FROM damage_records dr
            JOIN players p ON dr.player_id = p.id
            JOIN mobs m ON dr.mob_id = m.mob_id
            WHERE dr.mob_id IN ({placeholders})
            ORDER BY dr.damage DESC;
        """
        cursor.execute(query, mini_mob_ids)
        records = cursor.fetchall()

        player_strikes = defaultdict(lambda: {"pid": "N/A", "level": 0, "discord_id": "", "overcap_count": 0, "violations": []})

        for r in records:
            p_name = r["player_name"]
            pid = r["pid"] or "N/A"
            level = r["level"]
            discord_id = r["discord_id"]
            mob_name = r["mob_name"]
            dmg = r["damage"]

            if dmg > NORMAL_MOB_CAP:
                player_strikes[p_name]["pid"] = pid
                player_strikes[p_name]["level"] = level
                player_strikes[p_name]["discord_id"] = discord_id
                player_strikes[p_name]["overcap_count"] += 1
                player_strikes[p_name]["violations"].append({
                    "mob_name": mob_name,
                    "damage": dmg,
                })

        strike_ids: List[int] = []
        offender_lines: List[str] = []

        idx = 1
        for p_name, info in player_strikes.items():
            mult = info["overcap_count"]
            d_id = info["discord_id"]
            pid = info["pid"]

            max_dmg = max((int(v["damage"]) for v in info.get("violations", [])), default=0)
            line = f"{_format_offender_line(idx, d_id, p_name, pid)} — **{max_dmg/1e9:.2f}B** DMG"

            v_details = []
            for v in info.get("violations", []):
                d_pts = v["damage"]
                v_details.append(f"'{v['mob_name']}' ({d_pts/1e9:.3f}B)")

            if mult == 1:
                reason = f"[HD MINIs] Exceeded 7B cap on 1 mob: {v_details[0]}"
            else:
                reason = f"[HD MINIs] Exceeded 7B cap on {mult} mobs: {'; '.join(v_details)}"

            s_id = record_dungeon_strike(
                conn,
                dungeon="HD",
                player_name=p_name,
                reason=reason,
                issued_by="Auto HD MINIs Evaluator",
                strike_type="cap_exceeded",
                multiplier=mult,
                fine_amount_m=0,
                fine_amount_gold=0,
            )
            strike_ids.append(s_id)
            offender_lines.append(line)
            idx += 1

        conn.commit()

        embed = discord.Embed(
            title="🔥 Hard Dungeon MINIs — Cap Report",
            color=CHAOS_RED_COLOR if player_strikes else CLEAN_GREEN_COLOR,
        )
        embed.set_thumbnail(url=HD_IMAGE_URL)

        hd_link = f"https://demonicscans.org/guild_dungeon_enter.php?id={hd_id}"
        subtitle = f"🔗 [**Open Hard Dungeon (Instance #{hd_id})**]({hd_link})"
        if not player_strikes:
            embed.description = f"{subtitle}\n\n🎉 Clean Run! No agents of HAVOC exceeded the **7B** cap on HD MINIs today."
        else:
            embed.description = subtitle
            formatted_lines = (
                ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
                + offender_lines
                + ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
            )
            add_chunked_embed_fields(embed, "⚠️ Exceeded Cap", formatted_lines)

        embed.set_footer(text=f"HAVOC • Agents of Chaos • Total Offenders: {len(player_strikes)}")
        return len(player_strikes), embed, strike_ids


def run_hd_boss_evaluation(
    session: Optional[GuildSession],
    db_path: str,
    logger: logging.Logger,
    force: bool = True,
) -> Tuple[int, discord.Embed, List[int]]:
    """Evaluates the 5th Mob (Final Boss / HDB) in Hard Dungeon (HD) 10m before FFA."""
    logger.info("Executing Live HD Final Boss (HDB, 7B Cap) Strike Evaluation...")
    hd_id = _ensure_live_hd_crawl(session, db_path, logger)
    if not hd_id:
        logger.warning("Aborting HD Boss evaluation: DemonicScans.org was unreachable.")
        embed = discord.Embed(
            title="💀 Hard Dungeon Final Boss (HDB) — Cap Report",
            description="⚠️ **Evaluation Skipped:** Unable to fetch live Hard Dungeon data from `demonicscans.org`.",
            color=CHAOS_RED_COLOR,
        )
        embed.set_thumbnail(url=HD_IMAGE_URL)
        embed.set_footer(text="HAVOC • Agents of Chaos • HDB Strike Tracker")
        return 0, embed, []

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()

        # HDB is strictly Khaal — never fall back to Drazhul or another mini-boss
        cursor.execute(
            "SELECT mob_id, mob_name FROM mobs WHERE dungeon_type = 'HD' AND LOWER(mob_name) LIKE '%khaal%' ORDER BY mob_id DESC LIMIT 1;"
        )
        boss_mob = cursor.fetchone()

        if not boss_mob:
            logger.info("ℹ️ HDB (Khaal) has not spawned yet; skipping HDB strike evaluation.")
            embed = discord.Embed(
                title="💀 Hard Dungeon Final Boss (HDB) — Cap Report",
                description="⏳ **Evaluation Skipped:** **Khaal** (HDB) has not spawned yet.",
                color=CHAOS_RED_COLOR,
            )
            embed.set_thumbnail(url=HD_IMAGE_URL)
            embed.set_footer(text="HAVOC • Agents of Chaos • HDB Strike Tracker")
            return 0, embed, []

        boss_mob_id = boss_mob["mob_id"]
        boss_mob_name = boss_mob["mob_name"]

        query = """
            SELECT 
                p.id as player_id,
                p.player_name,
                p.pid,
                COALESCE(p.level, 0) as level,
                COALESCE(p.discord_id, '') as discord_id,
                m.mob_id,
                m.mob_name,
                dr.damage
            FROM damage_records dr
            JOIN players p ON dr.player_id = p.id
            JOIN mobs m ON dr.mob_id = m.mob_id
            WHERE dr.mob_id = ?
            ORDER BY dr.damage DESC;
        """
        cursor.execute(query, (boss_mob_id,))
        records = cursor.fetchall()

        player_strikes = defaultdict(lambda: {"pid": "N/A", "level": 0, "discord_id": "", "damage": 0})

        for r in records:
            p_name = r["player_name"]
            pid = r["pid"] or "N/A"
            level = r["level"]
            discord_id = r["discord_id"]
            dmg = r["damage"]

            if dmg > BOSS_MOB_CAP:
                player_strikes[p_name]["pid"] = pid
                player_strikes[p_name]["level"] = level
                player_strikes[p_name]["discord_id"] = discord_id
                player_strikes[p_name]["damage"] = dmg

        strike_ids: List[int] = []
        offender_lines: List[str] = []

        idx = 1
        for p_name, info in player_strikes.items():
            d_id = info["discord_id"]
            pid = info["pid"]
            p_dmg = info.get("damage", 0)
            line = f"{_format_offender_line(idx, d_id, p_name, pid)} — **{p_dmg/1e9:.2f}B** DMG"
            reason = f"[HDB] Exceeded 7B Final Boss '{boss_mob_name}' Cap ({p_dmg/1e9:.3f}B)"

            s_id = record_dungeon_strike(
                conn,
                dungeon="HD",
                player_name=p_name,
                reason=reason,
                issued_by="Auto HD Boss Evaluator",
                strike_type="cap_exceeded",
                multiplier=1,
                fine_amount_m=0,
                fine_amount_gold=0,
            )
            strike_ids.append(s_id)
            offender_lines.append(line)
            idx += 1

        conn.commit()

        embed = discord.Embed(
            title="💀 Hard Dungeon Final Boss (HDB) — Cap Report",
            color=CHAOS_RED_COLOR if player_strikes else CLEAN_GREEN_COLOR,
        )
        embed.set_thumbnail(url=HD_IMAGE_URL)

        hd_link = f"https://demonicscans.org/guild_dungeon_enter.php?id={hd_id}"
        subtitle = f"🔗 [**Open Hard Dungeon (Instance #{hd_id})**]({hd_link})"
        if not player_strikes:
            embed.description = f"{subtitle}\n\n🎉 Clean Run! No agents of HAVOC exceeded the **7B** Final Boss cap on `{boss_mob_name}` today."
        else:
            embed.description = subtitle
            formatted_lines = (
                ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
                + offender_lines
                + ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
            )
            add_chunked_embed_fields(embed, "⚠️ Exceeded Cap", formatted_lines)

        embed.set_footer(text=f"HAVOC • Agents of Chaos • Total Offenders: {len(player_strikes)}")
        return len(player_strikes), embed, strike_ids

