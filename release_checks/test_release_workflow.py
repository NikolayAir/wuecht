import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from django.conf import settings
from django.test import SimpleTestCase

BOUNDARY_PROBE = """
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from uuid import UUID

from scripts import run_release_check as driver

mode = os.environ["BOUNDARY_CASE"]
manage = driver._manage

def probe(environment, *args, **options):
    if args[0] == "check_release" and mode == "conflict":
        with closing(sqlite3.connect(environment["WUECHT_DB_PATH"])) as db, db:
            db.execute(
                "INSERT INTO release_checks_checkrun(id, started_at, target, wuecht_revision) "
                "VALUES (?, '2026-01-01', 'https://older.example', ?)",
                (UUID(args[2]).hex, "b" * 40),
            )
    result = manage(environment, *args, **options)
    if args[0] == "check_release" and mode == "latest":
        with closing(sqlite3.connect(environment["WUECHT_DB_PATH"])) as db, db:
            db.execute(
                "INSERT INTO release_checks_checkrun(id, started_at, target) "
                "VALUES (?, '2099-01-01', 'https://later.example')",
                (UUID(int=42).hex,),
            )
    if args[0] != "export_run":
        return result
    assert mode != "conflict", "A run with no creation acknowledgement was exported"
    assert result.returncode == 0, result.stderr
    if mode == "latest":
        second = manage(environment | {"PYTHONHASHSEED": "194"}, *args, **options)
        assert second.returncode == 0 and result.stdout == second.stdout
        path = os.environ["EXPECTED_EXPORT"]
        with open(path, "wb") as file:
            file.write(result.stdout)
        return result

    report = json.loads(result.stdout)
    if mode == "empty":
        data = b""
    elif mode == "truncated":
        data = result.stdout[:128]
    elif mode == "duplicate-key":
        data = b'{"schema_version": 1,' + result.stdout.lstrip()[1:]
    else:
        if mode == "nan":
            report["target"]["verified_revision"] = float("nan")
        elif mode == "infinity":
            report["extra"] = float("inf")
        elif mode == "empty-complete":
            report = {"run_id": args[1], "completion": {"status": "complete"}, "attempts": []}
        elif mode == "schema-version":
            report["schema_version"] = True
        elif mode == "wrong-id":
            report["run_id"] = str(UUID(int=42))
        elif mode == "wrong-revision":
            report["wuecht_revision"] = "b" * 40
        elif mode == "wrong-target":
            report["target"]["url"] = "https://older.example"
        elif mode == "wrong-label":
            report["target"]["supplied_release_label"] = "Other label"
        elif mode == "wrong-count":
            report["completion"]["recorded_cases"] = True
        elif mode == "incomplete-complete":
            report["attempts"].pop()
            report["completion"]["recorded_cases"] = 1
        elif mode == "other-case":
            report["attempts"][0]["case_id"] = "other"
        elif mode == "wrong-expected":
            report["attempts"][0]["expected"]["http_status"] = 200.0
        elif mode == "false-match":
            report["attempts"][0]["observed"]["verdict"] = "FAIL"
        elif mode == "no-plan":
            report["check_suite"]["cases"].clear()
            report["attempts"].clear()
            report["completion"].update(expected_cases=0, recorded_cases=0)
        else:
            raise AssertionError(mode)
        data = json.dumps(report).encode()
    return subprocess.CompletedProcess(result.args, 0, data, b"")

driver._manage = probe
raise SystemExit(driver.main())
"""

TERMINATION_PROBE = """
import os
import signal
from pathlib import Path
from scripts import run_release_check as driver

spawn = driver.subprocess.Popen
def capture(command, **options):
    if command[2] == "check_release":
        options["preexec_fn"] = lambda: signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = spawn(command, **options)
        Path(os.environ["CHECK_CHILD_PID"]).write_text(str(child.pid))
        return child
    return spawn(command, **options)

driver.subprocess.Popen = capture
driver.TERMINATION_GRACE_SECONDS = 0.2
raise SystemExit(driver.main())
"""


