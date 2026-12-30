"""Fetch this week's NFL odds from the-odds-api and hand them to the poster lambda.

This lambda owns the calendar: it decides whether the current Tuesday-to-Monday
window is a Regular-Season Week, a Playoff Round or nothing at all, builds the
subject and the body, and emails the owner when a post that should have gone
out did not. See ``GLOSSARY.md`` for the terms.
"""
import argparse
import io
import json
import logging
import os
from datetime import date, datetime, timedelta
from typing import NamedTuple

import boto3
import pytz
import requests
from dateutil.parser import isoparse

PT_TIME_ZOME = pytz.timezone('US/Pacific')
POSTER_LAMBDA_ARN = "POSTER_LAMBDA_ARN"
ENV_VAR_ALERT_TOPIC = "ALERT_TOPIC_ARN"
# "true" on the prod stack: email the owner whenever a due post fails.
ENV_VAR_NOTIFY_FAILURES = "NOTIFY_FAILURES"
EVENT_LOOK_AHEAD_DAYS = "look_ahead_days"
EVENT_PREVIEW = "preview"

REGULAR_SEASON_WEEKS = 18
# Weeks counted from kickoff. Week 22 is the gap week before the Super Bowl.
PLAYOFF_ROUNDS = {19: "Wild Card", 20: "Divisional", 21: "Conference Championships", 23: "Super Bowl"}
MARKET_NAMES = {"spreads": "spread", "totals": "total"}
SNS_SUBJECT_MAX = 100
REQUEST_TIMEOUT_SECONDS = 10

# https://the-odds-api.com/liveapi/guides/v4/#overview
API_BASE_URL = "https://api.the-odds-api.com/v4/sports/americanfootball_nfl/odds/"
API_PARAMETERS = "?regions=us&markets=spreads,totals&bookmakers=draftkings&apiKey="
ENV_VAR_CONFIG_PARAMETER = "CONFIG_PARAMETER_NAME"
CONFIG_KEY_ODDS_API = "the-odds-api-key"
# checkov:skip=CKV_SECRET_6: not a secret

logging.basicConfig(level=logging.INFO)


