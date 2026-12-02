"""Regression tests for server restarts, failed inserts and long or unusual absences."""

import datetime as dt
import os
import subprocess
import sys
from unittest import mock

import aw_core
import pytest
import requests

from aw_watcher_ask_away import core
from aw_watcher_ask_away.core import AWAskAwayClient, AWAskAwayState


def ev(start: dt.datetime, secs: float, status: str) -> aw_core.Event:
    return aw_core.Event(timestamp=start, duration=secs, data={"status": status})


def make_client(buckets: dict, afk_events: list[aw_core.Event]) -> mock.MagicMock:
    c = mock.MagicMock()
    c.client_hostname = "host"
    c.get_buckets.return_value = buckets
    c.get_events.side_effect = lambda b, **_: [] if b.startswith(core.WATCHER_NAME) else afk_events
    return c


def recent_gap_events() -> list[aw_core.Event]:
    now = core.get_utc_now()
    return [
        ev(now - dt.timedelta(seconds=10), 10, "not-afk"),
        ev(now - dt.timedelta(seconds=1000), 990, "afk"),
        ev(now - dt.timedelta(seconds=2000), 1000, "not-afk"),
    ]


def test_server_restart_is_logged_not_raised():
    c = make_client({"aw-watcher-afk_host": {}}, [])
    s = AWAskAwayClient(c)
    c.get_events.side_effect = requests.ConnectionError("Connection refused")
    assert list(s.get_new_afk_events_to_note(600, 300)) == []


def test_failed_insert_keeps_the_answer_queued():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    [gap] = list(s.get_new_afk_events_to_note(600, 300))
    c.insert_event.side_effect = requests.ConnectionError("down")
    assert s.post_event(gap, "lunch") is False
    # The answer is queued, not lost, so the user is not asked for it again.
    assert list(s.get_new_afk_events_to_note(600, 300)) == []
    assert len(s.state.pending_events) == 1


def test_unexpected_insert_error_does_not_block_later_answers():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    list(s.get_new_afk_events_to_note(600, 300))
    now = core.get_utc_now()
    bad = ev(now - dt.timedelta(seconds=5000), 500, "afk")
    good = ev(now - dt.timedelta(seconds=9000), 500, "afk")
    s.state.queue_event(bad, "bad")
    s.state.queue_event(good, "good")

    def insert(_bucket: str, event: aw_core.Event) -> None:
        if event is bad:
            msg = "cannot serialize"
            raise ValueError(msg)

    # A non-RequestException (serialization bug, malformed event) must not
    # escape and kill the watcher, and must not wedge the queue behind it.
    c.insert_event.side_effect = insert
    s.flush_pending()
    assert s.state.pending_events == []
    assert [call.args[1] for call in c.insert_event.call_args_list] == [bad, good]

    # The dropped gap is marked failed, so the same gap is not re-prompted
    # forever by a server that will keep rejecting it.
    assert s.state.has_event(bad)


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


def test_rejected_event_is_dropped_so_later_answers_land():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    list(s.get_new_afk_events_to_note(600, 300))
    now = core.get_utc_now()
    bad = ev(now - dt.timedelta(seconds=5000), 500, "afk")
    good = ev(now - dt.timedelta(seconds=9000), 500, "afk")
    s.state.queue_event(bad, "bad")
    s.state.queue_event(good, "good")

    def insert(_bucket: str, event: aw_core.Event) -> None:
        if event is bad:
            raise _http_error(400)

    # aw_client raises HTTPError (a RequestException subclass) on raise_for_status,
    # so a 4xx rejection must not be mistaken for a transport failure and retried
    # forever at the head of the queue.
    c.insert_event.side_effect = insert
    s.flush_pending()
    assert s.state.pending_events == []
    assert [call.args[1] for call in c.insert_event.call_args_list] == [bad, good]
    assert s.state.has_event(bad)


def test_permanently_rejected_gap_is_not_asked_about_again():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    [gap] = list(s.get_new_afk_events_to_note(600, 300))
    c.insert_event.side_effect = _http_error(400)
    assert s.post_event(gap, "lunch") is False
    # The server will reject this gap no matter what the user answers, so
    # re-prompting only loops. The next poll must not yield it again.
    assert list(s.get_new_afk_events_to_note(600, 300)) == []


def test_auth_failure_keeps_every_queued_answer():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    list(s.get_new_afk_events_to_note(600, 300))
    now = core.get_utc_now()
    first = ev(now - dt.timedelta(seconds=5000), 500, "afk")
    second = ev(now - dt.timedelta(seconds=9000), 500, "afk")
    s.state.queue_event(first, "first")
    s.state.queue_event(second, "second")
    # A 401 is not a verdict on the event: every queued answer would fail the
    # same way, so none of them may be discarded.
    c.insert_event.side_effect = _http_error(401)
    s.flush_pending()
    assert s.state.pending_events == [first, second]
    assert c.insert_event.call_count == 1


