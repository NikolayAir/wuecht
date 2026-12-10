import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import httpx

from .models import CheckResult, CheckSuiteSnapshot, Verdict

VERIFY_PATH = "/api/verify/observation"
MAX_RESPONSE_BYTES = 64 * 1024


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
    if len({case.identifier for case in cases}) != len(cases):
        raise ValueError("Check suite case IDs must be unique.")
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


def _reject_json_constant(_: str) -> None:
    raise ValueError("Invalid JSON numeric constant")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def _read_verdict(body: bytes | bytearray) -> tuple[Verdict | None, str]:
    try:
        document = json.loads(
            body,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_json_object,
        )
    except (ValueError, RecursionError):
        return None, "Invalid JSON response body."

    value = document.get("outcome") if isinstance(document, dict) else None
    if value not in (Verdict.PASS, Verdict.FAIL):
        return None, "Expected an OrbiRig outcome of PASS or FAIL."
    return Verdict(value), ""


class _UnusableBody(Exception):
    pass


async def _read_body(response: httpx.Response) -> bytearray:
    encodings = response.headers.get_list("Content-Encoding", split_commas=True)
    if any(encoding.lower() != "identity" for encoding in encodings):
        raise _UnusableBody("Unsupported Content-Encoding. Expected identity.")

    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
            raise _UnusableBody(
                f"Response body exceeds {MAX_RESPONSE_BYTES // 1024} KiB."
            )
        body.extend(chunk)
    return body


async def check_case(
    client: httpx.AsyncClient,
    target: str,
    case: Case,
    run_id: UUID,
    started_at: datetime,
    *,
    timeout: float,
) -> Observation:
    status = None
    verdict = None
    failure = None
    tcp_stream = None

    async def trace_connection(event, info):
        nonlocal tcp_stream
        if event.endswith(".connect_tcp.complete"):
            tcp_stream = info["return_value"]
        elif (
            tcp_stream is not None
            and event.endswith(".start_tls.failed")
            and isinstance(info["exception"], asyncio.CancelledError)
        ):
            # httpcore 1.0.9 closes on Exception, so CancelledError leaves
            # the TCP stream open before the pool takes ownership.
            # The documented trace extension exposes that stream for cleanup.
            # https://github.com/encode/httpcore/discussions/1128
            await tcp_stream.aclose()

    try:
        async with asyncio.timeout(timeout):
            async with client.stream(
                "POST",
                target,
                json=case.payload(run_id, started_at),
                headers={"Accept-Encoding": "identity"},
                extensions={"trace": trace_connection},
            ) as response:
                status = response.status_code
                body = await _read_body(response)
    except TimeoutError:
        failure, reason = (
            CheckResult.TIMEOUT,
            "The request exceeded the total deadline.",
        )
    except httpx.TimeoutException:
        failure, reason = CheckResult.TIMEOUT, "The request timed out."
    except _UnusableBody as exc:
        failure, reason = CheckResult.UNUSABLE_RESPONSE, str(exc)
    except httpx.DecodingError:
        failure = CheckResult.UNUSABLE_RESPONSE
        reason = "The response body could not be decoded."
    except httpx.RequestError as exc:
        failure = CheckResult.REQUEST_FAILED
        reason = f"Transport error ({type(exc).__name__})."
    else:
        verdict, reason = _read_verdict(body)
        if verdict is None:
            failure = CheckResult.UNUSABLE_RESPONSE

    if status is not None and status != case.expected_status:
        return Observation(
            CheckResult.MISMATCH, status, verdict, "Unexpected HTTP status."
        )
    if failure is not None:
        return Observation(failure, status, verdict, reason)
    if verdict != case.expected_verdict:
        return Observation(
            CheckResult.MISMATCH, status, verdict, "Unexpected OrbiRig verdict."
        )
    return Observation(CheckResult.MATCH, status, verdict)
