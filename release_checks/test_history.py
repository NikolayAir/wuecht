import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.test import Client, SimpleTestCase
from django.utils.timezone import now

from .models import CheckRun
from .orbirig import CASES, snapshot_suite


def _read_during_insert():
    call_command("migrate", verbosity=0)
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA journal_mode=WAL")
        assert cursor.fetchone() == ("wal",)

    start = now()
    target = "https://orbirig.example.test/api/verify/observation"
    suite = snapshot_suite(CASES)
    earlier = CheckRun.objects.create(
        target=target, started_at=start, check_suite=suite
    )
    CheckRun.objects.create(
        target=target, started_at=start + timedelta(seconds=1), check_suite=suite
    )
    client = Client(HTTP_HOST="localhost")
    run_id = str(earlier.pk)
    before = client.get("/").content.decode()
    assert before.count(run_id) == 1 and "0 of 2 cases recorded" in before

    read_attempts = False
    inserted = False

    def interleave(execute, sql, params, many, context):
        nonlocal read_attempts, inserted
        if 'FROM "release_checks_checkattempt"' in sql and "INNER JOIN" in sql:
            read_attempts = True
        if "NOT EXISTS" in sql:
            assert read_attempts and not inserted
            with (
                closing(
                    sqlite3.connect(connection.settings_dict["NAME"], timeout=1)
                ) as writer,
                writer,
            ):
                writer.execute(
                    "INSERT INTO release_checks_checkattempt "
                    '(run_id, "case", started_at, expected_status, expected_verdict, '
                    "observed_status, observed_verdict, result, elapsed_ms, failure_reason) "
                    "VALUES (?, ?, ?, 200, 'PASS', 200, 'PASS', 'match', 1, '')",
                    (earlier.pk.hex, "telemetry-agrees", start.isoformat()),
                )
            inserted = True
        return execute(sql, params, many, context)

    with connection.execute_wrapper(interleave):
        during = client.get("/").content.decode()
    assert inserted, "The writer must commit between the history reads."
    assert during.count(run_id) == 1, "The earlier run disappeared from the report."
    assert "Recent runs without recorded cases" in during
    after = client.get("/").content.decode()
    assert after.count(run_id) == 1 and "1 of 2 cases recorded" in after
    assert "Recent runs without recorded cases" not in after


class ReportHistoryTests(SimpleTestCase):
    def test_first_attempt_committed_during_a_report_appears_on_the_next_read(self):
        # A file-backed database allows an independent writer to commit in WAL mode.
        with TemporaryDirectory() as directory:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import django; django.setup(); "
                    "from release_checks.test_history import _read_during_insert; "
                    "_read_during_insert()",
                ],
                cwd=settings.BASE_DIR,
                env=os.environ
                | {
                    "DJANGO_SETTINGS_MODULE": "wuecht.settings",
                    "WUECHT_DB_PATH": str(Path(directory) / "results.sqlite3"),
                },
                capture_output=True,
                text=True,
                timeout=15,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
