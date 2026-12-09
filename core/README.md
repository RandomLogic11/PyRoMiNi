# Core Module (`core/`)

## Responsibility & Boundaries

The `core` module is the **foundational layer** of the Guild Management System (*Ishmael*). 
Every other module in the system depends on `core`, but `core` depends on **nothing else** in the application.

### Key Capabilities
1. **Configuration Management (`core/config.py`)**:
   - Reads version-controlled application settings from `config.yaml`.
   - Reads environment overrides and secrets from `.env`.
   - Enforces **Fail-Fast Validation** at startup to prevent misconfigured runs.
   - Exposes strongly typed, immutable dataclasses (`AppConfig`, `LoggingConfig`, `Config`).

2. **Diagnostic Logging (`core/logging_setup.py`)**:
   - Sets up dual output logging (Console stdout + Rotating File Handler).
   - Manages automatic log rotation (`maxBytes`, `backupCount`) in the `logs/` directory to prevent disk exhaustion.

---

## Architectural Rules for `core`

- **Zero Upstream Dependencies**: `core` must never import from `auth`, `parsers`, `database`, `discord_bot`, or any other application feature module.
- **Fail-Fast Exception Guarantee**: Any configuration or initialization failure must raise `ConfigError` with clear diagnostic remediation steps.
- **Immutable State**: Configuration instances returned by `load_config()` are frozen dataclasses. Downstream modules must treat configuration as read-only.
