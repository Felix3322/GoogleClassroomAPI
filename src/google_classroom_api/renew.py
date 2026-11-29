"""Keep a cookie file signed in without a browser.

    python -m google_classroom_api.renew cookies.txt              # once
    python -m google_classroom_api.renew cookies.txt --every 10   # stay running, every 10 minutes

Each run asks Google for a fresh session token the way a browser does, writes
the cookies back to the file and checks that Classroom still answers as signed
in. Run it once from a scheduler (cron, Task Scheduler) or leave it running
with ``--every``; a program that uses the library all the time can pass
``keep_alive=True`` to ``Classroom.from_cookie_file`` instead and needs neither.

This is for cookies written by ``python -m google_classroom_api.login``.
Cookies exported from an everyday Chrome are bound to that device: the request
is accepted but no new token is ever issued, and they stop working about two
hours after the export whatever is done here.

Once a file has been renewed, only its newest token and the one before it are
accepted (measured): a copy of the file made earlier stops working after the
second renewal. Keep one file and let everything read that one.

Exit status: 0 signed in, 1 signed out (sign in again), 2 could not tell
(network trouble or an unexpected answer).
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Callable, Optional

import httpx

from .errors import ReauthRequired
from .web.session import WebProtocolError, WebSession

CHECK_URL = "https://classroom.google.com/"


def renew_once(cookie_file: str) -> bool:
    """Renew the session in ``cookie_file`` and save it back.

    Returns True when Google issued a new token, False when the current one is
    still the newest. Raises :class:`ReauthRequired` when the session is signed
    out — at the renewal or at the check against Classroom that follows.
    """
    session = WebSession.from_cookie_file(cookie_file, save_back=True)
    issued = session.renew()
    session.get(CHECK_URL)          # raises ReauthRequired when Classroom bounces to the sign-in page
    session.save()
    return issued


def main(argv: Optional[list[str]] = None, *, say: Callable[[str], None] = print,
         sleep: Callable[[float], None] = time.sleep) -> int:
    parser = argparse.ArgumentParser(prog="python -m google_classroom_api.renew",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("cookie_file", help="Netscape cookies.txt to renew in place")
    parser.add_argument("--every", type=float, metavar="MINUTES",
                        help="keep running and renew every MINUTES (default: renew once and exit)")
    args = parser.parse_args(argv)
    while True:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            issued = renew_once(args.cookie_file)
            say(f"{stamp}  signed in; " + ("new token saved" if issued else "the token on file is still the newest"))
            status = 0
        except ReauthRequired:
            say(f"{stamp}  signed out: sign in again (python -m google_classroom_api.login {args.cookie_file})")
            return 1
        except (httpx.HTTPError, WebProtocolError, OSError) as exc:
            say(f"{stamp}  could not renew: {type(exc).__name__}: {exc}")
            status = 2
        if args.every is None:
            return status
        sleep(args.every * 60)


if __name__ == "__main__":
    sys.exit(main())
