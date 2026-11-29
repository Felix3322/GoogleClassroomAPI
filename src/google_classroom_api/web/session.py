"""A signed-in Google browser session, used by the reverse-engineered web clients.

The web clients talk to the same private endpoints as the Google web apps, so
they authenticate the same way a browser does: with the account's cookies.
You supply the cookies; this package never reads a browser profile itself.

Treat the cookies like a password. Anyone who holds them is signed in as you.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import time
from typing import Any, Mapping, Optional, Union

import httpx

from ..errors import ClassroomAPIError, ReauthRequired

XSSI_PREFIX = ")]}'"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class WebProtocolError(ClassroomAPIError):
    """A private endpoint did not answer the way it did when it was captured.

    Google changed something, or the request was rejected. The undocumented
    web protocol carries no compatibility promise, so expect this now and then.
    """


ROTATE_URL = "https://accounts.google.com/RotateCookies"
ROTATE_BODY = '[000,"-0000000000000000000"]'
SESSION_TOKEN = "__Secure-1PSIDTS"
#: How often ``keep_alive`` asks for a fresh token, in seconds.
KEEP_ALIVE_EVERY = 600.0


class WebSession:
    """A signed-in session built from a cookie file.

    Google keeps a browser signed in by handing it a fresh session token
    (``__Secure-1PSIDTS``) every few minutes. :meth:`renew` sends the request
    the browser uses for that. What it achieves depends on where the cookies
    came from (all of it measured, see ``docs/private-classroom-protocol.md``):

    * Cookies **exported from an everyday Chrome** belong to a session bound to
      that device. They stop working about two hours after the export (one
      still worked at 113 minutes and was signed out at 123, another still
      worked at 93 and was signed out at 113), and renewing does not help:
      twelve renewals, ten minutes apart, were all accepted and none issued a
      new token.
    * Cookies written by ``python -m google_classroom_api.login`` belong to an
      ordinary session. Left alone they still worked 19 hours later. Every
      renewal issues a new token, and from then on **only the newest token and
      the one before it are accepted**: a copy that has missed two renewals is
      signed out for good. A renewal too soon after the last one (refused 24
      seconds after it, issued 57 seconds after it) is answered with HTTP 429
      and changes nothing.

    So a renewed session must be saved back, and everything that uses it must
    read the same file: ``keep_alive`` (see :meth:`from_cookie_file`) does both.
    """

    def __init__(
        self,
        cookies: Union[None, Mapping[str, str], http.cookiejar.CookieJar] = None,
        *,
        client: Optional[httpx.Client] = None,
        user_agent: str = DEFAULT_USER_AGENT,
        cookie_file: Optional[str] = None,
        renew_every: Optional[float] = None,
        source_file: Optional[str] = None,
    ) -> None:
        self._client = client or httpx.Client(
            cookies=cookies,
            follow_redirects=True,
            timeout=30.0,
            headers={"User-Agent": user_agent},
        )
        self._cookie_file = cookie_file                  # where renewed cookies are saved (None: nowhere)
        self._source_file = source_file or cookie_file   # the file whose changes are followed
        self._renew_every = renew_every
        self._last_renewal = time.monotonic()
        self._retry_renewal_at = 0.0
        self._file_seen = self._file_time()

    @classmethod
    def from_cookie_file(cls, path: str, *, save_back: bool = False, keep_alive: bool = False,
                         **kwargs: Any) -> "WebSession":
        """Load cookies from a Netscape ``cookies.txt`` file.

        With ``save_back`` the file is rewritten whenever :meth:`renew` is
        called, so the newest token is always the one on disk.

        ``keep_alive=True`` is ``save_back`` plus a renewal whenever the file
        has not been renewed for :data:`KEEP_ALIVE_EVERY` seconds, checked
        before each request. The time of the last renewal is the file's own
        modification time, so it also works for a script that runs for a few
        seconds every now and then, and for several processes sharing one
        file (each picks up the token another one saved).
        """
        jar = http.cookiejar.MozillaCookieJar(path)
        jar.load(ignore_discard=True, ignore_expires=True)
        if keep_alive:
            save_back = True
            kwargs.setdefault("renew_every", KEEP_ALIVE_EVERY)
        return cls(jar, cookie_file=path if save_back else None, source_file=path, **kwargs)

    # --- keeping the session alive ------------------------------------------------

    def _token(self) -> Optional[str]:
        for cookie in self._client.cookies.jar:
            if cookie.name == SESSION_TOKEN and cookie.domain.endswith("google.com"):
                return cookie.value
        return None

    def renew(self) -> bool:
        """Ask Google for a fresh session token, as the browser does, and save the cookies.

        Returns True when a new ``__Secure-1PSIDTS`` came back. False means the
        token in hand is still the one to use: the session was renewed
        moments ago (Google answers 429), or it is a device-bound export, which
        is never given a new one. Raises :class:`ReauthRequired`
        when the token is no longer accepted (it has missed two renewals, or
        the account was signed out).

        After a True, older copies of these cookies survive one more renewal
        and no longer: keep the file this session saves to as the only source.
        """
        before = self._token()
        response = self._client.post(ROTATE_URL, content=ROTATE_BODY,
                                     headers={"Content-Type": "application/json"})
        self._last_renewal = time.monotonic()
        if response.status_code == 401:
            raise ReauthRequired("Google refused to renew the session; sign in again to get fresh cookies")
        if response.status_code == 429:      # renewed moments ago, by us or by another holder of the session
            self.save()                      # still marks the file as just renewed, so nobody retries at once
            return False
        if response.status_code != 200:
            raise WebProtocolError(f"RotateCookies answered HTTP {response.status_code}")
        self.save()
        after = self._token()
        return after is not None and after != before

    def save(self) -> None:
        """Write the current cookies back to the cookie file, if one was given."""
        jar = self._client.cookies.jar
        if not self._cookie_file or not isinstance(jar, http.cookiejar.MozillaCookieJar):
            return
        temporary = f"{self._cookie_file}.{os.getpid()}.tmp"
        jar.save(temporary, ignore_discard=True, ignore_expires=True)
        for attempt in range(40):
            try:
                os.replace(temporary, self._cookie_file)
                break
            except PermissionError:     # Windows: another process has the file open this instant
                if attempt == 39:
                    raise
                time.sleep(0.05)
        self._file_seen = self._file_time()

    def _file_time(self) -> Optional[float]:
        """When the cookie file was last written (by this process or another), if there is one."""
        if not self._source_file:
            return None
        try:
            return os.path.getmtime(self._source_file)
        except OSError:
            return None

    def _reload_if_newer(self) -> bool:
        """Take over the cookies another process saved to the file since we last looked."""
        written = self._file_time()
        jar = self._client.cookies.jar
        if written is None or written == self._file_seen or not isinstance(jar, http.cookiejar.MozillaCookieJar):
            return False
        try:
            jar.load(self._source_file, ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            return False                # caught mid-write or unreadable: keep what we have
        self._file_seen = written
        return True

    def _renewal_turn(self) -> Optional[str]:
        """Take the turn to renew among the processes sharing the file; None when another has it."""
        lock = f"{self._cookie_file}.lock"
        for _ in range(2):
            try:
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return lock
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(lock) < 120:
                        return None
                    os.remove(lock)     # left behind by a process that died while renewing
                except OSError:
                    return None
            except OSError:
                return None
        return None

    def _renew_if_due(self) -> None:
        if self._renew_every is None or time.monotonic() < self._retry_renewal_at:
            return
        # With a file to save to, its modification time is the time of the last renewal by
        # anyone; without one, only this process's own renewals count.
        written = self._file_time() if self._cookie_file else None
        idle = time.time() - written if written is not None else time.monotonic() - self._last_renewal
        if idle < self._renew_every:
            return
        lock = self._renewal_turn() if self._cookie_file else ""
        if lock is None:
            return                      # another process is renewing; its cookies are picked up from the file
        try:
            self.renew()
        except ReauthRequired:
            raise
        except (httpx.HTTPError, WebProtocolError, OSError):
            self._retry_renewal_at = time.monotonic() + 60   # a failed renewal must not block the real request
        finally:
            if lock:
                try:
                    os.remove(lock)
                except OSError:
                    pass

    # --- requests -----------------------------------------------------------------

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self._reload_if_newer()
        self._renew_if_due()
        response = self._client.request(method, url, **kwargs)
        if response.url.host == "accounts.google.com" and self._reload_if_newer():
            response = self._client.request(method, url, **kwargs)   # the file was renewed meanwhile
        if response.url.host == "accounts.google.com":
            raise ReauthRequired("the Google web session has expired; sign in again and refresh the cookies")
        return response

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)


def strip_xssi(text: str) -> str:
    """Drop the ``)]}'`` line Google puts in front of JSON answers."""
    stripped = text.lstrip()
    if stripped.startswith(XSSI_PREFIX):
        stripped = stripped[len(XSSI_PREFIX):]
    return stripped.lstrip()


def js_value(html: str, marker: str, opener: str) -> Any:
    """Parse the JSON value that follows ``marker`` in a page's inline script."""
    at = html.find(marker)
    if at < 0:
        raise WebProtocolError(f"{marker!r} not found in the page")
    start = html.find(opener, at + len(marker))
    if start < 0:
        raise WebProtocolError(f"no value after {marker!r}")
    try:
        value, _ = json.JSONDecoder().raw_decode(html, start)
    except ValueError as exc:
        raise WebProtocolError(f"cannot parse the value after {marker!r}: {exc}") from exc
    return value
