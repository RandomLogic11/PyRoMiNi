# Strike System Module (`strike/`)

## Responsibility & Boundaries

The `strike` module provides **guild member strike management** for slacking members, enabling administrators and officers to issue, list, and revoke member strike warnings.

### Key Capabilities
1. **Strike Manager (`strike/manager.py`)**:
   - `issue_member_strike(conn, player_name, reason, issued_by)`: Issues strike warnings.
   - `revoke_member_strike(conn, strike_id)`: Removes strike records by ID.
   - `list_member_strikes(conn, player_name)`: Returns active strikes for a member or all guild members.

---

## Architectural Rules for `strike`

- **Dependency Scope**: `strike` depends on `core` and `database`. It delegates SQL transactions directly to `database/repository.py`.
