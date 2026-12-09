"""Guild Treasury Ledger Crawler for demonicscans.org.

Crawls `guild_treasury_log.php` to fetch live guild member donation entries,
verifying whether players have completed required gold donations to settle strike fines.
"""

from datetime import datetime
import logging
import re
from typing import Any, Dict, List, Optional, Set

from bs4 import BeautifulSoup

from auth import GuildSession

TREASURY_LOG_URL = "guild_treasury_log.php"


def _clean_player_name(raw_name: str) -> str:
    """Strips guild tags and surrounding whitespace for fuzzy matching."""
    if not raw_name:
        return ""
    clean = re.sub(r"\[.*?\]", "", raw_name)
    clean = re.sub(r"\(.*?\)", "", clean)
    clean = re.sub(r"[^a-zA-Z0-9]", "", clean)
    return clean.lower().strip()


def parse_treasury_ledger(html: str) -> List[Dict[str, Any]]:
    """Parses demonicscans.org guild_treasury_log.php HTML into structured records.

    Table Columns:
    - Time: '2026-09-06 01:01:44'
    - User: '[AHAB] Red Egg' (with link containing pid=147895)
    - Kind: 'donation'
    - Resource: 'Gold'
    - Amount: '10,000,000'
    - Note: 'Member donation'
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if not table:
        return []

    records = []
    rows = table.find_all("tr")

    for r in rows:
        cells = r.find_all(["td", "th"])
        if len(cells) < 5 or cells[0].name == "th":
            continue

        time_str = cells[0].get_text(strip=True)
        user_cell = cells[1]
        a_tag = user_cell.find("a")
        pid = ""
        if a_tag and "pid=" in a_tag.get("href", ""):
            pid = a_tag["href"].split("pid=")[-1].strip()

        user_name = a_tag.get_text(strip=True) if a_tag else user_cell.get_text(strip=True)
        kind = cells[2].get_text(strip=True).lower()
        resource = cells[3].get_text(strip=True).lower()
        amount_raw = cells[4].get_text(strip=True).replace(",", "")
        note = cells[5].get_text(strip=True) if len(cells) > 5 else ""

        try:
            amount = int(amount_raw)
        except ValueError:
            amount = 0

        records.append({
            "timestamp": time_str,
            "pid": pid,
            "user_name": user_name,
            "clean_name": _clean_player_name(user_name),
            "kind": kind,
            "resource": resource,
            "amount": amount,
            "note": note,
        })

    return records


def verify_player_donations_since(
    session: GuildSession,
    pids: List[str],
    player_names: List[str],
    since_timestamp_str: str,
    logger: logging.Logger,
    conn: Optional[Any] = None,
) -> Dict[str, Any]:
    """Fetches guild treasury log, persists donations to treasury_donations table,
    and sums all Gold donations made by player(s) after since_timestamp_str.

    Args:
        session: Active authenticated GuildSession.
        pids: List of in-game Player IDs (main + alts).
        player_names: List of in-game character names (main + alts).
        since_timestamp_str: Timestamp string (e.g. '2026-09-07 11:25:00').
        logger: Logger instance.
        conn: Optional active database connection.

    Returns:
        Dict with total_gold_donated, total_gold_m, transactions, and matching count.
    """
    try:
        html = session.fetch_page(TREASURY_LOG_URL, timeout=25)
    except Exception as exc:
        logger.error("Failed to fetch guild treasury log: %s", exc)
        return {
            "total_gold_donated": 0,
            "total_gold_m": 0.0,
            "transactions": [],
            "error": str(exc),
            "fetch_failed": True,
        }

    records = parse_treasury_ledger(html)
    logger.info("Parsed %d records from guild treasury log.", len(records))
    if not records:
        logger.warning("Treasury ledger parsed 0 records from HTML (length %d bytes).", len(html))

    # Persist all parsed donation records into database
    try:
        from database.connection import get_db_connection
        from database.repository import record_treasury_donations

        if conn is not None:
            record_treasury_donations(conn, records)
        elif hasattr(session, "config") and hasattr(session.config, "database"):
            with get_db_connection(session.config.database.db_path) as auto_conn:
                record_treasury_donations(auto_conn, records)
    except Exception as rec_err:
        logger.warning("Could not persist treasury donations to database: %s", rec_err)

    pid_set: Set[str] = {str(p).strip() for p in pids if p and str(p).strip()}
    name_set: Set[str] = {_clean_player_name(n) for n in player_names if n and _clean_player_name(n)}

    total_donated = 0
    valid_txs = []

    # Parse threshold timestamp
    try:
        threshold_dt = datetime.strptime(since_timestamp_str[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        threshold_dt = None

    for r in records:
        if r["kind"] != "donation" or r["resource"] != "gold":
            continue

        # Check PID or clean username match
        matched = False
        if r["pid"] and r["pid"] in pid_set:
            matched = True
        elif r["clean_name"] and r["clean_name"] in name_set:
            matched = True

        if not matched:
            continue

        # Check timestamp >= threshold_dt
        if threshold_dt:
            try:
                row_dt = datetime.strptime(r["timestamp"][:19], "%Y-%m-%d %H:%M:%S")
                if row_dt < threshold_dt:
                    continue  # Made before announcement / cutoff
            except Exception:
                pass

        total_donated += r["amount"]
        valid_txs.append(r)

    total_m = round(total_donated / 1_000_000, 2)
    logger.info(
        "Verification result for PIDs %s / Names %s: Total Donated: %s Gold (%sM) across %d txs.",
        pids, player_names, f"{total_donated:,}", total_m, len(valid_txs)
    )

    return {
        "total_gold_donated": total_donated,
        "total_gold_m": total_m,
        "transactions": valid_txs,
    }
