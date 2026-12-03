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
