import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import Mock
from urllib.parse import quote
from uuid import uuid4

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase

from .models import CheckAttempt, CheckRun

START = datetime(2026, 1, 1, tzinfo=UTC)
PLAN = {
    "id": "fixture",
    "version": 1,
    "cases": [
        {
            "id": "first",
            "telemetry_mode": "SAFE",
            "expected": {"http_status": 200, "verdict": "PASS"},
        },
        {
            "id": "second",
            "telemetry_mode": "NOMINAL",
            "expected": {"http_status": 200, "verdict": "FAIL"},
        },
    ],
}
DJANGO_SETUP = "import django; django.setup(); "
LIMIT_OUTPUT = """
import resource
import runpy
import signal
import sys

signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (128, 128))
sys.argv = ['manage.py', 'export_run', sys.argv[1]]
runpy.run_path('manage.py', run_name='__main__')
"""


def _save_run(attempts=2):
    run = CheckRun.objects.create(
        target="https://orbirig.example.test", started_at=START, check_suite=PLAN
    )
    for case in PLAN["cases"][:attempts]:
        verdict = case["expected"]["verdict"]
        CheckAttempt.objects.create(
            run=run,
            case=case["id"],
            started_at=START,
            expected_status=200,
            expected_verdict=verdict,
            observed_status=200,
            observed_verdict=verdict,
            result="match",
            elapsed_ms=4,
        )
    return run


def _download_after_later_run(run_id):
    CheckRun.objects.create(target="https://later.example.test")
    response = Client(HTTP_HOST="localhost").get(f"/runs/{run_id}/report.json")
    assert response.status_code == 200
    sys.stdout.buffer.write(response.content)


def _export_during_write(change, *, download=False):
    call_command("migrate", verbosity=0)
    with connection.cursor() as cursor:
        assert cursor.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    run = _save_run(attempts=1 if change == "append" else 2)
    database = connection.settings_dict["NAME"]
    connection.close()
    wrote = False

    def interleave(execute, sql, params, many, context):
        nonlocal wrote
        if sql.startswith("SELECT") and 'FROM "release_checks_checkattempt"' in sql:
            assert not wrote
            with closing(sqlite3.connect(database, timeout=1)) as writer, writer:
                if change == "append":
                    writer.execute(
                        "INSERT INTO release_checks_checkattempt "
                        '(run_id, "case", started_at, expected_status, expected_verdict, '
                        "observed_status, observed_verdict, result, elapsed_ms, failure_reason) "
                        "VALUES (?, 'second', ?, 200, 'FAIL', 200, 'FAIL', 'match', 5, '')",
                        (run.pk.hex, START.replace(tzinfo=None).isoformat(sep=" ")),
                    )
                else:
                    writer.execute(
                        "DELETE FROM release_checks_checkattempt WHERE run_id = ?",
                        (run.pk.hex,),
                    )
                    writer.execute(
                        "DELETE FROM release_checks_checkrun WHERE id = ?",
                        (run.pk.hex,),
                    )
            wrote = True
        return execute(sql, params, many, context)

    class OutputOutsideTransaction(StringIO):
        def write(self, text):
            assert not connection.in_atomic_block, (
                "Export wrote within its read transaction"
            )
            return super().write(text)

    output = OutputOutsideTransaction()
    with connection.execute_wrapper(interleave):
        if download:
            response = Client(HTTP_HOST="localhost").get(f"/runs/{run.pk}/report.json")
            assert response.status_code == 200
            output.write(response.content.decode())
        else:
            call_command("export_run", str(run.pk), stdout=output)
    assert wrote, "The writer must commit between the run and attempt queries"
    print(output.getvalue(), end="")


def _export_with_read_only_uri(run_id):
    settings_dict = connection.settings_dict
    verified = False

    def observe(execute, sql, params, many, context):
        nonlocal verified
        if not verified and sql.startswith("SELECT"):
            try:
                connection.connection.execute(
                    "UPDATE release_checks_checkrun SET target=target WHERE 0"
                )
            except sqlite3.OperationalError as exc:
                assert "readonly database" in str(exc), exc
                verified = True
            else:
                raise AssertionError("Export opened a write-capable SQLite URI")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe):
        call_command("export_run", run_id, stdout=StringIO())
    assert verified, "The export must read using the file URI"
    assert connection.connection is None
    assert connection.settings_dict is settings_dict


