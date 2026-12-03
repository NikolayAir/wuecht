import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import httpx

from .models import CheckResult, CheckSuiteSnapshot, Verdict

VERIFY_PATH = "/api/verify/observation"


@dataclass(frozen=True)
class Case:
    identifier: str
    telemetry_mode: str
    expected_status: int
    expected_verdict: Verdict

    def payload(self, run_id: UUID, started_at: datetime) -> dict[str, str]:
        evidence = {
            "evidence_format_version": 1,
            "command": {
                "command_type": "SET_OPERATING_MODE",
                "target_mode": "SAFE",
            },
            "pre_state": {"operating_mode": "NOMINAL"},
            "acknowledgement": {"accepted": True},
            "post_state": {"operating_mode": "SAFE"},
            "telemetry": {"operating_mode": self.telemetry_mode},
        }
        return {
            "execution_id": f"{self.identifier}-{run_id.hex}",
            "executed_at": started_at.isoformat(),
            "scenario_id": "nominal_to_safe_mode",
            "observation_evidence": json.dumps(evidence),
        }


# Update the version when a synthetic observation or expectation changes.
CHECK_SUITE_ID = "orbirig-observation"
CHECK_SUITE_VERSION = 1


def snapshot_suite(cases: tuple[Case, ...]) -> CheckSuiteSnapshot:
    return {
        "id": CHECK_SUITE_ID,
        "version": CHECK_SUITE_VERSION,
        "cases": [
            {
                "id": case.identifier,
                "telemetry_mode": case.telemetry_mode,
                "expected": {
                    "http_status": case.expected_status,
                    "verdict": str(case.expected_verdict),
                },
            }
            for case in cases
        ],
    }


CASES = (
    Case(
        "telemetry-agrees", "SAFE", expected_status=200, expected_verdict=Verdict.PASS
    ),
    Case(
        "telemetry-contradicts",
        "NOMINAL",
        expected_status=200,
        expected_verdict=Verdict.FAIL,
    ),
)


@dataclass(frozen=True)
class Observation:
    result: CheckResult
    status: int | None = None
    verdict: Verdict | None = None
    reason: str = ""


def _read_verdict(response: httpx.Response) -> tuple[Verdict | None, str]:
    try:
        document = response.json()
    except (ValueError, RecursionError):
        return None, "Invalid JSON response body."

    value = document.get("outcome") if isinstance(document, dict) else None
    if value not in (Verdict.PASS, Verdict.FAIL):
        return None, "Expected an OrbiRig outcome of PASS or FAIL."
    return Verdict(value), ""


def check_case(
    client: httpx.Client,
    target: str,
    case: Case,
    run_id: UUID,
    started_at: datetime,
) -> Observation:
    status = None
    try:
        with client.stream(
            "POST", target, json=case.payload(run_id, started_at)
        ) as response:
            status = response.status_code
            response.read()
    except httpx.TimeoutException:
        return Observation(CheckResult.TIMEOUT, status, reason="The request timed out.")
    except httpx.RequestError as exc:
        return Observation(
            CheckResult.REQUEST_FAILED,
            status,
            reason=f"Transport error ({type(exc).__name__}).",
        )

    verdict, reason = _read_verdict(response)
    if status != case.expected_status:
        return Observation(
            CheckResult.MISMATCH, status, verdict, "Unexpected HTTP status."
        )
    if verdict is None:
        return Observation(CheckResult.UNUSABLE_RESPONSE, status, reason=reason)
    if verdict != case.expected_verdict:
        return Observation(
            CheckResult.MISMATCH, status, verdict, "Unexpected OrbiRig verdict."
        )
    return Observation(CheckResult.MATCH, status, verdict)
