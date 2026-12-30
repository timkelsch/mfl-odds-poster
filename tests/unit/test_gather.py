"""Unit tests for the gather_odds lambda."""
import logging
from datetime import datetime

import pytest
import pytz

import gather

PT = pytz.timezone("US/Pacific")
NOW = PT.localize(datetime(2026, 9, 9, 12, 0))  # Wednesday of 2026 NFL Week 1


def _game(away: str, home: str, commence_utc: str, spread_team: str | None = None,
          spread: float = -3.5, total: float = 44.5, order: tuple = ("spreads", "totals"),
          bookmakers: bool = True) -> dict:
    """Build a the-odds-api game. ``spread_team=None`` makes a pick'em."""
    if spread_team is None:
        outcomes = [{"name": away, "point": 0.0}, {"name": home, "point": 0.0}]
    else:
        other = home if spread_team == away else away
        outcomes = [{"name": spread_team, "point": spread}, {"name": other, "point": -spread}]
    markets = {
        "spreads": {"key": "spreads", "outcomes": outcomes},
        "totals": {"key": "totals", "outcomes": [
            {"name": "Over", "point": total}, {"name": "Under", "point": total}]},
    }
    return {
        "commence_time": commence_utc,
        "away_team": away,
        "home_team": home,
        "bookmakers": [{"key": "draftkings", "markets": [markets[k] for k in order]}] if bookmakers else [],
    }


def test_transform_filters_to_current_week_and_sorts() -> None:
    """Only Tue Sep 8 .. Mon Sep 14 (PT) games survive, in kickoff order."""
    games = gather.adjust_times_zones([
        _game("Denver Broncos", "Kansas City Chiefs", "2026-09-15T00:15:00Z", "Kansas City Chiefs", -2.5, 43.5),
        _game("New England Patriots", "Seattle Seahawks", "2026-09-10T00:20:00Z", "Seattle Seahawks", -3.5, 44.5),
        _game("Too Early", "Last Week", "2026-09-07T20:00:00Z", "Last Week"),
        _game("Too Late", "Next Week", "2026-09-17T00:15:00Z", "Next Week"),
    ])
    result = gather.transform_game_data(games, now=NOW)
    assert [g["home_team"] for g in result] == ["Seattle Seahawks", "Kansas City Chiefs"]
    assert result[0] == {
        "commence_time": "2026-09-09T17:20:00-07:00",
        "favored_team": "Seattle Seahawks",
        "away_team": "New England Patriots",
        "home_team": "Seattle Seahawks",
        "point_spread": -3.5,
        "totals_point": 44.5,
    }


def test_transform_handles_pickem_as_home_minus_half() -> None:
    """No negative spread: home team is favored and the line becomes -0.5."""
    games = gather.adjust_times_zones([_game("Away", "Home", "2026-09-13T17:00:00Z")])
    result = gather.transform_game_data(games, now=NOW)
    assert result[0]["favored_team"] == "Home"
    assert result[0]["point_spread"] == -0.5


def test_transform_skips_games_without_bookmaker(caplog: pytest.LogCaptureFixture) -> None:
    """A game DraftKings has not priced yet is skipped, not fatal."""
    games = gather.adjust_times_zones([
        _game("Unpriced", "Game", "2026-09-13T17:00:00Z", bookmakers=False),
        _game("Away", "Home", "2026-09-13T20:00:00Z", "Away", -7.0, 50.0),
    ])
    with caplog.at_level(logging.WARNING):
        result = gather.transform_game_data(games, now=NOW)
    assert [g["away_team"] for g in result] == ["Away"]
    assert "Skipping Unpriced @ Game" in caplog.text


def test_transform_does_not_depend_on_market_order() -> None:
    """Markets are looked up by key, not position."""
    games = gather.adjust_times_zones([
        _game("Away", "Home", "2026-09-13T17:00:00Z", "Away", -7.0, 50.0, order=("totals", "spreads")),
    ])
    result = gather.transform_game_data(games, now=NOW)
    assert result[0]["point_spread"] == -7.5
    assert result[0]["totals_point"] == 50.5


@pytest.mark.parametrize("value, expected", [
    (3.0, 3.5),
    (-3.0, -3.5),
    (44, 44.5),      # JSON int, has no is_integer() on Python 3.11
    (2.5, 2.5),
    (-6.5, -6.5),
    (0.0, -0.5),
])
def test_adjust_float(value: float, expected: float) -> None:
    """Whole numbers move half a point away from zero; halves are untouched."""
    assert gather.adjust_float(value) == expected


