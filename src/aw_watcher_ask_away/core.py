# ruff: noqa: EM101, EM102
import datetime
import logging
from collections import deque
from collections.abc import Iterable
from copy import deepcopy
from functools import cached_property
from http import HTTPStatus
from itertools import pairwise
from typing import Any

import aw_core
import aw_transform
from aw_client.client import ActivityWatchClient
from requests.exceptions import HTTPError, RequestException

WATCHER_NAME = "aw-watcher-ask-away"
LOCAL_TIMEZONE = datetime.datetime.now().astimezone().tzinfo
DATA_KEY = "message"
"""What field in the event data to store the user's message in."""

_SERVER_WIDE_CLIENT_ERRORS = frozenset(
    {
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.REQUEST_TIMEOUT,
        HTTPStatus.TOO_MANY_REQUESTS,
    }
)
"""4xx responses that say nothing about the event itself, only about the server or the credentials.

A 408 is per-request rather than per-event, but it is still not a verdict on the
event: retrying on the next poll is right and discarding the answer is not. It
is grouped here because the handling is the same (keep the queue, stop the pass).
"""


class AWWatcherAskAwayError(Exception):
    pass


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def find_afk_bucket(buckets: dict[str, Any], hostname: str | None = None):
    # Prefer this host's bucket: a renamed host or synced buckets leave other afk buckets around.
    if hostname is not None and (own := f"aw-watcher-afk_{hostname}") in buckets:
        return own
    match [bucket for bucket in buckets if "afk" in bucket]:
        case []:
            raise AWWatcherAskAwayError("Cannot find the afk bucket.")
        case [bucket]:
            return bucket
        case _:
            raise AWWatcherAskAwayError(f"Found too many afk buckets: {buckets}.")


def is_afk(event: aw_core.Event) -> bool:
    return event.data["status"] == "afk"


def squash_overlaps(events: list[aw_core.Event]) -> list[aw_core.Event]:
    # Make a deep copy because the period_union function edits the events instead of returning new ones.
    return aw_transform.sort_by_timestamp(aw_transform.period_union(deepcopy(events), []))


def get_utc_now():
    return datetime.datetime.now().astimezone(datetime.UTC)


def get_gaps(events: list[aw_core.Event]):
    flattened_events = aw_transform.sort_by_timestamp(squash_overlaps(events))
    for first, second in pairwise(flattened_events):
        first_end = first.timestamp + first.duration
        if first_end < second.timestamp:
            yield aw_core.Event(None, first_end, second.timestamp - first_end)


def prompt_text(event: aw_core.Event) -> str:
    # astimezone() with no argument uses the current local offset, so times stay right across DST.
    start_time_str = event.timestamp.astimezone().strftime("%I:%M")
    end_time_str = (event.timestamp + event.duration).astimezone().strftime("%I:%M")
    minutes = event.duration.total_seconds() / 60
    return f"What were you doing from {start_time_str} - {end_time_str} ({minutes:.1f} minutes)?"