class ExportProcessTests(SimpleTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = self.directory / "résults #1 ? 45% + review.sqlite3"
        self.environment = os.environ | {
            "DJANGO_SETTINGS_MODULE": "wuecht.settings",
            "WUECHT_DB_PATH": str(self.database),
            "PYTHONIOENCODING": "utf-8",
        }

    def _invoke(self, *args, stdout=subprocess.PIPE, **environment):
        return subprocess.run(
            [sys.executable, *args],
            cwd=settings.BASE_DIR,
            env=self.environment | environment,
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=15,
        )

    def _migrate(self, *args, **environment):
        result = self._invoke("manage.py", "migrate", "--noinput", *args, **environment)
        self.assertEqual(result.returncode, 0, result.stderr)

    def _seed(self):
        self._migrate()
        result = self._invoke(
            "-c",
            DJANGO_SETUP
            + "from release_checks.test_export_run import _save_run; print(_save_run().pk)",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.decode().strip()

    def _export(self, run_id, **options):
        return self._invoke("manage.py", "export_run", str(run_id), **options)

    def test_download_matches_standalone_export_after_a_later_run(self):
        run_id = self._seed()
        original = self._export(run_id)
        self.assertEqual(original.returncode, 0, original.stderr)
        self.assertTrue(original.stdout.endswith(b"}\n"))
        self.assertEqual(json.loads(original.stdout)["run_id"], run_id)
        response = self._invoke(
            "-c",
            DJANGO_SETUP
            + "from release_checks.test_export_run import _download_after_later_run; "
            + f"_download_after_later_run({run_id!r})",
        )
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(response.stdout, original.stdout)

    def _assert_database_error(self, database, run_id, *operations):
        result = self._export(run_id, WUECHT_DB_PATH=str(database))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertTrue(
            any(
                result.stderr.startswith(
                    f"CommandError: Could not {operation}".encode()
                )
                for operation in operations
            ),
            result.stderr,
        )
        self.assertIn(str(database).encode(), result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        return result.stderr

    def test_missing_database_and_unavailable_parent_are_not_created(self):
        for path in (self.database, self.directory / "absent" / "results.sqlite3"):
            with self.subTest(path=path):
                self._assert_database_error(path, uuid4(), "open SQLite database")
                self.assertFalse(path.exists())

    def test_file_uris_and_paths_export_the_same_bytes(self):
        run_id = self._seed()
        before = self.database.read_bytes()
        original = self._export(run_id)
        self.assertEqual(original.returncode, 0, original.stderr)
        relative = os.path.relpath(self.database, settings.BASE_DIR)
        uri = self.database.as_uri()
        for configured in (
            relative,
            uri,
            f"{uri}?mode=ro",
            f"{uri}?mode=rw",
            f"{uri}?mode=rwc",
            f"file://localhost{uri.removeprefix('file://')}?mode=ro",
            f"file:{quote(relative)}?mode=ro",
        ):
            with self.subTest(configured=configured):
                result = self._export(run_id, WUECHT_DB_PATH=configured)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, original.stdout)
                self.assertEqual(result.stderr, b"")
        self.assertEqual(self.database.read_bytes(), before)

    def test_file_uri_with_write_mode_opens_read_only_and_closes(self):
        run_id = self._seed()
        # Django identifies memory databases by a substring of the connection name.
        database = self.database.with_name("mode=memory.sqlite3")
        self.database.rename(database)
        uri = database.as_uri().replace("%3D", "=") + "?mode=rw"
        result = self._invoke(
            "-c",
            DJANGO_SETUP
            + "from release_checks.test_export_run import _export_with_read_only_uri; "
            + "import sys; _export_with_read_only_uri(sys.argv[1])",
            run_id,
            WUECHT_DB_PATH=uri,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_file_uri_with_create_mode_creates_no_database(self):
        uri = f"{self.database.as_uri()}?mode=rwc"
        self._assert_database_error(uri, uuid4(), "open SQLite database")
        self.assertFalse(self.database.exists())

    def test_incompatible_file_uris_are_rejected(self):
        uri = self.database.as_uri()
        for query in (
            "mode=ro&m%6Fde=rw",
            "mode=memory",
            "immutable=1",
            "nolock=1",
            "vfs=unix",
        ):
            with self.subTest(query=query):
                error = self._assert_database_error(
                    f"{uri}?{query}", uuid4(), "open SQLite database"
                )
                self.assertIn(b"only an optional mode", error)
        for name in (":memory:", "file::memory:", "file:?mode=ro"):
            with self.subTest(name=name):
                self._assert_database_error(name, uuid4(), "open SQLite database")
        self.assertFalse(self.database.exists())

    def test_corrupt_and_unmigrated_databases_leave_stdout_empty(self):
        corrupt = self.directory / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a SQLite database")
        self._migrate("release_checks", "0001")
        # SQLite can detect a corrupt header while connecting or on the first query.
        for path, operations, reason in (
            (corrupt, ("open SQLite database", "read run"), b"file is not a database"),
            (self.database, ("read run",), b"no such column"),
        ):
            with self.subTest(path=path):
                previous = path.read_bytes()
                self.assertIn(
                    reason, self._assert_database_error(path, uuid4(), *operations)
                )
                self.assertEqual(path.read_bytes(), previous)

    def test_attempt_read_failure_after_run_lookup_leaves_stdout_empty(self):
        run_id = self._seed()
        with closing(sqlite3.connect(self.database)) as writer, writer:
            writer.execute("DROP TABLE release_checks_checkattempt")
        previous = self.database.read_bytes()
        self._assert_database_error(self.database, run_id, "read attempts for run")
        self.assertEqual(self.database.read_bytes(), previous)

    def test_unknown_run_and_invalid_uuid_are_distinct(self):
        self._migrate()
        run_id = uuid4()
        unknown = self._export(run_id)
        self.assertEqual(unknown.returncode, 1, unknown.stderr)
        self.assertEqual(unknown.stdout, b"")
        self.assertIn(
            f"No saved release check run has ID {run_id}".encode(), unknown.stderr
        )
        invalid = self._export("not-a-uuid")
        self.assertEqual(invalid.returncode, 2, invalid.stderr)
        self.assertEqual(invalid.stdout, b"")
        self.assertIn(b"invalid UUID", invalid.stderr)

    @skipUnless(os.name == "posix", "requires RLIMIT_FSIZE")
    def test_file_size_limit_fails_with_buffered_and_unbuffered_stdout(self):
        run_id = self._seed()
        output = self.directory / "report.json"
        for mode in ("", "1"):
            with self.subTest(unbuffered=bool(mode)):
                complete = self._export(run_id, PYTHONUNBUFFERED=mode)
                self.assertEqual(complete.returncode, 0, complete.stderr)
                self.assertEqual(json.loads(complete.stdout)["run_id"], run_id)
                with output.open("wb") as stream:
                    failed = self._invoke(
                        "-c", LIMIT_OUTPUT, run_id, stdout=stream, PYTHONUNBUFFERED=mode
                    )
                self.assertEqual(failed.returncode, 1, failed.stderr)
                self.assertIn(b"Could not write JSON report to stdout", failed.stderr)
                self.assertNotIn(b"Traceback", failed.stderr)
                self.assertEqual(output.read_bytes(), complete.stdout[:128])
                with self.assertRaises(json.JSONDecodeError):
                    json.loads(output.read_bytes())

    @skipUnless(sys.platform == "linux", "requires Linux /dev/full")
    def test_full_device_reports_output_failure(self):
        run_id = self._seed()
        for mode in ("", "1"):
            with self.subTest(unbuffered=bool(mode)), open("/dev/full", "wb") as stream:
                result = self._export(run_id, stdout=stream, PYTHONUNBUFFERED=mode)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(b"Could not write JSON report to stdout", result.stderr)
                self.assertIn(b"No space left on device", result.stderr)

    def _interleaved_report(self, change, *, download=False):
        result = self._invoke(
            "-c",
            DJANGO_SETUP
            + "from release_checks.test_export_run import _export_during_write; "
            + f"_export_during_write({change!r}, download={download!r})",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_append_between_queries_appears_in_the_next_export(self):
        before = self._interleaved_report("append")
        self.assertEqual(before["completion"]["status"], "incomplete")
        self.assertEqual([a["case_id"] for a in before["attempts"]], ["first"])
        result = self._export(before["run_id"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["completion"]["status"], "complete")

    def test_download_reads_one_snapshot_while_an_attempt_is_saved(self):
        during = self._interleaved_report("append", download=True)
        self.assertEqual(during["completion"]["status"], "incomplete")
        self.assertEqual([a["case_id"] for a in during["attempts"]], ["first"])
        after = self._export(during["run_id"])
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(json.loads(after.stdout)["completion"]["status"], "complete")

    def test_delete_between_queries_does_not_remove_attempts_from_snapshot(self):
        before = self._interleaved_report("delete")
        self.assertEqual(before["completion"]["status"], "complete")
        self.assertEqual(
            [a["case_id"] for a in before["attempts"]], ["first", "second"]
        )
        result = self._export(before["run_id"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"No saved release check run", result.stderr)
        self.assertEqual(result.stdout, b"")


class ExportStreamTests(TestCase):
    def test_django_text_stream_is_flushed(self):
        run = _save_run()
        stream = Mock(spec=StringIO)
        stream.write.side_effect = len
        call_command("export_run", str(run.pk), stdout=stream)
        stream.flush.assert_called_once()
        document = stream.write.call_args.args[0]
        self.assertTrue(document.endswith("\n"))
        self.assertEqual(json.loads(document)["run_id"], str(run.pk))

    def test_nested_django_wrapper_delivers_the_report(self):
        run = _save_run()
        output = StringIO()
        parent = BaseCommand(stdout=output)
        call_command("export_run", str(run.pk), stdout=parent.stdout)
        self.assertFalse(output.closed)
        self.assertEqual(json.loads(output.getvalue())["run_id"], str(run.pk))

    def test_django_stdout_preserves_text_stream_encoding(self):
        run = _save_run()
        original = StringIO()
        call_command("export_run", str(run.pk), stdout=original)
        buffer = BytesIO()
        with TextIOWrapper(buffer, encoding="utf-16-le") as stream:
            call_command("export_run", str(run.pk), stdout=stream)
            self.assertEqual(buffer.getvalue(), original.getvalue().encode("utf-16-le"))

    def test_caller_text_stream_keeps_encoding_state_and_newline_translation(self):
        run = _save_run()
        original = StringIO()
        call_command("export_run", str(run.pk), stdout=original)
        buffer = BytesIO()
        with TextIOWrapper(buffer, encoding="utf-8-sig", newline="\r\n") as stream:
            stream.write(" \n")
            call_command("export_run", str(run.pk), stdout=stream)
            self.assertFalse(stream.closed)
            expected = (" \n" + original.getvalue()).replace("\n", "\r\n")
            self.assertEqual(buffer.getvalue(), expected.encode("utf-8-sig"))
            self.assertEqual(json.loads(buffer.getvalue())["run_id"], str(run.pk))

    def test_write_and_flush_failures_raise_command_error(self):
        run = _save_run()
        for failure in ("short", "write", "flush"):
            with self.subTest(failure=failure):
                stream = Mock(spec=StringIO)
                stream.write.side_effect = len
                if failure == "short":
                    stream.write.side_effect = lambda text: len(text) - 1
                else:
                    getattr(stream, failure).side_effect = OSError(
                        "fixture output failure"
                    )
                with self.assertRaisesMessage(
                    CommandError, "Could not write JSON report to stdout"
                ):
                    call_command("export_run", str(run.pk), stdout=stream)
