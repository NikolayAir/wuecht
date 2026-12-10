import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Semaphore, Thread
from uuid import UUID

from django.conf import settings
from django.test import SimpleTestCase

from .test_cli import ObservationFixture

EXPECTED_CASES = [
    ("telemetry-agrees", {"http_status": 200, "verdict": "PASS"}),
    ("telemetry-contradicts", {"http_status": 200, "verdict": "FAIL"}),
]


def _read_capture(database):
    with closing(sqlite3.connect(database)) as reader:
        return reader.execute(
            "SELECT id, check_suite, ("
            "SELECT COUNT(*) FROM release_checks_checkattempt WHERE run_id = run.id"
            ") FROM release_checks_checkrun AS run"
        ).fetchone()


class GatedObservationFixture(ObservationFixture):
    def do_POST(self):
        self.server.captures.put((self.path, _read_capture(self.server.database)))
        if self.server.reply.acquire(timeout=20) and not self.server.stopped.is_set():
            super().do_POST()


class DurableRunCaptureTests(SimpleTestCase):
    def test_plan_is_visible_before_execution_and_survives_interruption(self):
        for attempts in (0, 1):
            with self.subTest(attempts=attempts):
                self._interrupt_after(attempts)

    def _interrupt_after(self, attempts):
        with (
            TemporaryDirectory() as directory,
            ThreadingHTTPServer(("127.0.0.1", 0), GatedObservationFixture) as server,
        ):
            server.database = Path(directory) / "results.sqlite3"
            server.captures = Queue()
            server.reply = Semaphore(0)
            server.stopped = Event()
            server.bodies = {"SAFE": b'{"outcome":"PASS"}'}
            server.drip_interval = 0
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                self._verify_interruption(server, attempts)
            finally:
                server.stopped.set()
                server.reply.release()
                server.shutdown()
                worker.join()

    def _verify_interruption(self, server, attempts):
        command = [sys.executable, "manage.py"]
        options = {
            "cwd": settings.BASE_DIR,
            "env": os.environ
            | {
                "WUECHT_DB_PATH": str(server.database),
                "WUECHT_ORBIRIG_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "WUECHT_ORBIRIG_TIMEOUT_SECONDS": "20",
                "NO_PROXY": "127.0.0.1",
                "no_proxy": "127.0.0.1",
            },
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
        }
        for name in (
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "WUECHT_REVISION",
            "WUECHT_TARGET_RELEASE_LABEL",
        ):
            options["env"].pop(name, None)
        migration = subprocess.run(
            [*command, "migrate", "--noinput"], **options, timeout=15
        )
        self.assertEqual(migration.returncode, 0, migration.stderr)

        with subprocess.Popen([*command, "check_release"], **options) as process:
            try:
                path, capture = server.captures.get(timeout=10)
                self.assertEqual(path, "/api/verify/observation")
                self.assertIsNotNone(capture, "No committed run at the first request")
                run_id, plan, recorded = capture
                self.assertIsNotNone(plan, "No committed plan at the first request")
                self.assertEqual(recorded, 0)
                suite = json.loads(plan)
                self.assertEqual(suite["id"], "orbirig-observation")
                self.assertEqual(suite["version"], 1)
                self.assertEqual(
                    [(case["id"], case["expected"]) for case in suite["cases"]],
                    EXPECTED_CASES,
                )
                if attempts == 1:
                    server.reply.release()
                    path, capture = server.captures.get(timeout=10)
                    self.assertEqual(path, "/api/verify/observation")
                    self.assertEqual(capture, (run_id, plan, 1))

                process.terminate()
                _, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, -signal.SIGTERM, stderr)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=10)

        self.assertEqual(_read_capture(server.database), (run_id, plan, attempts))
        export = subprocess.run(
            [*command, "export_run", str(UUID(run_id))], **options, timeout=15
        )
        self.assertEqual(export.returncode, 0, export.stderr)
        report = json.loads(export.stdout)
        self.assertEqual(report["check_suite"], suite)
        self.assertEqual(
            report["completion"],
            {"status": "incomplete", "expected_cases": 2, "recorded_cases": attempts},
        )
        self.assertEqual(
            [attempt["case_id"] for attempt in report["attempts"]],
            [case_id for case_id, _ in EXPECTED_CASES[:attempts]],
        )
