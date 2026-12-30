"""End-to-end: deployed test stack posts the current period's odds to MFL copy league 22744.

``E2E_LOOK_AHEAD_DAYS=2 pytest -m e2e`` builds the post for the window two days
from now, using live odds: run it on a Monday to see Wednesday's Playoff Round
post on the copy league. A window with nothing to post passes by proving that
no thread was created; an Unpriced Game in a Playoff Round fails with the reason.

Run with ``pytest -m e2e`` after ``cdk deploy MflOddsPosterStackTest``. Needs AWS
credentials that can read the test stack, invoke its lambdas and read
``/mfl-odds`` (the CI OIDC role, or ``AWS_PROFILE=pmfl`` locally).

Safety: this only ever targets ``MflOddsPosterStackTest`` and aborts before
invoking anything unless the deployed poster is configured for league 22744.
"""
import datetime as dt
import json
import os
import time

import boto3
import pytest

import gather
import post
from tests.e2e import mfl_board

pytestmark = pytest.mark.e2e

STACK_NAME = "MflOddsPosterStackTest"
TEST_LEAGUE_ID = "22744"
FRANCHISE_ID = "0008"
CONFIG_PARAMETER = "/mfl-odds"
REGION = os.environ.get("AWS_REGION", "us-east-1")
POLL_SECONDS = 60
CLOCK_SKEW_SECONDS = 30
NO_POST_SETTLE_SECONDS = 10


@pytest.fixture(scope="module")
def outputs() -> dict:
    """Test stack outputs (function names)."""
    stack = boto3.client("cloudformation", region_name=REGION).describe_stacks(StackName=STACK_NAME)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def test_post_lands_on_test_league_board(outputs: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gather -> poster -> MFL: the post on 22744 matches what gather produced."""
    lambda_client = boto3.client("lambda", region_name=REGION)

    # Guard: never invoke anything that could post outside the copy league.
    poster_env = lambda_client.get_function_configuration(
        FunctionName=outputs["PosterFunctionName"])["Environment"]["Variables"]
    assert poster_env.get("LEAGUE_ID") == TEST_LEAGUE_ID, \
        f"Refusing to run: poster targets league {poster_env.get('LEAGUE_ID')}"
    assert poster_env.get("CONFIG_PARAMETER_NAME") == CONFIG_PARAMETER

    event = mfl_board.gather_event(os.environ)
    started = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=CLOCK_SKEW_SECONDS)
    response = lambda_client.invoke(FunctionName=outputs["GatherFunctionName"], InvocationType="RequestResponse",
                                    Payload=json.dumps(event))
    payload = response["Payload"].read().decode("utf-8")
    # An Unpriced Game in a Playoff Round surfaces here, with the game named in the payload.
    assert "FunctionError" not in response, f"Gather/poster failed: {payload[:1000]}"
    result = json.loads(payload)

    # Read the board as the copy account (same login code path as the poster).
    monkeypatch.setenv("CONFIG_PARAMETER_NAME", CONFIG_PARAMETER)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    cookie = post.login()
    host = post.get_host(TEST_LEAGUE_ID)

    def board_threads() -> list:
        board = mfl_board.export(host, cookie, {"TYPE": "messageBoard", "L": TEST_LEAGUE_ID})
        return mfl_board.as_list((board.get("messageBoard") or {}).get("thread"))

    # The test's own calendar, so a lambda that wrongly skips cannot pass vacuously.
    target = dt.datetime.now(gather.PT_TIME_ZOME) + dt.timedelta(days=event.get("look_ahead_days", 0))
    period = gather.get_period(target)

    if not result["posted"]:
        assert period is None, f"{period.subject} was due but nothing was posted: {result.get('reason')}"
        time.sleep(NO_POST_SETTLE_SECONDS)
        new_threads = mfl_board.threads_since(board_threads(), started)
        assert new_threads == [], f"Nothing was due ({result['reason']}) but threads appeared: {new_threads}"
        return

    assert period is not None, f"Nothing is due around {target.date()} but '{result['subject']}' was posted"
    subject = period.subject
    assert result["subject"] == subject
    sent_body = result["body"]
    assert mfl_board.normalize_body(sent_body), "Posted an empty odds body"

    thread = None
    deadline = time.monotonic() + POLL_SECONDS
    while thread is None and time.monotonic() < deadline:
        thread = mfl_board.find_new_thread(board_threads(), subject, started)
        if thread is None:
            time.sleep(5)
    assert thread is not None, f"No new thread '{subject}' on league {TEST_LEAGUE_ID} within {POLL_SECONDS}s"

    opening = mfl_board.first_post(mfl_board.export(
        host, cookie, {"TYPE": "messageBoardThread", "L": TEST_LEAGUE_ID, "THREAD": thread["id"]}))
    assert opening["franchise"] == FRANCHISE_ID
    assert mfl_board.normalize_body(opening["body"]) == mfl_board.normalize_body(sent_body)