def test_format_games_groups_by_day_and_marks_favorite() -> None:
    """Favored team carries the line; day headers appear once per day."""
    games = gather.adjust_times_zones([
        _game("New England Patriots", "Seattle Seahawks", "2026-09-10T00:20:00Z", "Seattle Seahawks", -3.5, 44.5),
        _game("Dallas Cowboys", "New York Giants", "2026-09-13T17:00:00Z", "Dallas Cowboys", -3.5, 48.5),
        _game("Atlanta Falcons", "Pittsburgh Steelers", "2026-09-13T17:00:00Z", "Pittsburgh Steelers", -3.5, 42.5),
    ])
    text = gather.format_games(gather.transform_game_data(games, now=NOW), "\n")
    assert text.count("*** WEDNESDAY ***") == 1
    assert text.count("*** SUNDAY ***") == 1
    assert "New England Patriots\nSeattle Seahawks | -3.5 | 44.5\n" in text
    assert "Dallas Cowboys | -3.5 | 48.5\nNew York Giants\n" in text


def test_main_with_local_source_needs_no_config(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI path reads a file and never touches SSM."""
    monkeypatch.delenv("CONFIG_PARAMETER_NAME", raising=False)
    source = tmp_path / "games.json"
    source.write_text('[{"commence_time": "2026-09-13T17:00:00Z", "away_team": "Away", "home_team": "Home", '
                      '"bookmakers": [{"key": "draftkings", "markets": ['
                      '{"key": "spreads", "outcomes": [{"name": "Away", "point": -3.5}, '
                      '{"name": "Home", "point": 3.5}]}, '
                      '{"key": "totals", "outcomes": [{"name": "Over", "point": 41.5}]}]}]}]', encoding="utf-8")

    class _FixedDatetime(datetime):
        """datetime whose now() is pinned to Week 1 Wednesday."""

        @classmethod
        def now(cls, tz=None):  # noqa: D102 - mirrors datetime.now
            return NOW.astimezone(tz) if tz else NOW

    monkeypatch.setattr(gather, "datetime", _FixedDatetime)
    body = gather.main("\n", str(source))["body"]
    assert "Away | -3.5 | 41.5" in body


def test_get_config_reads_decrypted_ssm_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The odds API key comes from the SecureString named in CONFIG_PARAMETER_NAME."""
    calls: list = []

    class _FakeSsm:
        def get_parameter(self, **kwargs) -> dict:
            calls.append(kwargs)
            return {"Parameter": {"Value": '{"the-odds-api-key": "abc"}'}}

    monkeypatch.setenv("CONFIG_PARAMETER_NAME", "/mfl-odds")
    monkeypatch.setattr(gather.boto3, "client", lambda service: _FakeSsm())
    assert gather.get_config("the-odds-api-key") == "abc"
    assert calls == [{"Name": "/mfl-odds", "WithDecryption": True}]


# --- calendar: Regular-Season Weeks and Playoff Rounds ---

def _pt(year: int, month: int, day: int, hour: int = 15) -> datetime:
    """A Pacific-time datetime (15:00 PT is when the schedules fire)."""
    return PT.localize(datetime(year, month, day, hour, 0))


@pytest.mark.parametrize("now, subject, playoff", [
    (_pt(2026, 9, 9), "Week 1: Three-Leg Parlay", False),
    (_pt(2026, 9, 8, 0), "Week 1: Three-Leg Parlay", False),     # first minute of Week 1
    (_pt(2026, 9, 14, 23), "Week 1: Three-Leg Parlay", False),   # Monday night is still Week 1
    (_pt(2026, 12, 30), "Week 17: Three-Leg Parlay", False),
    (_pt(2027, 1, 6), "Week 18: Three-Leg Parlay", False),
    (_pt(2027, 1, 13), "Wild Card: Pick'em", True),
    (_pt(2027, 1, 20), "Divisional: Pick'em", True),
    (_pt(2027, 1, 27), "Conference Championships: Pick'em", True),
    (_pt(2027, 2, 10), "Super Bowl: Pick'em", True),
    (_pt(2026, 1, 7), "Wild Card: Pick'em", True),               # 2025 season
    (_pt(2026, 2, 4), "Super Bowl: Pick'em", True),              # 2025 season
])
def test_get_period_names_weeks_and_rounds(now: datetime, subject: str, playoff: bool) -> None:
    """Weeks 1-18 are numbered; Playoff Rounds are named and never numbered."""
    period = gather.get_period(now)
    assert period.subject == subject
    assert period.playoff is playoff
    if playoff:
        assert "Week" not in period.subject


@pytest.mark.parametrize("now", [
    _pt(2027, 2, 3),    # gap week before the Super Bowl
    _pt(2027, 2, 17),   # after the Super Bowl
    _pt(2027, 2, 24),
    _pt(2026, 9, 2),    # Wednesday before Week 1
    _pt(2026, 6, 10),   # off-season
])
def test_get_period_is_none_when_nothing_is_played(now: datetime) -> None:
    """The gap week and the off-season have no period, so nothing is posted."""
    assert gather.get_period(now) is None


# --- Unpriced Games ---

def _wild_card_games(unpriced: bool = False) -> list:
    """Two Wild Card games (Jan 16-18, 2027); the second optionally unpriced."""
    return gather.adjust_times_zones([
        _game("Buffalo Bills", "Kansas City Chiefs", "2027-01-16T21:30:00Z", "Kansas City Chiefs", -2.5, 47.5),
        _game("Green Bay Packers", "Detroit Lions", "2027-01-19T01:15:00Z", "Detroit Lions", -3.0, 51.0,
              bookmakers=not unpriced),
    ])


WILD_CARD_NOW = _pt(2027, 1, 13)


def test_build_post_playoff_round_lists_every_game() -> None:
    """A fully priced Playoff Round renders every game, including the Monday one."""
    text = gather.build_post(_wild_card_games(), WILD_CARD_NOW, gather.get_period(WILD_CARD_NOW), "\n")
    assert "Buffalo Bills\nKansas City Chiefs | -2.5 | 47.5\n" in text
    assert "Green Bay Packers\nDetroit Lions | -3.5 | 51.5\n" in text
    assert "*** MONDAY ***" in text


def test_build_post_playoff_round_refuses_unpriced_game() -> None:
    """Pick'em needs every game: one Unpriced Game blocks the whole post and names the game."""
    with pytest.raises(gather.NotPostedError, match="Green Bay Packers @ Detroit Lions") as excinfo:
        gather.build_post(_wild_card_games(unpriced=True), WILD_CARD_NOW,
                          gather.get_period(WILD_CARD_NOW), "\n")
    assert "Wild Card" in str(excinfo.value)
    assert "spread" in str(excinfo.value) and "total" in str(excinfo.value)


def test_build_post_names_the_single_missing_line() -> None:
    """Only the line that is missing is reported."""
    games = _wild_card_games()
    games[0]["bookmakers"][0]["markets"] = [m for m in games[0]["bookmakers"][0]["markets"] if m["key"] == "spreads"]
    with pytest.raises(gather.NotPostedError, match="Buffalo Bills @ Kansas City Chiefs has no total"):
        gather.build_post(games, WILD_CARD_NOW, gather.get_period(WILD_CARD_NOW), "\n")


def test_build_post_playoff_round_without_games_is_an_error() -> None:
    """A named Playoff Round with no games at all should have posted, so it fails loudly."""
    with pytest.raises(gather.NotPostedError, match="no games"):
        gather.build_post([], WILD_CARD_NOW, gather.get_period(WILD_CARD_NOW), "\n")


def test_build_post_regular_season_drops_unpriced_game() -> None:
    """Three-Leg Parlay weeks keep today's behavior: the Unpriced Game is left out."""
    games = gather.adjust_times_zones([
        _game("Unpriced", "Game", "2026-09-13T17:00:00Z", bookmakers=False),
        _game("Away", "Home", "2026-09-13T20:00:00Z", "Away", -7.0, 50.0),
    ])
    text = gather.build_post(games, NOW, gather.get_period(NOW), "\n")
    assert "Away | -7.5 | 50.5" in text
    assert "Unpriced" not in text


def test_build_post_regular_season_without_games_is_empty() -> None:
    """No games in a Regular-Season Week is an empty post, which the handler skips."""
    assert gather.build_post([], NOW, gather.get_period(NOW), "\n") == ""


# --- lambda handler ---

class _FakeLambda:
    """Records poster invocations and returns a canned result."""

    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.payloads: list[dict] = []

    def invoke(self, **kwargs) -> dict:
        """Mimic lambda.invoke."""
        import io
        import json
        self.payloads.append(json.loads(kwargs["Payload"]))
        response = {"Payload": io.BytesIO(
            b'{"statusCode": 200, "body": "ok", "league_url": "https://www46.myfantasyleague.com/2026/home/22744"}')}
        if self.error:
            response["FunctionError"] = self.error
        return response


class _FakeSns:
    """Records published messages."""

    def __init__(self) -> None:
        self.messages: list[dict] = []

    def publish(self, **kwargs) -> dict:
        """Mimic sns.publish."""
        self.messages.append(kwargs)
        return {"MessageId": "1"}


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Fake lambda + sns clients and the env a deployed gather lambda has."""
    clients = {"lambda": _FakeLambda(), "sns": _FakeSns()}
    monkeypatch.setattr(gather.boto3, "client", lambda service, **_kw: clients[service])
    monkeypatch.setenv("POSTER_LAMBDA_ARN", "arn:poster")
    monkeypatch.setenv("ALERT_TOPIC_ARN", "arn:topic")
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "MflOddsPosterStack-GatherFunction")
    monkeypatch.delenv("NOTIFY_FAILURES", raising=False)
    return clients


def _freeze(monkeypatch: pytest.MonkeyPatch, now: datetime, games: list) -> None:
    """Pin gather's clock and replace the odds fetch with ``games`` (UTC times)."""

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: D102 - mirrors datetime.now
            return now.astimezone(tz) if tz else now

    monkeypatch.setattr(gather, "datetime", _FixedDatetime)
    monkeypatch.setattr(gather, "fetch_odds", lambda: games)


def _raw_wild_card(unpriced: bool = False) -> list:
    """Wild Card games as the odds API returns them (UTC)."""
    return [
        _game("Buffalo Bills", "Kansas City Chiefs", "2027-01-16T21:30:00Z", "Kansas City Chiefs", -2.5, 47.5),
        _game("Green Bay Packers", "Detroit Lions", "2027-01-19T01:15:00Z", "Detroit Lions", -3.0, 51.0,
              bookmakers=not unpriced),
    ]


def test_handler_posts_playoff_round_with_subject(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gather decides the subject and hands subject + body to the poster."""
    _freeze(monkeypatch, WILD_CARD_NOW, _raw_wild_card())
    result = gather.lambda_handler({}, None)
    payload, = aws["lambda"].payloads
    assert payload["subject"] == "Wild Card: Pick'em"
    assert "Kansas City Chiefs | -2.5 | 47.5<br>" in payload["body"]
    assert result["posted"] is True
    assert result["subject"] == "Wild Card: Pick'em"
    assert result["body"] == payload["body"]
    assert aws["sns"].messages == []


def test_handler_accepts_eventbridge_event(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """A scheduled event carries no look-ahead and posts for the real date."""
    _freeze(monkeypatch, WILD_CARD_NOW, _raw_wild_card())
    assert gather.lambda_handler({"source": "aws.events", "detail": {}}, None)["posted"] is True


@pytest.mark.parametrize("now", [_pt(2027, 2, 3), _pt(2027, 2, 17), _pt(2026, 6, 10)])
def test_handler_skips_when_no_period(aws: dict, monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    """Gap week / off-season: no post, no email, clean exit."""
    _freeze(monkeypatch, now, [])
    monkeypatch.setenv("NOTIFY_FAILURES", "true")
    result = gather.lambda_handler({}, None)
    assert result["posted"] is False
    assert result["reason"]
    assert aws["lambda"].payloads == []
    assert aws["sns"].messages == []


def test_handler_skips_regular_week_without_games(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """No games in the window: nothing is posted and nobody is emailed."""
    _freeze(monkeypatch, NOW, [])
    monkeypatch.setenv("NOTIFY_FAILURES", "true")
    result = gather.lambda_handler({}, None)
    assert result["posted"] is False
    assert aws["lambda"].payloads == []
    assert aws["sns"].messages == []


def test_handler_look_ahead_builds_wednesdays_post_on_monday(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Monday Jan 11 is still Week 18; looking 2 days ahead yields the Wild Card post."""
    _freeze(monkeypatch, _pt(2027, 1, 11), _raw_wild_card())
    result = gather.lambda_handler({"look_ahead_days": 2}, None)
    assert result["subject"] == "Wild Card: Pick'em"
    assert "Detroit Lions | -3.5 | 51.5" in result["body"]


def test_prod_failure_emails_reason_and_rerun_command(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """With NOTIFY_FAILURES an Unpriced Game is emailed with the fix command, and the run still fails."""
    _freeze(monkeypatch, WILD_CARD_NOW, _raw_wild_card(unpriced=True))
    monkeypatch.setenv("NOTIFY_FAILURES", "true")
    with pytest.raises(gather.NotPostedError):
        gather.lambda_handler({}, None)
    assert aws["lambda"].payloads == []
    message, = aws["sns"].messages
    assert message["TopicArn"] == "arn:topic"
    assert "not posted" in message["Subject"].lower()
    assert "Green Bay Packers @ Detroit Lions" in message["Message"]
    assert "aws lambda invoke --function-name MflOddsPosterStack-GatherFunction" in message["Message"]


def test_prod_emails_when_odds_api_or_poster_fails(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Any run that should have posted and did not is emailed, not only Unpriced Games."""
    _freeze(monkeypatch, NOW, [_game("Away", "Home", "2026-09-13T20:00:00Z", "Away", -7.0, 50.0)])
    monkeypatch.setenv("NOTIFY_FAILURES", "true")
    aws["lambda"].error = "Unhandled"
    with pytest.raises(RuntimeError, match="Poster lambda failed"):
        gather.lambda_handler({}, None)
    message, = aws["sns"].messages
    assert "Week 1: Three-Leg Parlay" in message["Subject"]
    assert "Poster lambda failed" in message["Message"]


def test_failure_without_notify_flag_sends_no_email(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """CI and manual runs on the test stack fail without emailing anyone."""
    _freeze(monkeypatch, WILD_CARD_NOW, _raw_wild_card(unpriced=True))
    with pytest.raises(gather.NotPostedError):
        gather.lambda_handler({"look_ahead_days": 0}, None)
    assert aws["sns"].messages == []


def test_email_failure_never_hides_the_real_error(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """If SNS is down the original failure still surfaces."""
    _freeze(monkeypatch, WILD_CARD_NOW, _raw_wild_card(unpriced=True))
    monkeypatch.setenv("NOTIFY_FAILURES", "true")

    def boom(**_kwargs) -> dict:
        raise RuntimeError("sns down")

    aws["sns"].publish = boom
    with pytest.raises(gather.NotPostedError):
        gather.lambda_handler({}, None)


def test_preview_emails_post_text_and_link(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Monday preview posts the round and emails the round, the full text and a link."""
    _freeze(monkeypatch, _pt(2027, 1, 11), _raw_wild_card())
    result = gather.lambda_handler({"look_ahead_days": 2, "preview": True}, None)
    assert result["posted"] is True
    message, = aws["sns"].messages
    assert "Wild Card: Pick'em" in message["Subject"]
    assert "Kansas City Chiefs | -2.5 | 47.5\n" in message["Message"]
    assert "<br>" not in message["Message"]
    assert "https://www46.myfantasyleague.com/2026/home/22744" in message["Message"]


def test_preview_emails_failure_reason(aws: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """An Unpriced Game found on Monday reaches the inbox two days before prod runs."""
    _freeze(monkeypatch, _pt(2027, 1, 11), _raw_wild_card(unpriced=True))
    with pytest.raises(gather.NotPostedError):
        gather.lambda_handler({"look_ahead_days": 2, "preview": True}, None)
    message, = aws["sns"].messages
    assert "Green Bay Packers @ Detroit Lions" in message["Message"]


@pytest.mark.parametrize("monday", [_pt(2027, 1, 4), _pt(2027, 2, 1), _pt(2027, 2, 15)])
def test_preview_is_silent_outside_playoff_rounds(aws: dict, monkeypatch: pytest.MonkeyPatch,
                                                  monday: datetime) -> None:
    """Week 18, the gap week and post-Super-Bowl Mondays: no post, no email."""
    _freeze(monkeypatch, monday, [_game("Away", "Home", "2027-01-10T18:00:00Z", "Away", -7.0, 50.0)])
    result = gather.lambda_handler({"look_ahead_days": 2, "preview": True}, None)
    assert result["posted"] is False
    assert aws["lambda"].payloads == []
    assert aws["sns"].messages == []
