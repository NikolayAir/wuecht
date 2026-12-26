from django.urls import path
from django.views.decorators.cache import never_cache
from django.views.defaults import page_not_found

from release_checks import views

# A run can appear in the local database after a lookup misses.
handler404 = never_cache(page_not_found)

urlpatterns = [
    path("", views.results, name="results"),
    path("runs/<uuid:run_id>/", views.saved_run, name="saved_run"),
    path(
        "runs/<uuid:run_id>/report.json", views.download_report, name="download_report"
    ),
]
