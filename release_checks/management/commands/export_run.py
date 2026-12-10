import sys
from contextlib import contextmanager
from io import BufferedWriter, TextIOWrapper
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError, OutputWrapper
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, transaction

from release_checks.models import CheckRun
from release_checks.reports import serialise_run


def _read_only_uri(database):
    name = str(database)
    if name == ":memory:":
        raise ValueError("Export requires an existing SQLite file")
    if not name.startswith("file:"):
        return f"{Path(database).absolute().as_uri()}?mode=ro"

    uri, _, query = name.partition("#")[0].partition("?")
    parts = urlsplit(uri)
    path = unquote(parts.path)
    if (
        parts.netloc not in ("", "localhost")
        or path in ("", ":memory:")
        or "\0" in path
    ):
        raise ValueError("Use a local SQLite file URI with a filename")
    options = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    if len(options) > 1 or any(
        key != "mode" or value not in ("ro", "rw", "rwc") for key, value in options
    ):
        raise ValueError(
            "A SQLite file URI accepts only an optional mode of ro, rw or rwc"
        )

    # Django treats a literal 'mode=memory' anywhere in the name as in-memory.
    return f"{uri.replace('=', '%3D')}?mode=ro"


@contextmanager
def _existing_database(connection, database):
    if connection.connection is not None:
        # In-process callers can already have a connection and transaction.
        yield
        return

    original = connection.settings_dict
    try:
        uri = _read_only_uri(database)
    except ValueError as exc:
        raise CommandError(
            f"Could not open SQLite database {database}. {exc}."
        ) from exc
    # Change only this wrapper's settings. SQLite must open an existing file.
    connection.settings_dict = {**original, "NAME": uri}
    try:
        yield
    finally:
        try:
            connection.close()
        finally:
            connection.settings_dict = original


class Command(BaseCommand):
    help = "Export one saved release check run as JSON."

    def add_arguments(self, parser):
        parser.add_argument("run_id", type=UUID, help="UUID of the saved run.")

    def handle(self, *args, **options):
        run_id = options["run_id"]
        connection = connections[DEFAULT_DB_ALIAS]
        database = connection.settings_dict["NAME"]
        location = f"SQLite database {database}"
        operation = f"open {location}"
        try:
            with _existing_database(connection, database), transaction.atomic():
                operation = f"read run {run_id} from {location}"
                run = CheckRun.objects.get(pk=run_id)
                operation = f"read attempts for run {run_id} from {location}"
                attempts = list(run.attempts.order_by("pk"))
        except CheckRun.DoesNotExist as exc:
            raise CommandError(f"No saved release check run has ID {run_id}.") from exc
        except DatabaseError as exc:
            raise CommandError(
                f"Could not {operation}. SQLite reported {exc}."
            ) from exc
        self._write_report(serialise_run(run, attempts))

    def _write_report(self, report):
        # Django 5.2's OutputWrapper discards the underlying write count.
        stream = self.stdout._out
        data = report + "\n"
        try:
            if (
                self._called_from_command_line
                and stream is sys.stdout
                and isinstance(stream, TextIOWrapper)
            ):
                stream.flush()
                data = data.encode(stream.encoding, stream.errors)
                stream = stream.buffer
                # TextIOWrapper can hide raw short writes. Writing without
                # buffering also avoids a failed flush at interpreter shutdown.
                if isinstance(stream, BufferedWriter):
                    stream = stream.raw
            written = stream.write(data)
            # A supplied Django wrapper returns None after forwarding the text.
            if written != len(data) and not (
                written is None and isinstance(stream, OutputWrapper)
            ):
                raise OSError("the output stream accepted only part of the JSON report")
            stream.flush()
        except (OSError, ValueError) as exc:
            raise CommandError(
                f"Could not write JSON report to stdout: {exc}."
            ) from exc
