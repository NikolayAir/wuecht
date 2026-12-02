"""Run the release check against a local HTTP fixture in the web container."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread


class ObservationHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/api/verify/observation":
            self.send_error(404)
            return

        try:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            evidence = json.loads(request["observation_evidence"])
            mode = evidence["telemetry"]["operating_mode"]
            verdict = {"SAFE": "PASS", "NOMINAL": "FAIL"}[mode]
        except (KeyError, TypeError, ValueError):
            self.send_error(400)
            return

        body = json.dumps({"outcome": verdict}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), ObservationHandler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            environment = os.environ | {
                "WUECHT_ORBIRIG_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "WUECHT_ORBIRIG_TIMEOUT_SECONDS": "5",
                "NO_PROXY": "127.0.0.1",
                "no_proxy": "127.0.0.1",
            }
            subprocess.run(
                [sys.executable, "manage.py", "check_release"],
                check=True,
                env=environment,
            )
        finally:
            server.shutdown()
            thread.join()
