# Wuecht

*Wuecht halen.* — *Keep watch.*

Wuecht sends two synthetic observations to OrbiRig and checks the HTTP statuses
and verdicts against explicit expectations. It keeps the results in a local
SQLite database. Both requests verify a transition from nominal to safe mode.

| Case | Reported telemetry | Expected HTTP status | Expected OrbiRig verdict |
| --- | --- | --- | --- |
| `telemetry-agrees` | `SAFE` | 200 | `PASS` |
| `telemetry-contradicts` | `NOMINAL` | 200 | `FAIL` |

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

### Configure OrbiRig

The command sends `POST /api/verify/observation` to the public OrbiRig demo by
default. Set `WUECHT_ORBIRIG_BASE_URL` to use another HTTP or HTTPS origin, for
example `https://orbirig.example.org`. Give the origin with an optional port
and trailing slash. HTTPS uses standard certificate verification.
[Public demo](https://orbirig-evidence-inspector.onrender.com/)

`WUECHT_ORBIRIG_TIMEOUT_SECONDS` sets the connection and I/O timeouts in seconds.
It defaults to 60. A cold start can lengthen the first request to the public demo.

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
