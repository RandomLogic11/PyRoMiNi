"""Guild Applications Crawler and Parser Module for DemonicScans.org.

Parses guild applications from `guild_applications_manage.php`, handles action dispatching
(Accept / Reject via `guild_app_actions.php`), and persists state.
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional
from bs4 import BeautifulSoup

from auth import GuildSession
from dungeon.models import GuildApplicationRecord


def parse_guild_applications(html: str) -> List[GuildApplicationRecord]:
    """Pure parser function extracting pending applications from guild_applications_manage.php HTML.

    Args:
        html: Raw HTML string of guild_applications_manage.php.

    Returns:
        List of parsed GuildApplicationRecord instances.
    """
    if not html or "No pending applications" in html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    applications: List[GuildApplicationRecord] = []

    # Each applicant is inside a .panel container with an .app div
    app_divs = soup.select("div.panel div.app")
    for app_el in app_divs:
        # 1. Player Link & PID
        player_link = app_el.select_one('a[href*="player.php?pid="]')
        if not player_link:
            continue

        import html as _html
        player_name = _html.unescape(player_link.get_text(strip=True))
        href = player_link.get("href", "")
        pid_match = re.search(r"pid=(\d+)", href)
        pid = pid_match.group(1) if pid_match else ""
        profile_url = f"https://demonicscans.org/player.php?pid={pid}" if pid else ""

        # 2. Application ID from act(app_id, 'accept') buttons
        app_id = ""
        act_btn = app_el.select_one('button[onclick*="act("]')
        if act_btn:
            onclick = act_btn.get("onclick", "")
            app_id_match = re.search(r"act\((\d+)", onclick)
            if app_id_match:
                app_id = app_id_match.group(1)

        # Fallback app_id to pid if not found in button
        if not app_id and pid:
            app_id = f"app_{pid}"

        # 3. Avatar Image
        avatar_img = app_el.select_one("img.avatar")
        avatar_url = ""
        if avatar_img and avatar_img.get("src"):
            src = avatar_img.get("src")
            if src.startswith("http"):
                avatar_url = src
            else:
                avatar_url = f"https://demonicscans.org/{src.lstrip('/')}"

        # 4. Applied At Timestamp
        applied_at = ""
        muted_span = app_el.select_one("span.muted")
        if muted_span:
            muted_text = muted_span.get_text(strip=True)
            time_match = re.search(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}", muted_text)
            if time_match:
                applied_at = time_match.group(0)

        # 5. Application Note / Message
        answers_pre = app_el.select_one("pre.answers")
        message = ""
        if answers_pre:
            raw_answers = answers_pre.get_text(strip=True)
            try:
                data = json.loads(raw_answers)
                if isinstance(data, dict):
                    message = str(data.get("msg", "")).strip()
                elif isinstance(data, str):
                    message = data.strip()
            except Exception:
                message = raw_answers.strip()

        if not message:
            message = "No message from player"

        applications.append(
            GuildApplicationRecord(
                app_id=str(app_id),
                pid=str(pid),
                player_name=player_name,
                applied_at=applied_at,
                message=message,
                avatar_url=avatar_url,
                profile_url=profile_url,
            )
        )

    return applications


def crawl_guild_applications(session: GuildSession, logger: logging.Logger) -> List[GuildApplicationRecord]:
    """Fetches and parses current pending guild applications from demonicscans.org.

    Args:
        session: Authenticated GuildSession.
        logger: Logger instance.

    Returns:
        List of GuildApplicationRecord objects.
    """
    logger.info("Checking live guild applications (guild_applications_manage.php)...")
    html = session.fetch_page("guild_applications_manage.php")
    applications = parse_guild_applications(html)
    logger.info("Found %d pending application(s).", len(applications))
    return applications


def submit_application_action(
    session: GuildSession,
    app_id: str,
    action: str,
    logger: logging.Logger,
) -> Dict[str, Any]:
    """Submits an Accept or Reject action for an applicant to guild_app_actions.php.

    Args:
        session: Authenticated GuildSession.
        app_id: The application ID (e.g. '38717').
        action: 'accept' or 'reject'.
        logger: Logger instance.

    Returns:
        Dictionary parsed from JSON response, e.g. {'status': 'ok'} or {'status': 'error', 'message': '...'}
    """
    act_clean = action.lower().strip()
    if act_clean not in ("accept", "reject"):
        return {"status": "error", "message": f"Invalid action '{action}'. Must be 'accept' or 'reject'."}

    logger.info("Submitting application action '%s' for App ID #%s...", act_clean, app_id)
    url = f"{session.base_url}/guild_app_actions.php"
    payload = {
        "app_id": str(app_id),
        "action": act_clean,
    }
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": f"{session.base_url}/guild_applications_manage.php",
    }

    try:
        response = session._session.post(url, data=payload, headers=headers, timeout=session._config.http.timeout_seconds)
        try:
            data = response.json()
            logger.info("Application action result for #%s: %s", app_id, data)
            return data
        except Exception:
            logger.warning("Application action response was not JSON: (Status %d) %s", response.status_code, response.text[:200])
            if response.status_code == 200:
                return {"status": "ok", "message": "Action processed."}
            return {"status": "error", "message": f"Server responded with status {response.status_code}"}
    except Exception as err:
        logger.error("Failed to submit application action for #%s: %s", app_id, err)
        return {"status": "error", "message": str(err)}
