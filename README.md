# Wuecht

*Wuecht halen.* — *Keep watch.*

Wuecht sends two synthetic observations of a `NOMINAL` to `SAFE` transition
to OrbiRig. For each case, Wuecht compares the observed HTTP status and
OrbiRig verdict with explicit expectations and saves the result in a local
SQLite database.

| Case | Reported telemetry | Expected HTTP status | Expected OrbiRig verdict |
| --- | --- | --- | --- |
| `telemetry-agrees` | `SAFE` | 200 | `PASS` |
| `telemetry-contradicts` | `NOMINAL` | 200 | `FAIL` |

For `telemetry-contradicts`, HTTP 200 with a `FAIL` verdict is a Wuecht match.

![Wuecht report showing two cases recorded, with PASS and FAIL matching their expected verdicts](docs/images/results-page.png)

*Local fixture run showing both checks matching their expected HTTP statuses and OrbiRig verdicts.*

The request uses the observation format published by OrbiRig.
[Example request](https://github.com/NikolayAir/OrbiRig/blob/main/docs/examples/verify-observation-request.json)

## Run locally

Use Python 3.12 and uv. From the repository root, install the locked dependencies
and create the local database. [Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```sh
uv sync --locked
uv run --locked python manage.py migrate
```

Run the check and open the results page. The command can be run again to add a
new run to the history.

```sh
uv run --locked python manage.py check_release
uv run --locked python manage.py runserver 127.0.0.1:8000
```

`check_release` exits with status `0` after saving two matched cases. A
mismatch, a check that cannot be evaluated or a command error such as
invalid configuration or a SQLite write error gives exit status `1`.

Wuecht saves each attempt separately, so earlier attempts remain available
if a later insert fails. A timed-out attempt keeps any HTTP status received
before the timeout and leaves the OrbiRig verdict unknown. The local
database defaults to the ignored `db.sqlite3` file.

## Inspect a saved run

Open <http://127.0.0.1:8000/> for the latest run. **History** lists up to 20 attempts from earlier runs and up to 20 earlier runs without recorded attempts. The read-only page shows runs from the web server's local database. GitHub Actions reports remain separate.

Select a run ID to open its permanent address, `/runs/<uuid>/`. Bookmark the address to return to the same run after later checks. **Latest run** returns to the most recent run.

For each case, compare the expected HTTP status and OrbiRig verdict with the observed values. The page highlights differences on a mismatch. Durations such as `194 ms`, `1.25 s` and `60 s` retain millisecond precision.

**Coverage complete** means the recorded case IDs and expectations match the saved plan. A complete run can include mismatches or timeouts. **Coverage incomplete** indicates missing cases. Each missing case shows **No attempt recorded**.

**Plan conflict** identifies attempts outside the plan or expectations that differ from the plan. The summary counts recorded attempts and lists missing cases, extra attempts and differences in expectations separately. The page also shows the attempt count without a ratio when the plan is invalid (**Invalid plan**) or absent (**Coverage unknown**).

**Inconsistent result** flags a conflict within an attempt, such as a recorded match with no observed verdict. The summary excludes inconsistent results from the match count. The row and JSON report retain the recorded result and any diagnostic.

Choose **Download JSON** to save `wuecht-<uuid>.json`. The file reflects the selected run when you download it. If Wuecht saved another attempt after you opened the page, refresh the page to see the new evidence. For the same saved state, the download matches the standard UTF-8 output of `export_run` byte for byte.

## Export a saved run

Apply migrations before recording new runs. Replace the example UUID
with the ID from the command output or the report page.

```sh
uv run --locked python manage.py migrate
uv run --locked python manage.py export_run 00000000-0000-0000-0000-000000000001 > release-check.json
```

The JSON report records the target URL, start time, check suite and
planned cases, and the expected and observed values for each attempt.
It preserves the recorded results, elapsed times in milliseconds and
failure reasons. Runs saved before suite snapshots keep their recorded
expectations and report unknown completion.

The report schema and check suite have separate versions.
`WUECHT_REVISION` can record the full commit SHA of Wuecht at run time.
`WUECHT_TARGET_RELEASE_LABEL` records a label supplied by the operator.
The target's verified revision is unknown for the current OrbiRig
integration. Exporting the same saved state produces the same JSON.

`export_run` reads an existing database. Use the redirected file only
when the command exits with status `0`. The shell can create or truncate
the destination before the command runs, and a failed export can leave
an empty or partial file.

`WUECHT_DB_PATH` accepts a filesystem path or a local SQLite `file:` URI.
For standalone export, a file URI can omit `mode` or specify `ro`, `rw`
or `rwc` once. Export opens an existing file read-only in each case.
Other URI options and in-memory database names are rejected.

## Run in Docker

From the repository root, use Docker Compose to build the Python 3.12 image
from `uv.lock`, apply the Django migrations and start the local report.
The `--wait` option waits for a healthy container. The health check requires
HTTP 200 from the report, which starts after the migrations.

```sh
docker compose up --build --wait
docker compose exec web python manage.py check_release
```

Compose runs Django's development server and publishes the report on
loopback for local use only. Open <http://127.0.0.1:8000/> after the server
starts. Set `WUECHT_PORT` when you need a different host port.

The web process and `docker compose exec web` use `/data/db.sqlite3` in the
named `results` volume. The host command uses `db.sqlite3` in the repository
root by default. `WUECHT_DB_PATH` sets the database path for a Django process.
`docker compose down` stops the stack and keeps the results volume.

To record revision metadata, set `WUECHT_REVISION` to the full Git SHA of
the Wuecht code in the running container. Set `WUECHT_TARGET_RELEASE_LABEL`
to the declared OrbiRig release label. Pass both values to the check
process explicitly.

```sh
docker compose exec -e WUECHT_REVISION="$WUECHT_REVISION" \
  -e WUECHT_TARGET_RELEASE_LABEL="$WUECHT_TARGET_RELEASE_LABEL" \
  web python manage.py check_release
```

### Verify Docker with a local fixture

Give the verification stack its own Compose project and volume. The fixture
sends the two expected OrbiRig responses over loopback inside the container.

```sh
export WUECHT_PORT=18000
wuecht_project="wuecht-verify-$(date +%s)-$$"
docker compose -p "$wuecht_project" up --build --wait
curl -fsS http://127.0.0.1:18000/
docker compose -p "$wuecht_project" exec -T web python manage.py showmigrations
docker compose -p "$wuecht_project" cp scripts/check_release_with_fixture.py web:/tmp/wuecht-check-release.py
docker compose -p "$wuecht_project" exec -T web python /tmp/wuecht-check-release.py
curl -fsS http://127.0.0.1:18000/
docker compose -p "$wuecht_project" up --wait --force-recreate
curl -fsS http://127.0.0.1:18000/
docker compose -p "$wuecht_project" down --volumes
```

The first request shows an empty report. After the fixture run, check the
report for its run ID, `2 of 2 cases recorded` and both matches. The same
results appear after recreation. The final command removes the disposable
verification volume.

## Configure OrbiRig

The command sends `POST /api/verify/observation` to the public OrbiRig demo by
default. Set `WUECHT_ORBIRIG_BASE_URL` to use another HTTP or HTTPS origin, for
example `https://orbirig.example.org`. A trailing slash and an explicit port
from 1 to 65535 are optional. HTTPS uses standard certificate verification.
[Public demo](https://orbirig-evidence-inspector.onrender.com/)

For a custom CA, set `SSL_CERT_FILE` to a readable PEM CA bundle or
`SSL_CERT_DIR` to an existing OpenSSL hashed CA directory. A non-empty
`SSL_CERT_FILE` takes precedence. [HTTPX environment variables](https://www.python-httpx.org/environment_variables/)

`WUECHT_ORBIRIG_TIMEOUT_SECONDS` sets the HTTPX operation timeouts and a
cancellation deadline for each exchange, from connection and TLS setup
through reading the response body.
It defaults to 60 seconds. The command can exit later than the deadline
while pending DNS work and connection cleanup finish. Wuecht parses the
body and saves the attempt after the exchange. A cold start can lengthen
the first request to the public demo.

Compose forwards `WUECHT_ORBIRIG_BASE_URL` and
`WUECHT_ORBIRIG_TIMEOUT_SECONDS` when you export them before startup. To use
a custom CA in Docker, mount the PEM bundle or hashed directory into the
container. In the container environment, set `SSL_CERT_FILE` or
`SSL_CERT_DIR` to the mounted path.

Wuecht requests uncompressed responses with `Accept-Encoding: identity`
and rejects compression before reading the body. It accumulates up to
64 KiB in its response body buffer. Transport buffers and JSON parsing
use additional memory. At the expected HTTP status, Wuecht marks
compressed or oversized bodies, invalid JSON and invalid verdicts as
unusable. Transport errors, including a connection closing before the
declared `Content-Length`, are request failures. Timeouts have their own
result. An unexpected HTTP status takes precedence over body errors, and
Wuecht records any valid verdict it received.

## Check deployed OrbiRig on demand

After an OrbiRig deployment, open **Check deployed OrbiRig** in GitHub
Actions and select **Run workflow**. The optional release label is
recorded as operator-supplied metadata. The job checks the fixed public
demo and publishes the selected Wuecht commit SHA in its report.

The job uses a fresh SQLite database and exports the UUID it allocated
for this run. A mismatch or HTTP timeout fails the job and retains the
JSON artefact. Failure before a run is saved is reported as an
infrastructure error. If the check process exceeds its time limit after
saving a run, the job retains the incomplete report where possible.

Open the workflow run's **Summary** and look under **Artifacts** for `wuecht-release-check-<run_id>-<run_attempt>`. The attempt number identifies the report from a particular rerun.

The driver checks the exported JSON and its saved evidence before registering the artefact. An interrupted check can leave a report with a saved plan and partial progress while the driver is still running. A cancelled runner may stop before that report can be uploaded.

The workflow driver can be verified without calling the public demo.
The regression tests run it against a local HTTP fixture.

```sh
uv run --locked --offline python manage.py test release_checks.test_release_workflow
```

## Run the offline checks

GitHub Actions runs these checks on pull requests and pushes to `main`.
Run the same commands locally from the repository root.

```sh
uv sync --locked
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
uv run --locked --offline python manage.py check
uv run --locked --offline python manage.py makemigrations --check --dry-run
uv run --locked --offline python manage.py test
```

The tests use controlled OrbiRig responses and a separate SQLite test
database. They exercise the command, saved attempts and rendered page without
calling the public demo.
