#!/usr/bin/env python3
"""Demonstrate roll splitting and cut correction against the service.

Runs one compact, fully-asserted scenario over HTTP (standard library only):

1. create a session (trial);
2. register one continuous split of three rolls with UTC minute boundaries;
3. upload moisture readings (two minutes left unrecorded);
4. interleave backfill / value edit / mark-missing and check the roll summaries
   returned together with the readings;
5. correct the R1/R2 cut from 08:04 to the observed true time 08:02 and check
   the transferred block and both roll summaries;
6. interleave another edit + mark-missing after the correction;
7. exercise the three rejection rules (stale seen time, new time outside the
   current side boundaries, non-adjacent rolls);
8. print the correction audit history and final roll summaries.

    python3 examples/roll_demo.py [base_url]
    python3 examples/roll_demo.py http://127.0.0.1:8000

Exits non-zero if any asserted behaviour disagrees.
"""

from __future__ import annotations

import json
import math
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
TRIAL = "roll-demo-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
START = datetime(2026, 1, 2, 8, 0, tzinfo=timezone.utc)

CHECKS: list[tuple[str, bool, str]] = []


def check(label: str, condition: bool, detail: object = "") -> None:
    CHECKS.append((label, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}"
          + (f" -- {detail}" if detail not in ("", None) else ""))


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def stamp(offset: int) -> str:
    # Canonical UTC minute key, matching the service's stored format, so the
    # same value works in request bodies and in response comparisons.
    return (START + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:00+00:00")


def approx(actual: float | None, expected: float, tol: float = 1e-9) -> bool:
    return actual is not None and math.isclose(actual, expected, rel_tol=0, abs_tol=tol)


def reading(offset: int, value: float | None = None, missing: bool = False) -> dict:
    item: dict = {"minute": stamp(offset)}
    if missing:
        item["missing"] = True
    else:
        item["value"] = value
    return item


def roll_by_id(body: dict, roll_id: str) -> dict:
    return next(roll for roll in body["rolls"] if roll["roll_id"] == roll_id)


def main() -> int:
    print(f"== roll split demo against {BASE_URL} (trial {TRIAL}) ==")

    status, health = call("GET", "/health")
    check("health ok", status == 200 and health.get("status") == "ok", health)

    # 1. session -----------------------------------------------------------
    status, body = call("POST", "/trials", {"trial_id": TRIAL, "max_lag": 2})
    check("create trial", status == 201, f"{status} {body}")

    # 2. one-time split: R1 [08:00,08:04), R2 [08:04,08:08), R3 [08:08,08:12)
    status, body = call(
        "POST", f"/trials/{TRIAL}/rolls",
        {
            "rolls": [
                {"roll_id": "R1", "start_at": stamp(0)},
                {"roll_id": "R2", "start_at": stamp(4)},
                {"roll_id": "R3", "start_at": stamp(8)},
            ],
            "end_at": stamp(12),
        },
    )
    check("register split (201)", status == 201, f"{status} {body}")
    if status != 201:
        return _report()
    print("  registered rolls:")
    for roll in body["rolls"]:
        print(f"    {roll['roll_id']}: [{roll['start_at']}, {roll['end_at']}) "
              f"total={roll['total_minutes']} measured={roll['measured_minutes']} "
              f"missing={roll['missing_minutes']} mean={roll['mean_moisture']}")
    check("fresh split has no measurements",
          all(r["measured_minutes"] == 0 and r["missing_minutes"] == r["total_minutes"]
              and r["mean_moisture"] is None for r in body["rolls"]))

    # duplicate registration must conflict
    status, dup = call(
        "POST", f"/trials/{TRIAL}/rolls",
        {"rolls": [{"roll_id": "R1", "start_at": stamp(0)}], "end_at": stamp(12)},
    )
    check("duplicate registration rejected 409", status == 409, dup.get("detail"))

    # 3. initial moisture batch; offsets 7 (08:07) and 11 (08:11) are
    #    deliberately left unrecorded.  The high values at offsets 2-3 are
    #    the minutes the wrong 08:04 cut wrongly attributes to R1.
    initial_values = {
        0: 6.0, 1: 6.1, 2: 8.0, 3: 9.0,
        4: 7.0, 5: 7.1, 6: 7.2,
        8: 5.0, 9: 5.1, 10: 5.2,
    }
    initial = [reading(offset, value) for offset, value in sorted(initial_values.items())]
    status, body = call(
        "PUT", f"/trials/{TRIAL}/readings", {"moisture": initial}
    )
    check("initial readings applied", status == 200, f"{status} {body.get('detail')}")
    r1 = roll_by_id(body, "R1")
    r2 = roll_by_id(body, "R2")
    r3 = roll_by_id(body, "R3")
    check("initial R1 mean 7.275 / 4 measured",
          r1["measured_minutes"] == 4 and approx(r1["mean_moisture"], 7.275),
          f"mean={r1['mean_moisture']}")
    check("initial R2 counts unrecorded minute 7 as missing",
          r2["measured_minutes"] == 3 and r2["missing_minutes"] == 1
          and approx(r2["mean_moisture"], 7.1),
          f"mean={r2['mean_moisture']} m={r2['measured_minutes']}")
    check("initial R3 counts unrecorded minute 11 as missing",
          r3["measured_minutes"] == 3 and r3["missing_minutes"] == 1
          and approx(r3["mean_moisture"], 5.1),
          f"mean={r3['mean_moisture']} m={r3['measured_minutes']}")

    # 4. interleaved maintenance BEFORE correction: edit / mark / backfill --
    maintenance = [
        reading(1, 6.5),            # 改值 08:01 (R1)
        reading(9, missing=True),  # 标缺 08:09 (R3)
        reading(7, 7.3),           # 补录 08:07 (R2, was unrecorded)
        reading(11, 5.3),           # 补录 08:11 (R3, was unrecorded)
    ]
    status, body = call(
        "PUT", f"/trials/{TRIAL}/readings", {"moisture": maintenance}
    )
    check("maintenance batch applied with roll summaries",
          status == 200 and len(body.get("rolls", [])) == 3, f"{status}")
    r1 = roll_by_id(body, "R1")
    r2 = roll_by_id(body, "R2")
    r3 = roll_by_id(body, "R3")
    check("after edit R1 mean 7.375", approx(r1["mean_moisture"], 7.375), r1)
    check("after backfill R2 mean 7.15, no missing",
          r2["measured_minutes"] == 4 and r2["missing_minutes"] == 0
          and approx(r2["mean_moisture"], 7.15), r2)
    check("after mark-missing R3: 3 measured, 1 missing, mean 15.5/3",
          r3["measured_minutes"] == 3 and r3["missing_minutes"] == 1
          and approx(r3["mean_moisture"], 15.5 / 3), r3)

    status, queried = call("GET", f"/trials/{TRIAL}/rolls")
    check("QC roll query is read-only summary", status == 200
          and len(queried["rolls"]) == 3)

    # 5. correct the R1/R2 cut: seen 08:04 -> new 08:02 -------------------
    print("\n-- correction: R1/R2 seen=08:04 new=08:02 (transfer [08:02,08:04)) --")
    status, corr = call(
        "POST", f"/trials/{TRIAL}/roll-corrections",
        {"front_roll_id": "R1", "back_roll_id": "R2",
         "seen_at": stamp(4), "new_at": stamp(2)},
    )
    check("correction accepted 200", status == 200, f"{status} {corr.get('detail')}")
    if status == 200:
        check("direction front_to_back", corr["direction"] == "front_to_back",
              corr["direction"])
        tr = corr["transferred"]
        check("transferred block is offsets [2,4): 2 minutes, sum 17.0",
              tr["start_at"] == stamp(2) and tr["end_at"] == stamp(4)
              and tr["minutes"] == 2 and tr["measured_minutes"] == 2
              and tr["missing_minutes"] == 0 and approx(tr["measured_sum"], 17.0),
              tr)
        check("R1 now [08:00,08:02) mean 6.25",
              corr["front"]["end_at"] == stamp(2)
              and corr["front"]["total_minutes"] == 2
              and approx(corr["front"]["mean_moisture"], 6.25), corr["front"])
        check("R2 now [08:02,08:08) mean 7.6",
              corr["back"]["start_at"] == stamp(2)
              and corr["back"]["total_minutes"] == 6
              and corr["back"]["measured_minutes"] == 6
              and approx(corr["back"]["mean_moisture"], 7.6), corr["back"])
        check("R3 untouched by the correction",
              corr["rolls"][2]["roll_id"] == "R3"
              and approx(corr["rolls"][2]["mean_moisture"], 15.5 / 3)
              and corr["rolls"][2]["missing_minutes"] == 1)

    # 6. interleaved maintenance AFTER the correction ---------------------
    after = [
        reading(3, 9.5),            # edit transferred minute 08:03 -> now R2
        reading(5, missing=True),   # mark 08:05 missing -> now R2
    ]
    status, body = call("PUT", f"/trials/{TRIAL}/readings", {"moisture": after})
    check("post-correction edits applied", status == 200, f"{status}")
    status, final_rolls = call("GET", f"/trials/{TRIAL}/rolls")
    r1 = roll_by_id(final_rolls, "R1")
    r2 = roll_by_id(final_rolls, "R2")
    r3 = roll_by_id(final_rolls, "R3")
    # R2 [08:02,08:08): values 8.0, 9.5, 7.0, missing, 7.2, 7.3 -> sum 39/5.
    check("post-correction edit lands in new R2 summary (mean 7.8, 1 missing)",
          r2["start_at"] == stamp(2) and r2["total_minutes"] == 6
          and r2["measured_minutes"] == 5 and r2["missing_minutes"] == 1
          and approx(r2["mean_moisture"], 7.8), r2)
    check("R1 keeps corrected boundary and mean 6.25",
          r1["end_at"] == stamp(2) and approx(r1["mean_moisture"], 6.25), r1)
    check("R3 keeps its own summary",
          r3["missing_minutes"] == 1 and approx(r3["mean_moisture"], 15.5 / 3), r3)

    # 7. rejection rules ----------------------------------------------------
    status, stale = call(
        "POST", f"/trials/{TRIAL}/roll-corrections",
        {"front_roll_id": "R1", "back_roll_id": "R2",
         "seen_at": stamp(4), "new_at": stamp(5)},
    )
    check("stale seen time rejected 409 seen_time_changed",
          status == 409 and stale["detail"]["reason"] == "seen_time_changed",
          stale.get("detail"))

    status, out_of_range = call(
        "POST", f"/trials/{TRIAL}/roll-corrections",
        # R2/R3 cut is still 08:08; its current left side boundary is the
        # moved R2 start 08:02, so new 08:01 is outside (08:02, 08:12).
        {"front_roll_id": "R2", "back_roll_id": "R3",
         "seen_at": stamp(8), "new_at": stamp(1)},
    )
    check("new time outside current side boundaries rejected 409",
          status == 409
          and out_of_range["detail"]["reason"] == "new_time_out_of_range"
          and out_of_range["detail"]["left_at"] == stamp(2),
          out_of_range.get("detail"))

    status, non_adjacent = call(
        "POST", f"/trials/{TRIAL}/roll-corrections",
        {"front_roll_id": "R1", "back_roll_id": "R3",
         "seen_at": stamp(0), "new_at": stamp(1)},
    )
    check("non-adjacent rolls rejected 409 rolls_not_adjacent",
          status == 409
          and non_adjacent["detail"]["reason"] == "rolls_not_adjacent",
          non_adjacent.get("detail"))

    # rejected corrections must not move anything: final boundaries intact
    check("boundaries still at corrected values after rejections",
          r1["end_at"] == stamp(2) and r2["start_at"] == stamp(2)
          and r2["end_at"] == stamp(8) and r3["start_at"] == stamp(8)
          and r3["end_at"] == stamp(12))

    # 8. audit history + final summary -------------------------------------
    status, history = call("GET", f"/trials/{TRIAL}/roll-corrections")
    statuses = [item["status"] + ":" + (item["reason"] or item["direction"] or "")
                for item in history.get("corrections", [])]
    check("correction audit records applied + 3 rejected",
          status == 200
          and [c["status"] for c in history["corrections"]]
          == ["applied", "rejected", "rejected", "rejected"],
          statuses)

    print("\n== final roll summaries ==")
    print(json.dumps(final_rolls, indent=2, ensure_ascii=False))
    print("== correction history ==")
    print(json.dumps(history, indent=2, ensure_ascii=False))

    return _report()


def _report() -> int:
    failed = [label for label, ok, _ in CHECKS if not ok]
    print(f"\n== {len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed ==")
    if failed:
        print("FAILED:")
        for label in failed:
            print("  -", label)
        return 1
    print("ALL DEMO CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