def fetch_game_data(source: str) -> list:
    """Load odds JSON from a URL or a local file.

    Args:
        source: ``http(s)://`` URL or a filesystem path.

    Returns:
        list: Parsed the-odds-api game list.

    Raises:
        requests.RequestException: On network errors or non-2xx responses.
        OSError: If the local file cannot be read.
        json.JSONDecodeError: If the local file is not valid JSON.
    """
    if source.startswith("http"):
        response = requests.get(source, timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.json()
    with open(source, "r", encoding="utf-8") as handle:
        return json.load(handle)


def convert_utc_to_pacific_time(utc_time_str: str) -> str:
    """Convert an ISO 8601 UTC timestamp to US Pacific time.

    Args:
        utc_time_str: UTC time string in ISO 8601 format (``Z`` suffix accepted).

    Returns:
        str: Pacific time string in ISO 8601 format.
    """
    utc_time = datetime.fromisoformat(utc_time_str)
    pacific_time = utc_time.astimezone(PT_TIME_ZOME)
    return pacific_time.isoformat()


def adjust_times_zones(games: list) -> list:
    """Rewrite each game's ``commence_time`` from UTC to Pacific, in place.

    Args:
        games: the-odds-api game list.

    Returns:
        list: The same list, mutated.
    """
    for game in games:
        game["commence_time"] = convert_utc_to_pacific_time(game["commence_time"])
    return games


def get_week_start_end(date: datetime, week_start: int = 1) -> tuple[datetime, datetime]:
    """Return the bounds of the NFL week containing ``date``.

    Args:
        date: Any datetime inside the week.
        week_start: ``datetime.weekday()`` value that begins a week
            (0=Monday, 1=Tuesday ... 6=Sunday).

    Returns:
        tuple[datetime, datetime]: Week start (00:00) and end (23:59:59).
    """
    while date.weekday() != week_start:
        date -= timedelta(days=1)

    week_start_date = date.replace(hour=0, minute=0, second=0, microsecond=0)
    week_end_date = (week_start_date + timedelta(days=6)
                     ).replace(hour=23, minute=59, second=59, microsecond=999)

    return week_start_date, week_end_date


class Period(NamedTuple):
    """The Regular-Season Week or Playoff Round a post is for."""

    name: str
    subject: str
    playoff: bool


class NotPostedError(RuntimeError):
    """A post was due but must not go out (e.g. an Unpriced Game in a Playoff Round)."""


def get_season_year(day: date) -> int:
    """Return the NFL season year for a date.

    Args:
        day: Date to evaluate.

    Returns:
        int: Season year. January and February belong to the previous autumn's season.
    """
    return day.year - 1 if day.month < 3 else day.year


def get_week_one_start(season_year: int) -> date:
    """Return the Tuesday that opens Week 1.

    Since 2002 the NFL has opened in the week after Labor Day (the first
    Monday of September), on Thursday or occasionally Wednesday.

    Args:
        season_year: NFL season year.

    Returns:
        date: The Tuesday after Labor Day.
    """
    sept_first = date(season_year, 9, 1)
    labor_day = sept_first + timedelta(days=(7 - sept_first.weekday()) % 7)
    return labor_day + timedelta(days=1)


def get_period(now: datetime) -> Period | None:
    """Classify the Tuesday-to-Monday window containing ``now``.

    Args:
        now: Reference time in Pacific time.

    Returns:
        Period | None: Weeks 1-18 are numbered Three-Leg Parlay weeks, the four
        Playoff Rounds are named Pick'em rounds, and anything else (off-season,
        the gap week, after the Super Bowl) is ``None``: nothing to post.
    """
    week_start, _ = get_week_start_end(now, 1)
    week_one = get_week_one_start(get_season_year(week_start.date()))
    week = (week_start.date() - week_one).days // 7 + 1
    if 1 <= week <= REGULAR_SEASON_WEEKS:
        return Period(f"Week {week}", f"Week {week}: Three-Leg Parlay", False)
    if week in PLAYOFF_ROUNDS:
        return Period(PLAYOFF_ROUNDS[week], f"{PLAYOFF_ROUNDS[week]}: Pick'em", True)
    return None


def games_in_week(games: list, now: datetime) -> list:
    """Return the games kicking off in the Tuesday-to-Monday window of ``now``.

    Args:
        games: the-odds-api game list with Pacific ``commence_time`` values.
        now: Reference time in Pacific time.

    Returns:
        list: Games in the window, in kickoff order.
    """
    start_of_week, end_of_week = get_week_start_end(now, 1)
    this_week = [game for game in games
                 if start_of_week <= isoparse(game["commence_time"]) <= end_of_week]
    return sorted(this_week, key=lambda x: isoparse(x["commence_time"]))


def game_markets(game: dict) -> dict:
    """Map market key to market for the first bookmaker of a game.

    Args:
        game: One the-odds-api game.

    Returns:
        dict: ``{"spreads": ..., "totals": ...}``, missing keys for unpriced lines.
    """
    bookmakers = game.get("bookmakers") or []
    return {market["key"]: market for market in bookmakers[0]["markets"]} if bookmakers else {}


def find_unpriced_games(games: list, now: datetime) -> list[str]:
    """Describe every Unpriced Game in the window of ``now``.

    Args:
        games: the-odds-api game list with Pacific ``commence_time`` values.
        now: Reference time in Pacific time.

    Returns:
        list[str]: e.g. ``["Bills @ Chiefs has no total"]``; empty when all are priced.
    """
    unpriced = []
    for game in games_in_week(games, now):
        markets = game_markets(game)
        missing = [name for key, name in MARKET_NAMES.items() if key not in markets]
        if missing:
            unpriced.append(f"{game['away_team']} @ {game['home_team']} has no {' or '.join(missing)}")
    return unpriced


def build_post(games: list, now: datetime, period: Period, newline_symbol: str) -> str:
    """Render the post body for a period, enforcing the Playoff Pick'em rule.

    Args:
        games: the-odds-api game list with Pacific ``commence_time`` values.
        now: Reference time in Pacific time.
        period: Output of :func:`get_period`.
        newline_symbol: ``"\\n"`` or ``"<br>"``.

    Returns:
        str: Formatted games; empty when a Regular-Season Week has no priced games.

    Raises:
        NotPostedError: In a Playoff Round, if there are no games or any game
            is unpriced. Pick'em covers every game, so a partial post is wrong.
    """
    if period.playoff:
        if not games_in_week(games, now):
            raise NotPostedError(f"{period.name} not posted: the odds API returned no games for this round")
        unpriced = find_unpriced_games(games, now)
        if unpriced:
            raise NotPostedError(f"{period.name} not posted: {'; '.join(unpriced)}")
    return format_games(transform_game_data(games, now), newline_symbol)


def transform_game_data(games: list, now: datetime | None = None) -> list:
    """Reduce this week's games to favored team, spread and total.

    Games outside the current Tuesday-to-Monday week, or without both a
    ``spreads`` and a ``totals`` market from the first bookmaker, are dropped.
    A pick'em (no negative spread) is attributed to the home team at 0, which
    :func:`adjust_float` renders as -0.5.

    Args:
        games: the-odds-api game list with Pacific ``commence_time`` values.
        now: Reference time for "this week". Defaults to now in Pacific time.

    Returns:
        list: Sorted list of dicts with ``commence_time``, ``favored_team``,
        ``away_team``, ``home_team``, ``point_spread`` and ``totals_point``.
    """
    now = now or datetime.now(tz=PT_TIME_ZOME)

    transformed_games = []

    for game in games_in_week(games, now):
        markets = game_markets(game)
        if "spreads" not in markets or "totals" not in markets:
            logging.warning("Skipping %s @ %s: bookmaker has no spreads/totals yet",
                            game["away_team"], game["home_team"])
            continue

        spreads = markets["spreads"]["outcomes"]
        totals = markets["totals"]["outcomes"][0]["point"]

        favored = next((outcome for outcome in spreads if outcome["point"] < 0), None)
        if favored is None:
            favored_team, point_spread = game["home_team"], 0.0
        else:
            favored_team, point_spread = favored["name"], favored["point"]

        transformed_games.append({
            "commence_time": game["commence_time"],
            "favored_team": favored_team,
            "away_team": game["away_team"],
            "home_team": game["home_team"],
            "point_spread": adjust_float(point_spread),
            "totals_point": adjust_float(totals)
        })

    return transformed_games


def format_games(formatted_games: list, newline_symbol: str) -> str:
    """Render games grouped by weekday, favored team carrying the line.

    Args:
        formatted_games: Output of :func:`transform_game_data`.
        newline_symbol: ``"\\n"`` for the CLI, ``"<br>"`` for the MFL board.

    Returns:
        str: Formatted text.
    """
    current_day = None

    buffer = io.StringIO()

    for game in formatted_games:
        game_day = isoparse(game["commence_time"]).strftime("%A")
        if game_day != current_day:
            current_day = game_day
            buffer.write(f"{newline_symbol}*** {current_day.upper()} ***{newline_symbol}{newline_symbol}")

        if game['favored_team'] == game['away_team']:
            buffer.write(
                f"{game['away_team']} | {game['point_spread']} | {game['totals_point']}{newline_symbol}")
            buffer.write(f"{game['home_team']}{newline_symbol}{newline_symbol}")
        else:
            buffer.write(f"{game['away_team']}{newline_symbol}")
            buffer.write(
                f"{game['home_team']} | {game['point_spread']} | {game['totals_point']}"
                f"{newline_symbol}{newline_symbol}")

    return buffer.getvalue()


def adjust_float(num: float) -> float:
    """Push whole-number lines off the integer so the parlay cannot push.

    Args:
        num: Spread or total. Ints are accepted (JSON may omit ``.0``).

    Returns:
        float: ``num`` moved half a point away from zero if it was whole.
    """
    num = float(num)
    if num.is_integer():
        return num + 0.5 if num > 0 else num - 0.5
    return num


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


def fetch_odds() -> list:
    """Fetch upcoming NFL games with odds from the-odds-api.

    Returns:
        list: the-odds-api game list (UTC ``commence_time`` values).
    """
    url = API_BASE_URL + API_PARAMETERS + get_config(CONFIG_KEY_ODDS_API)
    logging.info("Using API URL: %s", API_BASE_URL + API_PARAMETERS)
    return fetch_game_data(url)


def main(newline_symbol: str, source: str | None = None) -> dict:
    """Fetch, filter and format this week's odds (CLI entry point).

    Args:
        newline_symbol: Line separator for the rendered text.
        source: Optional local file or URL; when omitted, the-odds-api is
            queried with the key from SSM Parameter Store.

    Returns:
        dict: API-Gateway-style response with the text in ``body``.
    """
    if source:
        logging.info("Using local source: %s", source)
        games_data = fetch_game_data(source)
    else:
        games_data = fetch_odds()

    adjust_times_zones(games_data)
    transformed_game_data = transform_game_data(games_data)
    text = format_games(transformed_game_data, newline_symbol)
    return {
        "statusCode": 200,
        "headers": {
            "Content-Type": "text/plain"
        },
        "body": text
    }


def send_email(subject: str, message: str) -> None:
    """Email the owner through the stack's SNS topic. Never raises.

    Args:
        subject: Email subject (truncated to the SNS limit).
        message: Plain-text body.
    """
    try:
        boto3.client("sns").publish(TopicArn=get_env_var(ENV_VAR_ALERT_TOPIC),
                                    Subject=subject[:SNS_SUBJECT_MAX], Message=message)
    except Exception:  # pylint: disable=broad-exception-caught
        # An email problem must not hide the outcome of the run itself.
        logging.exception("Could not send email '%s'", subject)


def failure_message(period: Period, error: Exception, event: dict) -> str:
    """Build the "not posted" email body, including how to re-run.

    Args:
        period: The period that was due.
        error: What stopped the post.
        event: The invoke event, repeated in the re-run command.

    Returns:
        str: Plain-text message.
    """
    function_name = os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "<gather function>")
    region = os.environ.get("AWS_REGION", "us-east-1")
    payload = {key: event[key] for key in (EVENT_LOOK_AHEAD_DAYS, EVENT_PREVIEW) if key in event}
    payload_args = (f" --cli-binary-format raw-in-base64-out --payload '{json.dumps(payload)}'"
                    if payload else "")
    return (
        f"{period.subject} was NOT posted.\n\n"
        f"Reason: {error}\n\n"
        "Nothing retries automatically. Once it is fixed, post it by hand:\n\n"
        f"aws lambda invoke --function-name {function_name} --region {region}{payload_args} /dev/stdout\n"
    )


