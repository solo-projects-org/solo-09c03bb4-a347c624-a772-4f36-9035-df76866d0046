"""End-to-end tests for roll splitting, QC summaries and cut correction.

The reference helpers recompute roll statistics straight from the raw
``readings`` table and the current ``roll_segments`` boundaries, so every
API assertion is checked against an independent implementation.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.db import Store
from app.main import create_app

BASE = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)


def minute(offset: int) -> str:
    return (BASE + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:00+00:00")


def minute_dt(offset: int) -> datetime:
    return BASE + timedelta(minutes=offset)


def moisture_reading(offset: int, value: float | None = None, missing: bool = False) -> dict:
    payload: dict = {"minute": minute(offset), "missing": missing}
    if value is not None:
        payload["value"] = value
    return payload


def make_trial(client: TestClient, trial_id: str = "roll-session", max_lag: int = 2) -> None:
    response = client.post(
        "/trials", json={"trial_id": trial_id, "max_lag": max_lag}
    )
    assert response.status_code == 201, response.text


def register_split(
    client: TestClient,
    rolls: list[tuple[str, int]],
    end_offset: int,
    trial_id: str = "roll-session",
) -> dict:
    response = client.post(
        f"/trials/{trial_id}/rolls",
        json={
            "rolls": [
                {"roll_id": roll_id, "start_at": minute(start_offset)}
                for roll_id, start_offset in rolls
            ],
            "end_at": minute(end_offset),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def put_moisture(client: TestClient, readings: list[dict], trial_id: str = "roll-session") -> dict:
    response = client.put(
        f"/trials/{trial_id}/readings",
        json={"moisture": readings},
    )
    assert response.status_code == 200, response.text
    return response.json()


def get_rolls(client: TestClient, trial_id: str = "roll-session") -> list[dict]:
    response = client.get(f"/trials/{trial_id}/rolls")
    assert response.status_code == 200, response.text
    return response.json()["rolls"]


def correct(
    client: TestClient,
    front: str,
    back: str,
    seen_offset: int,
    new_offset: int,
    trial_id: str = "roll-session",
) -> tuple[int, dict]:
    response = client.post(
        f"/trials/{trial_id}/roll-corrections",
        json={
            "front_roll_id": front,
            "back_roll_id": back,
            "seen_at": minute(seen_offset),
            "new_at": minute(new_offset),
        },
    )
    return response.status_code, response.json()


def reference_rolls(store: Store, trial_id: str = "roll-session") -> dict[str, dict]:
    """Independent full recompute of every roll from raw readings + segments."""
    with store.snapshot() as conn:
        segments = conn.execute(
            "SELECT roll_id, start_minute, end_minute FROM roll_segments "
            "WHERE trial_id = ? ORDER BY position",
            (trial_id,),
        ).fetchall()
        rows = conn.execute(
            "SELECT minute, value, missing FROM readings "
            "WHERE trial_id = ? AND series = 'moisture'",
            (trial_id,),
        ).fetchall()
    raw: dict[str, float] = {}
    for row in rows:
        if not row["missing"]:
            raw[row["minute"]] = row["value"]
    expected: dict[str, dict] = {}
    for seg in segments:
        start = datetime.fromisoformat(seg["start_minute"])
        end = datetime.fromisoformat(seg["end_minute"])
        total = int((end - start).total_seconds() // 60)
        values: list[float] = []
        current = start
        while current < end:
            key = current.strftime("%Y-%m-%dT%H:%M:00+00:00")
            if key in raw:
                values.append(raw[key])
            current += timedelta(minutes=1)
        expected[seg["roll_id"]] = {
            "start_at": seg["start_minute"],
            "end_at": seg["end_minute"],
            "total_minutes": total,
            "measured_minutes": len(values),
            "missing_minutes": total - len(values),
            "mean_moisture": (sum(values) / len(values)) if values else None,
        }
    return expected


def assert_rolls_match_reference(client: TestClient, store: Store,
                                 trial_id: str = "roll-session") -> None:
    actual = {roll["roll_id"]: roll for roll in get_rolls(client, trial_id)}
    expected = reference_rolls(store, trial_id)
    assert set(actual) == set(expected)
    for roll_id, want in expected.items():
        got = actual[roll_id]
        assert got["start_at"] == want["start_at"], roll_id
        assert got["end_at"] == want["end_at"], roll_id
        assert got["total_minutes"] == want["total_minutes"], roll_id
        assert got["measured_minutes"] == want["measured_minutes"], roll_id
        assert got["missing_minutes"] == want["missing_minutes"], roll_id
        if want["mean_moisture"] is None:
            assert got["mean_moisture"] is None, (roll_id, got["mean_moisture"])
        else:
            assert got["mean_moisture"] == pytest.approx(
                want["mean_moisture"], abs=1e-9
            ), roll_id


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------


def test_register_split_builds_summaries_from_existing_readings(client):
    make_trial(client)
    put_moisture(
        client, [moisture_reading(i, 100.0 + i) for i in range(0, 120)]
    )
    body = register_split(client, [("R1", 0), ("R2", 60)], 120)
    assert body["trial_id"] == "roll-session"
    r1, r2 = body["rolls"]
    assert (r1["roll_id"], r1["position"], r1["start_at"], r1["end_at"]) == (
        "R1", 0, minute(0), minute(60)
    )
    assert (r2["roll_id"], r2["position"], r2["start_at"], r2["end_at"]) == (
        "R2", 1, minute(60), minute(120)
    )
    assert (r1["total_minutes"], r1["measured_minutes"], r1["missing_minutes"]) == (60, 60, 0)
    assert r1["mean_moisture"] == pytest.approx(129.5)  # mean(100..159)
    assert r2["mean_moisture"] == pytest.approx(189.5)  # mean(160..219)

    single = client.get("/trials/roll-session/rolls/R1")
    assert single.status_code == 200
    assert single.json()["mean_moisture"] == pytest.approx(129.5)


def test_duplicate_registration_conflicts(client):
    make_trial(client)
    register_split(client, [("R1", 0)], 30)
    response = client.post(
        "/trials/roll-session/rolls",
        json={
            "rolls": [{"roll_id": "R1", "start_at": minute(0)}],
            "end_at": minute(30),
        },
    )
    assert response.status_code == 409
    assert "already registered" in response.json()["detail"]


@pytest.mark.parametrize(
    "payload",
    [
        {"rolls": [], "end_at": minute(10)},
        {
            "rolls": [{"roll_id": "R1", "start_at": minute(0)}],
            "end_at": "2026-01-01T08:00:30Z",
        },
        {
            "rolls": [
                {"roll_id": "R1", "start_at": minute(10)},
                {"roll_id": "R2", "start_at": minute(5)},
            ],
            "end_at": minute(20),
        },
        {
            "rolls": [
                {"roll_id": "R1", "start_at": minute(0)},
                {"roll_id": "R1", "start_at": minute(10)},
            ],
            "end_at": minute(20),
        },
        {
            "rolls": [{"roll_id": "R1", "start_at": minute(20)}],
            "end_at": minute(20),
        },
    ],
)
def test_registration_validation_rejected(client, payload):
    make_trial(client)
    response = client.post("/trials/roll-session/rolls", json=payload)
    assert response.status_code == 422, response.text


def test_roll_endpoints_404_for_unknown_trial_and_missing_split(client):
    assert client.get("/trials/nope/rolls").status_code == 404
    assert client.post(
        "/trials/nope/rolls",
        json={"rolls": [{"roll_id": "R1", "start_at": minute(0)}], "end_at": minute(10)},
    ).status_code == 404

    make_trial(client, trial_id="empty-session")
    assert client.get("/trials/empty-session/rolls").status_code == 404
    assert client.get("/trials/empty-session/rolls/R1").status_code == 404
    assert client.post(
        "/trials/empty-session/roll-corrections",
        json={
            "front_roll_id": "R1", "back_roll_id": "R2",
            "seen_at": minute(0), "new_at": minute(5),
        },
    ).status_code == 404


def test_unknown_roll_id_404(client):
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60)], 120)
    assert client.get("/trials/roll-session/rolls/ghost").status_code == 404


# ---------------------------------------------------------------------------
# missing accounting and null mean
# ---------------------------------------------------------------------------


def test_unrecorded_and_marked_missing_both_count_as_missing(client):
    make_trial(client)
    register_split(client, [("R1", 0)], 10)
    put_moisture(
        client,
        [
            moisture_reading(0, 5.0),
            moisture_reading(1, missing=True),
            # offsets 2..9 have no row at all
        ],
    )
    roll = client.get("/trials/roll-session/rolls/R1").json()
    assert roll["total_minutes"] == 10
    assert roll["measured_minutes"] == 1
    assert roll["missing_minutes"] == 9  # 1 explicit + 8 unrecorded
    assert roll["mean_moisture"] == pytest.approx(5.0)


def test_no_measurements_gives_null_mean_and_all_missing(client):
    make_trial(client, trial_id="bare-session")
    register_split(client, [("R0", 0)], 7, trial_id="bare-session")
    roll = client.get("/trials/bare-session/rolls/R0").json()
    assert roll["total_minutes"] == 7
    assert roll["measured_minutes"] == 0
    assert roll["missing_minutes"] == 7
    assert roll["mean_moisture"] is None


# ---------------------------------------------------------------------------
# readings and roll summaries commit together
# ---------------------------------------------------------------------------


def test_backfill_edit_and_mark_missing_update_roll_summaries(client, store):
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60)], 120)
    # Offset 70 (inside R2) is deliberately unrecorded.
    put_moisture(
        client,
        [moisture_reading(i, 100.0 + i) for i in range(0, 120) if i != 70],
    )
    before = {r["roll_id"]: r for r in get_rolls(client)}
    assert before["R2"]["measured_minutes"] == 59
    assert before["R2"]["missing_minutes"] == 1

    body = put_moisture(
        client,
        [
            moisture_reading(10, 120.0),       # edit existing value
            moisture_reading(20, missing=True),  # mark missing
            moisture_reading(70, 170.0),        # backfill unrecorded minute
        ],
    )
    assert {r["roll_id"] for r in body["rolls"]} == {"R1", "R2"}
    assert_rolls_match_reference(client, store)

    rolls = {r["roll_id"]: r for r in get_rolls(client)}
    # R1: 60 slots; minute 20 missing; minute 10 edited 110 -> 120.
    assert rolls["R1"]["measured_minutes"] == 59
    assert rolls["R1"]["missing_minutes"] == 1
    assert rolls["R1"]["mean_moisture"] == pytest.approx(7660 / 59, abs=1e-9)
    # R2: backfilled minute 70, every slot measured again.
    assert rolls["R2"]["measured_minutes"] == 60
    assert rolls["R2"]["missing_minutes"] == 0
    assert rolls["R2"]["mean_moisture"] == pytest.approx(189.5, abs=1e-9)


def test_failed_reading_write_rolls_back_roll_summaries(
    client, store, monkeypatch, store_app
):
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60)], 120)
    put_moisture(
        client, [moisture_reading(i, 100.0 + i) for i in range(0, 120)]
    )
    before = get_rolls(client)

    def boom(*args, **kwargs):
        raise RuntimeError("roll summary disk on fire")

    monkeypatch.setattr("app.rolls.refresh_roll_summaries", boom)
    response = store_app.put(
        "/trials/roll-session/readings",
        json={"moisture": [moisture_reading(10, 999.0)]},
    )
    assert response.status_code == 500
    monkeypatch.undo()

    assert get_rolls(client) == before
    with store.snapshot() as conn:
        row = conn.execute(
            "SELECT value FROM readings WHERE trial_id='roll-session' "
            "AND series='moisture' AND minute=?",
            (minute(10),),
        ).fetchone()
    assert row["value"] == 110.0


def test_roll_query_reads_materialized_summary_not_raw(client, store):
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60)], 120)
    put_moisture(
        client, [moisture_reading(i, 100.0 + i) for i in range(0, 120)]
    )
    before = get_rolls(client)
    with store.transaction() as conn:
        conn.execute(
            "DELETE FROM readings WHERE trial_id = 'roll-session' "
            "AND series = 'moisture'"
        )
    after = get_rolls(client)
    assert after == before


# ---------------------------------------------------------------------------
# correction: success directions and math
# ---------------------------------------------------------------------------


def _setup_interleaved_session(client):
    """3 rolls, initial moisture with two unrecorded minutes and one edit/mark."""
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60), ("R3", 120)], 180)
    put_moisture(
        client,
        [
            moisture_reading(i, 100.0 + i)
            for i in range(0, 180)
            if i not in (70, 130)
        ],
    )
    # Pre-correction interleaved maintenance: edit, mark-missing, backfill.
    put_moisture(
        client,
        [
            moisture_reading(10, 120.0),
            moisture_reading(20, missing=True),
            moisture_reading(70, 170.0),
        ],
    )


def test_correction_front_to_back_moves_block_and_both_summaries(client, store):
    _setup_interleaved_session(client)
    status, body = correct(client, "R1", "R2", seen_offset=60, new_offset=55)
    assert status == 200, body
    assert body["status"] == "applied"
    assert body["direction"] == "front_to_back"
    assert body["seen_at"] == minute(60)
    assert body["old_boundary_at"] == minute(60)
    assert body["new_at"] == minute(55)
    assert body["transferred"] == {
        "start_at": minute(55),
        "end_at": minute(60),
        "minutes": 5,
        "measured_minutes": 5,
        "missing_minutes": 0,
        "measured_sum": pytest.approx(785.0),
    }
    assert body["front"]["start_at"] == minute(0)
    assert body["front"]["end_at"] == minute(55)
    assert (body["front"]["total_minutes"],
            body["front"]["measured_minutes"],
            body["front"]["missing_minutes"]) == (55, 54, 1)
    assert body["front"]["mean_moisture"] == pytest.approx(6875 / 54, abs=1e-9)
    assert body["back"]["start_at"] == minute(55)
    assert body["back"]["end_at"] == minute(120)
    assert (body["back"]["total_minutes"],
            body["back"]["measured_minutes"],
            body["back"]["missing_minutes"]) == (65, 65, 0)
    assert body["back"]["mean_moisture"] == pytest.approx(187.0, abs=1e-9)
    assert body["rolls"][2]["roll_id"] == "R3"
    # R3 = offsets 120..179; offset 130 is still unrecorded in this setup.
    assert body["rolls"][2]["measured_minutes"] == 59
    assert body["rolls"][2]["missing_minutes"] == 1
    assert body["rolls"][2]["mean_moisture"] == pytest.approx(14740 / 59, abs=1e-9)

    assert_rolls_match_reference(client, store)

    history = client.get("/trials/roll-session/roll-corrections").json()["corrections"]
    assert len(history) == 1
    assert history[0]["status"] == "applied"
    assert history[0]["direction"] == "front_to_back"


def test_second_correction_back_to_front_uses_latest_readings(client, store):
    _setup_interleaved_session(client)
    status, first = correct(client, "R1", "R2", 60, 55)
    assert status == 200, first

    # Edit a minute inside the block that the next correction transfers back.
    put_moisture(client, [moisture_reading(57, 160.0)])

    status, second = correct(client, "R1", "R2", seen_offset=55, new_offset=62)
    assert status == 200, second
    assert second["direction"] == "back_to_front"
    # Block [55,62) = offsets 55..61; offset 57 now holds 160 (latest reading).
    assert second["transferred"]["minutes"] == 7
    assert second["transferred"]["measured_minutes"] == 7
    assert second["transferred"]["measured_sum"] == pytest.approx(1109.0)
    assert second["front"]["end_at"] == minute(62)
    assert second["back"]["start_at"] == minute(62)
    # R1 final span 0..61: baseline sum 8091, edit i=10 +10, drop missing
    # i=20 (-120), and the interleaved edit i=57 157 -> 160 (+3).
    assert second["front"]["mean_moisture"] == pytest.approx(7984 / 61, abs=1e-9)
    assert second["back"]["mean_moisture"] == pytest.approx(11049 / 58, abs=1e-9)
    assert_rolls_match_reference(client, store)


def test_correction_with_same_time_is_noop(client, store):
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60)], 120)
    put_moisture(client, [moisture_reading(i, 100.0 + i) for i in range(0, 120)])
    before = get_rolls(client)
    status, body = correct(client, "R1", "R2", 60, 60)
    assert status == 200, body
    assert body["direction"] == "noop"
    assert body["transferred"]["minutes"] == 0
    assert get_rolls(client) == before


# ---------------------------------------------------------------------------
# correction rejection rules
# ---------------------------------------------------------------------------


def test_stale_seen_time_is_rejected_and_nothing_changes(client, store):
    _setup_interleaved_session(client)
    status, applied = correct(client, "R1", "R2", 60, 55)
    assert status == 200, applied
    before = get_rolls(client)

    status, body = correct(client, "R1", "R2", seen_offset=60, new_offset=65)
    assert status == 409
    detail = body["detail"]
    assert detail["reason"] == "seen_time_changed"
    assert detail["provided_seen_at"] == minute(60)
    assert detail["current_at"] == minute(55)

    assert get_rolls(client) == before
    history = client.get(
        "/trials/roll-session/roll-corrections"
    ).json()["corrections"]
    assert [item["status"] for item in history] == ["applied", "rejected"]
    rejected = history[1]
    assert rejected["reason"] == "seen_time_changed"


@pytest.mark.parametrize(
    "front,back,seen,new",
    [
        # R2/R3 pair after R1/R2 moved to 55: left side boundary is now 55.
        ("R2", "R3", 120, 50),   # new left of the current left boundary
        ("R2", "R3", 120, 55),   # equals the left side boundary (empty R2 head)
        ("R2", "R3", 120, 180),  # equals the right side boundary
        ("R2", "R3", 120, 181),  # beyond the right side boundary
        # R1/R2 pair: span is (0, 120) at this point.
        ("R1", "R2", 55, 0),     # equals R1 start
        ("R1", "R2", 55, 120),   # equals R2 end (== R3 start)
    ],
)
def test_new_time_outside_current_side_boundaries_rejected(
    client, store, front, back, seen, new
):
    _setup_interleaved_session(client)
    status, applied = correct(client, "R1", "R2", 60, 55)
    assert status == 200, applied
    before = get_rolls(client)

    status, body = correct(client, front, back, seen, new)
    assert status == 409, body
    assert body["detail"]["reason"] == "new_time_out_of_range"
    assert get_rolls(client) == before


def test_non_adjacent_rolls_rejected(client):
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60), ("R3", 120)], 180)
    status, body = correct(client, "R1", "R3", 60, 65)
    assert status == 409
    assert body["detail"]["reason"] == "rolls_not_adjacent"


def test_correction_unknown_roll_is_404(client):
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60)], 120)
    status, _ = correct(client, "R1", "ghost", 60, 65)
    assert status == 404


# ---------------------------------------------------------------------------
# interleaved correction + backfill (the required end-to-end rhythm)
# ---------------------------------------------------------------------------


def test_correction_interleaved_with_backfill_edit_and_missing(client, store):
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60), ("R3", 120)], 180)
    put_moisture(
        client,
        [
            moisture_reading(i, 100.0 + i)
            for i in range(0, 180)
            if i not in (70, 130)
        ],
    )
    # Interleave 1: maintenance before any correction.
    put_moisture(
        client,
        [
            moisture_reading(10, 120.0),
            moisture_reading(20, missing=True),
            moisture_reading(70, 170.0),
        ],
    )
    assert_rolls_match_reference(client, store)

    # Correction 1: wrong cut 09:00 -> observed true cut 08:55.
    status, c1 = correct(client, "R1", "R2", 60, 55)
    assert status == 200, c1
    assert_rolls_match_reference(client, store)

    # Interleave 2: edit inside the transferred region, mark a R3 minute
    # missing, and backfill the second never-recorded minute (i=130, R3).
    put_moisture(
        client,
        [
            moisture_reading(57, 160.0),
            moisture_reading(150, missing=True),
            moisture_reading(130, 230.0),
        ],
    )
    assert_rolls_match_reference(client, store)

    # A stale duplicate of the original correction must be退回; committed
    # interleaved edits remain in the served summaries.
    status, rejected = correct(client, "R1", "R2", 60, 62)
    assert status == 409
    assert rejected["detail"]["reason"] == "seen_time_changed"
    assert_rolls_match_reference(client, store)

    # Correction 2 against the current boundary (seen 08:55 -> 09:02).
    status, c2 = correct(client, "R1", "R2", 55, 62)
    assert status == 200, c2
    assert c2["transferred"]["measured_sum"] == pytest.approx(1109.0)
    assert_rolls_match_reference(client, store)

    # Interleave 3: mark the edited transferred minute missing after it has
    # landed in R1 under the new boundary.
    put_moisture(client, [moisture_reading(57, missing=True)])
    assert_rolls_match_reference(client, store)
    final = {r["roll_id"]: r for r in get_rolls(client)}
    assert final["R1"]["missing_minutes"] == 2  # i=20 and i=57
    assert final["R2"]["missing_minutes"] == 0
    assert final["R3"]["missing_minutes"] == 1  # i=150

    history = client.get(
        "/trials/roll-session/roll-corrections"
    ).json()["corrections"]
    assert [item["status"] for item in history] == [
        "applied", "rejected", "applied",
    ]
    # The lag analysis endpoint keeps working alongside the roll feature.
    analysis = client.get("/trials/roll-session/analysis")
    assert analysis.status_code == 200
    assert analysis.json()["sample_count"] >= 0


# ---------------------------------------------------------------------------
# correction reads only the transferred window
# ---------------------------------------------------------------------------


class StatsRecordingStore(Store):
    def __init__(self, path):
        super().__init__(path)
        self.stats_calls: list[tuple[str, str]] = []

    def roll_moisture_stats(self, conn, trial_id, start_minute, end_minute):
        self.stats_calls.append((start_minute, end_minute))
        return super().roll_moisture_stats(
            conn, trial_id, start_minute, end_minute
        )


def test_correction_only_reads_transferred_interval(tmp_path):
    store = StatsRecordingStore(str(tmp_path / "rolls.db"))
    try:
        with TestClient(create_app(store)) as client:
            make_trial(client)
            register_split(client, [("R1", 0), ("R2", 60), ("R3", 120)], 180)
            put_moisture(
                client, [moisture_reading(i, 100.0 + i) for i in range(0, 180)]
            )
            store.stats_calls.clear()

            status, body = correct(client, "R1", "R2", 60, 55)
            assert status == 200, body
            assert store.stats_calls == [(minute(55), minute(60))]
    finally:
        store.close()


def test_correction_does_not_touch_analysis_sample_path(tmp_path, monkeypatch):
    """Correction must not invoke the trial analysis incremental reader."""
    store = StatsRecordingStore(str(tmp_path / "rolls2.db"))
    try:
        with TestClient(create_app(store)) as client:
            make_trial(client, max_lag=1)
            register_split(client, [("R1", 0), ("R2", 60)], 120)
            put_moisture(
                client, [moisture_reading(i, 100.0 + i) for i in range(0, 120)]
            )
            put_steam = client.put(
                "/trials/roll-session/readings",
                json={"steam_flow": [
                    {"minute": minute(i), "value": float(i)} for i in range(0, 120)
                ]},
            )
            assert put_steam.status_code == 200

            called = {"raw_window": 0}
            original = store.read_raw_window

            def counting_reader(conn, trial_id, start, end):
                called["raw_window"] += 1
                return original(conn, trial_id, start, end)

            monkeypatch.setattr(store, "read_raw_window", counting_reader)
            status, body = correct(client, "R1", "R2", 60, 58)
            assert status == 200, body
            assert called["raw_window"] == 0
    finally:
        store.close()


def test_correction_runtime_failure_rolls_back_boundary_and_summaries(
    client, store_app, monkeypatch
):
    """A crash inside the correction transaction must leave the old split."""
    make_trial(client)
    register_split(client, [("R1", 0), ("R2", 60)], 120)
    put_moisture(
        client, [moisture_reading(i, 100.0 + i) for i in range(0, 120)]
    )
    before = get_rolls(client)

    def boom(*args, **kwargs):
        raise RuntimeError("summary write failed")

    monkeypatch.setattr("app.rolls._write_stats", boom)
    response = store_app.post(
        "/trials/roll-session/roll-corrections",
        json={
            "front_roll_id": "R1",
            "back_roll_id": "R2",
            "seen_at": minute(60),
            "new_at": minute(55),
        },
    )
    assert response.status_code == 500
    monkeypatch.undo()

    assert get_rolls(client) == before
    history = client.get(
        "/trials/roll-session/roll-corrections"
    ).json()["corrections"]
    assert history == []