class ObservationFixture(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        if self.path != "/api/verify/observation":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        evidence = json.loads(request["observation_evidence"])
        contradictory = evidence["telemetry"]["operating_mode"] == "NOMINAL"
        self.server.cases.append(contradictory)
        verdict = "FAIL" if contradictory and self.server.mode != "mismatch" else "PASS"
        body = json.dumps({"outcome": verdict}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if contradictory and self.server.mode == "blocked":
            self.server.blocked.set()
            self.server.release.wait(timeout=12)
        if contradictory and self.server.mode in {"timeout", "stall"}:
            time.sleep(0.8 if self.server.mode == "timeout" else 4)
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class ReleaseWorkflowTests(SimpleTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.server = self.enterContext(
            ThreadingHTTPServer(("127.0.0.1", 0), ObservationFixture)
        )
        self.server.cases = []
        self.server.mode = "match"
        self.server.blocked = Event()
        self.server.release = Event()
        thread = Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.release.set)
        self.report = directory / "report.json"
        self.github_output = directory / "outputs"
        self.github_output.touch()
        self.existing_db = directory / "existing.sqlite3"
        self.existing_db.write_bytes(b"Existing host database sentinel.")
        self.environment = os.environ | {
            "WUECHT_DB_PATH": str(self.existing_db),
            "WUECHT_ORBIRIG_BASE_URL": f"http://127.0.0.1:{self.server.server_port}",
            "WUECHT_ORBIRIG_TIMEOUT_SECONDS": "5",
            "WUECHT_REVISION": "d" * 40,
            "WUECHT_TARGET_RELEASE_LABEL": "Fixture release",
            "GITHUB_OUTPUT": str(self.github_output),
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
        }

    def _invoke(self, *entry_point):
        result = subprocess.run(
            [sys.executable, *entry_point, str(self.report)],
            cwd=settings.BASE_DIR,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            self.existing_db.read_bytes(), b"Existing host database sentinel."
        )
        return result

    def _exported(self, result):
        self.assertEqual(self.github_output.read_text(), f"report={self.report}\n")
        report = json.loads(self.report.read_text())
        self.assertIn(f"Run {report['run_id']} against", result.stdout)
        self.assertEqual(report["wuecht_revision"], "d" * 40)
        self.assertEqual(report["target"]["supplied_release_label"], "Fixture release")
        self.assertIsNone(report["target"]["verified_revision"])
        return report

    def test_completed_workflow_preserves_a_report_for_each_check_outcome(self):
        for mode, exit_code, second_result in (
            ("match", 0, "match"),
            ("mismatch", 1, "mismatch"),
            ("timeout", 1, "timeout"),
        ):
            with self.subTest(mode=mode):
                self.server.mode = mode
                self.server.cases.clear()
                self.report.unlink(missing_ok=True)
                self.github_output.write_text("")
                self.environment["WUECHT_ORBIRIG_TIMEOUT_SECONDS"] = (
                    "0.5" if mode == "timeout" else "5"
                )
                result = self._invoke("scripts/run_release_check.py")
                self.assertEqual(
                    result.returncode, exit_code, result.stdout + result.stderr
                )
                report = self._exported(result)

                self.assertEqual(self.server.cases, [False, True])
                self.assertEqual(report["completion"]["status"], "complete")
                self.assertEqual(
                    [attempt["result"] for attempt in report["attempts"]],
                    ["match", second_result],
                )
                if mode == "timeout":
                    self.assertEqual(
                        report["attempts"][1]["observed"],
                        {"http_status": 200, "verdict": None},
                    )

    def test_process_timeout_keeps_a_partial_report_and_fails(self):
        self.server.mode = "stall"
        result = self._invoke(
            "-c",
            "from scripts import run_release_check as driver; "
            "driver.CHECK_PROCESS_SECONDS = 2.5; raise SystemExit(driver.main())",
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("release check process exceeded its time limit", result.stderr)
        self.assertIn("saved report is available", result.stderr)
        report = self._exported(result)
        self.assertEqual(
            report["completion"],
            {"status": "incomplete", "expected_cases": 2, "recorded_cases": 1},
        )

    def test_missing_run_is_an_infrastructure_error_without_an_artifact(self):
        self.environment["WUECHT_REVISION"] = "main"
        result = self._invoke("scripts/run_release_check.py")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Could not export the report for run", result.stderr)
        self.assertFalse(self.report.exists())
        self.assertEqual(self.github_output.read_text(), "")
        self.assertEqual(self.server.cases, [])

    def test_previous_report_is_never_replaced_or_registered(self):
        self.report.write_text('{"run_id": "previous"}')
        result = self._invoke("scripts/run_release_check.py")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Report path already exists", result.stderr)
        self.assertEqual(self.report.read_text(), '{"run_id": "previous"}')
        self.assertEqual(self.github_output.read_text(), "")
        self.assertEqual(self.server.cases, [])

    def test_unusable_successful_exports_are_never_published(self):
        cases = (
            "empty",
            "truncated",
            "nan",
            "infinity",
            "duplicate-key",
            "empty-complete",
            "schema-version",
            "wrong-id",
            "wrong-revision",
            "wrong-target",
            "wrong-label",
            "wrong-count",
            "incomplete-complete",
            "other-case",
            "wrong-expected",
            "false-match",
            "no-plan",
        )
        for fault in cases:
            with self.subTest(fault=fault):
                self.environment["BOUNDARY_CASE"] = fault
                result = self._invoke("-c", BOUNDARY_PROBE)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("Invalid report for run", result.stderr)
                self.assertFalse(self.report.exists())
                self.assertEqual(self.github_output.read_bytes(), b"")

    def test_later_run_does_not_change_the_exported_uuid(self):
        self.environment["BOUNDARY_CASE"] = "latest"
        independent = self.report.with_name("independent.json")
        self.environment["EXPECTED_EXPORT"] = str(independent)
        result = self._invoke("-c", BOUNDARY_PROBE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self._exported(result)
        self.assertEqual(self.report.read_bytes(), independent.read_bytes())

    def test_uuid_conflict_does_not_export_the_existing_run(self):
        self.environment["BOUNDARY_CASE"] = "conflict"
        result = self._invoke("-c", BOUNDARY_PROBE)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("UNIQUE constraint failed", result.stderr)
        self.assertIn("The check process did not confirm creation", result.stderr)
        self.assertNotIn("AssertionError", result.stderr)
        self.assertEqual(self.server.cases, [])
        self.assertFalse(self.report.exists())
        self.assertEqual(self.github_output.read_bytes(), b"")

    def test_failed_file_write_does_not_register_an_artefact(self):
        result = self._invoke(
            "-c",
            "import resource; from scripts import run_release_check as driver\n"
            "save = driver._save_report\n"
            "def limit(path, content):\n"
            "    resource.setrlimit(resource.RLIMIT_FSIZE, (128, 128))\n"
            "    save(path, content)\n"
            "driver._save_report = limit\n"
            "raise SystemExit(driver.main())",
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse(self.report.exists())
        self.assertEqual(self.github_output.read_bytes(), b"")
        self.assertEqual(
            set(self.report.parent.iterdir()), {self.github_output, self.existing_db}
        )

    def test_driver_sigterm_reaps_the_child_and_retains_progress(self):
        self.server.mode = "blocked"
        child_pid_path = self.report.with_name("child-pid")
        self.environment["CHECK_CHILD_PID"] = str(child_pid_path)
        self.environment["WUECHT_ORBIRIG_TIMEOUT_SECONDS"] = "30"
        command = [sys.executable, "-c", TERMINATION_PROBE, str(self.report)]
        with subprocess.Popen(
            command,
            cwd=settings.BASE_DIR,
            env=self.environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                self.assertTrue(self.server.blocked.wait(timeout=8))
                child_pid = int(child_pid_path.read_text())
                process.terminate()
                stdout, stderr = process.communicate(timeout=6)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                self.server.release.set()
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)
        result = subprocess.CompletedProcess(
            command, process.returncode, stdout, stderr
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("The release check process was terminated", result.stderr)
        report = self._exported(result)
        self.assertEqual(
            report["completion"],
            {"status": "incomplete", "expected_cases": 2, "recorded_cases": 1},
        )
