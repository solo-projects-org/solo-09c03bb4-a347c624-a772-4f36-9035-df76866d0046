"""Roll splitting (分卷) and cut correction for one production session.

Domain model
------------
A trial (``trial_id``) is one production session ("场").  Its roll split is
registered exactly once as an ordered list of continuous rolls with UTC
whole-minute boundaries.  Roll ``i`` owns the half-open interval

    [start_minute, end_minute)

so the start boundary minute belongs to the roll and the end boundary minute
belongs to the next roll.  Adjacent rolls share one boundary
(``front.end == back.start``).

QC roll query is a read-only summary of the *moisture* series over that
interval:

* ``measured_minutes`` -- minutes with a real (non-missing) moisture value;
* ``missing_minutes``  -- every other minute in the interval.  Both a minute
  with no reading row and a row explicitly flagged ``missing`` count here;
* ``mean_moisture``    -- mean of the measured values, ``None`` when there is
  no measured minute.

Reading mutations (backfill / edit / mark-missing) refresh every roll summary
inside the same transaction (see ``service.apply_readings``), so readings and
roll summaries become visible together.

Cut correction
--------------
A correction names the two adjacent rolls around a cut (``front_roll_id``,
``back_roll_id``), the boundary time the operator saw (``seen_at``) and the
corrected time (``new_at``).  It is rejected (``CorrectionRejected`` -> 409)
when:

* ``seen_at`` is no longer the current shared boundary (the seen time moved,
  e.g. by an earlier correction);
* ``new_at`` is not strictly inside the current span of the two rolls,
  ``(front.start, back.end)`` -- the current two-side boundary points.

On success only the moisture records of the transferred interval
``[min(old, new), max(old, new))`` are read, using the latest readings
committed before the correction takes effect.  The block's measured count /
sum are delta-applied to the two stored summaries, the shared boundary is
moved (front end and back start together), and both summaries plus an audit
row commit in one transaction.  A rejected correction changes nothing: the
previously effective boundaries keep serving and committed reading edits stay
counted via the normal reading path.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from .db import Store
from .errors import (
    CorrectionRejected,
    RollNotFound,
    RollSplitExists,
    RollSplitNotFound,
    TrialNotFound,
)

MINUTE_FMT = "%Y-%m-%dT%H:%M:00+00:00"


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------


def as_utc_minute(value: datetime) -> datetime:
    """Normalize to UTC and reject sub-minute precision."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    if value.second or value.microsecond:
        raise ValueError("minute must be aligned to the minute")
    return value


def format_minute(value: datetime) -> str:
    return as_utc_minute(value).strftime(MINUTE_FMT)


def parse_minute(key: str) -> datetime:
    return datetime.fromisoformat(key).astimezone(timezone.utc)


