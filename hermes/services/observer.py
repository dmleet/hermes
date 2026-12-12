"""Observer stage: watch active grab attempts in their torrent clients (docs/plan.md 5.8).

One ``tick`` polls every instance that has active attempts and moves acquisitions:

    SUBMITTED   -> DOWNLOADING      first bytes arrive
    DOWNLOADING -> READY_FOR_BEETS  finished, seeding, and moved to the completed path
    DOWNLOADING -> STALLED -> SUBMITTED (next candidate) | FAILED   no progress for stall_hours
    SUBMITTED   -> STALLED          no first byte for stall_hours (queued or paused)
    any         -> FAILED           torrent gone from its client, or in error, for TROUBLE_GRACE

A browser add (origin ``browser``, taken over from the inbox first, ``services.inbox``) has
no other candidate: a stall or an error is a warning on its page and it is watched until it
finishes or leaves the client.

The same function is the startup reconcile: it trusts the client, never memory.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from hermes.domain.models import Acquisition, Event, GrabAttempt, GrabOutcome, Origin, utcnow
from hermes.domain.state import AcquisitionState as S
from hermes.domain.state import transition
from hermes.integrations.torrents import CLIENT_ERRORS, Phase, TorrentStatus
from hermes.services import inbox
from hermes.services.context import Context
from hermes.services.submit import submit

log = logging.getLogger(__name__)

ACTIVE_STATES = {S.SUBMITTED, S.DOWNLOADING}
MOVE_GRACE = timedelta(minutes=10)
# How long a torrent may be missing from its client, or in an error state, before Hermes gives
# up on it. A restarted daemon loads a large session in the background and answers with a
# partial map for minutes; a storage blip puts torrents in Error until a recheck. Giving up
# on a tick count wrote off downloads that came back and finished.
TROUBLE_GRACE = timedelta(minutes=15)


def active_attempts(session: Session) -> list[GrabAttempt]:
    rows = session.scalars(
        select(GrabAttempt)
        .join(Acquisition, GrabAttempt.acquisition_id == Acquisition.id)
        .where(GrabAttempt.outcome == GrabOutcome.ACTIVE, Acquisition.state.in_(ACTIVE_STATES))
    ).all()
    return list(rows)


def _aware(dt: datetime) -> datetime:
    """SQLite hands timezone-aware columns back naive; every stored time is UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _note_once(session: Session, acq: Acquisition, message: str, **kw: Any) -> None:
    """Add an event unless the last one already says the same thing (poll loops)."""
    if acq.events and acq.events[-1].message == message:
        return
    session.add(Event(acquisition=acq, message=message, **kw))


async def _fallback(session: Session, ctx: Context, acq: Acquisition, reason: str) -> bool:
    """After a stalled or broken attempt: fall back to the next candidate, but only when the
    policy would have allowed that grab without a human. Otherwise wait in STALLED for an
    approval, which is exactly what a grab is. A browser add has no other candidate: it
    keeps being watched, with the reason on its page. Returns whether it fell back."""
    if acq.origin == Origin.BROWSER:
        _note_once(
            session,
            acq,
            f"{reason}; still watching (a browser add has no other candidate to fall back to)",
            level="warning",
        )
        session.commit()
        return False
    transition(session, acq, S.STALLED, reason, level="warning")
    session.commit()
    policy = ctx.policy
    if policy.dry_run or policy.approval.timid:
        session.add(
            Event(
                acquisition=acq,
                message="next candidate needs approval (dry_run or timid); waiting",
            )
        )
        session.commit()
        return True
    try:
        await submit(session, ctx, acq)
    except Exception as exc:  # noqa: BLE001 - never leave it stranded in STALLED
        session.rollback()
        transition(
            session,
            acq,
            S.FAILED,
            f"fallback submit failed: {type(exc).__name__}: {exc}",
            data={"retryable": True},
        )
        session.commit()
    return True


# When each attempt was first seen missing from its client, or in error, in this process. A
# restart forgets them and the grace starts over: that only ever waits longer.
_missing_since: dict[int, datetime] = {}
_error_since: dict[int, datetime] = {}


def _trouble_for(seen: dict[int, datetime], attempt_id: int, now: datetime) -> timedelta:
    """How long the trouble recorded in ``seen`` has lasted, starting the clock now."""
    first = seen.setdefault(attempt_id, now)
    return _aware(now) - _aware(first)


