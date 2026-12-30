"""Post the subject and body from the gather lambda to the MyFantasyLeague message board."""
import datetime
import json
import logging
import os
import time

import boto3
import requests

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MAX_RETRIES = 3
SLEEP_SECONDS = 3
REQUEST_TIMEOUT_SECONDS = 5
MFL_API_HOST = "https://api.myfantasyleague.com"
ENV_VAR_CONFIG_PARAMETER = "CONFIG_PARAMETER_NAME"
ENV_VAR_LEAGUE_ID = "LEAGUE_ID"
ENV_VAR_FRANCHISE_ID = "FRANCHISE_ID"

MFL_USER_COOKIE_KEY = "MFL_USER_ID"
REQUEST_TYPE = "messageBoard"
API = "import"
THREAD = ""  # "6480193" == test thread


def get_season_year(today: datetime.date | None = None) -> int:
    """Return the NFL season year for a date.

    January and February (playoffs, Super Bowl) belong to the season that
    started the previous autumn, and MFL keys leagues by that season year.

    Args:
        today: Date to evaluate. Defaults to the current local date.

    Returns:
        int: Season year.
    """
    today = today or datetime.date.today()
    return today.year - 1 if today.month < 3 else today.year


YEAR = get_season_year()


def lambda_handler(event: dict, _context: object) -> dict:
    """Log in to MFL and post the subject and body carried in the event.

    Args:
        event: Payload from the gather lambda, ``{"subject": "...", "body": "<html>"}``.
            The gather lambda owns the calendar and decides the subject.
        _context: Lambda context (unused).

    Returns:
        dict: ``statusCode``, the MFL response text and ``league_url``.

    Raises:
        ValueError: If the event lacks a non-empty subject or body.
        KeyError: If ``LEAGUE_ID`` or ``FRANCHISE_ID`` is not set. There is
            deliberately no default, so a misconfigured stack cannot post to
            the prod league.
        RuntimeError: If MFL login, host lookup, or the post itself fails.
    """
    subject = event.get("subject") if isinstance(event, dict) else None
    body = event.get("body") if isinstance(event, dict) else None
    if not isinstance(subject, str) or not subject or not isinstance(body, str) or not body:
        raise ValueError("Event must carry a non-empty 'subject' and 'body' from the gather lambda")

    league_id = get_env_var(ENV_VAR_LEAGUE_ID)
    franchise_id = get_env_var(ENV_VAR_FRANCHISE_ID)
    logger.info("Posting '%s' to league %s as franchise %s", subject, league_id, franchise_id)

    cookie = login()
    host = get_host(league_id)

    query_object = build_query_object(REQUEST_TYPE, league_id, franchise_id, THREAD, subject, body)
    response = build_http_get_request(f"{host}/{YEAR}/{API}", cookie, query_object)
    return {"statusCode": response.status_code, "body": response.text,
            "league_url": f"{host}/{YEAR}/home/{league_id}"}


def build_query_object(request_type: str, league_id: str, franchise_id: str,
                       thread: str, subject: str, body: str) -> dict:
    """Build the MFL ``import`` query parameters for a message-board post.

    Args:
        request_type: MFL import TYPE, e.g. ``messageBoard``.
        league_id: MFL league id.
        franchise_id: Posting franchise id.
        thread: Existing thread id, or empty string for a new thread.
        subject: Post subject.
        body: Post body (HTML ``<br>`` line breaks).

    Returns:
        dict: Query parameters.
    """
    return {
        "TYPE": request_type,
        "L": league_id,
        "FRANCHISE_ID": franchise_id,
        "THREAD": thread,
        "SUBJECT": subject,
        "BODY": body,
        "JSON": 1
    }


def get_config(key: str) -> str:
    """Read one key from the JSON SecureString named in ``CONFIG_PARAMETER_NAME``.

    Args:
        key: Key inside the JSON parameter value.

    Returns:
        str: The value. Never log it.

    Raises:
        KeyError: If ``CONFIG_PARAMETER_NAME`` is unset or ``key`` is missing.
        botocore.exceptions.ClientError: If the parameter cannot be read.
    """
    parameter_name = get_env_var(ENV_VAR_CONFIG_PARAMETER)
    response = boto3.client("ssm").get_parameter(Name=parameter_name, WithDecryption=True)
    return json.loads(response["Parameter"]["Value"])[key]


