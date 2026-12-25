from django.db import transaction
from django.db.models import Exists, OuterRef
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .models import CheckAttempt, CheckRun
from .reports import run_progress, serialise_run

RECENT_LIMIT = 20


@transaction.atomic
def _saved_run(run_id):
    run = get_object_or_404(CheckRun, pk=run_id)
    return run, list(run.attempts.order_by("pk"))


@require_safe
@never_cache
def download_report(request, run_id):
    run, attempts = _saved_run(run_id)
    return HttpResponse(
        serialise_run(run, attempts),
        content_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="wuecht-{run.pk}.json"'},
    )


@require_safe
def results(request):
    latest_attempts = []
    latest_progress = None
    recent_attempts = []
    recent_empty_runs = []
    # Saving a first attempt moves the run between the two history lists.
    with transaction.atomic():
        latest_run = CheckRun.objects.order_by("-started_at", "-pk").first()
        if latest_run is not None:
            latest_attempts = list(latest_run.attempts.order_by("pk"))
            latest_progress = run_progress(latest_run.saved_suite, latest_attempts)
            recent_attempts = list(
                CheckAttempt.objects.exclude(run=latest_run)
                .select_related("run")
                .prefetch_related("run__attempts")
                .order_by("-started_at", "-pk")[:RECENT_LIMIT]
            )
            for attempt in recent_attempts:
                attempt.progress = run_progress(
                    attempt.run.saved_suite, list(attempt.run.attempts.all())
                )
            has_attempts = Exists(CheckAttempt.objects.filter(run_id=OuterRef("pk")))
            recent_empty_runs = list(
                CheckRun.objects.exclude(pk=latest_run.pk)
                .filter(~has_attempts)
                .order_by("-started_at", "-pk")[:RECENT_LIMIT]
            )
            for run in recent_empty_runs:
                run.progress = run_progress(run.saved_suite, [])
    return render(
        request,
        "release_checks/results.html",
        {
            "latest_run": latest_run,
            "latest_attempts": latest_attempts,
            "latest_progress": latest_progress,
            "recent_attempts": recent_attempts,
            "recent_empty_runs": recent_empty_runs,
        },
    )
