"""HTTP Session wrapper and network transport engine for Ishmael.

Wraps `requests.Session` to centralize header management, timeout enforcement,
session cookie persistence, and status code error handling.
"""

import importlib
import logging
from typing import Any, Dict, Optional, Self
from urllib.parse import urljoin

from core.config import Config


class AuthError(Exception):
    """Base exception for all authentication and session errors."""

    pass


class SessionExpiredError(AuthError):
    """Raised when target site session cookies are invalid or expired."""

    pass


class HTTPFetchError(AuthError):
    """Raised when HTTP network transport, timeout, or 4xx/5xx status failures occur."""

    pass


# Dynamic import of requests to handle environments where requests is not yet installed
try:
    _requests_mod: Any = importlib.import_module("requests")
    HAS_REQUESTS = True
except ImportError:
    _requests_mod = None
    HAS_REQUESTS = False


class GuildSession:
    """Centralized HTTP session wrapper around `requests.Session`.

    Enforces configurable timeouts, user-agent headers, unified status code checking,
    and persistent session cookies.
    """

    def __init__(self, config: Config, logger: logging.Logger) -> None:
        """Initializes GuildSession with application configuration and logger.

        Args:
            config: Validated application Config dataclass.
            logger: Configured system Logger instance.

        Raises:
            HTTPFetchError: If third-party `requests` library is not installed.
        """
        if not HAS_REQUESTS or _requests_mod is None:
            raise HTTPFetchError(
                "Third-party library 'requests' is not installed. "
                "Please run: pip install requests"
            )

        self._config = config
        self._logger = logger
        self._session = _requests_mod.Session()
        self._session.verify = False

        # Suppress urllib3 InsecureRequestWarning for SSL verification fallbacks
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass

        # Set standard headers
        self._session.headers.update({"User-Agent": config.http.user_agent})


        import os

        # Check raw cookie string (e.g. "demon=12345; demontemp=abcdef...")
        raw_cookie_str = os.getenv("RAW_COOKIES", "").strip()
        if raw_cookie_str:
            for pair in raw_cookie_str.split(";"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    self.set_session_cookie(k.strip(), v.strip())
            self._logger.info("Loaded RAW_COOKIES string into GuildSession.")

        # Check individual site cookies: demon, demontemp, cf_clearance
        demon = os.getenv("COOKIE_DEMON", "").strip()
        demontemp = os.getenv("COOKIE_DEMONTEMP", "").strip()
        cf_clearance = os.getenv("COOKIE_CF_CLEARANCE", "").strip()

        if demon:
            self.set_session_cookie("demon", demon)
        if demontemp:
            self.set_session_cookie("demontemp", demontemp)
        if cf_clearance:
            self.set_session_cookie("cf_clearance", cf_clearance)

        if demon or demontemp or cf_clearance or raw_cookie_str:
            self._logger.info(
                "Loaded target site session cookies into GuildSession (demon: %s, demontemp: %s, cf_clearance: %s).",
                bool(demon),
                bool(demontemp),
                bool(cf_clearance),
            )

        # Fallback: If demontemp is missing or placeholder, attempt credential login from .env or DB
        has_valid_temp = bool(
            (demontemp and demontemp != "your_demontemp_cookie_value_here")
            or "demontemp" in self._session.cookies
        )
        if not has_valid_temp:
            if not self._login_with_env_credentials():
                self._load_fallback_cookies_from_db()

    def _login_with_env_credentials(self) -> bool:
        """Logs into demonicscans.org/signin.php using DEMONIC_EMAIL/DEMONIC_PASSWORD from environment."""
        import os
        from bs4 import BeautifulSoup

        email = (os.getenv("DEMONIC_EMAIL") or os.getenv("Username/Email") or "").strip()
        password = (os.getenv("DEMONIC_PASSWORD") or os.getenv("Pass") or "").strip()
        if not email or not password or email == "your_email_here" or password == "your_password_here":
            return False

        try:
            signin_url = urljoin(self._config.http.base_url, "signin.php")
            resp = self._session.get(signin_url, timeout=self._config.http.timeout_seconds, verify=False)
            soup = BeautifulSoup(resp.text, "html.parser")
            form = soup.find("form")
            payload: Dict[str, str] = {}
            if form:
                for inp in form.find_all("input"):
                    name = inp.get("name")
                    if name:
                        payload[str(name)] = str(inp.get("value") or "")
            payload["email"] = email
            payload["password"] = password
            payload.setdefault("submit", "Sign In")

            self._session.post(
                signin_url,
                data=payload,
                headers={"Referer": signin_url},
                timeout=self._config.http.timeout_seconds,
                allow_redirects=True,
                verify=False,
            )
            if self._session.cookies.get("demon") and self._session.cookies.get("demontemp"):
                self._logger.info("Authenticated GuildSession via DEMONIC_EMAIL/DEMONIC_PASSWORD.")
                return True
        except Exception as exc:
            self._logger.warning("Credential login via signin.php failed: %s", exc)
        return False

    def _load_fallback_cookies_from_db(self) -> bool:
        """Attempts to load live session cookies (including cf_clearance) from the database."""
        try:
            db_path = getattr(getattr(self._config, "database", None), "db_path", "data/pyro.db")
            import json
            import sqlite3
            try:
                from farming.crypto import decrypt_secret, encrypt_secret  # type: ignore
            except ImportError:
                return False

            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT discord_id, ign, encrypted_cookies 
                    FROM boss_farm_accounts 
                    WHERE is_active = 1 AND encrypted_cookies IS NOT NULL AND encrypted_cookies != ''
                    ORDER BY (discord_id = '770622164621721611') DESC;
                    """
                )
                rows = cursor.fetchall()
                for r in rows:
                    raw_json = decrypt_secret(r["encrypted_cookies"])
                    if not raw_json:
                        continue
                    try:
                        c_dict = json.loads(raw_json)
                    except Exception:
                        continue
                    if c_dict.get("demon") and c_dict.get("demontemp"):
                        self.set_session_cookie("demon", str(c_dict["demon"]).strip())
                        self.set_session_cookie("demontemp", str(c_dict["demontemp"]).strip())
                        if c_dict.get("cf_clearance"):
                            self.set_session_cookie("cf_clearance", str(c_dict["cf_clearance"]).strip())
                        self._logger.info(
                            "Loaded session cookies for %s (Discord: %s, has_cf: %s) from database.",
                            r["ign"],
                            r["discord_id"],
                            bool(c_dict.get("cf_clearance")),
                        )
                        return True

                # Secondary pass: attempt credential-based login if cookies are absent or expired
                cursor.execute(
                    """
                    SELECT discord_id, ign, encrypted_username, encrypted_password 
                    FROM boss_farm_accounts 
                    WHERE is_active = 1 AND encrypted_username IS NOT NULL AND encrypted_password IS NOT NULL
                    ORDER BY (discord_id = '770622164621721611') DESC;
                    """
                )
                cred_rows = cursor.fetchall()
                for cr in cred_rows:
                    u = decrypt_secret(cr["encrypted_username"])
                    p = decrypt_secret(cr["encrypted_password"])
                    if u and p:
                        base_u = getattr(getattr(self._config, "http", None), "base_url", "https://demonicscans.org/")
                        login_url = urljoin(base_u, "signin.php")
                        login_resp = self._session.post(
                            login_url,
                            data={"email": u, "password": p, "submit": "Sign In"},
                            timeout=12,
                            allow_redirects=True,
                        )
                        demon_cookie = self._session.cookies.get("demon")
                        temp_cookie = self._session.cookies.get("demontemp")
                        if demon_cookie and temp_cookie:
                            self._logger.info("Successfully authenticated via credentials for %s (%s).", cr["ign"], cr["discord_id"])
                            try:
                                fresh_json = json.dumps({"demon": demon_cookie, "demontemp": temp_cookie})
                                enc_cookies = encrypt_secret(fresh_json)
                                cursor.execute(
                                    "UPDATE boss_farm_accounts SET encrypted_cookies = ? WHERE discord_id = ?;",
                                    (enc_cookies, cr["discord_id"]),
                                )
                                conn.commit()
                            except Exception:
                                pass
                            return True
        except Exception as exc:
            self._logger.debug("Could not load fallback session cookies from database: %s", exc)
        return False



    @property
    def base_url(self) -> str:
        """Returns configured base URL for target site."""
        return self._config.http.base_url

    def set_session_cookie(self, name: str, value: str, domain: Optional[str] = None) -> None:
        """Injects a session cookie into the underlying session store.

        Args:
            name: Cookie key name (e.g., 'PHPSESSID', 'session_id').
            value: Sensitive session token string.
            domain: Optional target domain string.
        """
        kwargs: Dict[str, Any] = {}
        if domain:
            kwargs["domain"] = domain
        self._session.cookies.set(name, value, **kwargs)
        self._logger.debug("Set session cookie '%s' (value masked).", name)

    def fetch_page(
        self,
        url_or_path: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> str:
        """Fetches HTML page or API endpoint content from the target network.

        Args:
            url_or_path: Full absolute URL or relative path (e.g., '/dungeon/overview').
            params: Optional query string parameters dictionary.
            headers: Optional additional request headers dictionary.
            timeout: Optional custom request timeout in seconds.

        Returns:
            Raw response text string.

        Raises:
            SessionExpiredError: If server returns 401 Unauthorized or 403 Forbidden.
            HTTPFetchError: If network request times out or returns 4xx/5xx HTTP errors.
        """
        # Resolve full URL if relative path is provided
        if url_or_path.startswith("http://") or url_or_path.startswith("https://"):
            full_url = url_or_path
        else:
            full_url = urljoin(self._config.http.base_url, url_or_path)

        req_timeout = timeout if (timeout is not None and timeout > 0) else self._config.http.timeout_seconds
        self._logger.info("Fetching HTTP GET '%s' (timeout=%ds)...", full_url, req_timeout)

        try:
            response = self._session.get(
                full_url,
                params=params,
                headers=headers,
                timeout=req_timeout,
                verify=False,
            )


            # Check status codes
            if response.status_code == 403 and "still sealed" in response.text.lower():
                self._logger.debug("Dungeon location route is still sealed: %s", full_url)
                return response.text

            if response.status_code in (401, 403):
                cf_ray = response.headers.get("cf-ray", "")
                is_cf = bool(
                    cf_ray
                    or "cloudflare" in response.text.lower()
                    or "just a moment" in response.text.lower()
                    or "attention required" in response.text.lower()
                    or "turnstile" in response.text.lower()
                )
                if is_cf:
                    self._logger.error(
                        "HTTP %d Cloudflare WAF Block on '%s' (CF-Ray: %s). "
                        "Cloudflare rejected the request because this host's IP (e.g. KataBump datacenter) "
                        "does not match the cf_clearance token IP or is being issued a bot challenge.",
                        response.status_code,
                        full_url,
                        cf_ray or "N/A",
                    )
                    raise SessionExpiredError(
                        f"Cloudflare WAF IP Block (HTTP {response.status_code}, CF-Ray: {cf_ray or 'N/A'}). "
                        "The cloud server's datacenter IP address was challenged/blocked by Cloudflare. "
                        "Session cookies ('demon'/'demontemp') are valid, but Cloudflare is intercepting the connection."
                    )
                else:
                    self._logger.warning(
                        "HTTP %d Unauthorized fetching '%s'. Attempting session re-login...",
                        response.status_code,
                        full_url,
                    )
                    if self._login_with_env_credentials() or self._load_fallback_cookies_from_db():
                        retry_resp = self._session.get(
                            full_url,
                            params=params,
                            headers=headers,
                            timeout=req_timeout,
                            verify=False,
                        )
                        if retry_resp.status_code == 200:
                            self._logger.info(
                                "Successfully fetched '%s' on re-login retry (Status %d, %d bytes).",
                                full_url, retry_resp.status_code, len(retry_resp.text),
                            )
                            return retry_resp.text
                    self._logger.error(
                        "HTTP %d Unauthorized fetching '%s'. Game session cookie ('demon'/'demontemp') may be expired.",
                        response.status_code,
                        full_url,
                    )
                    raise SessionExpiredError(
                        f"Session expired or unauthorized (HTTP {response.status_code}). "
                        "Please check your .env credentials."
                    )

            if response.status_code >= 400:
                self._logger.error(
                    "HTTP %d error fetching '%s'.",
                    response.status_code,
                    full_url,
                )
                raise HTTPFetchError(
                    f"HTTP {response.status_code} server error fetching '{full_url}'."
                )

            # Detect DemonicScans unauthenticated HTTP 200 "Access denied." response or redirect to signin.php
            clean_text = response.text.strip().lower()
            is_unauth = (
                ("access denied" in clean_text and len(clean_text) < 100)
                or "signin.php" in clean_text
                or "demonic scans - sign in" in clean_text
                or 'action="signin.php"' in clean_text
                or "please sign in" in clean_text
                or str(response.url).endswith("signin.php")
            )
            if is_unauth:
                self._logger.warning(
                    "HTTP 200 unauthenticated/signin response for '%s'. Attempting to reload session cookies from database...",
                    full_url,
                )
                if self._login_with_env_credentials() or self._load_fallback_cookies_from_db():
                    retry_resp = self._session.get(
                        full_url,
                        params=params,
                        headers=headers,
                        timeout=req_timeout,
                        verify=False,
                    )
                    retry_clean = retry_resp.text.strip().lower()
                    retry_unauth = (
                        ("access denied" in retry_clean and len(retry_clean) < 100)
                        or "signin.php" in retry_clean
                        or "demonic scans - sign in" in retry_clean
                        or 'action="signin.php"' in retry_clean
                        or "please sign in" in retry_clean
                        or str(retry_resp.url).endswith("signin.php")
                    )
                    if retry_resp.status_code == 200 and not retry_unauth:
                        self._logger.info(
                            "Successfully fetched '%s' on cookie reload retry (Status %d, %d bytes).",
                            full_url, retry_resp.status_code, len(retry_resp.text),
                        )
                        return retry_resp.text

                self._logger.error(
                    "HTTP 200 unauthenticated sign-in response received for '%s'. Game session cookies are invalid, expired, or unauthorized.",
                    full_url,
                )
                raise SessionExpiredError(
                    f"Target site returned unauthenticated sign-in page or 'Access denied.' for '{full_url}'. "
                    "Game session cookies are invalid, expired, or unauthorized."
                )

            self._logger.info(
                "Successfully fetched '%s' (Status %d, %d bytes).",
                full_url,
                response.status_code,
                len(response.text),
            )
            return response.text

        except _requests_mod.exceptions.Timeout as exc:
            self._logger.error("HTTP request timeout after %ds for '%s'.", req_timeout, full_url)
            raise HTTPFetchError(
                f"HTTP request timed out after {req_timeout}s for URL '{full_url}'."
            ) from exc
        except _requests_mod.exceptions.RequestException as exc:
            self._logger.error("HTTP transport error fetching '%s': %s", full_url, exc)
            raise HTTPFetchError(f"HTTP transport error: {exc}") from exc

    def post(
        self,
        url_or_path: str,
        data: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> Any:
        """Executes an HTTP POST request to target network.

        Args:
            url_or_path: Full absolute URL or relative path.
            data: Optional form-encoded dictionary or payload.
            json: Optional JSON serializable dictionary.
            headers: Optional request headers.
            timeout: Optional custom timeout in seconds.

        Returns:
            requests.Response object.

        Raises:
            SessionExpiredError: If server returns 401 Unauthorized or 403 Forbidden.
            HTTPFetchError: If network request times out or returns HTTP errors.
        """
        if url_or_path.startswith("http://") or url_or_path.startswith("https://"):
            full_url = url_or_path
        else:
            full_url = urljoin(self._config.http.base_url, url_or_path)

        req_timeout = timeout if (timeout is not None and timeout > 0) else self._config.http.timeout_seconds
        self._logger.info("Executing HTTP POST '%s' (timeout=%ds)...", full_url, req_timeout)

        try:
            response = self._session.post(
                full_url,
                data=data,
                json=json,
                headers=headers,
                timeout=req_timeout,
                verify=False,
            )

            if response.status_code in (401, 403):
                self._logger.warning("HTTP %d Unauthorized posting to '%s'. Attempting re-login...", response.status_code, full_url)
                if self._login_with_env_credentials() or self._load_fallback_cookies_from_db():
                    response = self._session.post(
                        full_url,
                        data=data,
                        json=json,
                        headers=headers,
                        timeout=req_timeout,
                        verify=False,
                    )
                if response.status_code in (401, 403):
                    self._logger.error("HTTP %d Unauthorized posting to '%s'.", response.status_code, full_url)
                    raise SessionExpiredError(f"Session expired or unauthorized (HTTP {response.status_code}).")

            if response.status_code >= 500:
                self._logger.error("HTTP %d server error posting to '%s'.", response.status_code, full_url)
                raise HTTPFetchError(f"HTTP {response.status_code} server error posting to '{full_url}'.")

            return response
        except _requests_mod.exceptions.Timeout as exc:
            self._logger.error("HTTP POST timeout after %ds for '%s'.", req_timeout, full_url)
            raise HTTPFetchError(f"HTTP POST timed out after {req_timeout}s for URL '{full_url}'.") from exc
        except _requests_mod.exceptions.RequestException as exc:
            self._logger.error("HTTP POST transport error for '%s': %s", full_url, exc)
            raise HTTPFetchError(f"HTTP POST transport error: {exc}") from exc

    def close(self) -> None:
        """Closes underlying requests Session and releases connection pool resources."""
        self._session.close()
        self._logger.debug("Closed GuildSession connection pool.")

    def __enter__(self) -> Self:
        """Context manager entry point."""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Context manager exit point."""
        self.close()