def get_env_var(var_name: str) -> str:
    """Read a required environment variable.

    Args:
        var_name: Variable name.

    Returns:
        str: Variable value.

    Raises:
        KeyError: If the variable is not set.
    """
    value = os.environ.get(var_name)
    if value is None:
        raise KeyError(f"Required environment variable {var_name} is not set")
    return value


def login() -> str:
    """Log in to MFL and return the session cookie value.

    Returns:
        str: ``MFL_USER_ID`` cookie value. Never log it.

    Raises:
        RuntimeError: If no attempt yields a 200 with a session cookie.
    """
    username = get_config("mfl-username")
    password = get_config("mfl-password")

    url = f"{MFL_API_HOST}/{YEAR}/login?"
    data = {"USERNAME": username, "PASSWORD": password, "XML": 1}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}

    for attempt in range(1, MAX_RETRIES + 1):
        response = requests.post(url, headers=headers, data=data, timeout=REQUEST_TIMEOUT_SECONDS)
        # Do not log the response body or cookies: they carry the session credential.
        cookie_value = response.cookies.get(MFL_USER_COOKIE_KEY)
        if response.status_code == 200 and cookie_value:
            logger.info("MFL login succeeded on attempt %s", attempt)
            return cookie_value
        logger.error("Login attempt %s failed (HTTP %s, cookie present: %s). Retrying...",
                     attempt, response.status_code, bool(cookie_value))
        time.sleep(SLEEP_SECONDS)

    raise RuntimeError(f"MFL login failed after {MAX_RETRIES} attempts")


def get_host(league_id: str) -> str:
    """Look up the league's API host for the current season.

    MFL leagues live on a numbered host (``https://wwwNN.myfantasyleague.com``)
    that can change between seasons.

    Args:
        league_id: MFL league id.

    Returns:
        str: League base URL.

    Raises:
        RuntimeError: If the league export fails or has no ``baseURL``.
    """
    url = f"{MFL_API_HOST}/{YEAR}/export?TYPE=league&L={league_id}&JSON=1"
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        base_url = response.json()["league"]["baseURL"]
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise RuntimeError(f"Cannot obtain MFL API host for league {league_id}, season {YEAR}") from exc
    if not base_url:
        raise RuntimeError("MFL league export returned an empty baseURL")
    return base_url


def pretty_print_response(response: requests.Response) -> None:
    """Log the interesting parts of an HTTP response.

    Args:
        response: Response to log. Must not be a login response (cookie).
    """
    logger.info("URL: %s", response.url)
    logger.info("Status Code: %s", response.status_code)
    logger.info("Reason: %s", response.reason)
    logger.info("Text: %s", response.text)


def build_http_get_request(base_url: str, cookie: str, query_params: dict) -> requests.Response:
    """Post to the MFL message board, retrying on non-200 responses.

    Args:
        base_url: ``{host}/{year}/import``.
        cookie: ``MFL_USER_ID`` session cookie value.
        query_params: Output of :func:`build_query_object`.

    Returns:
        requests.Response: The successful response.

    Raises:
        RuntimeError: If MFL rejects the post (200 with an ``<error>`` body,
            e.g. "Invalid League ID") or every attempt fails.
    """
    url = f"{base_url}?"
    cookies = {MFL_USER_COOKIE_KEY: cookie}

    for attempt in range(1, MAX_RETRIES + 1):
        response = requests.get(url, cookies=cookies, params=query_params, timeout=REQUEST_TIMEOUT_SECONDS)
        logger.info("***MAIN REQUEST***")
        pretty_print_response(response)

        if response.status_code == 200:
            if "<error>" in response.text:
                raise RuntimeError(f"MFL rejected the post: {response.text.strip()[:200]}")
            return response
        logger.error("Attempt #%s to post to messageBoard failed with status code %s. Retrying...",
                     attempt, response.status_code)
        time.sleep(SLEEP_SECONDS)

    raise RuntimeError(f"Posting to the MFL messageBoard failed after {MAX_RETRIES} attempts")
