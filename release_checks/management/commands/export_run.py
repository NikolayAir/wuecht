from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from release_checks.models import CheckRun
from release_checks.reports import serialise_run


class Command(BaseCommand):
    help = "Export one saved release check run as JSON."

    def add_arguments(self, parser):
        parser.add_argument("run_id", type=UUID, help="UUID of the saved run.")

    def handle(self, *args, **options):
        run_id = options["run_id"]
        try:
            run = CheckRun.objects.get(pk=run_id)
        except CheckRun.DoesNotExist as exc:
            raise CommandError(f"No saved release check run has ID {run_id}.") from exc
        self.stdout.write(serialise_run(run))
