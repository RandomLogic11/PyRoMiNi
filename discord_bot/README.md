# Discord Bot Module (`discord_bot/`)

## Responsibility & Boundaries

The `discord_bot` module provides a **client interface** for the Guild Management System (*Ishmael*). 
It exposes Discord bot commands to query leaderboard data, view player stats, and link in-game account names to Discord user accounts.

### Key Capabilities
1. **Bot Factory (`discord_bot/bot.py`)**:
   - Creates a `discord.ext.commands.Bot` instance with prefix configuration (`!`).
   - Registers command handlers (`!topdps`, `!linkplayer`, `!mystats`).
2. **Gateway Lifecycle (`run_bot`)**:
   - Checks `DISCORD_BOT_TOKEN` in `.env`.
   - Connects to Discord Gateway if token is present, or gracefully logs diagnostic fallback if missing.

---

## Commands Summary

| Command | Usage | Description |
|---|---|---|
| `!topdps` | `!topdps [limit]` | Displays top damage dealers in a formatted Embed. |
| `!linkplayer` | `!linkplayer <name>` | Links the calling Discord user ID to an in-game player name. |
| `!mystats` | `!mystats` | Displays damage stats for the linked in-game player. |

---

## Architectural Rules for `discord_bot`

- **Rule 2 ("The Discord bot is deferred to its designated phase")**: The bot is an interface layer built after core database and parsing logic.
- **Dependency Scope**: `discord_bot` depends on `core` (for config/logging) and `database` (for CRUD queries). It does not perform HTML parsing or direct HTTP network transport.
