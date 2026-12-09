"""Auth & HTTP Session Management Module for Ishmael.

Provides centralized HTTP transport wrappers around `requests.Session` with
configurable timeouts, standard User-Agent headers, cookie persistence, and unified exception handling.
"""

from auth.session import AuthError, GuildSession, HTTPFetchError, SessionExpiredError

__all__ = [
    "AuthError",
    "SessionExpiredError",
    "HTTPFetchError",
    "GuildSession",
]
