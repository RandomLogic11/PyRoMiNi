# Auth & HTTP Session Module (`auth/`)

## Responsibility & Boundaries

The `auth` module provides the **network transport engine** for the Guild Management System (*Ishmael*).
It wraps Python's `requests.Session` inside a managed `GuildSession` object.

### Key Capabilities
1. **Centralized Transport Engine (`auth/session.py`)**:
   - Manages HTTP connection pooling, standard User-Agent headers, and timeout enforcement.
   - Translates raw relative path endpoints (`/dungeon/view`) to full target URLs using `config.http.base_url`.
2. **Session & Cookie State Management**:
   - Manages target site session cookies (`set_session_cookie`).
   - Raises specialized exceptions (`SessionExpiredError`) when HTTP 401/403 status codes indicate expired login credentials.
3. **Unified Exception Hierarchy**:
   - `AuthError` (Base exception)
   - `SessionExpiredError` (Login/cookie expired)
   - `HTTPFetchError` (Timeouts, network failure, 4xx/5xx errors)

---

## Architectural Rules for `auth`

- **Network Transport Only**: `auth` fetches raw HTML/text string data from the network and returns it. **`auth` never parses HTML or extracts domain models.**
- **Enforcing Rule 4 ("Parsers are Pure Functions")**: Parsers in Phase 3+ receive raw HTML strings returned by `GuildSession.fetch_page()`. Parsers never import `requests` or execute network calls themselves.
- **Dependency Scope**: `auth` depends on `core` (for logging and `Config`). Higher-level domain modules (Dungeon parser, Player DB, Ledger) depend on `auth` for network fetching.
