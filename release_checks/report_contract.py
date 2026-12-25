from collections.abc import Mapping
from datetime import datetime

from .strict_json import load_json

REPORT_SCHEMA_VERSION = 1
VERDICTS = ("PASS", "FAIL")
CHECK_RESULTS = ("match", "mismatch", "unusable_response", "timeout", "request_failed")


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _expected_values(values: object) -> bool:
    return (
        isinstance(values, dict)
        and type(values.get("http_status")) is int
        and values.get("verdict") in VERDICTS
    )


def saved_expectations(suite: object) -> dict | None:
    if not isinstance(suite, dict):
        return None
    version = suite.get("version")
    cases = suite.get("cases")
    if (
        not _has_text(suite.get("id"))
        or type(version) is not int
        or version < 1
        or not isinstance(cases, list)
    ):
        return None

    planned = {}
    for case in cases:
        if (
            not isinstance(case, dict)
            or not _has_text(case.get("id"))
            or not _has_text(case.get("telemetry_mode"))
            or not _expected_values(case.get("expected"))
            or case["id"] in planned
        ):
            return None
        planned[case["id"]] = case["expected"]
    return planned


def _is_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not value.endswith("Z"):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def match_is_consistent(
    expected: Mapping[str, object],
    observed: Mapping[str, object],
    failure_reason: str | None,
) -> bool:
    return observed == expected and failure_reason is None


def _validate_attempt(attempt: dict, expected: dict) -> None:
    observed = attempt["observed"]
    if (
        not _expected_values(attempt["expected"])
        or attempt["expected"] != expected
        or not isinstance(observed, dict)
        or (
            observed["http_status"] is not None
            and type(observed["http_status"]) is not int
        )
        or (observed["verdict"] is not None and observed["verdict"] not in VERDICTS)
        or attempt["result"] not in CHECK_RESULTS
        or not _is_timestamp(attempt["started_at"])
        or type(attempt["elapsed_ms"]) is not int
        or attempt["elapsed_ms"] < 0
        or (
            attempt["failure_reason"] is not None
            and not isinstance(attempt["failure_reason"], str)
        )
    ):
        raise ValueError("Invalid recorded attempt.")
    if attempt["result"] == "match" and not match_is_consistent(
        expected, observed, attempt["failure_reason"]
    ):
        raise ValueError("A matching attempt must contain the expected observations.")


def validate_check_report(
    content: bytes,
    run_id: str,
    target: str,
    revision: str | None,
    release_label: str | None,
) -> tuple[bool, int]:
    report = load_json(content)
    if not isinstance(report, dict):
        raise ValueError("Expected a JSON report object.")
    version = report["schema_version"]
    if type(version) is not int or version != REPORT_SCHEMA_VERSION:
        raise ValueError("Unsupported report schema version.")
    if report["run_id"] != run_id:
        raise ValueError("The export identified a different run.")
    reported_target = report["target"]
    if (
        reported_target["url"] != target
        or report["wuecht_revision"] != revision
        or reported_target["supplied_release_label"] != release_label
        or reported_target["verified_revision"] is not None
    ):
        raise ValueError("Report provenance differs from the current check.")
    if not _is_timestamp(report["started_at"]):
        raise ValueError("Invalid run timestamp.")

    planned = saved_expectations(report["check_suite"])
    attempts = report["attempts"]
    if not planned or not isinstance(attempts, list):
        raise ValueError("Expected a saved case plan and recorded attempts.")
    recorded = set()
    for attempt in attempts:
        case_id = attempt["case_id"]
        if (
            not isinstance(case_id, str)
            or case_id not in planned
            or case_id in recorded
        ):
            raise ValueError("Recorded attempts must identify distinct planned cases.")
        _validate_attempt(attempt, planned[case_id])
        recorded.add(case_id)

    complete = recorded == planned.keys()
    completion = report["completion"]
    if (
        completion["status"] != ("complete" if complete else "incomplete")
        or type(completion["expected_cases"]) is not int
        or completion["expected_cases"] != len(planned)
        or type(completion["recorded_cases"]) is not int
        or completion["recorded_cases"] != len(recorded)
    ):
        raise ValueError("Reported completion differs from the saved evidence.")
    return complete, int(any(attempt["result"] != "match" for attempt in attempts))