def test_post_event_returns_false_when_the_answer_is_permanently_dropped():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    [gap] = list(s.get_new_afk_events_to_note(600, 300))
    c.insert_event.side_effect = _http_error(400)
    # A permanent rejection discards the answer, so it never reached aw-server
    # and post_event must not report success for it.
    assert s.post_event(gap, "lunch") is False
    assert s.state.pending_events == []


def test_missing_bucket_is_recreated_and_the_answer_kept():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    [gap] = list(s.get_new_afk_events_to_note(600, 300))
    c.create_bucket.reset_mock()
    c.insert_event.side_effect = _http_error(404)
    assert s.post_event(gap, "lunch") is False
    # A 404 means the bucket is gone, not that the event is bad. The answer
    # stays queued and the bucket is recreated, so the next poll can save it
    # instead of dropping every answer behind it.
    assert len(s.state.pending_events) == 1
    c.create_bucket.assert_called_with(s.bucket_id, event_type="afktask")

    c.insert_event.side_effect = None
    s.flush_pending()
    assert s.state.pending_events == []
    assert s.state.recent_events[-1].data[core.DATA_KEY] == "lunch"


def test_server_error_keeps_the_answer_queued():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    [gap] = list(s.get_new_afk_events_to_note(600, 300))
    c.insert_event.side_effect = _http_error(500)
    assert s.post_event(gap, "lunch") is False
    # A 5xx is transient: the answer stays queued for the next poll.
    assert len(s.state.pending_events) == 1


def test_queued_answer_is_stored_after_the_gap_ages_out():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    [gap] = list(s.get_new_afk_events_to_note(600, 300))
    c.insert_event.side_effect = requests.ConnectionError("down")
    assert s.post_event(gap, "lunch") is False
    # The server returns, but by now the gap has aged out of the prompt window
    # (empty AFK events -> nothing new to ask about).
    c.insert_event.side_effect = None
    c.get_events.side_effect = lambda *_, **__: []
    assert list(s.get_new_afk_events_to_note(600, 300)) == []
    # The answer typed during the outage must still land on the server.
    assert c.insert_event.call_args.args[1].data[core.DATA_KEY] == "lunch"
    assert s.state.pending_events == []


def test_successful_insert_is_marked_seen():
    c = make_client({"aw-watcher-afk_host": {}}, recent_gap_events())
    s = AWAskAwayClient(c)
    [gap] = list(s.get_new_afk_events_to_note(600, 300))
    assert s.post_event(gap, "lunch") is True
    assert c.insert_event.call_args.args[1].data[core.DATA_KEY] == "lunch"
    assert list(s.get_new_afk_events_to_note(600, 300)) == []


def test_absence_longer_than_a_day_is_prompted():
    now = core.get_utc_now()
    gap = dt.timedelta(days=1, seconds=60)
    events = [
        ev(now - dt.timedelta(seconds=10), 10, "not-afk"),
        ev(now - dt.timedelta(seconds=10) - gap - dt.timedelta(seconds=100), 100, "not-afk"),
    ]
    assert len(list(AWAskAwayState([]).get_unseen_afk_events(events, 600, 300))) == 1


def test_empty_afk_bucket_does_not_crash():
    s = AWAskAwayClient(make_client({"aw-watcher-afk_host": {}}, []))
    assert list(s.get_new_afk_events_to_note(600, 300)) == []


def test_own_host_afk_bucket_preferred_over_others():
    c = make_client({"aw-watcher-afk_host": {}, "aw-watcher-afk_oldhost": {}}, [])
    assert AWAskAwayClient(c).afk_bucket_id == "aw-watcher-afk_host"


def test_prompt_text_long_absence_and_dst():
    # Run in a subprocess so TZ applies from interpreter start, like a long-running watcher.
    tz = "America/New_York"
    probe = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import datetime as d;"
            "print(int(d.datetime(2026,1,15,12,tzinfo=d.UTC).astimezone().utcoffset().total_seconds() // 3600),"
            "int(d.datetime(2026,7,15,12,tzinfo=d.UTC).astimezone().utcoffset().total_seconds() // 3600))",
        ],
        env={**os.environ, "TZ": tz},
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.stdout.split() != ["-5", "-4"]:
        # Windows' CRT and slim images without a zoneinfo database ignore Olson
        # names in TZ, so the expected local times would not hold there.
        pytest.skip(f"host does not resolve TZ={tz} through the zoneinfo database")
    code = (
        "import datetime as d, aw_core\n"
        "from aw_watcher_ask_away.core import prompt_text\n"
        "jan = aw_core.Event(timestamp=d.datetime(2026,1,15,12,tzinfo=d.UTC), duration=d.timedelta(hours=25))\n"
        "jul = aw_core.Event(timestamp=d.datetime(2026,7,15,12,tzinfo=d.UTC), duration=60)\n"
        "print(prompt_text(jan)); print(prompt_text(jul))\n"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        env={**os.environ, "TZ": tz},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert out[0] == "What were you doing from 07:00 - 08:00 (1500.0 minutes)?"
    assert out[1] == "What were you doing from 08:00 - 08:01 (1.0 minutes)?"
