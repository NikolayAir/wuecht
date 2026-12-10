import math
import os
import re
from asyncio import Runner
from contextlib import contextmanager
from pathlib import Path
from time import monotonic_ns
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.utils import timezone
from httpx import URL, AsyncClient, InvalidURL

from release_checks.models import CheckAttempt, CheckResult, CheckRun
from release_checks.orbirig import CASES, VERIFY_PATH, check_case, snapshot_suite


def _target_url() -> str:
    message = (
        "WUECHT_ORBIRIG_BASE_URL must be an HTTP or HTTPS origin "
        "such as https://orbirig.example.org."
    )
    base_url = settings.ORBIRIG_BASE_URL
    try:
        parts = urlsplit(base_url)
    except ValueError:
        raise CommandError(message) from None

    port_message = "WUECHT_ORBIRIG_BASE_URL must use a port between 1 and 65535."
    try:
        port = parts.port
    except ValueError:
        raise CommandError(port_message) from None
    if port == 0 or parts.netloc.endswith(":"):
        raise CommandError(port_message)

    try:
        origin = URL(base_url)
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


def _create_client(timeout: float) -> AsyncClient:
    ca_bundle = os.environ.get("SSL_CERT_FILE")
    ca_directory = None if ca_bundle else os.environ.get("SSL_CERT_DIR")
    hint = (
        "Set SSL_CERT_FILE to a readable PEM CA bundle."
        if ca_bundle
        else "Set SSL_CERT_DIR to an accessible directory in OpenSSL's hashed CA layout."
    )
    message = f"Could not initialise TLS verification. {hint}"
    try:
        # OpenSSL can defer looking at the CA directory until a handshake.
        if ca_directory and not Path(ca_directory).is_dir():
            raise CommandError(message)
        return AsyncClient(timeout=timeout, verify=True, follow_redirects=False)
    except OSError:
        if ca_bundle or ca_directory:
            raise CommandError(message) from None
        raise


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


@contextmanager
def _database_operation(action: str):
    try:
        yield
    except DatabaseError as exc:
        database = settings.DATABASES["default"]["NAME"]
        raise CommandError(
            f"Could not {action} in SQLite database {database}. SQLite reported {exc}.\n"
            "Run 'python manage.py migrate' if tables are missing. Check write "
            "permissions and wait for any active SQLite writer before retrying."
        ) from exc


class Command(BaseCommand):
    help = "Check the configured OrbiRig target and save both synthetic results."
    requires_migrations_checks = True

    def add_arguments(self, parser):
        parser.add_argument("--run-id", type=UUID, help="UUID for the new run.")

    def check_migrations(self):
        with _database_operation("check migrations"):
            super().check_migrations()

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
        try:
            suite = snapshot_suite(cases)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        run_fields = {
            "id": options["run_id"] or uuid4(),
            "target": target,
            "check_suite": suite,
            "wuecht_revision": revision,
            "supplied_release_label": release_label,
        }
        failures = 0

        with Runner() as runner:
            client = _create_client(timeout)
            try:
                with _database_operation("create a run"):
                    run = CheckRun.objects.create(**run_fields)
                self.stdout.write(f"Run {run.pk} against {target}")
                for case in cases:
                    started_at = timezone.now()
                    timer = monotonic_ns()
                    observation = runner.run(
                        check_case(
                            client, target, case, run.pk, started_at, timeout=timeout
                        )
                    )
                    with _database_operation(
                        f"save {case.identifier} for run {run.pk}"
                    ):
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
            finally:
                runner.run(client.aclose())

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
