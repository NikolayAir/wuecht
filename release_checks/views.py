from collections import Counter

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .models import CheckAttempt, CheckRun
from .report_contract import REPORT_SCHEMA_VERSION, saved_expectations
from .reports import case_rows, result_details, run_progress, serialise_run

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
        serialise_run(run, attempts).encode("utf-8"),
        content_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="wuecht-{run.pk}.json"'},
    )


def _coverage(suite, attempts):
    progress = run_progress(suite, attempts)
    planned = saved_expectations(suite)
    rows = case_rows(suite if planned is not None else None, attempts)
    if planned is None:
        label = "Coverage unknown" if suite is None else "Invalid plan"
        return {**progress, "planned": None, "label": label}, rows

    missing = sum(row.attempt is None for row in rows)
    outside = sum(row.planned is None for row in rows)
    disagreements = sum(row.conflicting_expectations for row in rows)
    conflict = bool(outside or disagreements)
    return {
        **progress,
        "label": "Plan conflict" if conflict else f"Coverage {progress['status']}",
        "planned": len(planned),
        "missing": missing,
        "outside": outside,
        "disagreements": disagreements,
        "conflict": conflict,
    }, rows


def _duplicate_case_ids(suite):
    cases = suite.get("cases") if isinstance(suite, dict) else None
    if not isinstance(cases, list):
        return False
    ids = [
        case["id"]
        for case in cases
        if isinstance(case, dict) and isinstance(case.get("id"), str) and case["id"]
    ]
    return len(ids) != len(set(ids))


def _run_context(run, attempts):
    suite = run.saved_suite
    progress, rows = _coverage(suite, attempts)
    valid_suite = suite if progress["planned"] is not None else None
    counts = Counter()
    for attempt in attempts:
        attempt.warning, attempt.differences = result_details(attempt)
        counts["inconsistent" if attempt.warning else attempt.result] += 1
    return {
        "run": run,
        "suite": valid_suite,
        "rows": rows,
        "progress": progress,
        "duplicate_ids": valid_suite is None and _duplicate_case_ids(suite),
        "counts": counts,
        "schema_version": REPORT_SCHEMA_VERSION,
    }


@require_safe
@never_cache
def saved_run(request, run_id):
    run, attempts = _saved_run(run_id)
    return render(request, "release_checks/results.html", _run_context(run, attempts))


@require_safe
@never_cache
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
                .prefetch_related("run__attempts")
                .order_by("-started_at", "-pk")[:RECENT_LIMIT]
            )
            for attempt in recent_attempts:
                attempt.warning, attempt.differences = result_details(attempt)
                attempt.progress, rows = _coverage(
                    attempt.run.saved_suite, list(attempt.run.attempts.all())
                )
                attempt.row = next(row for row in rows if row.attempt == attempt)
            has_attempts = Exists(CheckAttempt.objects.filter(run_id=OuterRef("pk")))
            recent_empty_runs = list(
                CheckRun.objects.exclude(pk=latest_run.pk)
                .filter(~has_attempts)
                .order_by("-started_at", "-pk")[:RECENT_LIMIT]
            )
            for run in recent_empty_runs:
                run.progress, _ = _coverage(run.saved_suite, [])
    context = {
        "latest_run": latest_run,
        "latest_attempts": latest_attempts,
        "recent_attempts": recent_attempts,
        "recent_empty_runs": recent_empty_runs,
    }
    if latest_run is not None:
        context.update(_run_context(latest_run, latest_attempts))
    return render(request, "release_checks/results.html", context)