async def observe_attempt(
    session: Session,
    ctx: Context,
    attempt: GrabAttempt,
    status: TorrentStatus | None,
    now: datetime,
) -> None:
    acq = attempt.acquisition
    kind = ctx.client_kind(attempt.client_instance)
    if status is None:
        if _trouble_for(_missing_since, attempt.id, now) < TROUBLE_GRACE:
            _note_once(
                session,
                acq,
                f"torrent {attempt.infohash} not reported by {kind}; giving it "
                f"{TROUBLE_GRACE} to reappear (a restarting daemon loads its session slowly)",
            )
            session.commit()
            return
        _missing_since.pop(attempt.id, None)
        attempt.outcome = GrabOutcome.REMOVED
        transition(
            session,
            acq,
            S.FAILED,
            f"torrent {attempt.infohash} is no longer in "
            f"{ctx.client_label(attempt.client_instance)}",
            data={"attempt_id": attempt.id},
        )
        session.commit()
        return
    _missing_since.pop(attempt.id, None)

    total_done = status.total_done
    if total_done > (attempt.last_total_done or 0):
        attempt.last_total_done = total_done
        attempt.last_progress_at = now

    if status.phase == Phase.ERROR:
        if _trouble_for(_error_since, attempt.id, now) < TROUBLE_GRACE:
            _note_once(
                session,
                acq,
                f"{kind} reports an error for {status.name}; giving it {TROUBLE_GRACE} "
                "to recover (a storage blip clears on a recheck)",
                level="warning",
            )
            session.commit()
            return
        if await _fallback(session, ctx, acq, f"{kind} reports an error for {status.name}"):
            _error_since.pop(attempt.id, None)
            attempt.outcome = GrabOutcome.FAILED
        return
    _error_since.pop(attempt.id, None)

    if acq.state == S.SUBMITTED and (total_done > 0 or status.phase == Phase.ACTIVE):
        transition(
            session,
            acq,
            S.DOWNLOADING,
            f"downloading: {status.name}",
            data={"total_done": total_done, "total_wanted": status.total_wanted},
        )
        session.commit()

    # A complete torrent is done whether it seeds, waits in a queue or is paused; one the
    # client is still checking or moving is not.
    finished = status.complete and status.phase not in (Phase.BUSY, Phase.ERROR)
    moved = status.save_path.rstrip("/") == attempt.completed_location.rstrip("/")
    if finished and not moved:
        # The client moves on the finished alert; an adopted torrent that was already complete
        # never gets that alert and stays where it is. Give the move a grace period, then
        # accept the actual location: the files are there and beets copies from anywhere.
        since = _aware(attempt.last_progress_at or attempt.added_at)
        if _aware(now) - since < MOVE_GRACE:
            _note_once(
                session,
                acq,
                f"finished; waiting for {kind} to move to {attempt.completed_location}",
                data={"save_path": status.save_path},
            )
            session.commit()
            return
        session.add(
            Event(
                acquisition=acq,
                level="warning",
                message=f"{kind} did not move the torrent; using its actual location "
                f"{status.save_path}",
            )
        )
        moved = True
    if finished and moved:
        attempt.outcome = GrabOutcome.COMPLETED
        attempt.completed_at = now
        attempt.completed_path = status.content_path
        if acq.state == S.SUBMITTED:  # finished within one poll interval
            transition(session, acq, S.DOWNLOADING, "downloading (completed before first poll)")
        transition(
            session,
            acq,
            S.READY_FOR_BEETS,
            f"download complete at {attempt.completed_path}",
            data={
                "attempt_id": attempt.id,
                "completed_path": attempt.completed_path,
                "beets_path": ctx.policy.paths.to_beets(attempt.completed_path),
                "total_done": total_done,
            },
        )
        session.commit()
        return

    stall_after = timedelta(hours=ctx.policy.torrents.stall_hours)
    last = _aware(attempt.last_progress_at or attempt.added_at)
    # SUBMITTED too: a torrent the client keeps queued (its active-download limit) or paused
    # never gets a first byte, and without this it would wait there for good.
    stalled = acq.state in (S.SUBMITTED, S.DOWNLOADING) and _aware(now) - last > stall_after
    if stalled and await _fallback(
        session,
        ctx,
        acq,
        f"no progress for {ctx.policy.torrents.stall_hours}h "
        f"({total_done / 1e6:.0f} MB done, {status.num_seeds} seeds)",
    ):
        attempt.outcome = GrabOutcome.STALLED


async def tick(session: Session, ctx: Context, now: datetime | None = None) -> dict[str, int]:
    """Poll the torrent clients for every active attempt. Returns counts for logging/tests."""
    now = now or utcnow()
    counts: dict[str, int] = defaultdict(int)
    # First the inbox, so a torrent taken over now is observed in this same tick.
    try:
        for key, n in (await inbox.tick(session, ctx, now)).items():
            counts[f"inbox_{key}"] += n
    except Exception:  # noqa: BLE001 - the inbox must never stop the watch on downloads
        log.exception("inbox pass failed")
        session.rollback()
        counts["inbox_errors"] += 1
    by_instance: dict[str, list[GrabAttempt]] = defaultdict(list)
    for attempt in active_attempts(session):
        by_instance[attempt.client_instance].append(attempt)

    for instance, attempts in by_instance.items():
        client = ctx.torrent_clients.get(instance)
        if client is None:
            counts["unconfigured_instance"] += len(attempts)
            continue
        try:
            statuses = await client.statuses([a.infohash for a in attempts])
        except CLIENT_ERRORS:
            counts["unreachable"] += len(attempts)
            continue  # transient; try again next tick, never fail acquisitions for this
        for attempt in attempts:
            try:
                await observe_attempt(
                    session, ctx, attempt, statuses.get(attempt.infohash.lower()), now
                )
                session.commit()  # progress bookkeeping must persist even when no state changed
                counts["observed"] += 1
            except Exception:  # noqa: BLE001 - one bad row must not stop the others
                log.exception("observing attempt %s failed", attempt.id)
                session.rollback()
                counts["errors"] += 1
    return dict(counts)
