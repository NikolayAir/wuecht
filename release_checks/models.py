from typing import TypedDict, cast
from uuid import uuid4

from django.db import models
from django.utils import timezone


class Verdict(models.TextChoices):
    PASS = "PASS", "PASS"
    FAIL = "FAIL", "FAIL"


class CheckResult(models.TextChoices):
    MATCH = "match", "Matched"
    MISMATCH = "mismatch", "Mismatch"
    UNUSABLE_RESPONSE = "unusable_response", "Unusable response"
    TIMEOUT = "timeout", "Timeout"
    REQUEST_FAILED = "request_failed", "Request failed"


class ExpectedValues(TypedDict):
    http_status: int
    verdict: str


class ExpectedCase(TypedDict):
    id: str
    telemetry_mode: str
    expected: ExpectedValues


class CheckSuiteSnapshot(TypedDict):
    id: str
    version: int
    cases: list[ExpectedCase]


class CheckRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    target = models.URLField(max_length=500)
    check_suite = models.JSONField(null=True)
    wuecht_revision = models.CharField(max_length=64, null=True)
    supplied_release_label = models.CharField(max_length=200, null=True)

    @property
    def saved_suite(self) -> CheckSuiteSnapshot | None:
        return cast(CheckSuiteSnapshot | None, self.check_suite)

    @property
    def expected_case_count(self) -> int | None:
        suite = self.saved_suite
        return None if suite is None else len(suite["cases"])


class CheckAttempt(models.Model):
    objects = models.Manager()

    run = models.ForeignKey(CheckRun, on_delete=models.CASCADE, related_name="attempts")
    case = models.CharField(max_length=64)
    started_at = models.DateTimeField()
    expected_status = models.PositiveSmallIntegerField()
    observed_status = models.PositiveSmallIntegerField(null=True, blank=True)
    expected_verdict = models.CharField(max_length=4, choices=Verdict.choices)
    observed_verdict = models.CharField(
        max_length=4, choices=Verdict.choices, null=True, blank=True
    )
    result = models.CharField(max_length=17, choices=CheckResult.choices)
    elapsed_ms = models.PositiveIntegerField()
    failure_reason = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("run", "case"), name="unique_case_per_run"),
        )