def lambda_handler(event: dict, _context: object) -> dict:
    """Gather the odds for the current period and have the poster post them.

    Args:
        event: EventBridge event or a manual payload. Two optional keys:
            ``look_ahead_days`` (int) builds the post as if it were that many
            days later, and ``preview`` (bool, the test stack's Monday
            schedule) restricts the run to Playoff Rounds and emails the result.
        _context: Lambda context (unused).

    Returns:
        dict: ``{"posted": True, "subject": ..., "body": ...}`` or
        ``{"posted": False, "reason": ...}`` when there was nothing to post.

    Raises:
        NotPostedError: A Playoff Round has an Unpriced Game or no games.
        RuntimeError: If the poster lambda reports a function error.
    """
    event = event if isinstance(event, dict) else {}
    look_ahead_days = int(event.get(EVENT_LOOK_AHEAD_DAYS) or 0)
    preview = bool(event.get(EVENT_PREVIEW))
    now = datetime.now(tz=PT_TIME_ZOME) + timedelta(days=look_ahead_days)

    period = get_period(now)
    if period is None:
        return _skipped(f"No Regular-Season Week or Playoff Round in the week of {now.date()}")
    if preview and not period.playoff:
        return _skipped(f"Preview only covers Playoff Rounds; {now.date()} is in {period.name}")

    notify_failures = preview or os.environ.get(ENV_VAR_NOTIFY_FAILURES) == "true"
    try:
        games = adjust_times_zones(fetch_odds())
        body = build_post(games, now, period, "<br>")
        if not body:
            return _skipped(f"No games with lines in {period.name}")
        poster_result = invoke_poster(period.subject, body)
    except Exception as exc:
        logging.error("%s not posted: %s", period.subject, exc)
        if notify_failures:
            send_email(f"NOT POSTED - {period.subject}", failure_message(period, exc, event))
        raise

    if preview:
        send_email(
            f"Check the preview - {period.subject}",
            f"The preview of {period.subject} is on the test league. Prod posts the same thing "
            "Wednesday at 22:00 UTC.\n\n"
            f"League: {poster_result.get('league_url', '(link unavailable)')}\n\n"
            f"Subject: {period.subject}\n"
            f"{body.replace('<br>', chr(10))}")
    return {"posted": True, "subject": period.subject, "body": body}


