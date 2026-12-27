import gzip
import json
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

import httpx
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from .models import CheckAttempt, CheckRun

FIXTURE_ORIGIN = "https://orbirig.example.test"
FIXTURE_TARGET = f"{FIXTURE_ORIGIN}/api/verify/observation"


class FailingBody(httpx.AsyncByteStream):
    def __init__(self, error):
        self.error = error

    async def __aiter__(self):
        yield b"{"
        raise self.error


class RecordingBody(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.chunks_read = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.chunks_read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@override_settings(ORBIRIG_BASE_URL=f"{FIXTURE_ORIGIN}/", ORBIRIG_TIMEOUT_SECONDS="2.5")
class ReleaseCheckTests(TestCase):
    def _run_release(self, *, safe_telemetry, nominal_telemetry):
        replies = {"SAFE": safe_telemetry, "NOMINAL": nominal_telemetry}

        def respond(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), FIXTURE_TARGET)
            self.assertEqual(request.headers["Accept-Encoding"], "identity")
            payload = json.loads(request.content)
            self.assertEqual(payload["scenario_id"], "nominal_to_safe_mode")
            executed_at = datetime.fromisoformat(payload["executed_at"])
            self.assertEqual(executed_at.utcoffset(), timedelta(0))
            evidence = json.loads(payload["observation_evidence"])
            self.assertEqual(evidence["evidence_format_version"], 1)
            self.assertEqual(
                evidence["command"],
                {"command_type": "SET_OPERATING_MODE", "target_mode": "SAFE"},
            )
            self.assertEqual(evidence["pre_state"], {"operating_mode": "NOMINAL"})
            self.assertEqual(evidence["acknowledgement"], {"accepted": True})
            self.assertEqual(evidence["post_state"], {"operating_mode": "SAFE"})
            reply = replies.pop(evidence["telemetry"]["operating_mode"])
            if isinstance(reply, BaseException):
                raise reply
            if reply.is_stream_consumed:
                return httpx.Response(
                    reply.status_code,
                    headers=reply.headers,
                    stream=httpx.ByteStream(reply.content),
                )
            return reply

        def make_client(**options):
            self.assertEqual(
                options, {"timeout": 2.5, "verify": True, "follow_redirects": False}
            )
            return httpx.AsyncClient(transport=httpx.MockTransport(respond), **options)

        output = StringIO()
        with patch(
            "release_checks.management.commands.check_release.AsyncClient",
            side_effect=make_client,
        ):
            call_command("check_release", stdout=output)
        return output.getvalue()

    def _assert_values(self, page, label, status, verdict, *, count=1):
        self.assertContains(
            page,
            f'<td><span class="compact" aria-hidden="true">{label}</span>'
            f"<span>HTTP {status}</span><span>Verdict {verdict}</span></td>",
            count=count,
            html=True,
        )

    def test_expected_pair_is_saved_and_displayed_as_two_matches(self):
        output = self._run_release(
            safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
            nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
        )

        run = CheckRun.objects.get()
        self.assertEqual(run.target, FIXTURE_TARGET)
        self.assertIn(f"Both checks matched. Results saved for run {run.pk}.", output)
        attempts = run.attempts.order_by("pk")
        self.assertEqual(
            list(
                attempts.values_list(
                    "case",
                    "expected_status",
                    "observed_status",
                    "expected_verdict",
                    "observed_verdict",
                    "result",
                    "failure_reason",
                )
            ),
            [
                ("telemetry-agrees", 200, 200, "PASS", "PASS", "match", ""),
                ("telemetry-contradicts", 200, 200, "FAIL", "FAIL", "match", ""),
            ],
        )
        for attempt in attempts:
            self.assertGreaterEqual(attempt.started_at, run.started_at)
            self.assertEqual(attempt.started_at.utcoffset(), timedelta(0))
            self.assertGreaterEqual(attempt.elapsed_ms, 0)

        page = self.client.get("/")
        self.assertContains(page, str(run.pk))
        self.assertIn(FIXTURE_TARGET, page.content.decode().replace("<wbr>", ""))
        self.assertContains(page, " UTC")
        self.assertContains(page, "2 of 2 cases recorded", count=1)
        self.assertNotContains(page, "Coverage incomplete")
        for label in ("Expected", "Observed"):
            self._assert_values(page, label, 200, "PASS")
            self._assert_values(page, label, 200, "FAIL")
        self.assertContains(
            page,
            '<strong class="result" data-result="match">Matched</strong>',
            count=2,
            html=True,
        )

    def test_two_pass_verdicts_fail_the_contradictory_check(self):
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
                nominal_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
            )

        attempts = CheckRun.objects.get().attempts.order_by("pk")
        self.assertEqual(
            list(
                attempts.values_list(
                    "case", "expected_verdict", "observed_verdict", "result"
                )
            ),
            [
                ("telemetry-agrees", "PASS", "PASS", "match"),
                ("telemetry-contradicts", "FAIL", "PASS", "mismatch"),
            ],
        )
        page = self.client.get("/")
        self.assertContains(
            page,
            '<strong class="result" data-result="mismatch">Mismatch</strong>',
            count=1,
            html=True,
        )
        self.assertContains(page, "Unexpected OrbiRig verdict.")

    def test_timeout_saves_unknown_observations_and_the_second_attempt(self):
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.ReadTimeout("Fixture timed out"),
                nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
            )

        attempts = CheckRun.objects.get().attempts.order_by("pk")
        self.assertEqual(
            list(
                attempts.values_list(
                    "case", "observed_status", "observed_verdict", "result"
                )
            ),
            [
                ("telemetry-agrees", None, None, "timeout"),
                ("telemetry-contradicts", 200, "FAIL", "match"),
            ],
        )
        page = self.client.get("/")
        self._assert_values(page, "Observed", "unknown", "unknown")
        self.assertContains(
            page,
            '<strong class="result" data-result="timeout">Timeout</strong>',
            html=True,
        )
        self.assertContains(page, "The request timed out.")

    def test_timeout_during_body_read_preserves_the_received_http_status(self):
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
                nominal_telemetry=httpx.Response(
                    200, stream=FailingBody(httpx.ReadTimeout("Fixture body timed out"))
                ),
            )

        attempt = CheckAttempt.objects.get(case="telemetry-contradicts")
        self.assertEqual(attempt.observed_status, 200)
        self.assertIsNone(attempt.observed_verdict)
        self.assertEqual(attempt.result, "timeout")
        self._assert_values(self.client.get("/"), "Observed", 200, "unknown")

    def test_unexpected_status_fails_with_a_matching_verdict(self):
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
                nominal_telemetry=httpx.Response(503, json={"outcome": "FAIL"}),
            )

        attempt = CheckAttempt.objects.get(case="telemetry-contradicts")
        self.assertEqual(attempt.expected_status, 200)
        self.assertEqual(attempt.observed_status, 503)
        self.assertEqual(attempt.observed_verdict, "FAIL")
        self.assertEqual(attempt.result, "mismatch")
        page = self.client.get("/")
        self.assertContains(page, "HTTP 503")
        self.assertContains(page, "Unexpected HTTP status.")

    def test_unusable_responses_keep_http_status_and_unknown_verdict(self):
        invalid_json = (
            "<html>",
            '{"outcome":"FAIL","measurement":NaN}',
            '{"outcome":"FAIL","measurement":Infinity}',
            '{"outcome":"FAIL","measurement":-Infinity}',
            '{"outcome":"PASS","outcome":"FAIL"}',
            '{"outcome":"FAIL","reading":{"x":1,"x":2}}',
        )
        fixtures = tuple(
            (httpx.Response(200, text=body), "Invalid JSON response body.")
            for body in invalid_json
        ) + (
            (
                httpx.Response(200, json={"verdict": "FAIL"}),
                "Expected an OrbiRig outcome",
            ),
            (
                httpx.Response(200, json={"outcome": ["FAIL"]}),
                "Expected an OrbiRig outcome",
            ),
            (
                httpx.Response(200, json={"outcome": "ERROR"}),
                "Expected an OrbiRig outcome",
            ),
        )
        for response, reason in fixtures:
            with self.subTest(body=response.content):
                with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
                    self._run_release(
                        safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
                        nominal_telemetry=response,
                    )

                attempt = CheckAttempt.objects.latest("pk")
                self.assertEqual(attempt.case, "telemetry-contradicts")
                self.assertEqual(attempt.observed_status, 200)
                self.assertIsNone(attempt.observed_verdict)
                self.assertEqual(attempt.result, "unusable_response")
                self.assertIn(reason, attempt.failure_reason)
                page = self.client.get("/")
                self.assertContains(page, "Unusable response")
                self.assertContains(page, attempt.failure_reason)

    def test_decoding_failure_after_http_200_is_unusable(self):
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.Response(
                    200, stream=FailingBody(httpx.DecodingError("Invalid encoding"))
                ),
                nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
            )

        attempt = CheckAttempt.objects.get(case="telemetry-agrees")
        self.assertEqual(attempt.observed_status, 200)
        self.assertIsNone(attempt.observed_verdict)
        self.assertEqual(attempt.result, "unusable_response")
        self.assertEqual(
            attempt.failure_reason, "The response body could not be decoded."
        )

    def test_unexpected_status_takes_precedence_over_a_body_timeout(self):
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.Response(
                    503, stream=FailingBody(httpx.ReadTimeout("Fixture body timed out"))
                ),
                nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
            )

        attempt = CheckAttempt.objects.get(case="telemetry-agrees")
        self.assertEqual(attempt.observed_status, 503)
        self.assertIsNone(attempt.observed_verdict)
        self.assertEqual(attempt.result, "mismatch")
        self.assertEqual(attempt.failure_reason, "Unexpected HTTP status.")

    def test_invalid_port_stops_before_a_run_or_connection_is_created(self):
        invalid_authorities = (
            "localhost:0",
            "localhost:65536",
            "localhost:",
            "[::1]:0",
        )
        for authority in invalid_authorities:
            with (
                self.subTest(authority=authority),
                self.settings(ORBIRIG_BASE_URL=f"http://{authority}"),
                patch(
                    "release_checks.management.commands.check_release.AsyncClient"
                ) as client,
            ):
                with self.assertRaisesMessage(CommandError, "port between 1 and 65535"):
                    call_command("check_release")
                client.assert_not_called()
                self.assertFalse(CheckRun.objects.exists())

    def test_accepts_a_body_at_the_size_limit(self):
        verdict = b'{"outcome":"PASS"}'
        body = verdict.ljust(65536)
        self._run_release(
            safe_telemetry=httpx.Response(200, stream=httpx.ByteStream(body)),
            nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
        )
        attempt = CheckAttempt.objects.get(case="telemetry-agrees")
        self.assertEqual(attempt.result, "match")
        self.assertEqual(attempt.observed_verdict, "PASS")

    def test_abandons_a_body_at_the_first_chunk_over_the_limit(self):
        body = RecordingBody([b'{"outcome":"PASS"}'.ljust(65536), b" ", b"unused"])
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.Response(200, stream=body),
                nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
            )

        self.assertEqual(body.chunks_read, 2)
        self.assertTrue(body.closed)
        attempt = CheckAttempt.objects.get(case="telemetry-agrees")
        self.assertEqual(attempt.observed_status, 200)
        self.assertIsNone(attempt.observed_verdict)
        self.assertEqual(attempt.result, "unusable_response")
        self.assertEqual(attempt.failure_reason, "Response body exceeds 64 KiB.")

    def test_rejects_a_compressed_response_before_reading_its_body(self):
        body = RecordingBody([gzip.compress(b'{"outcome":"PASS"}'.ljust(131072))])
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.Response(
                    200, headers={"Content-Encoding": "gzip"}, stream=body
                ),
                nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
            )

        self.assertEqual(body.chunks_read, 0)
        self.assertTrue(body.closed)
        attempt = CheckAttempt.objects.get(case="telemetry-agrees")
        self.assertEqual(attempt.observed_status, 200)
        self.assertIsNone(attempt.observed_verdict)
        self.assertEqual(attempt.result, "unusable_response")
        self.assertEqual(
            attempt.failure_reason, "Unsupported Content-Encoding. Expected identity."
        )

    def test_transport_failure_is_reported_with_unknown_observations(self):
        with self.assertRaisesMessage(CommandError, "1 of 2 checks failed"):
            self._run_release(
                safe_telemetry=httpx.ConnectError("Fixture connection failed"),
                nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
            )

        attempt = CheckAttempt.objects.get(case="telemetry-agrees")
        self.assertIsNone(attempt.observed_status)
        self.assertIsNone(attempt.observed_verdict)
        self.assertEqual(attempt.result, "request_failed")
        page = self.client.get("/")
        self.assertContains(page, "Request failed")
        self.assertContains(page, "Transport error (ConnectError).")

    def test_interrupted_run_remains_visible_with_its_recorded_case_count(self):
        with self.assertRaises(KeyboardInterrupt):
            self._run_release(
                safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
                nominal_telemetry=KeyboardInterrupt(),
            )

        interrupted = CheckRun.objects.get()
        self.assertEqual(
            list(
                interrupted.attempts.values_list("case", "observed_verdict", "result")
            ),
            [("telemetry-agrees", "PASS", "match")],
        )
        page = self.client.get("/")
        self.assertContains(page, "Coverage incomplete", count=1)
        self.assertContains(page, "1 of 2 cases recorded", count=1)
        self.assertContains(page, "telemetry-contradicts", count=1)
        self._assert_values(page, "Expected", 200, "FAIL")
        self.assertContains(page, "No attempt recorded", count=1)
        self.assertContains(page, 'class="result"', count=1)
        self.assertNotContains(page, "Verdict unknown")

        self._run_release(
            safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
            nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
        )
        page = self.client.get("/")
        self.assertContains(page, "2 of 2 cases recorded", count=1)
        self.assertContains(page, "Coverage incomplete", count=1)
        self.assertContains(page, "1 of 2 cases recorded", count=1)
        self.assertEqual(
            [attempt.run_id for attempt in page.context["recent_attempts"]],
            [interrupted.pk],
        )

    def test_previous_run_attempts_stay_visible_after_another_run(self):
        self._run_release(
            safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
            nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
        )
        previous = CheckRun.objects.get()
        self._run_release(
            safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
            nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
        )
        latest = CheckRun.objects.exclude(pk=previous.pk).get()

        page = self.client.get("/")
        self.assertEqual(page.context["latest_run"], latest)
        self.assertEqual(
            [attempt.run_id for attempt in page.context["latest_attempts"]],
            [latest.pk, latest.pk],
        )
        self.assertEqual(
            [attempt.run_id for attempt in page.context["recent_attempts"]],
            [previous.pk, previous.pk],
        )
        for run, count in ((previous, 2), (latest, 1)):
            self.assertContains(page, f'href="/runs/{run.pk}/"', count=count)
            self.assertContains(page, f"<code>{run.pk}</code>", count=count)

    def test_run_interrupted_before_its_first_case_stays_visible(self):
        with self.assertRaises(KeyboardInterrupt):
            self._run_release(
                safe_telemetry=KeyboardInterrupt(),
                nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
            )

        interrupted = CheckRun.objects.get()
        self.assertFalse(interrupted.attempts.exists())
        page = self.client.get("/")
        self.assertContains(page, f'href="/runs/{interrupted.pk}/"', count=1)
        self.assertContains(page, "No attempt recorded", count=2)
        self.assertNotContains(page, 'class="result"')
        self.assertContains(page, "0 of 2 cases recorded", count=1)
        self.assertNotContains(page, "Recent runs without recorded cases")

        self._run_release(
            safe_telemetry=httpx.Response(200, json={"outcome": "PASS"}),
            nominal_telemetry=httpx.Response(200, json={"outcome": "FAIL"}),
        )
        page = self.client.get("/")
        self.assertContains(page, "2 of 2 cases recorded", count=1)
        self.assertContains(page, "Recent runs without recorded cases", count=1)
        self.assertContains(page, f'href="/runs/{interrupted.pk}/"', count=1)
        self.assertContains(page, f"<code>{interrupted.pk}</code>", count=1)
        self.assertContains(page, "0 of 2 cases recorded", count=1)
        self.assertContains(page, "Coverage incomplete", count=1)
        self.assertEqual(list(page.context["recent_empty_runs"]), [interrupted])

    def test_only_twenty_earlier_runs_without_attempts_are_displayed(self):
        start = datetime.fromisoformat("2026-01-01T00:00:00Z")
        runs = [
            CheckRun.objects.create(
                target=FIXTURE_TARGET, started_at=start + timedelta(seconds=index)
            )
            for index in range(22)
        ]
        page = self.client.get("/")
        self.assertEqual(page.context["latest_run"], runs[-1])
        self.assertEqual(list(page.context["recent_empty_runs"]), runs[-2:0:-1])
        self.assertNotContains(page, str(runs[0].pk))

    def test_empty_page_and_read_only_methods(self):
        page = self.client.get("/")
        self.assertContains(page, "No saved runs in this database")
        self.assertNotContains(page, "Latest run")
        self.assertContains(
            page, "<code>uv run --locked python manage.py check_release</code>"
        )
        self.assertContains(
            page, "<code>docker compose exec web python manage.py check_release</code>"
        )
        self.assertEqual(self.client.head("/").status_code, 200)
        self.assertEqual(self.client.post("/").status_code, 405)
        self.assertFalse(CheckRun.objects.exists())
