from unittest.mock import patch
from uuid import uuid4

from django.db import OperationalError
from django.test import TestCase

from .models import CheckRun


class ReportDownloadTests(TestCase):
    def setUp(self):
        self.saved_run = CheckRun.objects.create(target="https://orbirig.example.test")
        self.path = f"/runs/{self.saved_run.pk}/report.json"

    def test_attachment_uses_the_uuid_and_disables_caching(self):
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(
            response["Content-Disposition"],
            f'attachment; filename="wuecht-{self.saved_run.pk}.json"',
        )
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json()["completion"]["status"], "unknown")
        head = self.client.head(self.path)
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head["Content-Disposition"], response["Content-Disposition"])
        self.assertEqual(head.content, b"")
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(self.client.generic(method, self.path).status_code, 405)
        self.assertEqual(CheckRun.objects.get(), self.saved_run)

    def test_missing_run_does_not_download_the_latest_run(self):
        for run_id in ("invalid", uuid4()):
            response = self.client.get(f"/runs/{run_id}/report.json")
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("Content-Disposition", response)
            self.assertNotIn(str(self.saved_run.pk).encode(), response.content)

    def test_read_and_serialisation_errors_never_return_an_attachment(self):
        self.client.raise_request_exception = False
        for name, error in (
            ("_saved_run", OperationalError("private-path")),
            ("serialise_run", ValueError("private-path")),
        ):
            with (
                self.subTest(name=name),
                patch(f"release_checks.views.{name}", side_effect=error),
            ):
                response = self.client.get(self.path)
                self.assertEqual(response.status_code, 500)
                self.assertNotIn("Content-Disposition", response)
                self.assertNotIn(b"private-path", response.content)
