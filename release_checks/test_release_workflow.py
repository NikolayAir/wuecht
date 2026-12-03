import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from django.conf import settings
from django.test import SimpleTestCase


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
        thread = Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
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