class AWAskAwayClient:
    def __init__(self, client: ActivityWatchClient):
        self.client = client
        self.bucket_id = f"{WATCHER_NAME}_{self.client.client_hostname}"

        if self.bucket_id not in self._all_buckets:
            # TODO: Look into why aw-watcher-afk uses queued=True here.
            client.create_bucket(self.bucket_id, event_type="afktask")

        recent_events = deque(maxlen=10)
        recent_events.extend(aw_transform.sort_by_timestamp(client.get_events(self.bucket_id, limit=10)))
        self.state = AWAskAwayState(recent_events)

        self.afk_bucket_id = find_afk_bucket(self._all_buckets, self.client.client_hostname)

    @cached_property
    def _all_buckets(self):
        return self.client.get_buckets()

    def post_event(self, event: aw_core.Event, message: str) -> bool:
        """Store the answer on the server, retrying later if the insert fails.

        A failed insert means aw-server is unreachable, so the answer is queued
        and retried by `flush_pending` instead of being dropped. Returns True
        only once the answer has reached aw-server: False while it is still
        queued, and False if the server permanently rejected it (the answer is
        unsaved then, even though it is no longer retried).
        """
        self.state.queue_event(event, message)
        dropped = self.flush_pending()
        return not any(e is event for e in self.state.pending_events) and not any(e is event for e in dropped)

    def _ensure_bucket(self) -> None:
        """Recreate the event bucket after the server lost it.

        `create_bucket` is idempotent (aw-server PUTs the bucket), so calling it
        when the bucket already exists is harmless. A transport failure here is
        logged and retried on the next poll; it must never kill the watcher.
        """
        try:
            self.client.create_bucket(self.bucket_id, event_type="afktask")
        except RequestException:
            logger.exception("Failed to recreate the event bucket; will retry on the next poll.")

    def flush_pending(self) -> list[aw_core.Event]:
        """Store answers queued while aw-server was unreachable.

        Called on every poll so a queued answer lands as soon as the server
        returns, even if its gap has aged out of the prompt window.

        A transport failure keeps the answer queued and stops the pass: the
        server is down, so every event would fail the same way. Any other
        failure is permanent for that event (for example an event that cannot
        be serialized), so it is dropped instead of blocking every answer
        queued behind it. A 4xx response is also permanent: the server
        understood the request and rejected it, so retrying cannot help. Two
        classes are exceptions: a 404 means the bucket is gone, not that the
        event is bad, so the bucket is recreated and the answer kept; an auth
        or rate-limit 4xx is server-wide, so it stops the pass and keeps every
        queued answer instead of discarding them one by one.

        Returns the events that were permanently dropped, so a caller can tell
        a saved answer from a discarded one.
        """
        dropped: list[aw_core.Event] = []
        for event in list(self.state.pending_events):
            try:
                self.client.insert_event(self.bucket_id, event)
            except HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                if status == HTTPStatus.NOT_FOUND:
                    # The bucket is gone (deleted in the web UI, or a fresh
                    # server database). Dropping the event would discard every
                    # answer queued behind it and re-prompt for the same gap
                    # forever. Recreate the bucket and retry on the next poll.
                    logger.exception("The event bucket is missing; recreating it.")
                    self._ensure_bucket()
                    return dropped
                if status in _SERVER_WIDE_CLIENT_ERRORS:
                    # Auth and rate-limit failures are not per-event: every
                    # queued answer fails the same way. Dropping them one by
                    # one would discard answers the user typed for no reason,
                    # so stop the pass and retry on the next poll.
                    logger.exception("Server refused the request; will retry on the next poll.")
                    return dropped
                if status is not None and 400 <= status < 500:
                    # Permanent rejection (malformed or invalid event). Dropping
                    # it lets the answers behind it land. The gap is recorded as
                    # failed so it is not asked about again: re-prompting cannot
                    # fix a permanently rejected event, and the re-prompted gap
                    # is yielded first, so the loop would wedge every later gap.
                    logger.exception("Dropping an event the server rejected.")
                    self.state.pending_events.remove(event)
                    self.state.failed_events.append(event)
                    dropped.append(event)
                    continue
                # A 5xx is transient: keep it queued and retry next poll.
                logger.exception("Failed to save the event; will retry on the next poll.")
                return dropped
            except RequestException:
                # The server is unreachable. Any failure here must not kill the
                # watcher: an uncaught error reaches main(), which exits and
                # drops every queued answer. Keep it queued and retry next poll.
                logger.exception("Failed to save the event; will retry on the next poll.")
                return dropped
            except Exception:
                # Permanent per-event failure. Dropping it lets the answers
                # behind it land; recording it as failed keeps the same gap from
                # being re-prompted forever (see the 4xx branch above).
                logger.exception("Dropping an event that can never be saved.")
                self.state.pending_events.remove(event)
                self.state.failed_events.append(event)
                dropped.append(event)
                continue
            self.state.pending_events.remove(event)
            self.state.recent_events.append(event)
        return dropped

    def get_new_afk_events_to_note(self, seconds: float, durration_thresh: float):
        """Check whether we recently finished a large AFK event.

        Parameters
        ----------
        seconds : float
            The number of seconds to look into the past for events.
        durration_thresh : float
            The number of seconds you need to be away before reporting on it.
        """
        self.flush_pending()
        try:
            events = self.client.get_events(self.afk_bucket_id, limit=10)
            if not events or is_afk(events[0]):  # Currently AFK, wait to bring up the prompt.
                return
            yield from self.state.get_unseen_afk_events(events, seconds, durration_thresh)
        except RequestException:
            logger.exception("Failed to get events from the server.")
            return


