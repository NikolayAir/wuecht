# Wuecht

*Wuecht halen.* — *Keep watch.*

Wuecht sends two synthetic observations to OrbiRig and checks the HTTP statuses
and verdicts against explicit expectations. It keeps the results in a local
SQLite database. Both requests verify a transition from nominal to safe mode.

| Case | Reported telemetry | Expected HTTP status | Expected OrbiRig verdict |
| --- | --- | --- | --- |
| `telemetry-agrees` | `SAFE` | 200 | `PASS` |
| `telemetry-contradicts` | `NOMINAL` | 200 | `FAIL` |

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

The read-only page at <http://127.0.0.1:8000/> shows the latest run, up to 20
earlier attempts and up to 20 earlier runs without saved cases. It shows the
number of cases recorded per run and marks incomplete runs. The command saves
each attempt and exits with status 1 if either check differs from its
expectation or cannot be evaluated. A timeout leaves the observed OrbiRig
verdict unknown. The results are kept in the ignored `db.sqlite3` file.

## Export a saved run

Apply migrations before recording new runs. Replace the example UUID
with the ID from the command output or the report page.

```sh
uv run --locked python manage.py migrate
uv run --locked python manage.py export_run 00000000-0000-0000-0000-000000000001 > release-check.json
```

The JSON report records the target URL, start time, check suite and
planned cases, and the expected and observed values for each attempt.
It preserves elapsed time and failure reasons. Completion describes
whether all planned cases were recorded. A complete run can contain
mismatches or timeouts. Runs saved before suite snapshots keep their
recorded expectations and report unknown completion.

The report schema and check suite have separate versions.
`WUECHT_REVISION` can record the full commit SHA of Wuecht at run time.
`WUECHT_TARGET_RELEASE_LABEL` records a label supplied by the operator.
The target's verified revision is unknown for the current OrbiRig
integration. Exporting the same saved state produces the same JSON.

## Run in Docker

From the repository root, use Docker Compose to build the Python 3.12 image
from `uv.lock`, apply the Django migrations and start the local report.

```sh
docker compose up --build -d
docker compose logs web
docker compose exec web python manage.py check_release
```

Compose runs Django's development server and publishes the report on
loopback for local use only. Open <http://127.0.0.1:8000/> after the server
starts. Set `WUECHT_PORT` when you need a different host port.

The web process and `docker compose exec web` use `/data/db.sqlite3` in the
named `results` volume. The host command uses `db.sqlite3` in the repository
root by default. `WUECHT_DB_PATH` sets the database path for a Django process.
`docker compose down` stops the stack and keeps the results volume.

### Verify Docker with a local fixture

Give the verification stack its own Compose project and volume. The fixture
sends the two expected OrbiRig responses over loopback inside the container.

```sh
export WUECHT_PORT=18000
wuecht_project="wuecht-verify-$(date +%s)-$$"
docker compose -p "$wuecht_project" up --build -d
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 http://127.0.0.1:18000/
docker compose -p "$wuecht_project" exec -T web python manage.py showmigrations
docker compose -p "$wuecht_project" cp scripts/check_release_with_fixture.py web:/tmp/wuecht-check-release.py
docker compose -p "$wuecht_project" exec -T web python /tmp/wuecht-check-release.py
curl -fsS http://127.0.0.1:18000/
docker compose -p "$wuecht_project" up -d --force-recreate
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 http://127.0.0.1:18000/
docker compose -p "$wuecht_project" down --volumes
```

The first request shows an empty report. After the fixture run, check the
report for its run ID, `2 of 2 cases recorded` and both matches. The same
results appear after recreation. The final command removes the disposable
verification volume.

## Configure OrbiRig

The command sends `POST /api/verify/observation` to the public OrbiRig demo by
default. Set `WUECHT_ORBIRIG_BASE_URL` to use another HTTP or HTTPS origin, for
example `https://orbirig.example.org`. Give the origin with an optional port
and trailing slash. HTTPS uses standard certificate verification.
[Public demo](https://orbirig-evidence-inspector.onrender.com/)

`WUECHT_ORBIRIG_TIMEOUT_SECONDS` sets the connection and I/O timeouts in seconds.
It defaults to 60. A cold start can lengthen the first request to the public demo.
For Docker, export these settings before running `docker compose up`.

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
