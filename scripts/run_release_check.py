"""Run the release check in a disposable database and retain its report."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

PROJECT = Path(__file__).resolve().parents[1]
DATABASE_STEP_SECONDS = 30
CHECK_PROCESS_SECONDS = 150


class ReleaseCheckError(Exception):
    """The check infrastructure did not finish normally."""


def _manage(environment, *arguments, timeout, capture_output=False):
    return subprocess.run(
        [sys.executable, "manage.py", *arguments],
        cwd=PROJECT,
        env=environment,
        timeout=timeout,
        capture_output=capture_output,
        check=False,
    )


def _save_report(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary_path = Path(output.name)
        try:
            output.write(content)
            output.close()
            # Publish the complete file without replacing an earlier report.
            os.link(temporary_path, path)
        finally:
            temporary_path.unlink()
    if output_file := os.environ.get("GITHUB_OUTPUT"):
        with Path(output_file).open("a", encoding="utf-8") as output:
            output.write(f"report={path}\n")


def run_release_check(report_path: Path) -> int:
    if report_path.exists():
        raise ReleaseCheckError(f"Report path already exists: {report_path}")
    if "\n" in str(report_path) or "\r" in str(report_path):
        raise ReleaseCheckError("Use a report path without line breaks.")
    run_id = str(uuid4())
    with TemporaryDirectory(prefix="wuecht-release-") as directory:
        environment = os.environ | {
            "WUECHT_DB_PATH": str(Path(directory) / "results.sqlite3"),
            "PYTHONUNBUFFERED": "1",
        }
        migrate = _manage(
            environment, "migrate", "--noinput", timeout=DATABASE_STEP_SECONDS
        )
        if migrate.returncode != 0:
            raise ReleaseCheckError("Could not migrate the isolated release database.")
        try:
            check = _manage(
                environment,
                "check_release",
                "--run-id",
                run_id,
                timeout=CHECK_PROCESS_SECONDS,
            )
            status = check.returncode
        except subprocess.TimeoutExpired:
            print("The release check process exceeded its time limit.", file=sys.stderr)
            status = 2
        export = _manage(
            environment,
            "export_run",
            run_id,
            timeout=DATABASE_STEP_SECONDS,
            capture_output=True,
        )
        if export.returncode != 0:
            detail = export.stderr.decode("utf-8", errors="replace").strip()
            raise ReleaseCheckError(
                f"Could not export the report for run {run_id}. {detail}"
            )

        try:
            report = json.loads(export.stdout)
            finished = report["completion"]["status"] == "complete"
            expected_status = int(
                any(attempt["result"] != "match" for attempt in report["attempts"])
            )
            if report["run_id"] != run_id:
                raise ReleaseCheckError("The export identified a different run.")
        except (ValueError, KeyError, TypeError) as exc:
            raise ReleaseCheckError(f"Invalid report for run {run_id}.") from exc
        _save_report(report_path, export.stdout)
        if not finished or status != expected_status:
            raise ReleaseCheckError(
                f"Run {run_id} did not finish normally. Its saved report is available."
            )
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="Path for the new JSON report.")
    args = parser.parse_args()
    try:
        return run_release_check(args.report.absolute())
    except (OSError, ReleaseCheckError, subprocess.TimeoutExpired) as exc:
        print(f"wuecht: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
