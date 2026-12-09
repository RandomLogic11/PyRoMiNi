# Dungeon Module (`dungeon/`)

## Responsibility & Boundaries

The `dungeon` module handles **domain data modeling and pure HTML parsing** for `demonicscans.org` guild dungeon pages.

### Key Capabilities
1. **Domain Models (`dungeon/models.py`)**:
   - Strongly-typed, frozen dataclasses (`PlayerDamageRecord`, `MobInstanceData`, `LocationData`, `DungeonInstanceData`).
   - Damage threshold filtering (`get_players_above_threshold`).

2. **Pure HTML Parsers (`dungeon/parser.py`)**:
   - `parse_instance_locations(html: str)`: Extracts location links (`a.pin[href*="guild_dungeon_location.php"]`).
   - `parse_location_mobs(html: str)`: Extracts mob names, `dgmid` identifiers, and battle links from `.mon` cards.
   - `parse_battle_leaderboard(html: str)`: Extracts player damage records from `.lb-row` elements.

---

## Architectural Rules for `dungeon`

- **Rule 4 ("Parsers are pure functions")**: Parsing functions receive HTML string data and return structured objects. They **never call network APIs (`requests`) or access external IO**.
- **Rule 5 ("Defer abstractions")**: Plain functions and dataclasses are used directly without premature interfaces or base classes.
- **Dependency Scope**: `dungeon` depends on `BeautifulSoup4` for HTML DOM traversal and standard Python libraries (`dataclasses`, `re`). It does not depend on `auth`, `discord_bot`, or `database`.
