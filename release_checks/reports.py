import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from .models import (
    CheckAttempt,
    CheckResult,
    CheckRun,
    CheckSuiteSnapshot,
    ExpectedCase,
    ExpectedValues,
)
from .report_contract import (
    REPORT_SCHEMA_VERSION,
    match_is_consistent,
    saved_expectations,
)


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _expected_values(attempt: CheckAttempt) -> ExpectedValues:
    return {
        "http_status": cast(int, attempt.expected_status),
        "verdict": cast(str, attempt.expected_verdict),
    }


def _observed_values(attempt: CheckAttempt) -> dict:
    return {"http_status": attempt.observed_status, "verdict": attempt.observed_verdict}


def result_details(attempt: CheckAttempt) -> tuple[str | None, set[str]]:
    """Explain contradictions and identify observed values to emphasise."""
    expected: Mapping[str, object] = _expected_values(attempt)
    observed = _observed_values(attempt)
    differences: set[str] = set()
    warning = None
    if attempt.result == CheckResult.MATCH and not match_is_consistent(
        expected, observed, attempt.failure_reason or None
    ):
        warning = "The recorded match has a failure diagnostic."
        for key, label in (("http_status", "HTTP status"), ("verdict", "verdict")):
            if observed[key] is None:
                warning = f"The recorded match has no observed {label}."
                break
            if observed[key] != expected[key]:
                warning = f"The recorded match conflicts with the observed {label}."
                break
    elif attempt.result == CheckResult.MISMATCH:
        differences = {
            key
            for key, value in observed.items()
            if value is not None and value != expected[key]
        }
        if not differences:
            warning = "No observed difference supports the recorded mismatch."
    elif (
        attempt.result
        in (
            CheckResult.TIMEOUT,
            CheckResult.REQUEST_FAILED,
            CheckResult.UNUSABLE_RESPONSE,
        )
        and attempt.observed_verdict is not None
    ):
        warning = "The recorded failure conflicts with the observed verdict."
    return warning, differences


@dataclass(frozen=True)
class CaseRow:
    planned: ExpectedCase | None
    attempt: CheckAttempt | None

    @property
    def conflicting_expectations(self) -> bool:
        return (
            self.planned is not None
            and self.attempt is not None
            and self.planned["expected"] != _expected_values(self.attempt)
        )


def case_rows(
    suite: CheckSuiteSnapshot | None, attempts: list[CheckAttempt]
) -> list[CaseRow]:
    # Keep unmatched attempts visible, including every attempt without a valid plan.
    remaining = {cast(str, attempt.case): attempt for attempt in attempts}
    cases = suite["cases"] if suite is not None else []
    rows = [CaseRow(case, remaining.pop(case["id"], None)) for case in cases]
    rows.extend(CaseRow(None, attempt) for attempt in remaining.values())
    return rows


def _attempt_payload(attempt: CheckAttempt) -> dict[str, object]:
    return {
        "case_id": attempt.case,
        "started_at": _utc(cast(datetime, attempt.started_at)),
        "expected": _expected_values(attempt),
        "observed": _observed_values(attempt),
        "result": attempt.result,
        "elapsed_ms": attempt.elapsed_ms,
        "failure_reason": attempt.failure_reason or None,
    }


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
    planned = saved_expectations(suite)
    if planned is None:
        return progress

    recorded = {attempt.case: _expected_values(attempt) for attempt in attempts}
    if len(planned) == len(attempts) and recorded == planned:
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
    return json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
