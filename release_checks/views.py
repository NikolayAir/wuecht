from django.shortcuts import render
from django.views.decorators.http import require_safe

from .models import CheckAttempt, CheckRun


@require_safe
def results(request):
    latest_run = CheckRun.objects.order_by("-started_at", "-pk").first()
    latest_attempts = []
    recent_attempts = []
    if latest_run is not None:
        latest_attempts = latest_run.attempts.order_by("pk")
        recent_attempts = (
            CheckAttempt.objects.exclude(run=latest_run)
            .select_related("run")
            .order_by("-started_at", "-pk")[:20]
        )
    return render(
        request,
        "release_checks/results.html",
        {
            "latest_run": latest_run,
            "latest_attempts": latest_attempts,
            "recent_attempts": recent_attempts,
        },
    )
