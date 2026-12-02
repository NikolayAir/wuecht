from django.db.models import Count, Window
from django.shortcuts import render
from django.views.decorators.http import require_safe

from .models import CheckAttempt, CheckRun
from .orbirig import CASES


@require_safe
def results(request):
    latest_run = CheckRun.objects.order_by("-started_at", "-pk").first()
    latest_attempts = []
    recent_attempts = []
    if latest_run is not None:
        latest_attempts = list(latest_run.attempts.order_by("pk"))
        recent_attempts = (
            CheckAttempt.objects.exclude(run=latest_run)
            .select_related("run")
            .annotate(cases_recorded=Window(Count("pk"), partition_by="run_id"))
            .order_by("-started_at", "-pk")[:20]
        )
    return render(
        request,
        "release_checks/results.html",
        {
            "latest_run": latest_run,
            "latest_attempts": latest_attempts,
            "recent_attempts": recent_attempts,
            "expected_cases": len(CASES),
        },
    )
