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

The read-only page at <http://127.0.0.1:8000/> shows the latest run and up to 20
attempts from earlier runs. It shows the number of cases recorded per run and
marks runs with fewer than two saved cases as incomplete. The command saves
each attempt and exits with status 1 if either check differs from its
expectation or cannot be evaluated. A timeout leaves the observed OrbiRig
verdict unknown. The results are kept in the ignored `db.sqlite3` file.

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

For a custom CA, set `SSL_CERT_FILE` to a readable PEM CA bundle or
`SSL_CERT_DIR` to an existing OpenSSL hashed CA directory. A non-empty
`SSL_CERT_FILE` takes precedence. [HTTPX environment variables](https://www.python-httpx.org/environment_variables/)

`WUECHT_ORBIRIG_TIMEOUT_SECONDS` sets the HTTPX operation timeouts and a
cancellation deadline for each exchange, from connection and TLS setup
through reading the response body.
It defaults to 60 seconds. The command can exit later than the deadline
while pending DNS work and connection cleanup finish. Wuecht parses the
body and saves the attempt after the exchange. A cold start can lengthen
the first request to the public demo. For Docker, export these settings
before running `docker compose up`.

Wuecht requests uncompressed responses with `Accept-Encoding: identity`
and rejects compression before reading the body. It accumulates up to
64 KiB in its response body buffer. Transport buffers and JSON parsing
use additional memory. At the expected HTTP status, Wuecht marks
compressed or oversized bodies, invalid JSON and invalid verdicts as
unusable. Transport errors, including a connection closing before the
declared `Content-Length`, are request failures. Timeouts have their own
result. An unexpected HTTP status takes precedence over body errors, and
Wuecht records any valid verdict it received.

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
