import re
from copy import deepcopy
from io import StringIO
from unittest.mock import patch
from uuid import UUID, uuid4

from django.core.management import call_command
from django.test import TestCase
from django.test.html import parse_html
from django.utils.timezone import now

from .models import CheckAttempt, CheckRun

TARGET = "https://orbirig.example.test/api/verify/observation"
PLAN = {
    "id": "archived-suite",
    "version": 7,
    "cases": [
        {
            "id": "one",
            "telemetry_mode": "SAFE",
            "expected": {"http_status": 202, "verdict": "PASS"},
        },
        {
            "id": "two",
            "telemetry_mode": "NOMINAL",
            "expected": {"http_status": 200, "verdict": "FAIL"},
        },
    ],
}


def record(run, case="one", **changes):
    values = {
        "started_at": now(),
        "expected_status": 202,
        "expected_verdict": "PASS",
        "observed_status": 202,
        "observed_verdict": "PASS",
        "result": "match",
        "elapsed_ms": 0,
    }
    return CheckAttempt.objects.create(run=run, case=case, **(values | changes))


def table_body(page, name):
    table = page.content.decode().split(f'<table class="{name}"', 1)[1]
    return table.split("<tbody>", 1)[1].split("</tbody>", 1)[0]


class SavedRunTests(TestCase):
    def setUp(self):
        self.saved_run = CheckRun.objects.create(
            target=TARGET,
            check_suite=deepcopy(PLAN),
            wuecht_revision="a" * 40,
            supplied_release_label="Release candidate 3",
        )
        self.path = f"/runs/{self.saved_run.pk}/"
        self.download = self.path + "report.json"

    def test_run_selection_survives_later_runs_and_changed_active_cases(self):
        record(self.saved_run)
        original = self.client.get(self.path)
        self.assertContains(original, "1 of 2 cases recorded")
        self.assertContains(original, "No attempt recorded", count=1)
        self.assertContains(original, "NOMINAL")
        self.assertContains(original, "Verdict FAIL")
        self.assertContains(original, "HTTP 202", count=2)
        self.assertContains(original, "0 ms")
        self.assertContains(original, 'href="/">Latest run</a>')
        self.assertContains(original, f'href="{self.download}"')
        self.assertContains(original, "archived-suite")
        self.assertContains(original, "v7")
        self.assertContains(original, "a" * 40)
        self.assertContains(original, "Release candidate 3")
        self.assertContains(
            original, "<dt>Verified target revision</dt><dd>Unknown</dd>", html=True
        )
        self.assertIn(TARGET, original.content.decode().replace("<wbr>", ""))

        later = CheckRun.objects.create(target="https://later.example.test")
        home = self.client.get("/")
        self.assertContains(home, f'href="/runs/{later.pk}/report.json"')
        self.assertContains(home, f'href="{self.path}"')
        with patch("release_checks.orbirig.CASES", ()):
            again = self.client.get(self.path)
            self.assertEqual(again.content, original.content)
            self.assertNotContains(again, str(later.pk))
            report = self.client.get(self.download).json()
        self.assertEqual(report["run_id"], str(self.saved_run.pk))
        self.assertEqual(report["check_suite"], PLAN)
        self.assertEqual([a["case_id"] for a in report["attempts"]], ["one"])
        self.assertIsNone(report["target"]["verified_revision"])

    def test_download_can_include_attempts_saved_after_the_page_opened(self):
        before = self.client.get(self.path)
        self.assertContains(before, "0 of 2 cases recorded")
        self.assertContains(before, "No attempt recorded", count=2)
        record(
            self.saved_run,
            "two",
            expected_status=200,
            expected_verdict="FAIL",
            observed_status=200,
            observed_verdict="FAIL",
        )
        report = self.client.get(self.download).json()
        self.assertEqual(report["completion"]["recorded_cases"], 1)
        self.assertEqual(report["attempts"][0]["case_id"], "two")
        record(self.saved_run)
        after = self.client.get(self.path)
        self.assertContains(after, "2 matched")
        self.assertNotContains(after, "No attempt recorded")
        self.assertLess(
            after.content.index(b"<code>one</code>"),
            after.content.index(b"<code>two</code>"),
        )
        # The CLI exports in recorded order. HTML presents the plan in its own order.
        self.assertEqual(
            [a["case_id"] for a in self.client.get(self.download).json()["attempts"]],
            ["two", "one"],
        )

    def test_legacy_invalid_and_conflicting_plans_keep_the_attempts(self):
        record(self.saved_run)
        record(
            self.saved_run,
            "other",
            result="timeout",
            observed_verdict=None,
            failure_reason="No verdict.",
        )
        for suite, state in (
            (None, "Coverage unknown"),
            ({"cases": []}, "Invalid plan"),
            (["invalid"], "Invalid plan"),
            (PLAN, "Plan conflict"),
        ):
            with self.subTest(state=state, suite=suite):
                self.saved_run.check_suite = suite
                self.saved_run.save(update_fields=["check_suite"])
                page = self.client.get(self.path)
                self.assertContains(page, state)
                self.assertContains(page, "No verdict.")
                self.assertContains(page, "Verdict unknown")
                self.assertContains(page, "<code>other</code>")
                if suite == {"cases": []}:
                    self.assertContains(page, "2 attempts recorded")
                    self.assertNotContains(page, "2 of 0")
                self.assertNotContains(page, "Coverage complete")
                self.assertContains(
                    page, "No attempt recorded", count=int(suite == PLAN)
                )
                output = StringIO()
                call_command("export_run", str(self.saved_run.pk), stdout=output)
                self.assertEqual(
                    self.client.get(self.download).content, output.getvalue().encode()
                )

    def test_coverage_counts_distinct_planned_ids_and_retains_all_attempts(self):
        record(self.saved_run)
        record(self.saved_run, "extra")
        for path in (self.path, "/"):
            page = self.client.get(path)
            self.assertContains(page, "Plan conflict")
            self.assertContains(page, "2 cases planned, 1 missing")
            self.assertContains(page, "2 attempts recorded")
            self.assertContains(page, "1 outside the plan")
            self.assertContains(page, "Outside the saved plan")
            self.assertContains(page, "No attempt recorded", count=1)
            self.assertNotContains(page, "2 of 2")
        self.assertEqual(
            self.client.get(self.download).json()["completion"],
            {"status": "incomplete", "expected_cases": 2, "recorded_cases": 2},
        )
        self.saved_run.check_suite["cases"][1]["id"] = "one"
        self.saved_run.save()
        page = self.client.get(self.path)
        self.assertContains(page, "Duplicate case IDs")
        self.assertNotContains(page, "2 of 2")
        self.assertContains(page, "2 attempts recorded")
        CheckRun.objects.create(target=TARGET)
        history = table_body(self.client.get("/"), "previous")
        self.assertNotIn("2 of 2", history)
        self.assertEqual(history.count("2 attempts recorded"), 2)
        self.assertEqual(history.count("Invalid plan"), 2)

    def test_empty_legacy_run_has_one_plan_notice_without_a_ratio(self):
        self.saved_run.check_suite = None
        self.saved_run.save()
        page = self.client.get(self.path)
        self.assertContains(page, "Coverage unknown")
        self.assertContains(page, "0 attempts recorded")
        self.assertContains(page, "No plan or attempts were saved for this run.")
        self.assertContains(page, '<p class="notice">', count=1)
        self.assertNotContains(page, "0 of")

    def test_extra_attempt_is_visible_without_an_impossible_coverage_ratio(self):
        record(self.saved_run)
        record(self.saved_run, "extra")
        self.saved_run.check_suite["cases"].pop()
        self.saved_run.save(update_fields=["check_suite"])
        page = self.client.get(self.path)
        self.assertContains(page, "2 attempts recorded")
        self.assertContains(page, "Plan conflict")
        self.assertContains(page, "1 case planned")
        self.assertNotContains(page, "1 of 1")
        self.assertContains(page, "1 outside the plan")
        self.assertNotContains(page, "2 of 1")
        self.assertContains(page, "Outside the saved plan")
        self.assertContains(page, "<code>extra</code>")
        self.assertEqual(
            self.client.get(self.download).json()["completion"],
            {"status": "incomplete", "expected_cases": 1, "recorded_cases": 2},
        )

    def test_mismatch_summary_and_observations_belong_to_the_right_case(self):
        record(self.saved_run, elapsed_ms=194)
        record(
            self.saved_run,
            "two",
            expected_status=200,
            expected_verdict="FAIL",
            observed_status=200,
            observed_verdict="PASS",
            result="mismatch",
            elapsed_ms=837,
            failure_reason="Unexpected OrbiRig verdict.",
        )
        page = self.client.get(self.path)
        self.assertContains(
            page,
            '<p class="summary"><span>2 of 2 cases recorded</span>'
            "<span>1 matched</span><span>1 mismatch</span></p>",
            html=True,
        )
        for name in ("cases", "previous"):
            with self.subTest(table=name):
                if name == "previous":
                    CheckRun.objects.create(target=TARGET)
                    page = self.client.get("/")
                rows = parse_html("<tbody>" + table_body(page, name) + "</tbody>")
                first, second = rows.children
                one, two = (first, second) if name == "cases" else (second, first)
                self.assertInHTML("<code>one</code>", str(one.children[0]))
                self.assertInHTML("<code>two</code>", str(two.children[0]))
                expected, observed, result, _, duration = two.children[-5:]
                self.assertIn("Verdict FAIL", str(expected))
                self.assertIn("Verdict PASS", str(observed))
                self.assertInHTML(
                    '<span class="difference">Verdict PASS</span>', str(observed)
                )
                self.assertNotIn("difference", str(expected))
                self.assertIn("Mismatch", str(result))
                self.assertIn("Unexpected OrbiRig verdict.", str(result))
                self.assertEqual(duration.children[-1], "837 ms")
                self.assertEqual(one.children[-1].children[-1], "194 ms")

    def test_only_different_observations_are_emphasised(self):
        first = record(self.saved_run, observed_status=503, result="mismatch")
        record(
            self.saved_run,
            "two",
            expected_status=200,
            expected_verdict="FAIL",
            observed_status=200,
            observed_verdict="FAIL",
        )
        body = table_body(self.client.get(self.path), "cases")
        self.assertInHTML('<span class="difference">HTTP 503</span>', body)
        self.assertEqual(body.count('class="difference"'), 1)
        self.assertIn('data-result="match">Matched', body)
        first.observed_verdict = "FAIL"
        first.save()
        body = table_body(self.client.get(self.path), "cases")
        row = parse_html("<tbody>" + body + "</tbody>").children[0]
        observed = str(row.children[2])
        self.assertInHTML('<span class="difference">HTTP 503</span>', observed)
        self.assertInHTML('<span class="difference">Verdict FAIL</span>', observed)
        self.assertEqual(body.count('class="difference"'), 2)

    def test_duration_preserves_milliseconds_in_each_row(self):
        record(self.saved_run)
        attempt = record(
            self.saved_run,
            "two",
            expected_status=200,
            expected_verdict="FAIL",
            observed_status=200,
            observed_verdict="FAIL",
        )
        for value, text in (
            (999, "999 ms"),
            (1000, "1 s"),
            (1001, "1.001 s"),
            (1250, "1.25 s"),
            (60000, "60 s"),
            (60001, "60.001 s"),
            (60010, "60.01 s"),
        ):
            with self.subTest(value=value):
                attempt.elapsed_ms = value
                attempt.save()
                body = table_body(self.client.get(self.path), "cases")
                one, two = parse_html("<tbody>" + body + "</tbody>").children
                self.assertEqual(one.children[-1].children[-1], "0 ms")
                self.assertEqual(two.children[-1].children[-1], text)
                self.assertEqual(
                    self.client.get(self.download).json()["attempts"][1]["elapsed_ms"],
                    value,
                )

    def test_conflicting_expectations_remain_distinct_at_equal_counts(self):
        record(self.saved_run, expected_status=200, observed_status=200)
        record(
            self.saved_run,
            "two",
            expected_status=200,
            expected_verdict="FAIL",
            observed_status=200,
            observed_verdict="PASS",
            result="mismatch",
            failure_reason="Unexpected OrbiRig verdict.",
        )
        page = self.client.get(self.path)
        self.assertNotContains(page, "2 of 2")
        self.assertContains(page, "Plan conflict")
        self.assertContains(page, "1 case with different expectations")
        self.assertContains(page, "The attempts differ from the saved plan")
        self.assertContains(page, "Plan expected HTTP 202 and PASS.")
        self.assertContains(page, "1 matched")
        self.assertNotContains(page, "Inconsistent result")
        self.assertContains(page, "HTTP 200", count=4)
        self.assertContains(page, "Mismatch")
        self.assertContains(page, "Unexpected OrbiRig verdict.")

    def test_plan_and_result_conflicts_are_independent_in_each_view(self):
        record(self.saved_run, expected_status=200, observed_status=200)
        record(self.saved_run, "extra", observed_verdict=None)
        for path in ("/", self.path):
            page = self.client.get(path)
            self.assertContains(page, "Plan conflict")
            self.assertNotContains(page, "2 of 2")
            self.assertContains(
                page,
                '<p class="summary"><span>2 attempts recorded</span>'
                "<span>2 cases planned, 1 missing</span>"
                "<span>1 outside the plan</span>"
                "<span>1 case with different expectations</span>"
                "<span>1 matched</span><span>1 inconsistent result</span></p>",
                html=True,
            )
            self.assertContains(page, "No attempt recorded", count=1)
        CheckRun.objects.create(target=TARGET)
        history = table_body(self.client.get("/"), "previous")
        self.assertEqual(history.count("Plan conflict"), 2)
        self.assertNotIn("2 of 2", history)
        extra, planned, _ = history.split("</tr>")
        self.assertIn("Outside the saved plan", extra)
        self.assertIn("Recorded result: match", extra)
        self.assertIn("Inconsistent result", extra)
        self.assertNotIn("Plan expected", extra)
        self.assertIn("Plan expected HTTP 202 and PASS.", planned)
        self.assertIn("Matched", planned)
        self.assertNotIn("Inconsistent result", planned)
        report = self.client.get(self.download).json()
        self.assertEqual(report["completion"]["status"], "incomplete")
        self.assertEqual(report["check_suite"], PLAN)
        self.assertEqual(report["attempts"][1]["result"], "match")
        self.assertIsNone(report["attempts"][1]["observed"]["verdict"])

    def test_inconsistent_matches_keep_the_saved_evidence_in_all_views(self):
        record(self.saved_run)
        attempt = record(
            self.saved_run,
            "two",
            expected_status=200,
            expected_verdict="FAIL",
        )
        for status, verdict, reason, message in (
            (200, None, "", "The recorded match has no observed verdict."),
            (
                200,
                "PASS",
                "Unexpected OrbiRig verdict.",
                "The recorded match conflicts with the observed verdict.",
            ),
            (None, "FAIL", "", "The recorded match has no observed HTTP status."),
            (
                503,
                "FAIL",
                "",
                "The recorded match conflicts with the observed HTTP status.",
            ),
            (
                200,
                "FAIL",
                "Transport error.",
                "The recorded match has a failure diagnostic.",
            ),
        ):
            with self.subTest(status=status, verdict=verdict, reason=reason):
                attempt.observed_status = status
                attempt.observed_verdict = verdict
                attempt.failure_reason = reason
                attempt.full_clean()
                attempt.save()
                before = self.client.get(self.download)
                for url in (self.path, "/"):
                    page = self.client.get(url)
                    self.assertContains(page, "<span>1 matched</span>")
                    self.assertContains(page, "<span>1 inconsistent result</span>")
                    body = table_body(page, "cases")
                    self.assertEqual(body.count('data-result="match"'), 1)
                    self.assertIn("Inconsistent result", body)
                    self.assertIn("Recorded result: match", body)
                    self.assertIn(message, body)
                    if reason:
                        self.assertIn(reason, body)
                report = before.json()
                self.assertEqual(report["completion"]["status"], "complete")
                saved = report["attempts"][1]
                self.assertEqual(saved["result"], "match")
                self.assertEqual(
                    saved["observed"], {"http_status": status, "verdict": verdict}
                )
                self.assertEqual(saved["failure_reason"], reason or None)
                self.assertEqual(self.client.get(self.download).content, before.content)

        CheckRun.objects.create(target=TARGET)
        history = table_body(self.client.get("/"), "previous")
        self.assertIn("Inconsistent result", history)
        self.assertIn("Recorded result: match", history)
        self.assertIn("Transport error.", history)
        self.assertEqual(history.count('data-result="match"'), 1)

    def test_other_results_can_contradict_the_observations(self):
        attempt = record(self.saved_run)
        for result in ("mismatch", "timeout", "request_failed", "unusable_response"):
            with self.subTest(result=result):
                attempt.result = result
                attempt.save()
                page = self.client.get(self.path)
                self.assertContains(page, f"Recorded result: {result}")
                self.assertContains(page, "1 inconsistent result")
                self.assertNotContains(page, "1 matched")
        attempt.result = "mismatch"
        attempt.observed_status = 503
        attempt.observed_verdict = None
        attempt.save()
        page = self.client.get(self.path)
        self.assertContains(page, "1 mismatch")
        self.assertNotContains(page, "Inconsistent result")

    def test_complete_plan_does_not_imply_a_match_or_a_known_verdict(self):
        record(self.saved_run)
        attempt = record(
            self.saved_run, "two", expected_status=200, expected_verdict="FAIL"
        )
        for result, label, status, verdict in (
            ("mismatch", "Mismatch", 503, "FAIL"),
            ("timeout", "Timeout", 200, None),
            ("timeout", "Timeout", None, None),
            ("request_failed", "Request failed", None, None),
            ("unusable_response", "Unusable response", 200, None),
        ):
            with self.subTest(result=result, status=status):
                attempt.result = result
                attempt.observed_status = status
                attempt.observed_verdict = verdict
                attempt.failure_reason = f"Diagnostic for {result}"
                attempt.save()
                page = self.client.get(self.path)
                self.assertContains(
                    page, '<span class="coverage">Coverage complete</span>'
                )
                self.assertContains(page, "1 matched")
                self.assertContains(page, f'data-result="{result}">{label}</strong>')
                self.assertContains(
                    page, f"HTTP {status or 'unknown'}", count=2 if status == 200 else 1
                )
                self.assertContains(
                    page, f"Verdict {verdict or 'unknown'}", count=2 if verdict else 1
                )
                self.assertContains(page, attempt.failure_reason)
                self.assertNotContains(page, "No attempt recorded")
                report = self.client.get(self.download).json()
                self.assertEqual(report["completion"]["status"], "complete")
                self.assertEqual(report["attempts"][1]["result"], result)
                self.assertEqual(
                    report["attempts"][1]["observed"],
                    {"http_status": status, "verdict": verdict},
                )

    def test_target_breaks_preserve_the_url_and_escape_its_query(self):
        target = TARGET + "?a=1&b=<value>"
        self.saved_run.target = target
        self.saved_run.save()
        self.assertContains(
            self.client.get(self.path),
            "https://<wbr>orbirig.<wbr>example.<wbr>test/<wbr>api/<wbr>verify/<wbr>"
            "observation?<wbr>a=<wbr>1&amp;<wbr>b=&lt;value&gt;",
        )
        self.assertEqual(self.client.get(self.download).json()["target"]["url"], target)

    def test_saved_text_is_escaped_in_the_run_and_history(self):
        value = '<script>alert("evidence")</script>'
        self.saved_run.supplied_release_label = value
        self.saved_run.target = TARGET + value
        self.saved_run.check_suite["cases"][0]["telemetry_mode"] = value
        self.saved_run.save()
        record(
            self.saved_run,
            result="request_failed",
            observed_status=None,
            observed_verdict=None,
            failure_reason=value,
        )
        CheckRun.objects.create(target=TARGET)
        for path, count in ((self.path, 4), ("/", 2)):
            page = self.client.get(path)
            self.assertNotContains(page, value)
            self.assertContains(
                page,
                "&lt;script&gt;alert(&quot;evidence&quot;)&lt;/script&gt;",
                count=count,
            )
            self.assertContains(page, "Request failed")
        self.assertEqual(
            self.client.get(self.download).json()["target"]["supplied_release_label"],
            value,
        )

    def test_detail_and_history_are_read_only(self):
        for path in ("/", self.path):
            with self.subTest(path=path):
                self.assertEqual(self.client.head(path).status_code, 200)
                self.assertIn("no-store", self.client.get(path)["Cache-Control"])
                for method in ("POST", "PUT", "PATCH", "DELETE"):
                    self.assertEqual(self.client.generic(method, path).status_code, 405)
        self.assertEqual(CheckRun.objects.get(), self.saved_run)
        self.assertFalse(CheckAttempt.objects.exists())

    def test_invalid_or_unknown_id_never_selects_the_latest_run(self):
        for value in ("invalid", uuid4()):
            page = self.client.get(f"/runs/{value}/")
            self.assertContains(page, "Page not found", status_code=404)
            self.assertContains(page, 'href="/">Open the latest run', status_code=404)
            self.assertNotIn(str(self.saved_run.pk).encode(), page.content)

    def test_a_missing_run_can_be_saved_after_the_first_lookup(self):
        run_id = uuid4()
        path = f"/runs/{run_id}/"
        for url in (path, path + "report.json"):
            for method in (self.client.get, self.client.head):
                missing = method(url)
                self.assertEqual(missing.status_code, 404)
                self.assertIn("no-store", missing["Cache-Control"])
                self.assertNotIn("Content-Disposition", missing)
        CheckRun.objects.create(pk=run_id, target=TARGET)
        self.assertContains(self.client.get(path), str(run_id))
        self.assertEqual(
            self.client.get(path + "report.json").json()["run_id"], str(run_id)
        )

    def test_history_limits_and_ties_do_not_affect_direct_links(self):
        record(self.saved_run)
        start = now()
        # The highest UUID must be neither the first nor the last insert.
        for index in (1, 22, *range(2, 22)):
            run = CheckRun.objects.create(
                id=UUID(int=index), target=TARGET, started_at=start
            )
            record(run)
        page = self.client.get("/")
        self.assertContains(page, f'href="/runs/{UUID(int=22)}/report.json"')
        self.assertEqual(len(page.context["recent_attempts"]), 20)
        self.assertNotContains(page, self.path)
        self.assertContains(self.client.get(self.path), "1 of 2 cases recorded")

    def test_tied_history_links_are_ordered_and_limited_in_each_table(self):
        start = now()
        for index in range(1, 23):
            # Attempt order follows insertion, independently of the run UUID.
            run = CheckRun.objects.create(
                id=UUID(int=100 - index), target=TARGET, started_at=start
            )
            record(run, started_at=start)
            CheckRun.objects.create(id=UUID(int=index), target=TARGET, started_at=start)
        CheckRun.objects.create(target=TARGET, started_at=now())
        page = self.client.get("/")
        for name, ids in (
            ("previous", range(78, 98)),
            ("no-attempts", range(22, 2, -1)),
        ):
            with self.subTest(table=name):
                self.assertEqual(
                    re.findall('href="([^"]+)"', table_body(page, name)),
                    [f"/runs/{UUID(int=value)}/" for value in ids],
                )
