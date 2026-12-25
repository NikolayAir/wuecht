import json
from dataclasses import replace
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import CheckAttempt, CheckResult, CheckRun, Verdict
from .orbirig import CASES, Observation

COMMAND = "release_checks.management.commands.check_release"
TARGET = "http://orbirig.example.test"
OBSERVED_PASS = Observation(CheckResult.MATCH, 200, Verdict.PASS)
OBSERVED_FAIL = Observation(CheckResult.MATCH, 200, Verdict.FAIL)


@override_settings(
    ORBIRIG_BASE_URL=TARGET, WUECHT_REVISION=None, TARGET_RELEASE_LABEL=None
)
class RunReportTests(TestCase):
    def _run_checks(self, *observations):
        with patch(f"{COMMAND}.check_case", side_effect=observations):
            call_command("check_release", stdout=StringIO())

    def _report(self, run_id):
        stdout = StringIO()
        call_command("export_run", str(run_id), stdout=stdout)
        return stdout.getvalue()

    @override_settings(WUECHT_REVISION="a" * 40, TARGET_RELEASE_LABEL="OrbiRig demo")
    def test_exports_the_selected_run_and_its_versions_deterministically(self):
        self._run_checks(OBSERVED_PASS, OBSERVED_FAIL)
        selected = CheckRun.objects.get()
        content = self._report(selected.pk)
        self.assertEqual(self._report(selected.pk), content)
        self._run_checks(OBSERVED_PASS, OBSERVED_FAIL)
        with patch(f"{COMMAND}.CASES", ()), patch("release_checks.orbirig.CASES", ()):
            self.assertEqual(self._report(selected.pk), content)
            self.assertContains(self.client.get("/"), "2 of 2 cases recorded")
        report = json.loads(content)

        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["run_id"], str(selected.pk))
        self.assertTrue(report["started_at"].endswith("Z"))
        self.assertEqual(report["wuecht_revision"], "a" * 40)
        self.assertEqual(
            report["target"],
            {
                "url": TARGET + "/api/verify/observation",
                "supplied_release_label": "OrbiRig demo",
                "verified_revision": None,
            },
        )
        self.assertEqual(
            report["check_suite"],
            {
                "id": "orbirig-observation",
                "version": 1,
                "cases": [
                    {
                        "id": "telemetry-agrees",
                        "telemetry_mode": "SAFE",
                        "expected": {"http_status": 200, "verdict": "PASS"},
                    },
                    {
                        "id": "telemetry-contradicts",
                        "telemetry_mode": "NOMINAL",
                        "expected": {"http_status": 200, "verdict": "FAIL"},
                    },
                ],
            },
        )
        self.assertEqual(
            report["completion"],
            {"status": "complete", "expected_cases": 2, "recorded_cases": 2},
        )
        attempt = report["attempts"][1]
        self.assertEqual(attempt["case_id"], "telemetry-contradicts")
        self.assertEqual(attempt["expected"], {"http_status": 200, "verdict": "FAIL"})
        self.assertEqual(attempt["observed"], {"http_status": 200, "verdict": "FAIL"})
        self.assertEqual(attempt["result"], "match")
        self.assertIsNone(attempt["failure_reason"])
        self.assertGreaterEqual(attempt["elapsed_ms"], 0)
        self.assertTrue(attempt["started_at"].endswith("Z"))

    def test_complete_run_preserves_mismatched_and_timed_out_attempts(self):
        with self.assertRaisesMessage(CommandError, "2 of 2 checks failed"):
            self._run_checks(
                Observation(CheckResult.TIMEOUT, 200, reason="Response timed out."),
                Observation(
                    CheckResult.MISMATCH, 200, Verdict.PASS, "Unexpected verdict."
                ),
            )
        report = json.loads(self._report(CheckRun.objects.get().pk))
        self.assertEqual(report["completion"]["status"], "complete")
        self.assertNotContains(self.client.get("/"), "Coverage incomplete")
        timed_out, mismatch = report["attempts"]
        self.assertEqual(timed_out["result"], "timeout")
        self.assertEqual(timed_out["observed"], {"http_status": 200, "verdict": None})
        self.assertEqual(timed_out["failure_reason"], "Response timed out.")
        self.assertEqual(mismatch["result"], "mismatch")
        self.assertEqual(mismatch["observed"], {"http_status": 200, "verdict": "PASS"})
        self.assertEqual(mismatch["failure_reason"], "Unexpected verdict.")

    def test_incomplete_runs_keep_their_plan_even_after_another_run(self):
        for observed in ([], [OBSERVED_PASS]):
            with (
                self.subTest(recorded=len(observed)),
                self.assertRaises(KeyboardInterrupt),
            ):
                self._run_checks(*observed, KeyboardInterrupt())
        self._run_checks(OBSERVED_PASS, OBSERVED_FAIL)
        interrupted = CheckRun.objects.order_by("started_at")[:2]
        for count, run in enumerate(interrupted):
            with self.subTest(recorded=count):
                report = json.loads(self._report(run.pk))
                self.assertEqual(
                    report["completion"],
                    {
                        "status": "incomplete",
                        "expected_cases": 2,
                        "recorded_cases": count,
                    },
                )
                self.assertEqual(len(report["check_suite"]["cases"]), 2)
                self.assertEqual(len(report["attempts"]), count)

    def test_legacy_runs_keep_recorded_expectations_with_unknown_coverage(self):
        run = CheckRun.objects.create(target=TARGET)
        CheckAttempt.objects.create(
            run=run,
            case="earlier-case",
            started_at=timezone.now(),
            expected_status=202,
            expected_verdict=Verdict.FAIL,
            result=CheckResult.TIMEOUT,
            elapsed_ms=23,
            failure_reason="No response.",
        )
        report = json.loads(self._report(run.pk))
        self.assertIsNone(report["check_suite"])
        self.assertIsNone(report["wuecht_revision"])
        self.assertIsNone(report["target"]["supplied_release_label"])
        self.assertEqual(
            report["completion"],
            {"status": "unknown", "expected_cases": None, "recorded_cases": 1},
        )
        self.assertEqual(
            report["attempts"][0]["expected"], {"http_status": 202, "verdict": "FAIL"}
        )
        page = self.client.get("/")
        self.assertContains(page, "This run has no saved plan")
        self.assertContains(page, "1 attempt recorded")
        self.assertNotContains(page, "1 of 2 cases recorded")

    def test_duplicate_suite_ids_are_rejected_before_creating_a_run(self):
        cases = (CASES[0], replace(CASES[1], identifier=CASES[0].identifier))
        with (
            patch(f"{COMMAND}.CASES", cases),
            patch(f"{COMMAND}.check_case") as check_case,
            self.assertRaisesMessage(
                CommandError, "Check suite case IDs must be unique"
            ),
        ):
            call_command("check_release", stdout=StringIO())
        check_case.assert_not_called()
        self.assertFalse(CheckRun.objects.exists())

    def test_duplicate_saved_ids_cannot_make_one_attempt_complete(self):
        with self.assertRaises(KeyboardInterrupt):
            self._run_checks(OBSERVED_PASS, KeyboardInterrupt())
        run = CheckRun.objects.get()
        cases = run.check_suite["cases"]
        cases[1] = cases[0]
        run.save(update_fields=["check_suite"])

        report = json.loads(self._report(run.pk))
        self.assertEqual(
            report["completion"],
            {"status": "incomplete", "expected_cases": 2, "recorded_cases": 1},
        )
        page = self.client.get("/")
        self.assertContains(page, "Invalid plan")
        self.assertContains(page, "1 attempt recorded")
        self.assertContains(page, "Duplicate case IDs")
        self.assertNotContains(page, "1 of 2 cases recorded")

    def test_history_does_not_show_contradictory_evidence_as_complete(self):
        self._run_checks(OBSERVED_PASS, OBSERVED_FAIL)
        earlier = CheckRun.objects.get()
        self._run_checks(OBSERVED_PASS, OBSERVED_FAIL)
        second_case = earlier.check_suite["cases"][1]
        for field, value in (
            ("id", "unrecorded-case"),
            ("expected", {"http_status": 202, "verdict": "FAIL"}),
        ):
            with self.subTest(field=field):
                previous = second_case[field]
                second_case[field] = value
                earlier.save(update_fields=["check_suite"])

                report = json.loads(self._report(earlier.pk))
                self.assertEqual(
                    report["completion"],
                    {"status": "incomplete", "expected_cases": 2, "recorded_cases": 2},
                )
                self.assertEqual(
                    report["attempts"][1]["case_id"], "telemetry-contradicts"
                )
                page = self.client.get("/")
                self.assertContains(page, "Plan conflict", count=2)
                self.assertContains(page, "2 of 2 cases recorded", count=1)
                self.assertContains(page, "2 attempts recorded", count=2)
                if field == "id":
                    self.assertContains(page, "2 cases planned, 1 missing", count=2)
                    self.assertContains(page, "1 outside the plan", count=2)
                    self.assertContains(page, "Outside the saved plan", count=1)
                else:
                    self.assertContains(
                        page, "Plan expected HTTP 202 and FAIL.", count=1
                    )
                second_case[field] = previous

    def test_malformed_saved_suite_is_incomplete_in_json_and_html(self):
        self._run_checks(OBSERVED_PASS, OBSERVED_FAIL)
        run = CheckRun.objects.get()
        suite = run.check_suite
        without_id = suite.copy()
        del without_id["id"]
        without_version = suite.copy()
        del without_version["version"]
        first, second = suite["cases"]
        float_status = second | {
            "expected": second["expected"] | {"http_status": 200.0}
        }
        without_telemetry = second.copy()
        del without_telemetry["telemetry_mode"]

        for defect, plan in (
            ("missing ID", without_id),
            ("missing version", without_version),
            ("boolean version", suite | {"version": True}),
            ("floating-point status", suite | {"cases": [first, float_status]}),
            ("missing telemetry mode", suite | {"cases": [first, without_telemetry]}),
        ):
            with self.subTest(defect=defect):
                run.check_suite = plan
                run.save(update_fields=["check_suite"])
                page = self.client.get("/")
                self.assertContains(page, "Invalid plan")
                self.assertNotContains(page, "2 of 2 cases recorded")
                self.assertContains(page, "2 attempts recorded")
                report = json.loads(self._report(run.pk))
                self.assertEqual(
                    report["completion"],
                    {"status": "incomplete", "expected_cases": 2, "recorded_cases": 2},
                )
                self.assertEqual(
                    json.dumps(report["check_suite"], sort_keys=True),
                    json.dumps(plan, sort_keys=True),
                )

    def test_missing_run_has_no_json_output(self):
        stdout = StringIO()
        with self.assertRaisesMessage(CommandError, "No saved release check run"):
            call_command("export_run", str(uuid4()), stdout=stdout)
        self.assertEqual(stdout.getvalue(), "")

    @override_settings(WUECHT_REVISION="main")
    def test_invalid_revision_stops_before_a_run_starts(self):
        with self.assertRaisesMessage(CommandError, "full lowercase Git commit SHA"):
            call_command("check_release", stdout=StringIO())
        self.assertFalse(CheckRun.objects.exists())
