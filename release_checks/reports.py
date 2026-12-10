import json
from datetime import UTC, datetime
from typing import cast

from .models import CheckAttempt, CheckRun, CheckSuiteSnapshot, ExpectedValues, Verdict

REPORT_SCHEMA_VERSION = 1


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _expected_values(attempt: CheckAttempt) -> ExpectedValues:
    return {"http_status": attempt.expected_status, "verdict": attempt.expected_verdict}


def _attempt_payload(attempt: CheckAttempt) -> dict[str, object]:
    return {
        "case_id": attempt.case,
        "started_at": _utc(cast(datetime, attempt.started_at)),
        "expected": _expected_values(attempt),
        "observed": {
            "http_status": attempt.observed_status,
            "verdict": attempt.observed_verdict,
        },
        "result": attempt.result,
        "elapsed_ms": attempt.elapsed_ms,
        "failure_reason": attempt.failure_reason or None,
    }


def _is_saved_case(case: object) -> bool:
    if not isinstance(case, dict):
        return False
    expected = case.get("expected")
    return (
        isinstance(case.get("id"), str)
        and bool(case["id"])
        and isinstance(case.get("telemetry_mode"), str)
        and bool(case["telemetry_mode"])
        and isinstance(expected, dict)
        and type(expected.get("http_status")) is int
        and expected.get("verdict") in (Verdict.PASS, Verdict.FAIL)
    )


def run_progress(
    suite: CheckSuiteSnapshot | None, attempts: list[CheckAttempt]
) -> dict[str, str | int | None]:
    progress = {
        "status": "unknown",
        "expected_cases": None,
        "recorded_cases": len(attempts),
    }
    if suite is None:
        return progress

    progress["status"] = "incomplete"
    cases = suite.get("cases") if isinstance(suite, dict) else None
    if not isinstance(cases, list):
        return progress

    progress["expected_cases"] = len(cases)
    version = suite.get("version")
    if (
        not isinstance(suite.get("id"), str)
        or not suite["id"]
        or type(version) is not int
        or version < 1
        or not all(_is_saved_case(case) for case in cases)
    ):
        return progress

    planned = {case["id"]: case["expected"] for case in cases}
    recorded = {attempt.case: _expected_values(attempt) for attempt in attempts}
    if len(planned) == len(cases) == len(attempts) and recorded == planned:
        progress["status"] = "complete"
    return progress


def serialise_run(run: CheckRun, attempts: list[CheckAttempt]) -> str:
    suite = run.saved_suite
    payload = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "run_id": str(run.pk),
        "started_at": _utc(cast(datetime, run.started_at)),
        "target": {
            "url": run.target,
            "supplied_release_label": run.supplied_release_label,
            "verified_revision": None,
        },
        "wuecht_revision": run.wuecht_revision,
        "check_suite": suite,
        "completion": run_progress(suite, attempts),
        "attempts": [_attempt_payload(attempt) for attempt in attempts],
    }
    return json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)
