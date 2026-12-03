import json
import os
import select
import sqlite3
import subprocess
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

import certifi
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
        mode = evidence["telemetry"]["operating_mode"]
        body = self.server.bodies[mode]
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

        try:
            if self.server.drip_interval:
                for offset in range(len(body)):
                    if offset:
                        readable, _, _ = select.select(
                            [self.connection], [], [], self.server.drip_interval
                        )
                        if readable and self.connection.recv(1) == b"":
                            self.server.closed_during_body[mode].set()
                            return
                    self.wfile.write(body[offset : offset + 1])
                    self.wfile.flush()
            else:
                self.wfile.write(body)
        except ConnectionResetError:
            if self.server.drip_interval:
                self.server.closed_during_body[mode].set()
        except BrokenPipeError:
            pass


class ReleaseCheckCLITests(SimpleTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "results.sqlite3"
        self.server = self.enterContext(
            ThreadingHTTPServer(("127.0.0.1", 0), ObservationFixture)
        )
        self.server.bodies = {
            "SAFE": b'{"outcome":"PASS"}',
            "NOMINAL": b'{"outcome":"FAIL"}',
        }
        self.server.drip_interval = 0
        self.server.closed_during_body = {mode: Event() for mode in self.server.bodies}
        worker = Thread(target=self.server.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.environment = os.environ | {
            "WUECHT_DB_PATH": str(self.database),
            "WUECHT_ORBIRIG_BASE_URL": f"http://127.0.0.1:{self.server.server_port}",
            "WUECHT_ORBIRIG_TIMEOUT_SECONDS": "5",
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
        }
        self.environment.pop("SSL_CERT_FILE", None)
        self.environment.pop("SSL_CERT_DIR", None)

    def _manage(self, *args):
        return subprocess.run(
            [sys.executable, "manage.py", *args],
            cwd=settings.BASE_DIR,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def _migrate(self):
        result = self._manage("migrate", "--noinput")
        self.assertEqual(result.returncode, 0, result.stderr)

    def _latest_attempts(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(
                "SELECT observed_status, observed_verdict, result, failure_reason, elapsed_ms "
                "FROM release_checks_checkattempt "
                "WHERE run_id = (SELECT id FROM release_checks_checkrun "
                "ORDER BY started_at DESC LIMIT 1) ORDER BY id"
            ).fetchall()

    def test_cli_exit_codes_and_saved_outcomes(self):
        self._migrate()
        scenarios = (
            (b'{"outcome":"FAIL"}', 0, ("FAIL", "match")),
            (b'{"outcome":"PASS"}', 1, ("PASS", "mismatch")),
            (b'{"outcome":"FAIL","reading":NaN}', 1, (None, "unusable_response")),
            (b'{"outcome":"PASS","outcome":"FAIL"}', 1, (None, "unusable_response")),
        )
        for body, exit_code, expected in scenarios:
            with self.subTest(body=body):
                self.server.bodies["NOMINAL"] = body
                result = self._manage("check_release", "--no-color")
                self.assertEqual(
                    result.returncode, exit_code, result.stdout + result.stderr
                )
                self.assertEqual(
                    [attempt[:3] for attempt in self._latest_attempts()],
                    [(200, "PASS", "match"), (200, *expected)],
                )

    def test_invalid_ca_configuration_does_not_save_a_run(self):
        self._migrate()
        directory = self.database.parent
        malformed = directory / "malformed-ca.pem"
        malformed.write_text("invalid fixture certificate\n", encoding="utf-8")
        for setting, path in (
            ("SSL_CERT_FILE", directory / "missing-ca.pem"),
            ("SSL_CERT_FILE", malformed),
            ("SSL_CERT_DIR", directory / "missing-ca-directory"),
            ("SSL_CERT_DIR", malformed),
        ):
            with self.subTest(setting=setting, path=path.name):
                with patch.dict(self.environment, {setting: str(path)}):
                    result = self._manage("check_release", "--no-color")
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 1, output)
                self.assertIn("CommandError:", result.stderr)
                self.assertIn(setting, result.stderr)
                self.assertNotIn("Traceback", output)
                self.assertNotIn(str(path), output)
                with closing(sqlite3.connect(self.database)) as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) FROM release_checks_checkrun"
                        ).fetchone(),
                        (0,),
                    )

    def test_ca_bundle_takes_precedence_over_the_ca_directory(self):
        self._migrate()
        self.environment["SSL_CERT_FILE"] = certifi.where()
        self.environment["SSL_CERT_DIR"] = str(
            self.database.parent / "missing-ca-directory"
        )
        result = self._manage("check_release", "--no-color")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            [attempt[:3] for attempt in self._latest_attempts()],
            [(200, "PASS", "match"), (200, "FAIL", "match")],
        )

    def test_deadline_stops_a_slow_stream_before_it_can_complete(self):
        self._migrate()
        self.environment["WUECHT_ORBIRIG_TIMEOUT_SECONDS"] = "0.5"
        self.server.drip_interval = 0.08

        result = self._manage("check_release", "--no-color")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        attempts = self._latest_attempts()
        self.assertEqual(len(attempts), 2)
        for status, verdict, outcome, reason, elapsed in attempts:
            self.assertEqual(
                (status, verdict, outcome, reason),
                (200, None, "timeout", "The request exceeded the total deadline."),
            )
            # The full valid JSON takes over 1.3 seconds to arrive.
            self.assertLess(elapsed, 1250)
        for mode, closed in self.server.closed_during_body.items():
            self.assertTrue(
                closed.wait(timeout=1), f"No EOF or TCP reset during the {mode} body"
            )

    def test_error_before_first_run_names_the_database_and_migration_command(self):
        result = self._manage("check_release", "--no-color")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            f"Could not create a run in SQLite database {self.database}", result.stderr
        )
        self.assertIn("python manage.py migrate", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_unavailable_database_path_reports_the_failed_migration_check(self):
        unavailable = self.database.parent / "missing-directory" / "results.sqlite3"
        self.environment["WUECHT_DB_PATH"] = str(unavailable)
        result = self._manage("check_release", "--no-color")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            f"Could not check migrations in SQLite database {unavailable}",
            result.stderr,
        )
        self.assertIn("Check write permissions", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_second_write_failure_reports_the_run_and_preserves_the_first_case(self):
        self._migrate()
        with closing(sqlite3.connect(self.database)) as db:
            db.execute(
                """CREATE TRIGGER reject_second_write
                BEFORE INSERT ON release_checks_checkattempt
                WHEN NEW."case" = 'telemetry-contradicts'
                BEGIN
                    SELECT RAISE(FAIL, 'fixture write failure');
                END"""
            )
            db.commit()

        result = self._manage("check_release", "--no-color")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        run_line = next(
            line for line in result.stdout.splitlines() if line.startswith("Run ")
        )
        run_id = run_line.split()[1]
        self.assertIn(
            f"Could not save telemetry-contradicts for run {run_id}", result.stderr
        )
        self.assertIn("fixture write failure", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(
            [attempt[:3] for attempt in self._latest_attempts()],
            [(200, "PASS", "match")],
        )

        with closing(sqlite3.connect(self.database)) as db:
            db.execute("DROP TRIGGER reject_second_write")
            db.commit()
        retry = self._manage("check_release", "--no-color")
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual(
            [attempt[:3] for attempt in self._latest_attempts()],
            [(200, "PASS", "match"), (200, "FAIL", "match")],
        )
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT result FROM release_checks_checkattempt WHERE run_id = ?",
                    (run_id.replace("-", ""),),
                ).fetchall(),
                [("match",)],
            )
