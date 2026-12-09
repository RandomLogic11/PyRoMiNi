"""Live In-Game Guild Chat Crawler & Embed Builder for PyRo (HAVOC).

Discovers and fetches only the Guild ([HVC]) tab from demonicscans.org's bottom-right chat widget
(ignoring Global and Council tabs), returning normalized message dicts and formatting a single clean
HAVOC Chaos embed per update cycle.
"""

from dataclasses import dataclass
import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import discord

from auth import GuildSession

CHAOS_RED_COLOR = 0xDC2626
PID_RE = re.compile(r"pid=(\d+)", re.IGNORECASE)
CHAT_ENDPOINT_RE = re.compile(
    r"""['"]([^'"]*(?:chat|guild_chat|messages)[^'"]*\.php[^'"]*)['"]""",
    re.IGNORECASE,
)


@dataclass
class GuildChatMessage:
    msg_id: str
    player_name: str
    pid: str
    timestamp: str
    message: str


def _make_msg_id(raw_id: Any, player_name: str, timestamp: str, message: str) -> str:
    if raw_id is not None and str(raw_id).strip():
        return str(raw_id).strip()
    digest = hashlib.sha1(f"{player_name}|{timestamp}|{message}".encode("utf-8")).hexdigest()[:16]
    return digest


def _parse_json_chat_payload(data: Any) -> List[GuildChatMessage]:
    """Extracts GuildChatMessage list from JSON responses."""
    items: List[Any] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("messages", "guild", "data", "rows", "chat"):
            val = data.get(key)
            if isinstance(val, list):
                items = val
                break

    results: List[GuildChatMessage] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        chan = str(item.get("channel") or item.get("room") or item.get("type") or item.get("tab") or "guild").lower()
        if chan not in ("guild", "hvc", "1", "2", "") and "global" in chan or "council" in chan:
            continue

        player_name = str(
            item.get("player_name")
            or item.get("username")
            or item.get("name")
            or item.get("author")
            or "Unknown"
        ).strip()
        pid = str(item.get("pid") or item.get("user_id") or item.get("player_id") or "").strip()
        ts = str(
            item.get("created_at")
            or item.get("timestamp")
            or item.get("time")
            or item.get("date")
            or ""
        ).strip()
        msg_text = str(item.get("message") or item.get("msg") or item.get("text") or item.get("content") or "").strip()
        if not msg_text:
            continue
        raw_id = item.get("id") or item.get("msg_id") or item.get("message_id")
        results.append(
            GuildChatMessage(
                msg_id=_make_msg_id(raw_id, player_name, ts, msg_text),
                player_name=player_name,
                pid=pid,
                timestamp=ts,
                message=msg_text,
            )
        )
    return results


def _parse_html_chat_fragment(html: str) -> List[GuildChatMessage]:
    """Parses Guild chat messages from HTML containers."""
    soup = BeautifulSoup(html, "html.parser")
    results: List[GuildChatMessage] = []

    # Target guild-specific container first if multiple tabs are rendered in DOM
    containers = (
        soup.select("#chat-guild, [data-chat-tab='guild'], [data-channel='guild'], .chat-guild")
        or [soup]
    )
    for root in containers:
        msg_nodes = root.select(".chat-msg, .chat-message, .msg-item, .chat-row, [data-msg-id]")
        for node in msg_nodes:
            link = node.select_one('a[href*="player.php"]')
            player_name = link.get_text(" ", strip=True) if link else ""
            pid = ""
            if link and link.get("href"):
                m = PID_RE.search(str(link.get("href")))
                if m:
                    pid = m.group(1)

            if not player_name:
                name_el = node.select_one(".chat-name, .sender, .name, strong")
                player_name = name_el.get_text(" ", strip=True) if name_el else "Unknown"

            time_el = node.select_one(".chat-time, .time, .timestamp, .date, small, .muted")
            ts = time_el.get_text(" ", strip=True) if time_el else ""

            body_el = node.select_one(".chat-text, .chat-body, .message, .text, p")
            if body_el:
                msg_text = body_el.get_text(" ", strip=True)
            else:
                raw_txt = node.get_text(" ", strip=True)
                msg_text = raw_txt.replace(player_name, "", 1).replace(ts, "", 1).strip()

            if not msg_text:
                continue

            raw_id = node.get("data-msg-id") or node.get("data-id") or node.get("id")
            results.append(
                GuildChatMessage(
                    msg_id=_make_msg_id(raw_id, player_name, ts, msg_text),
                    player_name=player_name,
                    pid=pid,
                    timestamp=ts,
                    message=msg_text,
                )
            )
    return results


