# Crawler Module (`crawler/`)

## Responsibility & Boundaries

The `crawler` module **orchestrates sequential data pipelines** between `auth` (network transport), `dungeon` (pure parsers), and `database` (SQLite repository persistence).

### Key Capabilities
1. **Roster Crawling (`crawl_guild_roster`)**:
   - Fetches `guild_members.php` via `GuildSession`.
   - Passes raw HTML to `parse_guild_members()`.
   - Saves/updates player records in SQLite via `upsert_guild_member()`.

2. **Dungeon Crawling (`crawl_dungeon_instance`)**:
   - Executes 3-tier traversal:
     1. Instance Page -> Location URLs
     2. Location Pages -> Mob Cards (`dgmid`)
     3. Battle Pages -> Player Damage Records
   - Persists all parsed mob and player damage records into SQLite via `save_mob_damage_records()`.

---

## Architectural Rules for `crawler`

- **Rule 4 ("Parsers are pure functions")**: `crawler` contains no HTML string parsing or regular expression logic. It strictly delegates parsing to `dungeon/parser.py`.
- **Error Resiliency**: If network transport fails or a session cookie is missing/expired, `crawler` catches `AuthError` and gracefully logs diagnostic messages or uses offline fallbacks.
- **Dependency Scope**: `crawler` depends on `auth`, `dungeon`, and `database`.
