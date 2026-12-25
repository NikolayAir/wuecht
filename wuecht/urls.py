from django.urls import path

from release_checks import views

urlpatterns = [
    path("", views.results, name="results"),
    path("runs/<uuid:run_id>/", views.saved_run, name="saved_run"),
    path(
        "runs/<uuid:run_id>/report.json", views.download_report, name="download_report"
    ),
]
