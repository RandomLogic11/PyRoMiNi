# Database Module (`database/`)

## Responsibility & Boundaries

The `database` module manages persistent SQLite storage for players, mobs, and dungeon damage records.

### Key Capabilities
1. **Schema Initialization (`database/schema.py`)**:
   - Manages relational DDL statements for `players`, `mobs`, and `damage_records`.
   - Creates indexes, primary keys, and foreign keys.

2. **Connection Management (`database/connection.py`)**:
   - Provides `get_db_connection(db_path)` context manager.
   - Automatically enables WAL journal mode (`PRAGMA journal_mode = WAL`) and Foreign Keys (`PRAGMA foreign_keys = ON`).

3. **Repository Operations (`database/repository.py`)**:
   - `upsert_player(conn, player_name)`
   - `upsert_mob(conn, mob_id, mob_name, battle_url)`
   - `save_mob_damage_records(conn, mob)`
   - `get_top_players_by_total_damage(conn, limit)`

---

## Architectural Rules for `database`

- **Rule 3 ("Schema follows data")**: Database schema maps directly to domain models defined in Phase 3 (`dungeon/models.py`).
- **Rule 5 ("Defer abstractions")**: Standard library `sqlite3` is used with parameterized SQL queries to prevent SQL injection. No heavy ORMs are introduced prematurely.
- **Dependency Scope**: `database` depends on `core` (for configuration) and `dungeon` (for data model types).
