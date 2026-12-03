import gc
from io import StringIO
from queue import Empty, Queue
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Thread
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models.signals import post_save
from django.test import TestCase

from .models import CheckAttempt


class SilentTLSPeer(StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        try:
            header = self.rfile.read(5)
            hello = self.rfile.read(int.from_bytes(header[3:5], "big"))
            after_hello = self.rfile.read(1)
        except TimeoutError:
            return
        self.server.closed_handshakes.put((header[:1], hello[:1], after_hello))


class TLSDeadlineTests(TestCase):
    def test_deadline_closes_tcp_before_the_next_case(self):
        if gc.isenabled():
            gc.disable()
            self.addCleanup(gc.enable)
        peer = self.enterContext(ThreadingTCPServer(("127.0.0.1", 0), SilentTLSPeer))
        peer.closed_handshakes = Queue()
        worker = Thread(target=peer.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(peer.shutdown)

        def verify_peer_closure(**kwargs):
            # The command and its client are still active inside the save hook.
            try:
                record_type, first_message, after_hello = peer.closed_handshakes.get(
                    timeout=1
                )
            except Empty:
                self.fail("The peer did not see EOF while the client was active.")
            self.assertEqual((record_type, first_message), (b"\x16", b"\x01"))
            self.assertEqual(after_hello, b"")

        post_save.connect(verify_peer_closure, sender=CheckAttempt)
        self.addCleanup(post_save.disconnect, verify_peer_closure, sender=CheckAttempt)
        with (
            self.settings(
                ORBIRIG_BASE_URL=f"https://127.0.0.1:{peer.server_address[1]}",
                ORBIRIG_TIMEOUT_SECONDS="0.5",
            ),
            patch.dict(
                "os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
            ),
            self.assertRaisesMessage(CommandError, "2 of 2 checks failed"),
        ):
            call_command("check_release", stdout=StringIO())

        self.assertEqual(
            list(
                CheckAttempt.objects.order_by("pk").values_list(
                    "case",
                    "observed_status",
                    "observed_verdict",
                    "result",
                    "failure_reason",
                )
            ),
            [
                (
                    case,
                    None,
                    None,
                    "timeout",
                    "The request exceeded the total deadline.",
                )
                for case in ("telemetry-agrees", "telemetry-contradicts")
            ],
        )