class AWAskAwayState:
    def __init__(self, recent_events: Iterable[aw_core.Event]):
        self.recent_events = recent_events if isinstance(recent_events, deque) else deque(recent_events, 10)
        """The recent events we have posted to the aw-watcher-ask-away bucket.

        This is used to avoid asking the user to log an absence that they have already logged.

        Sorted from earliest to most recent."""

        self.pending_events: list[aw_core.Event] = []
        """Answers typed by the user that have not reached aw-server yet.

        Retried by `AWAskAwayClient.flush_pending` so an outage does not lose
        them, and checked by `has_event` so the same gap is not asked twice."""

        self.failed_events: deque[aw_core.Event] = deque(maxlen=10)
        """Answers the server permanently rejected.

        Checked by `has_event` so a gap that can never be saved is not asked
        about again: a re-prompt cannot fix a malformed event, and the
        re-prompted gap is yielded first, wedging every later gap behind it."""

    def has_event(self, new: aw_core.Event, overlap_thresh: float = 0.95) -> bool:
        """Check whether we have already posted an event that overlaps with the new event.

        The self.recent_events data structure used to be a dictionary with keys as timestamp/durration.
        This method merely checked to see if the new event's (timestamp, durration) tuple was in the dictionary.

        However, for some reason the events coming from the aw-server seem to be slightly inconsistent at times.
        For example, look at the logs below:

            2023-09-23 19:33:45 [DEBUG]: Got events from the server: [('2023-09-23T23:33:37.730000+00:00', 'not-afk'), ...]
            2023-09-23 19:33:58 [DEBUG]: Got events from the server: [('2023-09-23T23:33:37.730000+00:00', 'not-afk'), ('2023-09-23T23:33:37.729000+00:00', 'not-afk'), ...]

        The second query returns an overlapping 'not-afk' event with a slightly earlier timestamp.
        This duplication + offset combination was causing us to double ask the user for input.
        Using overlaps with a percentage is more robust against this kind of thing.
        """  # noqa: E501
        for recent in [*self.pending_events, *self.failed_events, *self.recent_events]:
            overlap_start = max(recent.timestamp, new.timestamp)
            overlap_end = min(recent.timestamp + recent.duration, new.timestamp + new.duration)
            overlap = overlap_end - overlap_start
            if overlap / new.duration > overlap_thresh:
                return True
        return False

    def queue_event(self, event: aw_core.Event, message: str):
        """Attach the answer and hold the event until it is stored on the server."""
        assert not self.has_event(event)  # noqa: S101
        event.data[DATA_KEY] = message
        event["id"] = None  # Wipe the ID so we don't edit the AFK event.
        logger.debug(f"Queueing event: {event}")
        self.pending_events.append(event)

    def get_unseen_afk_events(self, events: list[aw_core.Event], recency_thresh: float, durration_thresh: float):
        """Check whether we recently finished a large AFK event.

        Parameters
        ----------
        events : list[aw_core.Event]
            The events to check for AFK events.
        seconds : float
            Events more than this many seconds ago will be ignored.
        durration_thresh : float
            Events with a durration less than this many seconds will be ignored.
        """
        events_log = [
            (e.timestamp.astimezone(LOCAL_TIMEZONE).isoformat(), e.duration.total_seconds(), e.data["status"])
            for e in events
        ]
        logger.debug(f"Checking for unseen in: {events_log}")

        # Filter out events that have zero length. Sometimes a zero length not-afk event is generated if you open
        # up your computer from being suspended but don't do anything with it. This event is overwritten soon and
        # doesn't exist in later queries. If we don't filter them out we can ask the user to fill the time in twice.
        events = [e for e in events if e.duration.total_seconds() > 0]

        # Use gaps in non-afk events instead of the afk-events themselves to handle when the computer
        # is suspended or powered off.
        non_afk_events = squash_overlaps([e for e in events if not is_afk(e)])
        pseudo_afk_events = list(get_gaps(non_afk_events))

        pseudo_afk_events = [e for e in pseudo_afk_events if not self.has_event(e)]
        buffered_now = get_utc_now() - datetime.timedelta(seconds=recency_thresh)
        for event in pseudo_afk_events:
            long_enough = event.duration.total_seconds() > durration_thresh
            recent_enough = event.timestamp + event.duration > buffered_now
            if long_enough and recent_enough:
                logger.debug(f"Found event to note: {event}")
                yield event
