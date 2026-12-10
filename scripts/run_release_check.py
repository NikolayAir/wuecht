"""Run the release check in a disposable database and retain its report."""

import argparse
import os
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic
from uuid import uuid4

PROJECT = Path(__file__).resolve().parents[1]
# Direct script invocation starts Python with scripts/ on its import path.
if __package__ in (None, ""):
    sys.path.insert(0, str(PROJECT))

from release_checks.report_contract import validate_check_report  # noqa: E402

DATABASE_STEP_SECONDS = 30
CHECK_PROCESS_SECONDS = 150
TERMINATION_GRACE_SECONDS = 2


class ReleaseCheckError(Exception):
    """The check infrastructure did not finish normally."""


def _manage(environment, *arguments, timeout, capture_output=False):
    command = [sys.executable, "manage.py", *arguments]
    pipe = subprocess.PIPE if capture_output else None
    terminated = False

    def request_termination(_signum, _frame):
        nonlocal terminated
        terminated = True

    previous = signal.signal(signal.SIGTERM, request_termination)
    try:
        with subprocess.Popen(
            command, cwd=PROJECT, env=environment, stdout=pipe, stderr=pipe
        ) as child:
            try:
                deadline = monotonic() + timeout
                while not terminated:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        child.kill()
                        stdout, stderr = child.communicate()
                        raise subprocess.TimeoutExpired(
                            command, timeout, stdout, stderr
                        )
                    try:
                        stdout, stderr = child.communicate(timeout=min(remaining, 0.1))
                    except subprocess.TimeoutExpired:
                        continue
                    if not terminated:
                        return subprocess.CompletedProcess(
                            command, child.returncode, stdout, stderr
                        )
                    break

                child.terminate()
                try:
                    stdout, stderr = child.communicate(
                        timeout=TERMINATION_GRACE_SECONDS
                    )
                except subprocess.TimeoutExpired:
                    child.kill()
                    stdout, stderr = child.communicate()
                return subprocess.CompletedProcess(
                    command, -signal.SIGTERM, stdout, stderr
                )
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
    finally:
        signal.signal(signal.SIGTERM, previous)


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
                capture_output=True,
            )
            status = check.returncode
            stdout, stderr = check.stdout, check.stderr
            if status == -signal.SIGTERM:
                print("The release check process was terminated.", file=sys.stderr)
        except subprocess.TimeoutExpired as exc:
            print("The release check process exceeded its time limit.", file=sys.stderr)
            status = 2
            stdout, stderr = exc.stdout, exc.stderr
        check_output = (stdout or b"").decode(
            sys.stdout.encoding or "utf-8", errors="replace"
        )
        sys.stdout.write(check_output)
        sys.stderr.write(
            (stderr or b"").decode(sys.stderr.encoding or "utf-8", errors="replace")
        )

        # The check command prints this line after committing the run and before HTTP.
        prefix = f"Run {run_id} against "
        target = next(
            (
                line[len(prefix) :]
                for line in check_output.splitlines()
                if line.startswith(prefix)
            ),
            None,
        )
        if not target:
            raise ReleaseCheckError(
                f"Could not export the report for run {run_id}. "
                "The check process did not confirm creation."
            )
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
            finished, expected_status = validate_check_report(
                export.stdout,
                run_id,
                target,
                environment.get("WUECHT_REVISION") or None,
                environment.get("WUECHT_TARGET_RELEASE_LABEL") or None,
            )
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise ReleaseCheckError(f"Invalid report for run {run_id}. {exc}") from exc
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