def minute_span(start_key: str, end_key: str) -> int:
    return int((parse_minute(end_key) - parse_minute(start_key)).total_seconds() // 60)


def _now() -> str:
    return datetime.now(timezone.utc).strftime(MINUTE_FMT)


# ---------------------------------------------------------------------------
# payloads / serialization
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RollSpec:
    roll_id: str
    start_at: datetime


def roll_dict(row: Any) -> dict[str, Any]:
    return {
        "roll_id": row["roll_id"],
        "position": int(row["position"]),
        "start_at": row["start_minute"],
        "end_at": row["end_minute"],
        "total_minutes": int(row["total_minutes"]),
        "measured_minutes": int(row["measured_minutes"]),
        "missing_minutes": int(row["missing_minutes"]),
        "mean_moisture": (
            None if row["mean_moisture"] is None else float(row["mean_moisture"])
        ),
        "updated_at": row["updated_at"],
    }


def _stats_dict(
    total: int, measured: int, measured_sum: float, now: str
) -> dict[str, Any]:
    missing = total - measured
    mean = round(measured_sum / measured, 12) if measured > 0 else None
    return {
        "total_minutes": total,
        "measured_minutes": measured,
        "missing_minutes": missing,
        "measured_sum": measured_sum,
        "mean_moisture": mean,
        "updated_at": now,
    }


def _write_stats(
    store: Store,
    conn: Any,
    trial_id: str,
    roll_id: str,
    stats: dict[str, Any],
) -> None:
    store.upsert_roll_summary(
        conn,
        trial_id,
        roll_id,
        stats["total_minutes"],
        stats["measured_minutes"],
        stats["missing_minutes"],
        stats["measured_sum"],
        stats["mean_moisture"],
        stats["updated_at"],
    )


# ---------------------------------------------------------------------------
# summary maintenance (called from the reading mutation transaction)
# ---------------------------------------------------------------------------


def refresh_roll_summaries(
    store: Store, conn: Any, trial_id: str, now: str
) -> list[dict[str, Any]]:
    """Recompute every roll summary from raw moisture readings.

    Runs inside the caller's transaction.  Each roll's statistics are an exact
    aggregate over its current half-open interval, so reading mutations and
    their roll summaries commit together.  Returns the serialized summaries.
    """
    result: list[dict[str, Any]] = []
    for seg in store.fetch_roll_segments(conn, trial_id):
        start_key = seg["start_minute"]
        end_key = seg["end_minute"]
        total = minute_span(start_key, end_key)
        measured, measured_sum = store.roll_moisture_stats(
            conn, trial_id, start_key, end_key
        )
        stats = _stats_dict(total, measured, measured_sum, now)
        _write_stats(store, conn, trial_id, seg["roll_id"], stats)
        result.append(
            {
                "roll_id": seg["roll_id"],
                "position": int(seg["position"]),
                "start_at": start_key,
                "end_at": end_key,
                **{k: v for k, v in stats.items() if k != "measured_sum"},
            }
        )
    return result


# ---------------------------------------------------------------------------
# registration (once per session)
# ---------------------------------------------------------------------------


def _validate_registration(rolls: Sequence[RollSpec], end_at: datetime) -> None:
    if not rolls:
        raise ValueError("at least one roll is required")
    ids = [spec.roll_id for spec in rolls]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate roll_id in registration")
    starts = [as_utc_minute(spec.start_at) for spec in rolls]
    for prev, nxt in zip(starts, starts[1:]):
        if not prev < nxt:
            raise ValueError("roll start_at values must be strictly increasing")
    end = as_utc_minute(end_at)
    if not starts[-1] < end:
        raise ValueError("end_at must be after the last roll start_at")


def register_roll_split(
    store: Store,
    trial_id: str,
    rolls: Sequence[RollSpec],
    end_at: datetime,
) -> dict[str, Any]:
    """Register the single continuous roll split of a session."""
    _validate_registration(rolls, end_at)
    end_key = format_minute(end_at)
    now = _now()
    with store.transaction() as conn:
        if store.fetch_trial(conn, trial_id) is None:
            raise TrialNotFound(trial_id)
        if store.count_roll_segments(conn, trial_id) > 0:
            raise RollSplitExists(trial_id)

        start_keys = [format_minute(spec.start_at) for spec in rolls]
        for position, (spec, start_key) in enumerate(zip(rolls, start_keys)):
            segment_end = (
                end_key
                if position == len(rolls) - 1
                else start_keys[position + 1]
            )
            store.insert_roll_segment(
                conn, trial_id, spec.roll_id, position,
                start_key, segment_end, now,
            )
        # Readings may already have been uploaded before the split; build the
        # initial summaries from the committed raw series.
        refresh_roll_summaries(store, conn, trial_id, now)
        rows = store.fetch_rolls_with_summary(conn, trial_id)

    return {
        "trial_id": trial_id,
        "created_at": now,
        "rolls": [roll_dict(row) for row in rows],
    }


# ---------------------------------------------------------------------------
# read-only QC queries
# ---------------------------------------------------------------------------


def list_rolls(store: Store, trial_id: str) -> dict[str, Any]:
    with store.snapshot() as conn:
        if store.fetch_trial(conn, trial_id) is None:
            raise TrialNotFound(trial_id)
        rows = store.fetch_rolls_with_summary(conn, trial_id)
    if not rows:
        raise RollSplitNotFound(trial_id)
    return {"trial_id": trial_id, "rolls": [roll_dict(row) for row in rows]}


def get_roll(store: Store, trial_id: str, roll_id: str) -> dict[str, Any]:
    with store.snapshot() as conn:
        if store.fetch_trial(conn, trial_id) is None:
            raise TrialNotFound(trial_id)
        rows = store.fetch_rolls_with_summary(conn, trial_id)
    if not rows:
        raise RollSplitNotFound(trial_id)
    for row in rows:
        if row["roll_id"] == roll_id:
            return roll_dict(row)
    raise RollNotFound(roll_id)


def list_corrections(store: Store, trial_id: str) -> dict[str, Any]:
    with store.snapshot() as conn:
        if store.fetch_trial(conn, trial_id) is None:
            raise TrialNotFound(trial_id)
        rows = store.list_corrections(conn, trial_id)
    corrections: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        detail = item.pop("detail_json", None)
        item["detail"] = json.loads(detail) if detail else None
        corrections.append(item)
    return {"trial_id": trial_id, "corrections": corrections}


# ---------------------------------------------------------------------------
# cut correction
# ---------------------------------------------------------------------------


def _adjust_summary(
    row: Any, block: dict[str, float], sign: int
) -> dict[str, Any]:
    """Add (sign=+1) or remove (sign=-1) a transferred block from a summary."""
    total = int(row["total_minutes"]) + sign * int(block["total"])
    measured = int(row["measured_minutes"]) + sign * int(block["measured"])
    missing = int(row["missing_minutes"]) + sign * int(block["missing"])
    measured_sum = float(row["measured_sum"]) + sign * float(block["sum"])
    if total < 0 or measured < 0 or missing < 0 or measured > total:
        raise RuntimeError("correction delta violates roll summary invariants")
    return _stats_dict(total, measured, measured_sum, row["updated_at"])


def _record_rejection(
    store: Store,
    trial_id: str,
    front_roll_id: str,
    back_roll_id: str,
    seen_key: str,
    new_key: str,
    exc: CorrectionRejected,
    now: str,
) -> None:
    """Audit a rejected correction in its own transaction.

    Best effort: audit storage must never turn a 409 rejection into a 500.
    """
    try:
        with store.transaction() as conn:
            store.insert_correction(
                conn,
                {
                    "trial_id": trial_id,
                    "front_roll_id": front_roll_id,
                    "back_roll_id": back_roll_id,
                    "seen_at": seen_key,
                    "new_at": new_key,
                    "old_boundary_at": exc.details.get("current_at"),
                    "transferred_start": None,
                    "transferred_end": None,
                    "transfer_minutes": None,
                    "direction": None,
                    "status": "rejected",
                    "reason": exc.reason,
                    "detail_json": json.dumps(
                        exc.details, ensure_ascii=False, default=str
                    ),
                    "created_at": now,
                },
            )
    except Exception:  # pragma: no cover - audit best effort
        pass


def correct_boundary(
    store: Store,
    trial_id: str,
    front_roll_id: str,
    back_roll_id: str,
    seen_at: datetime,
    new_at: datetime,
) -> dict[str, Any]:
    """Move the shared boundary between two adjacent rolls.

    See the module docstring for the rules.  Raises
    ``CorrectionRejected`` (mapped to HTTP 409) when the request cannot be
    applied; in that case no boundary or summary changes.
    """
    seen_key = format_minute(seen_at)
    new_key = format_minute(new_at)
    now = _now()

    try:
        with store.transaction() as conn:
            if store.fetch_trial(conn, trial_id) is None:
                raise TrialNotFound(trial_id)
            segments = store.fetch_roll_segments(conn, trial_id)
            if not segments:
                raise RollSplitNotFound(trial_id)

            by_id = {row["roll_id"]: row for row in segments}
            front = by_id.get(front_roll_id)
            back = by_id.get(back_roll_id)
            if front is None or back is None:
                raise RollNotFound(
                    f"roll '{front_roll_id}' or '{back_roll_id}' "
                    f"is not part of trial '{trial_id}'"
                )
            front_pos = int(front["position"])
            back_pos = int(back["position"])
            if back_pos != front_pos + 1:
                raise CorrectionRejected(
                    "rolls_not_adjacent",
                    f"rolls '{front_roll_id}' and '{back_roll_id}' are not "
                    "adjacent in the registered production order",
                    front_position=front_pos,
                    back_position=back_pos,
                )

            # The shared boundary is front's end and back's start.
            old_key = front["end_minute"]
            if back["start_minute"] != old_key:
                raise CorrectionRejected(
                    "boundary_inconsistent",
                    "the two rolls do not share one boundary in the database",
                    front_end=old_key,
                    back_start=back["start_minute"],
                )

            # Optimistic check: the operator must have seen the current cut.
            if seen_key != old_key:
                raise CorrectionRejected(
                    "seen_time_changed",
                    f"the seen time {seen_key!r} is no longer the current "
                    f"boundary {old_key!r}; re-query the roll split and retry",
                    provided_seen_at=seen_key,
                    current_at=old_key,
                )

            # The new cut must stay inside the span currently covered by the
            # two rolls, i.e. strictly between the two outer side boundaries.
            left_key = front["start_minute"]
            right_key = back["end_minute"]
            if not (left_key < new_key < right_key):
                raise CorrectionRejected(
                    "new_time_out_of_range",
                    f"new boundary {new_key!r} must be strictly between the "
                    f"current side boundaries {left_key!r} and {right_key!r}",
                    new_at=new_key,
                    left_at=left_key,
                    right_at=right_key,
                    current_at=old_key,
                )

            old_dt = parse_minute(old_key)
            new_dt = parse_minute(new_key)
            lo_dt = min(old_dt, new_dt)
            hi_dt = max(old_dt, new_dt)
            lo_key = format_minute(lo_dt)
            hi_key = format_minute(hi_dt)
            block_minutes = minute_span(lo_key, hi_key)

            # The ONLY raw moisture read of a correction: the transferred
            # half-open interval, with the latest committed readings.
            block_measured, block_sum = store.roll_moisture_stats(
                conn, trial_id, lo_key, hi_key
            )
            block_missing = block_minutes - block_measured
            block = {
                "total": block_minutes,
                "measured": block_measured,
                "missing": block_missing,
                "sum": block_sum,
            }

            front_row = store.fetch_roll_summary(conn, trial_id, front_roll_id)
            back_row = store.fetch_roll_summary(conn, trial_id, back_roll_id)
            if front_row is None or back_row is None:  # pragma: no cover
                raise RuntimeError("roll summary rows are missing")

            if new_dt > old_dt:
                # [old, new) was inside the BACK roll's old interval and is
                # handed to the FRONT roll.
                direction = "back_to_front"
                front_stats = _adjust_summary(front_row, block, +1)
                back_stats = _adjust_summary(back_row, block, -1)
            elif new_dt < old_dt:
                # [new, old) was inside the FRONT roll's old interval and is
                # handed to the BACK roll.
                direction = "front_to_back"
                front_stats = _adjust_summary(front_row, block, -1)
                back_stats = _adjust_summary(back_row, block, +1)
            else:
                # Moving the boundary onto itself: nothing is transferred and
                # the stored summaries/boundary are left untouched (only the
                # applied audit row is written).
                direction = "noop"

            if direction != "noop":
                # Boundary and both summaries commit together.
                store.move_roll_boundary(
                    conn, trial_id, front_roll_id, back_roll_id, new_key, now
                )
                _write_stats(store, conn, trial_id, front_roll_id, front_stats)
                _write_stats(store, conn, trial_id, back_roll_id, back_stats)

            transfer_start = lo_key if direction != "noop" else old_key
            transfer_end = hi_key if direction != "noop" else old_key
            transfer_minutes = block_minutes if direction != "noop" else 0
            correction_id = store.insert_correction(
                conn,
                {
                    "trial_id": trial_id,
                    "front_roll_id": front_roll_id,
                    "back_roll_id": back_roll_id,
                    "seen_at": seen_key,
                    "new_at": new_key,
                    "old_boundary_at": old_key,
                    "transferred_start": transfer_start,
                    "transferred_end": transfer_end,
                    "transfer_minutes": transfer_minutes,
                    "direction": direction,
                    "status": "applied",
                    "reason": None,
                    "detail_json": json.dumps(
                        {
                            "block_measured_minutes": block_measured,
                            "block_missing_minutes": block_missing,
                            "block_measured_sum": round(block_sum, 12),
                        },
                        ensure_ascii=False,
                    ),
                    "created_at": now,
                },
            )

            rolls = [
                roll_dict(row)
                for row in store.fetch_rolls_with_summary(conn, trial_id)
            ]
            front_out = next(r for r in rolls if r["roll_id"] == front_roll_id)
            back_out = next(r for r in rolls if r["roll_id"] == back_roll_id)

        return {
            "correction_id": correction_id,
            "trial_id": trial_id,
            "status": "applied",
            "front_roll_id": front_roll_id,
            "back_roll_id": back_roll_id,
            "seen_at": seen_key,
            "old_boundary_at": old_key,
            "new_at": new_key,
            "direction": direction,
            "transferred": {
                "start_at": transfer_start,
                "end_at": transfer_end,
                "minutes": transfer_minutes,
                "measured_minutes": block_measured,
                "missing_minutes": block_missing,
                "measured_sum": round(block_sum, 12),
            },
            "front": front_out,
            "back": back_out,
            "rolls": rolls,
            "updated_at": now,
        }
    except CorrectionRejected as exc:
        _record_rejection(
            store, trial_id, front_roll_id, back_roll_id,
            seen_key, new_key, exc, now,
        )
        raise
