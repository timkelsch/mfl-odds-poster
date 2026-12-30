"""Helpers for reading the MFL message board in the e2e test.

Pure functions are unit-tested in ``tests/unit/test_mfl_board.py``; the
network calls are only exercised by the e2e test itself.
"""
import datetime as dt
import re

import requests

import post

REQUEST_TIMEOUT_SECONDS = 10
_BR = re.compile(r"<br\s*/?>", re.IGNORECASE)
LOOK_AHEAD_ENV_VAR = "E2E_LOOK_AHEAD_DAYS"


def as_list(value) -> list:
    """Normalize MFL JSON, which collapses one-element arrays to an object.

    Args:
        value: ``None``, a dict, or a list.

    Returns:
        list: Zero or more items.
    """
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def normalize_body(text: str) -> list[str]:
    """Reduce a post body to stripped, non-empty text lines.

    Args:
        text: Body with ``<br>`` and/or newline separators.

    Returns:
        list[str]: Lines for comparison.
    """
    lines = _BR.sub("\n", text).splitlines()
    return [line.strip() for line in lines if line.strip()]


def find_new_thread(threads: list[dict], subject: str, since: dt.datetime) -> dict | None:
    """Return the newest thread with ``subject`` last posted at or after ``since``.

    Args:
        threads: ``messageBoard.thread`` entries.
        subject: Expected subject.
        since: Test start time (timezone-aware).

    Returns:
        dict | None: The thread, or ``None`` if not there yet.
    """
    cutoff = since.timestamp()
    matches = [t for t in threads
               if t.get("subject") == subject and float(t.get("lastPostTime", 0)) >= cutoff]
    return max(matches, key=lambda t: float(t["lastPostTime"]), default=None)


def first_post(thread_export: dict) -> dict:
    """Extract franchise and body of a thread's opening post.

    Args:
        thread_export: JSON from ``TYPE=messageBoardThread``.

    Returns:
        dict: ``{"franchise": ..., "body": ...}``.

    Raises:
        AssertionError: If the export does not have the expected shape.
    """
    posts = as_list((thread_export.get("messageBoardThread") or {}).get("post"))
    assert posts, f"No messageBoardThread posts in export: {str(thread_export)[:300]}"
    opening = posts[0]
    return {"franchise": opening.get("franchise"), "body": opening.get("body", "")}


def threads_since(threads: list[dict], since: dt.datetime) -> list[dict]:
    """Return every thread posted to at or after ``since``, whatever its subject.

    Args:
        threads: ``messageBoard.thread`` entries.
        since: Test start time (timezone-aware).

    Returns:
        list[dict]: New threads; empty when the run posted nothing.
    """
    cutoff = since.timestamp()
    return [t for t in threads if float(t.get("lastPostTime", 0)) >= cutoff]


def gather_event(env: dict) -> dict:
    """Build the gather lambda's invoke event from the e2e environment.

    Args:
        env: Environment mapping. ``E2E_LOOK_AHEAD_DAYS=2`` builds the post
            for the window two days from now (e.g. Monday -> Wednesday).

    Returns:
        dict: ``{}`` or ``{"look_ahead_days": n}``. Never sets ``preview``,
        so e2e runs do not send email.

    Raises:
        ValueError: If ``E2E_LOOK_AHEAD_DAYS`` is not an integer.
    """
    raw = env.get(LOOK_AHEAD_ENV_VAR, "")
    return {"look_ahead_days": int(raw)} if raw else {}


def export(host: str, cookie: str, params: dict) -> dict:
    """Call an authenticated MFL export.

    Args:
        host: League base URL, e.g. ``https://www46.myfantasyleague.com``.
        cookie: ``MFL_USER_ID`` value.
        params: Export query parameters (``TYPE``, ``L``...).

    Returns:
        dict: Parsed JSON.
    """
    response = requests.get(f"{host}/{post.YEAR}/export",
                            params={**params, "JSON": 1},
                            cookies={post.MFL_USER_COOKIE_KEY: cookie},
                            timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()
