import math
import re
from time import monotonic_ns
from uuid import UUID, uuid4

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from httpx import URL, Client, InvalidURL

from release_checks.models import CheckAttempt, CheckResult, CheckRun
from release_checks.orbirig import CASES, VERIFY_PATH, check_case, snapshot_suite


def _target_url() -> str:
    message = (
        "WUECHT_ORBIRIG_BASE_URL must be an HTTP or HTTPS origin "
        "such as https://orbirig.example.org."
    )
    try:
        origin = URL(settings.ORBIRIG_BASE_URL)
    except InvalidURL:
        raise CommandError(message) from None
    if (
        origin.scheme not in ("https", "http")
        or not origin.host
        or origin.userinfo
        or origin.path != "/"
        or origin.query
        or origin.fragment
    ):
        raise CommandError(message)
    return str(origin.copy_with(path=VERIFY_PATH))


def _timeout() -> float:
    message = "WUECHT_ORBIRIG_TIMEOUT_SECONDS must be a positive, finite number."
    try:
        timeout = float(settings.ORBIRIG_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        raise CommandError(message) from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise CommandError(message)
    return timeout


def _revision() -> str | None:
    value = settings.WUECHT_REVISION
    if value is not None and not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", value):
        raise CommandError("WUECHT_REVISION must be a full lowercase Git commit SHA.")
    return value


class Command(BaseCommand):
    help = "Check the configured OrbiRig target and save both synthetic results."
    requires_migrations_checks = True

    def add_arguments(self, parser):
        parser.add_argument("--run-id", type=UUID, help="UUID for the new run.")

    def handle(self, *args, **options):
        target = _target_url()
        timeout = _timeout()
        revision = _revision()
        release_label = settings.TARGET_RELEASE_LABEL
        if release_label is not None and len(release_label) > 200:
            raise CommandError(
                "WUECHT_TARGET_RELEASE_LABEL must be at most 200 characters."
            )
        cases = tuple(CASES)
        run_fields = {
            "id": options["run_id"] or uuid4(),
            "target": target,
            "check_suite": snapshot_suite(cases),
            "wuecht_revision": revision,
            "supplied_release_label": release_label,
        }
        failures = 0

        with Client(timeout=timeout, verify=True, follow_redirects=False) as client:
            run = CheckRun.objects.create(**run_fields)
            self.stdout.write(f"Run {run.pk} against {target}")
            for case in cases:
                started_at = timezone.now()
                timer = monotonic_ns()
                observation = check_case(client, target, case, run.pk, started_at)
                attempt = CheckAttempt.objects.create(
                    run=run,
                    case=case.identifier,
                    started_at=started_at,
                    expected_status=case.expected_status,
                    expected_verdict=case.expected_verdict,
                    observed_status=observation.status,
                    observed_verdict=observation.verdict,
                    result=observation.result,
                    elapsed_ms=(monotonic_ns() - timer) // 1_000_000,
                    failure_reason=observation.reason,
                )
                if attempt.result != CheckResult.MATCH:
                    failures += 1
                self._write_attempt(attempt)

        if failures:
            raise CommandError(
                f"{failures} of {len(cases)} checks failed. Results saved for run {run.pk}."
            )
        self.stdout.write(
            self.style.SUCCESS(f"Both checks matched. Results saved for run {run.pk}.")
        )

    def _write_attempt(self, attempt: CheckAttempt) -> None:
        status = (
            attempt.observed_status
            if attempt.observed_status is not None
            else "unknown"
        )
        verdict = attempt.observed_verdict or "unknown"
        self.stdout.write(
            f"{attempt.case} — {attempt.get_result_display()}. "
            f"Expected HTTP {attempt.expected_status}, verdict {attempt.expected_verdict}. "
            f"Observed HTTP {status}, verdict {verdict}."
        )
        if attempt.failure_reason:
            self.stdout.write(f"  {attempt.failure_reason}")
