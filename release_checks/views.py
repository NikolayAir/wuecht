from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Window
from django.shortcuts import render
from django.views.decorators.http import require_safe

from .models import CheckAttempt, CheckRun
from .orbirig import CASES

RECENT_LIMIT = 20


@require_safe
def results(request):
    latest_attempts = []
    recent_attempts = []
    recent_empty_runs = []
    # Saving a first attempt moves the run between the two history lists.
    with transaction.atomic():
        latest_run = CheckRun.objects.order_by("-started_at", "-pk").first()
        if latest_run is not None:
            latest_attempts = list(latest_run.attempts.order_by("pk"))
            recent_attempts = list(
                CheckAttempt.objects.exclude(run=latest_run)
                .select_related("run")
                .annotate(cases_recorded=Window(Count("pk"), partition_by="run_id"))
                .order_by("-started_at", "-pk")[:RECENT_LIMIT]
            )
            has_attempts = Exists(CheckAttempt.objects.filter(run_id=OuterRef("pk")))
            recent_empty_runs = list(
                CheckRun.objects.exclude(pk=latest_run.pk)
                .filter(~has_attempts)
                .order_by("-started_at", "-pk")[:RECENT_LIMIT]
            )
    return render(
        request,
        "release_checks/results.html",
        {
            "latest_run": latest_run,
            "latest_attempts": latest_attempts,
            "recent_attempts": recent_attempts,
            "recent_empty_runs": recent_empty_runs,
            "expected_cases": len(CASES),
        },
    )
