#!/usr/bin/env bash
# Demonstrate the roll-splitting and cut-correction API with plain curl.
#
# Usage:
#   bash examples/roll_api_curl.sh [base_url]
#   bash examples/roll_api_curl.sh http://127.0.0.1:8000
#
# Scenario (all times UTC, minute-aligned), three continuous rolls:
#   R1 = [08:00, 08:04)   registered cut R1/R2 at 08:04 (later found wrong)
#   R2 = [08:04, 08:08)   registered cut R2/R3 at 08:08
#   R3 = [08:08, 08:12)   session end 08:12
# The true R1/R2 cut was seen at 08:02, so the correction moves the shared
# boundary 08:04 -> 08:02 and transfers minutes [08:02, 08:04) from R1 to R2.
# Reading maintenance (backfill / edit / mark-missing) is interleaved before
# and after the correction.  The last three calls are expected rejections.

set -u

BASE="${1:-http://127.0.0.1:8000}"
T="roll-curl-$(date -u +%Y%m%d%H%M%S)"

stamp() { date -u -d "2026-01-02T08:00:00Z + $1 minutes" +%Y-%m-%dT%H:%M:00Z; }

call() {
  local method="$1" path="$2" payload="${3:-}"
  echo
  echo "=================================================================="
  echo "### $method $path"
  if [ -n "$payload" ]; then
    echo "--- request body ---"
    printf '%s\n' "$payload"
    echo "--- response ---"
    curl -sS -w '\n[HTTP %{http_code}]\n' -X "$method" \
      -H 'Content-Type: application/json' --data "$payload" "$BASE$path"
  else
    echo "--- response ---"
    curl -sS -w '\n[HTTP %{http_code}]\n' -X "$method" "$BASE$path"
  fi
}

echo "Base URL: $BASE  trial: $T"

call GET /health

# 1. Create the session ("场"). max_lag is the existing correlation setting.
call POST "/trials" "{\"trial_id\":\"$T\",\"max_lag\":2}"

# 2. One-time roll registration: roll numbers + UTC minute boundary points.
#    Each roll interval is [start_at, next start_at / end_at) -- start
#    included, end excluded.
call POST "/trials/$T/rolls" "{
  \"rolls\": [
    {\"roll_id\":\"R1\",\"start_at\":\"$(stamp 0)\"},
    {\"roll_id\":\"R2\",\"start_at\":\"$(stamp 4)\"},
    {\"roll_id\":\"R3\",\"start_at\":\"$(stamp 8)\"}
  ],
  \"end_at\":\"$(stamp 12)\"
}"

# 3. Initial moisture readings. Minutes 08:07 (offset 7) and 08:11
#    (offset 11) are deliberately NOT recorded yet.
call PUT "/trials/$T/readings" "{
  \"moisture\": [
    {\"minute\":\"$(stamp 0)\",\"value\":6.0},
    {\"minute\":\"$(stamp 1)\",\"value\":6.1},
    {\"minute\":\"$(stamp 2)\",\"value\":8.0},
    {\"minute\":\"$(stamp 3)\",\"value\":9.0},
    {\"minute\":\"$(stamp 4)\",\"value\":7.0},
    {\"minute\":\"$(stamp 5)\",\"value\":7.1},
    {\"minute\":\"$(stamp 6)\",\"value\":7.2},
    {\"minute\":\"$(stamp 8)\",\"value\":5.0},
    {\"minute\":\"$(stamp 9)\",\"value\":5.1},
    {\"minute\":\"$(stamp 10)\",\"value\":5.2}
  ]
}"

# 4. Interleaved maintenance BEFORE the correction:
#    edit 08:01 (6.1 -> 6.5), mark 08:09 missing, backfill 08:07 and 08:11.
#    The response carries the refreshed roll summaries in the same commit.
call PUT "/trials/$T/readings" "{
  \"moisture\": [
    {\"minute\":\"$(stamp 1)\",\"value\":6.5},
    {\"minute\":\"$(stamp 9)\",\"missing\":true},
    {\"minute\":\"$(stamp 7)\",\"value\":7.3},
    {\"minute\":\"$(stamp 11)\",\"value\":5.3}
  ]
}"

# 5. QC roll query: read-only summaries (measured / missing / mean).
call GET "/trials/$T/rolls"
call GET "/trials/$T/rolls/R1"

# 6. Correct the R1/R2 cut: front=R1, back=R2, seen=08:04 (the boundary the
#    operator originally saw/registered), new=08:02 (the true cut time).
#    Only moisture in the transferred block [08:02, 08:04) is re-read;
#    the shared boundary and both roll summaries update atomically.
call POST "/trials/$T/roll-corrections" "{
  \"front_roll_id\":\"R1\",
  \"back_roll_id\":\"R2\",
  \"seen_at\":\"$(stamp 4)\",
  \"new_at\":\"$(stamp 2)\"
}"

# 7. Interleaved maintenance AFTER the correction: edit a transferred minute
#    (08:03 now belongs to R2) and mark 08:05 missing (R2).
call PUT "/trials/$T/readings" "{
  \"moisture\": [
    {\"minute\":\"$(stamp 3)\",\"value\":9.5},
    {\"minute\":\"$(stamp 5)\",\"missing\":true}
  ]
}"

# 8. Query the corrected summaries and the correction audit trail.
call GET "/trials/$T/rolls"
call GET "/trials/$T/roll-corrections"

# 9. Expected rejection: the seen time 08:04 has already moved to 08:02.
echo
echo "=================================================================="
echo "### Expected 409: stale seen time"
curl -sS -w '\n[HTTP %{http_code}]\n' -X POST \
  -H 'Content-Type: application/json' \
  --data "{\"front_roll_id\":\"R1\",\"back_roll_id\":\"R2\",\"seen_at\":\"$(stamp 4)\",\"new_at\":\"$(stamp 5)\"}" \
  "$BASE/trials/$T/roll-corrections"

# 10. Expected rejection: for the R2/R3 cut the current side boundaries
#     are R2.start=08:02 (moved by step 6) and R3.end=08:12; new 08:01 is
#     outside that span.
echo
echo "=================================================================="
echo "### Expected 409: new time outside the current two side boundaries"
curl -sS -w '\n[HTTP %{http_code}]\n' -X POST \
  -H 'Content-Type: application/json' \
  --data "{\"front_roll_id\":\"R2\",\"back_roll_id\":\"R3\",\"seen_at\":\"$(stamp 8)\",\"new_at\":\"$(stamp 1)\"}" \
  "$BASE/trials/$T/roll-corrections"

# 11. Expected rejection: R1 and R3 are not adjacent.
echo
echo "=================================================================="
echo "### Expected 409: rolls not adjacent"
curl -sS -w '\n[HTTP %{http_code}]\n' -X POST \
  -H 'Content-Type: application/json' \
  --data "{\"front_roll_id\":\"R1\",\"back_roll_id\":\"R3\",\"seen_at\":\"$(stamp 0)\",\"new_at\":\"$(stamp 1)\"}" \
  "$BASE/trials/$T/roll-corrections"

echo
echo "Done. Trial id used in this run: $T"
