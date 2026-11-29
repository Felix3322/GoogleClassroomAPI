"""Sign in by hand once, in a browser window of its own, and keep the cookies.

    python -m google_classroom_api.login cookies.txt

A window opens on Google's sign-in page. You sign in yourself (password, second
factor — this program never sees or types them) and close the window. The
cookies of that session are then written to ``cookies.txt``.

Why not simply export the cookies of the browser you use every day? Chrome
binds a Google session to the device ("Device Bound Session Credentials"):
the short-lived session token can only be renewed with a key that never leaves
the machine's security chip, so cookies copied out of it stop working after
about two hours and cannot be renewed (measured, see the README). The window
opened here uses a separate profile with that binding switched off, so the
session is an ordinary cookie session.

A browser is needed for this one sign-in only. Chrome, Chromium and Brave are
looked for, in that order; another Chromium-family browser is used only when
its path is given with ``--browser``. The cookies are read through the
browser's own DevTools protocol, with nothing but the standard library.

Before anything is written the cookies are tried against Classroom. That
matters when the command is run a second time: once a cookie file has been
renewed outside the browser (``keep_alive``, ``google_classroom_api.renew``),
the profile's own copy of the session is out of date and signed out
(measured), and it must not replace the file that still works. Sign in again
in the window in that case.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
from typing import Any, Iterable, Optional

LOGIN_URL = "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fclassroom.google.com%2F"
CHECK_URL = "https://classroom.google.com/"

#: Chromium features that bind a session to the device; both spellings are passed, a browser
#: ignores the names it does not know.
BINDING_FEATURES = ("DeviceBoundSessions", "EnableBoundSessionCredentials")

_CANDIDATES = (
    # Windows
    r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
    r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
    r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
    r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe",
    # macOS
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
)
_ON_PATH = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave-browser")


class LoginError(RuntimeError):
    """The sign-in helper could not do its job (no browser, no cookies, …)."""


def find_browser() -> str:
    """The first Chromium-family browser found on this machine."""
    for candidate in _CANDIDATES:
        path = os.path.expandvars(candidate)
        if os.path.isfile(path):
            return path
    for name in _ON_PATH:
        path = shutil.which(name)
        if path:
            return path
    raise LoginError("no Chrome, Chromium or Brave found; pass the browser's path with --browser")


def _common_flags(profile_dir: str) -> list[str]:
    # allow-browser-signin=false: signing in to Google on the web must not sign the browser itself in.
    return [f"--user-data-dir={profile_dir}", "--no-first-run", "--no-default-browser-check",
            "--disable-background-mode", "--allow-browser-signin=false",
            "--disable-features=" + ",".join(BINDING_FEATURES)]


def profile_in_use(profile_dir: str) -> bool:
    """Whether a browser is running on this profile.

    Chromium keeps ``lockfile`` (Windows) or ``SingletonLock`` (elsewhere) in the
    profile folder for as long as it runs. Waiting for the process that was
    started is not reliable: a browser may hand over to another process, and
    the first one then returns at once.
    """
    return any(os.path.lexists(os.path.join(profile_dir, name)) for name in ("lockfile", "SingletonLock"))


def wait_until_closed(profile_dir: str, *, appear_timeout: float = 60.0) -> None:
    """Block until the browser on this profile has started and has been closed again."""
    deadline = time.monotonic() + appear_timeout
    while not profile_in_use(profile_dir) and time.monotonic() < deadline:
        time.sleep(0.5)
    while profile_in_use(profile_dir):
        time.sleep(1)
    time.sleep(1)


# --- the smallest DevTools client that can read the cookies ---------------------------------

class _DevTools:
    """One WebSocket connection to a browser's DevTools endpoint (RFC 6455, text frames)."""

    def __init__(self, port: int, path: str) -> None:
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self._sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                            "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise LoginError("the browser closed the DevTools connection")
            head += chunk
        status, _, rest = head.partition(b"\r\n\r\n")
        if b" 101 " not in status.split(b"\r\n", 1)[0]:
            raise LoginError("the browser refused the DevTools connection")
        self._buffer = rest
        self._next_id = 0

    def _read(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise LoginError("the browser closed the DevTools connection")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def _send(self, text: str, opcode: int = 1) -> None:
        payload = text.encode()
        mask = os.urandom(4)
        head = bytearray([0x80 | opcode])
        if len(payload) < 126:
            head.append(0x80 | len(payload))
        elif len(payload) < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", len(payload))
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", len(payload))
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        self._sock.sendall(bytes(head) + mask + masked)

    def _receive(self) -> str:
        parts = []
        while True:
            first, second = self._read(2)
            opcode, length = first & 0x0F, second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if second & 0x80 else None
            data = self._read(length)
            if mask:
                data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
            if opcode == 8:
                raise LoginError("the browser closed the DevTools connection")
            if opcode == 9:                      # ping
                self._send(data.decode(errors="replace"), opcode=10)
                continue
            if opcode in (0, 1, 2):
                parts.append(data)
                if first & 0x80:
                    return b"".join(parts).decode()

    def call(self, method: str, params: Optional[dict] = None) -> Any:
        self._next_id += 1
        wanted = self._next_id
        self._send(json.dumps({"id": wanted, "method": method, "params": params or {}}))
        while True:
            message = json.loads(self._receive())
            if message.get("id") == wanted:
                if "error" in message:
                    raise LoginError(f"{method} failed: {message['error'].get('message')}")
                return message.get("result", {})

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


# --- cookies ----------------------------------------------------------------------------------

def netscape_lines(cookies: Iterable[dict]) -> str:
    """Cookies as DevTools reports them, in the Netscape ``cookies.txt`` format."""
    lines = ["# Netscape HTTP Cookie File",
             "# Written by google_classroom_api.login. This is the account's full sign-in state:",
             "# treat it like a password."]
    for cookie in cookies:
        domain = cookie.get("domain", "")
        expires = cookie.get("expires", -1)
        lines.append("\t".join([
            domain, "TRUE" if domain.startswith(".") else "FALSE", cookie.get("path") or "/",
            "TRUE" if cookie.get("secure") else "FALSE",
            "0" if cookie.get("session") or expires is None or expires < 0 else str(int(expires)),
            cookie.get("name", ""), cookie.get("value", "")]))
    return "\n".join(lines) + "\n"


def _is_google(cookie: dict) -> bool:
    domain = cookie.get("domain", "").lstrip(".")
    return domain == "google.com" or domain.endswith(".google.com")


def read_cookies(browser: str, profile_dir: str, *, timeout: float = 60.0) -> list[dict]:
    """Start the browser without a window on ``profile_dir`` and read its Google cookies."""
    port_file = os.path.join(profile_dir, "DevToolsActivePort")
    if profile_in_use(profile_dir):
        raise LoginError("a browser window of this profile is still open; close it first")
    if os.path.exists(port_file):
        os.remove(port_file)
    process = subprocess.Popen([browser, *_common_flags(profile_dir), "--headless=new",
                                "--remote-debugging-port=0", "about:blank"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + timeout
        while not os.path.exists(port_file):
            if time.monotonic() > deadline:
                raise LoginError("the browser did not open its DevTools port "
                                 "(is another window of this profile still open?)")
            time.sleep(0.2)
        time.sleep(0.3)
        with open(port_file, encoding="utf-8") as handle:
            port, path = handle.read().split("\n")[:2]
        devtools = _DevTools(int(port), path.strip())
        try:
            cookies = devtools.call("Storage.getCookies").get("cookies", [])
            try:
                devtools.call("Browser.close")
            except LoginError:
                pass
        finally:
            devtools.close()
    finally:
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
        deadline = time.monotonic() + 15
        while profile_in_use(profile_dir) and time.monotonic() < deadline:
            time.sleep(0.3)
    return [cookie for cookie in cookies if _is_google(cookie)]


def save_cookies(cookies: list[dict], cookie_file: str) -> None:
    temporary = cookie_file + ".tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(netscape_lines(cookies))
    os.replace(temporary, cookie_file)


def save_if_signed_in(cookies: list[dict], cookie_file: str) -> None:
    """Write the cookies, unless Classroom does not accept them as signed in.

    The cookies go to a temporary file first and are tried from there, so a
    file that is in use is only ever replaced by cookies that work.
    """
    import httpx

    from .errors import ReauthRequired
    from .web.session import WebSession
    names = {cookie.get("name") for cookie in cookies}
    if "__Secure-1PSID" not in names:      # the session cookie every signed-in Google session has
        raise LoginError("the window was closed without a completed Google sign-in; nothing was written")
    candidate = cookie_file + ".new"
    save_cookies(cookies, candidate)
    try:
        WebSession.from_cookie_file(candidate).get(CHECK_URL)
    except ReauthRequired:
        os.remove(candidate)
        raise LoginError("the browser profile is not signed in to Google (any more); nothing was written. "
                         "Run the command again and sign in in the window.") from None
    except httpx.HTTPError as exc:
        os.remove(candidate)
        raise LoginError(f"could not check the sign-in ({type(exc).__name__}); nothing was written. "
                         "Run the command again with --read-only when the network is back.") from None
    os.replace(candidate, cookie_file)


def sign_in(cookie_file: str, *, browser: Optional[str] = None, profile_dir: Optional[str] = None,
            url: str = LOGIN_URL, say: Any = print) -> int:
    """Open the sign-in window, wait until it is closed, write the cookies. Returns their number.

    ``profile_dir`` is where the browser keeps this session; by default a folder
    next to the cookie file (``<cookie file>.profile``). Keep it and a later
    sign-in starts already signed in; delete it to sign out for good.
    """
    browser = browser or find_browser()
    profile_dir = os.path.abspath(profile_dir or cookie_file + ".profile")
    os.makedirs(profile_dir, exist_ok=True)
    if profile_in_use(profile_dir):
        say("A window of this profile is already open. Sign in to Google in it, wait for Classroom "
            "to appear, then close the window.")
    else:
        say(f"Opening {os.path.basename(browser)}. Sign in to Google in that window, wait for Classroom "
            "to appear, then close the window.")
        subprocess.Popen([browser, *_common_flags(profile_dir), "--new-window", url],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_until_closed(profile_dir)
    cookies = read_cookies(browser, profile_dir)
    save_if_signed_in(cookies, cookie_file)
    say(f"{len(cookies)} cookies written to {cookie_file}.")
    return len(cookies)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m google_classroom_api.login", description=__doc__.split("\n\n")[0])
    parser.add_argument("cookie_file", help="where to write the cookies (Netscape cookies.txt)")
    parser.add_argument("--browser", help="path of a Chromium-family browser (default: the first one found)")
    parser.add_argument("--profile", help="folder for the browser profile (default: <cookie_file>.profile)")
    parser.add_argument("--read-only", action="store_true",
                        help="do not open a window; just write the cookies of the existing profile again")
    args = parser.parse_args(argv)
    try:
        if args.read_only:
            browser = args.browser or find_browser()
            cookies = read_cookies(browser, os.path.abspath(args.profile or args.cookie_file + ".profile"))
            save_if_signed_in(cookies, args.cookie_file)
            print(f"{len(cookies)} cookies written to {args.cookie_file}.")
        else:
            sign_in(args.cookie_file, browser=args.browser, profile_dir=args.profile)
    except LoginError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