def _skipped(reason: str) -> dict:
    """Log and return the "nothing to post" result.

    Args:
        reason: Why no post was made.

    Returns:
        dict: ``{"posted": False, "reason": reason}``.
    """
    logging.info("Not posting: %s", reason)
    return {"posted": False, "reason": reason}


def invoke_poster(subject: str, body: str) -> dict:
    """Invoke the poster lambda synchronously.

    Args:
        subject: Post subject.
        body: Post body with ``<br>`` line breaks.

    Returns:
        dict: The poster's response (``statusCode``, ``body``, ``league_url``).

    Raises:
        RuntimeError: If the poster lambda reports a function error.
    """
    response = boto3.client("lambda").invoke(
        FunctionName=get_env_var(POSTER_LAMBDA_ARN),
        Payload=json.dumps({"subject": subject, "body": body})
    )
    payload = response["Payload"].read().decode("utf-8")
    if response.get("FunctionError"):
        raise RuntimeError(f"Poster lambda failed ({response['FunctionError']}): {payload[:500]}")
    logging.info("Poster lambda response: %s", payload[:500])
    try:
        result = json.loads(payload)
    except ValueError:
        return {}
    return result if isinstance(result, dict) else {}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Process football game data")
    parser.add_argument("source", nargs="?", type=str,
                        help="File path or URL for the JSON data (optional)")
    print(main("\n", parser.parse_args().source)["body"])
