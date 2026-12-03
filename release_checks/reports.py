import json
from datetime import UTC, datetime
from typing import cast

from .models import CheckAttempt, CheckRun

REPORT_SCHEMA_VERSION = 1


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _attempt_payload(attempt: CheckAttempt) -> dict[str, object]:
    return {
        "case_id": attempt.case,
        "started_at": _utc(cast(datetime, attempt.started_at)),
        "expected": {
            "http_status": attempt.expected_status,
            "verdict": attempt.expected_verdict,
        },
        "observed": {
            "http_status": attempt.observed_status,
            "verdict": attempt.observed_verdict,
        },
        "result": attempt.result,
        "elapsed_ms": attempt.elapsed_ms,
        "failure_reason": attempt.failure_reason or None,
    }


def serialise_run(run: CheckRun) -> str:
    attempts = list(CheckAttempt.objects.filter(run=run).order_by("pk"))
    suite = run.saved_suite
    completion = "unknown"
    if suite is not None:
        expected = {case["id"] for case in suite["cases"]}
        recorded = {attempt.case for attempt in attempts}
        completion = "complete" if recorded == expected else "incomplete"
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
        "completion": {
            "status": completion,
            "expected_cases": run.expected_case_count,
            "recorded_cases": len(attempts),
        },
        "attempts": [_attempt_payload(attempt) for attempt in attempts],
    }
    return json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)