def fetch_guild_chat_messages(
    session: GuildSession,
    logger: logging.Logger,
) -> List[GuildChatMessage]:
    """Fetches current Guild [HVC] chat messages from demonicscans.org."""
    base_url = session.base_url.rstrip("/") + "/"
    candidate_urls: List[str] = []

    try:
        index_html = session.fetch_page("index.php")
    except Exception as exc:
        logger.warning("Failed to fetch index.php for guild chat discovery: %s", exc)
        return []

    # 1. Discover dynamic chat endpoints inside index.php JS
    for match in CHAT_ENDPOINT_RE.findall(index_html):
        full = urljoin(base_url, match)
        if full not in candidate_urls:
            candidate_urls.append(full)

    # Check external JS files referenced in index.php if no inline endpoint matched
    if not candidate_urls:
        soup = BeautifulSoup(index_html, "html.parser")
        for sc in soup.select("script[src]"):
            src = str(sc.get("src") or "")
            if "chat" in src.lower() or "main" in src.lower() or "game" in src.lower():
                try:
                    js_txt = session.fetch_page(urljoin(base_url, src))
                    for match in CHAT_ENDPOINT_RE.findall(js_txt):
                        full = urljoin(base_url, match)
                        if full not in candidate_urls:
                            candidate_urls.append(full)
                except Exception:
                    continue

    # 2. Fallback common DemonicScans chat endpoint patterns (Guild tab)
    for rel in (
        "guild_chat.php",
        "guild_chat_fetch.php",
        "chat_fetch.php?channel=guild",
        "chat_fetch.php?tab=guild",
        "chat_api.php?action=fetch&channel=guild",
        "chat.php?channel=guild",
        "ajax/chat.php?channel=guild",
    ):
        full = urljoin(base_url, rel)
        if full not in candidate_urls:
            candidate_urls.append(full)

    for url in candidate_urls:
        try:
            resp = session._session.get(url, timeout=8, verify=False)
            if resp.status_code != 200 or not resp.text.strip():
                continue
            txt = resp.text.strip()
            if txt.startswith("{") or txt.startswith("["):
                try:
                    parsed = _parse_json_chat_payload(json.loads(txt))
                    if parsed:
                        return parsed
                except Exception:
                    pass
            else:
                parsed = _parse_html_chat_fragment(txt)
                if parsed:
                    return parsed
        except Exception:
            continue

    # 3. Last fallback: parse directly from index.php DOM if chat is pre-rendered
    dom_msgs = _parse_html_chat_fragment(index_html)
    return dom_msgs


def build_guild_chat_embed(
    messages: List[GuildChatMessage],
    is_initial: bool = False,
) -> discord.Embed:
    """Formats new Guild [HVC] chat messages into 1 clean HAVOC Chaos embed."""
    title = "💬 HAVOC Guild Chat • Latest 5 Messages" if is_initial else "💬 HAVOC Guild Chat • New Messages"
    blocks: List[str] = []
    for msg in messages:
        if msg.pid and msg.pid.isdigit():
            author_str = f"[**{msg.player_name}**](https://demonicscans.org/player.php?pid={msg.pid})"
        else:
            author_str = f"**{msg.player_name}**"
        ts_str = f" • `{msg.timestamp}`" if msg.timestamp else ""
        safe_body = msg.message.replace("\n", "\n> ")
        blocks.append(f"🔥 {author_str}{ts_str}\n> {safe_body}")

    description = "\n\n".join(blocks)
    if len(description) > 4000:
        description = description[:3970] + "\n\n*...truncated*"

    embed = discord.Embed(
        title=title,
        description=description,
        color=CHAOS_RED_COLOR,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"HAVOC • Agents of Chaos • Guild [HVC] Live Comms ({len(messages)} msg{'s' if len(messages) != 1 else ''})")
    return embed
