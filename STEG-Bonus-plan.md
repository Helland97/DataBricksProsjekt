# Steg Bonus: Airflow som alternativ orkestrering

Goal: run the **same pipeline** as the Databricks job `regnskap-daily` (step 5), but orchestrated by **Airflow
running locally in Docker**: dlt load → dbt build → tests. Then let Airflow **trigger the Databricks job itself**
with `DatabricksRunNowOperator`. Along the way, add retries, failure alerts and a sensor that waits for new files.

The company doesn't use Airflow, so the point isn't to replace Workflows. The point is to have used both, so you
can compare them from experience. That includes explaining **why a company that runs everything on Databricks
usually doesn't need Airflow** (section 12).

One rule runs through the whole step: **Airflow only decides when and in what order.** The logic stays where it
already is: `ingestion/jobs/daily_load.py` and the dbt project. No DAG contains SQL or load logic of its own. This
is the same "one entry point per task" principle as in step 5, and it's what makes the comparison fair.

Every section below is one step, in the order you do them. Section N = step N.

## 0. Scope, cost and decisions

| Decision | Choice | Why |
|---|---|---|
| Where Airflow runs | **Locally**, Docker Desktop (WSL 2) | No Azure cost. `astro dev stop` and it's gone |
| How | **Astro CLI** (`astro dev init/start`) | One command starts the API server/UI, scheduler, DAG processor, triggerer and Postgres. Less YAML than the official `docker-compose.yaml`. Compose is a fine alternative (section 2.3) |
| Airflow version | **Airflow 3** (the Astro Runtime 3.x that `astro dev init` writes) | Current major version. Import paths differ from Airflow 2 (`airflow.sdk`, `airflow.providers.standard`). Pin the exact runtime tag in the `Dockerfile` |
| Target for dlt/dbt | The **same** `lakehouse_dev` / SQL warehouse as the job | The dbt project is Databricks-specific (`dbt-databricks`, `persist_docs`, Delta). No point maintaining a DuckDB copy |
| Auth from the container | A **PAT** with a short lifetime (30 days) | There's no `az login` in the container, and step 4's service principals were blocked. Same as tier C in step 5 |
| Where the code lives | `orchestration/airflow/` (the Astro project) | The README's folder table already reserves `orchestration/` for this |

**Cost:** Airflow itself is free locally. Every DAG run that loads into Databricks uses the same SQL warehouse as the
job (auto-stop applies), so a run costs about the same as a scheduled job run. Sensors (section 7) watch a **local**
folder and cost nothing. A sensor that polls Databricks would keep the warehouse awake (section 7.4).

**Pause the Databricks schedule while you work on this** (`job_schedule_paused = true`). Airflow and the job write
to the same bronze tables and the same dlt state (`regnskap_databricks`), and nothing locks across the two
orchestrators. `max_concurrent_runs = 1` in `jobs.tf` only protects against the job itself. This is itself an
interview point: two schedulers on the same tables = two sources of truth and no shared lock.

## 1. What already exists (and what Airflow reuses)

- `ingestion/jobs/daily_load.py` is a script with arguments: `--day auto|N`, `--run-date`, `--destination`,
  `--server-hostname`, `--http-path`. It brings its own source (generator + in-process FastAPI), loads one simulated
  day, checks bronze against the source and fails on any difference. **Airflow calls exactly this file.**
- `resolve_day()` maps a run date to a simulated day (anchor `2026-11-17`). Airflow's `{{ ds }}` (logical date) can
  go straight into `--run-date`, so catchup/backfill maps to simulated days for free (section 11).
- `publish_sim_date()` hands the simulated date to `dbt_build` as a **Databricks task value**, used as
  `snapshot_time`. Outside Databricks it does nothing. Airflow needs the same handoff through **XCom** (section 3.3).
- `pipelines/databricks_setup.py`: if an access token is set (in `secrets.toml` **or** the env var
  `DESTINATION__DATABRICKS__CREDENTIALS__ACCESS_TOKEN`), it skips the `az login` fallback. That's the hook the
  container uses.
- dbt: `dbt/profiles.example.yml` uses `auth_type: oauth` (browser login). That can't work in a container, so
  Airflow gets its own profile with a token (section 4).
- The job: `regnskap-daily` in `infra/02-databricks/jobs.tf`, job parameter `sim_day` (default `auto`), failure
  email, `max_retries = 1` on `ingest`. Section 9 triggers it from Airflow.
- Versions are pinned in `ingestion/uv.lock` and `dbt/uv.lock`, and `ci/check_pins.py` keeps `jobs.tf` in line.
  Airflow will install from the **same lock files** (section 3.2).

## 2. Install and start Airflow locally

### 2.1 Prerequisites

1. **Docker Desktop** with the WSL 2 backend. Give it at least 4 GB RAM (Settings → Resources).
2. **Astro CLI**: `winget install -e --id Astronomer.Astro`. Check with `astro version`.

### 2.2 Create the project

```powershell
cd orchestration
Remove-Item .gitkeep
mkdir airflow; cd airflow
astro dev init          # writes Dockerfile, requirements.txt, dags/, include/, tests/, .env, airflow_settings.yaml
astro dev start         # UI at http://localhost:8080 (admin/admin)
```

Delete the example DAG (`dags/exampledag.py`) and its test. Check that `.env` and `airflow_settings.yaml` are in
the `.gitignore` that `astro dev init` writes (they will hold the token). Add `include/incoming/` too (section 7).

**OneDrive:** the repo lives in OneDrive. Bind mounts work, but OneDrive syncs everything dbt writes. Section 3.4
moves dbt's `target/` and `logs/` out of the mount.

### 2.3 Alternative: the official Docker Compose

`curl -LfO https://airflow.apache.org/docs/apache-airflow/<version>/docker-compose.yaml`, then `docker compose up`.
More moving parts to see (Postgres, scheduler, api-server, dag-processor, triggerer as separate services), which is
nice to have looked at once. Everything else in this plan works the same, only the paths and the `Dockerfile`
differ. Pick one and stick with it.

**Done when:** the Airflow UI is up and shows no DAGs and no import errors.

## 3. Give the container the code and the pinned packages

### 3.1 Mount the repo

The Astro image only sees `orchestration/airflow/`. Mount `ingestion/` and `dbt/` with a
`docker-compose.override.yml` next to the `Dockerfile` (Astro picks it up automatically):

```yaml
services:
  scheduler: &repo
    volumes:
      - ../../ingestion:/usr/local/airflow/repo/ingestion
      - ../../dbt:/usr/local/airflow/repo/dbt
  dag-processor: *repo
  triggerer: *repo
  api-server: *repo
```

Mounted, not copied: change `daily_load.py` or a dbt model and the next run uses it, with no rebuild. This is the
Airflow equivalent of "what's on the branch is what runs", except that here it's what's on your disk.

### 3.2 Two virtualenvs, from the existing lock files

Don't install dlt and dbt into Airflow's own Python. Airflow, dlt and dbt all pin overlapping packages
(`pydantic`, `sqlalchemy`, `protobuf` ...), and one shared environment is a dependency conflict waiting to happen.
This is the most common real-world Airflow pain, so it's worth doing properly:

```powershell
# From the repo root. Generated files, committed. Regenerate whenever a uv.lock changes.
uv export --directory ingestion --frozen --no-dev --no-hashes -o ../orchestration/airflow/include/requirements/ingest.txt
uv export --directory dbt       --frozen --no-dev --no-hashes -o ../orchestration/airflow/include/requirements/dbt.txt
```

```dockerfile
# Dockerfile: keep the FROM line astro dev init wrote, pinned to an exact tag
FROM astrocrpublic.azurecr.io/runtime:<exact 3.x tag>

COPY include/requirements/ /tmp/req/
RUN python -m venv /usr/local/airflow/venvs/ingest \
 && /usr/local/airflow/venvs/ingest/bin/pip install --no-cache-dir -r /tmp/req/ingest.txt \
 && python -m venv /usr/local/airflow/venvs/dbt \
 && /usr/local/airflow/venvs/dbt/bin/pip install --no-cache-dir -r /tmp/req/dbt.txt
```

Check the runtime's Python version first (`astro dev run python --version`, or the runtime release notes).
`ingestion/pyproject.toml` requires `>=3.12`.

`requirements.txt` (Airflow's own environment) only gets the providers:

```text
apache-airflow-providers-databricks==<exact>
apache-airflow-providers-smtp==<exact>
astronomer-cosmos==<exact, a version that supports Airflow 3>
```

**CI guard (optional, cheap):** add a step to `ci.yml` that re-runs the two `uv export` commands and fails on
`git diff --exit-code orchestration/airflow/include/requirements`. Same idea as `check_pins.py`: the Airflow image,
the job and your laptop run the same versions. Also extend the `ruff check`/`ruff format` steps to
`orchestration`.

### 3.3 The sim_date handoff: task value → XCom

The Databricks job passes the simulated date from `ingest` to `dbt_build` as a task value. In Airflow, a
`BashOperator` pushes **the last line of stdout** to XCom. Small change in `daily_load.py`:

- Print "Bronze matches the source ..." **before** `publish_sim_date(day)`.
- In `publish_sim_date()`, when not on Databricks, print the bare ISO date (`2026-10-05`) as the last line.
  Docstring: "Outside Databricks the last stdout line is the handoff (Airflow pushes it to XCom)."
- Add a unit test in `tests/test_daily_load.py` that the last line is the date.

The job is unaffected: on Databricks the task value is set as before.

### 3.4 dbt output out of the mount

Set in `.env`: `DBT_TARGET_PATH=/tmp/dbt/target` and `DBT_LOG_PATH=/tmp/dbt/logs`. `dbt_packages/` still lands in
`dbt/` on your disk (gitignored, and the same files `dbt deps` puts there locally).

**Done when:** `astro dev restart` builds, and
`astro dev bash` → `/usr/local/airflow/venvs/dbt/bin/dbt --version` and
`/usr/local/airflow/venvs/ingest/bin/python -c "import dlt"` both work.

## 4. Databricks credentials for Airflow

1. Create a PAT in the workspace (User settings → Developer → Access tokens), **lifetime 30 days**, comment
   `airflow-local`.
2. Put everything in `orchestration/airflow/.env` (gitignored, check with `git check-ignore -v .env`):

```dotenv
# dlt (daily_load.py). With a token set, databricks_setup.py skips the az login fallback.
DESTINATION__DATABRICKS__CREDENTIALS__SERVER_HOSTNAME=adb-<id>.<n>.azuredatabricks.net
DESTINATION__DATABRICKS__CREDENTIALS__HTTP_PATH=/sql/1.0/warehouses/<id>
DESTINATION__DATABRICKS__CREDENTIALS__ACCESS_TOKEN=dapi...
# dbt (profiles.yml below)
DATABRICKS_HOST=adb-<id>.<n>.azuredatabricks.net
DATABRICKS_HTTP_PATH=/sql/1.0/warehouses/<id>
DATABRICKS_TOKEN=dapi...
DBT_PROFILES_DIR=/usr/local/airflow/include/dbt
# Airflow connection for the Databricks provider (section 9)
AIRFLOW_CONN_DATABRICKS_DEFAULT='{"conn_type": "databricks", "host": "https://adb-<id>.<n>.azuredatabricks.net", "password": "dapi..."}'
```

3. `include/dbt/profiles.yml` (committed, no secrets, only `env_var`):

```yaml
regnskap:
  target: airflow
  outputs:
    airflow:
      type: databricks
      catalog: lakehouse_dev
      schema: silver
      host: "{{ env_var('DATABRICKS_HOST') }}"
      http_path: "{{ env_var('DATABRICKS_HTTP_PATH') }}"
      token: "{{ env_var('DATABRICKS_TOKEN') }}"
      threads: 4
```

The token appears three times because three tools read it in three ways. In a real deployment it would live in
**one** secrets backend (Azure Key Vault via the Airflow secrets backend), and Cosmos can build the dbt profile from
the Airflow connection (`DatabricksTokenProfileMapping`) instead of a file. Mention it, don't build it.

**Done when:** `astro dev bash` → `cd repo/dbt && /usr/local/airflow/venvs/dbt/bin/dbt debug` says "All checks
passed".

## 5. DAG 1: `regnskap_bash` (dlt → dbt build → tests)

The direct translation of the Databricks job, with `BashOperator`. Put the task definitions in a shared module so
the sensor DAG (section 7) reuses them instead of copying them.

```python
# include/regnskap_tasks.py (sketch)
from airflow.providers.standard.operators.bash import BashOperator

REPO = "/usr/local/airflow/repo"
PY = "/usr/local/airflow/venvs/ingest/bin/python"
DBT = "/usr/local/airflow/venvs/dbt/bin/dbt"


def ingest(day: str) -> BashOperator:
    """day: a Jinja expression, e.g. "{{ params.sim_day }}". The last stdout line (the sim date) goes to XCom."""
    return BashOperator(
        task_id="ingest",
        bash_command=f"{PY} {REPO}/ingestion/jobs/daily_load.py --destination databricks "
                     f"--day {day} --run-date {{{{ ds }}}}",
    )


def dbt(task_id: str, command: str, **kwargs) -> BashOperator:
    return BashOperator(task_id=task_id, cwd=f"{REPO}/dbt", bash_command=f"{DBT} {command}",
                        do_xcom_push=False, **kwargs)
```

```python
# dags/regnskap_bash.py (sketch)
import pendulum
from airflow.sdk import DAG, Param
from include import regnskap_tasks as t
from include.common import default_args, on_dag_failure   # section 6

SNAP = "--vars '{\"snapshot_time\": \"{{ ti.xcom_pull(task_ids=\"ingest\") }}\"}'"

with DAG(
    dag_id="regnskap_bash",
    schedule="0 6 * * *",           # same as the job; Airflow 3 uses the DAG's timezone (set Europe/Oslo)
    start_date=pendulum.datetime(2026, 11, 17, tz="Europe/Oslo"),
    catchup=False,                  # turn on in section 11
    max_active_runs=1,              # same reason as max_concurrent_runs = 1 in jobs.tf
    params={"sim_day": Param("auto", type="string")},
    default_args=default_args,
    on_failure_callback=on_dag_failure,
    tags=["regnskap"],
):
    ingest = t.ingest("{{ params.sim_day }}")
    deps = t.dbt("dbt_deps", "deps")
    freshness = t.dbt("source_freshness", "source freshness")
    build = t.dbt("dbt_build", f"build --exclude-resource-type unit_test --exclude test_type:singular {SNAP}")
    audit = t.dbt("audit_tests", "test --select test_type:singular", retries=0)

    ingest >> deps >> freshness >> build >> audit
```

Why split `build` and `audit_tests`: `dbt build` runs models with their generic tests (not_null, unique,
relationships). The **singular tests** in `dbt/tests/` are the accounting reconciliations (trial balance nets to
zero, AR subledger = GL, no double billing). They're "the tests at the end": a separate gate, visible as its own
task in the graph, with **no retries** (section 6). In the Databricks job these all run inside one `dbt build`.
Both are fine. Note the trade-off.

Run it: in the UI, *Trigger DAG w/ config* with `sim_day = 3`, or `astro dev run dags test regnskap_bash`.

**Done when:** a green run, and the `ingest` task's XCom shows the sim date. Compare the run in the Airflow UI with
the same day run by the Databricks job (section 9 makes that comparison direct).

## 6. Retries, timeouts and alerting

### 6.1 Retries: decide per task, not globally

```python
# include/common.py (sketch)
default_args = {
    "retries": 2,
    "retry_delay": timedelta(minutes=1),
    "retry_exponential_backoff": True,
    "max_retry_delay": timedelta(minutes=10),
    "execution_timeout": timedelta(minutes=30),   # like timeout_seconds on the job tasks
}
```

| Task | Retries | Why |
|---|---|---|
| `ingest` | 2 | Idempotent (merge on keys + dlt state in bronze). A network blip or warehouse cold start should heal itself. `BronzeMismatch` will fail again, which is fine: 3 failures, then alert |
| `dbt_deps`, `source_freshness`, `dbt_build` | 2 | Idempotent. `dbt build` rebuilds tables, snapshots skip unchanged rows |
| `audit_tests` | **0** | A failing reconciliation is a **data** problem, not a flaky one. Retrying only delays the alert |
| `DatabricksRunNowOperator` (section 9) | 1, with `repair_run=True` | Without repair, a retry starts the **whole** job again. With it, Databricks reruns only the failed tasks |

This is the same reasoning as STEG5 section 4.4 ("fail for the right reasons"). Retries only make sense on top of
idempotency.

### 6.2 Alerting with a local mail server

Add **Mailpit** (a fake SMTP server with a web inbox) to `docker-compose.override.yml`:

```yaml
  mailpit:
    image: axllent/mailpit:<exact tag>
    ports: ["8025:8025"]          # inbox at http://localhost:8025
```

```dotenv
AIRFLOW_CONN_SMTP_DEFAULT='{"conn_type": "smtp", "host": "mailpit", "port": 1025, "extra": {"disable_ssl": true, "disable_tls": true}}'
```

```python
# include/common.py
from airflow.providers.smtp.notifications.smtp import SmtpNotifier

on_dag_failure = SmtpNotifier(
    from_email="airflow@localhost",
    to="you@example.com",
    subject="[Airflow] {{ dag.dag_id }} failed ({{ ds }})",
    html_content="Run {{ run_id }} failed. Log: {{ ti.log_url if ti else '' }}",
)
```

Set it as the DAG-level `on_failure_callback`: **one mail per failed run**, like `email_notifications.on_failure`
on the job, not one per task attempt. Optional: `on_retry_callback` on `ingest` with a quieter message.

Airflow 3 removed SLA misses. For "the run is too slow" (the job's `RUN_DURATION_SECONDS` health rule), rely on
`execution_timeout`, or the Deadline Alerts feature if your runtime version has it. Don't spend long on this.

**Done when:** you break something on purpose (wrong `DATABRICKS_HTTP_PATH` in `.env`, restart), trigger the DAG,
see the retries with growing delays in the task log, and get exactly one mail in Mailpit. Put the path back.

## 7. Sensor: wait for new files

### 7.1 The scenario

A real source often drops a file and a marker ("day 5 is complete"). Simulate it with a local drop folder:

```text
orchestration/airflow/include/incoming/day_05.ready   # the marker, contents irrelevant
```

`scripts/drop_day.ps1 -Day 5` writes the marker. Only the marker is simulated: `daily_load.py` still generates the
data itself, as in the job.

### 7.2 DAG 2: `regnskap_on_file`

```python
from airflow.providers.standard.sensors.filesystem import FileSensor

with DAG(dag_id="regnskap_on_file", schedule="@continuous", max_active_runs=1, ...):
    wait = FileSensor(
        task_id="wait_for_day_file",
        fs_conn_id="fs_incoming",          # AIRFLOW_CONN_FS_INCOMING with extra.path = .../include/incoming
        filepath="day_*.ready",            # FileSensor accepts glob patterns
        deferrable=True,                   # waits in the triggerer, holds no worker slot
        poke_interval=30,
        timeout=timedelta(hours=12),
    )

    @task
    def claim_file() -> int:
        """The oldest marker. Returns the simulated day (day_05.ready -> 5)."""

    day = claim_file()
    ingest = t.ingest("{{ ti.xcom_pull(task_ids='claim_file') }}")
    # ... deps >> freshness >> build >> audit, the same task factories as section 5

    @task
    def archive_file(): ...            # move to done/ after audit_tests is green

    @task(trigger_rule="one_failed")
    def quarantine_file(): ...         # move to failed/, so @continuous doesn't loop on a bad file
```

`@continuous` + `max_active_runs=1` = "always have one run waiting for the next file". The sensor is
**deferrable**: while it waits, no worker slot is used. That's the difference from `mode="poke"`, which holds a slot
the whole time, and worth being able to explain.

### 7.3 Wire `drop_day.ps1` and the connection

```dotenv
AIRFLOW_CONN_FS_INCOMING='{"conn_type": "fs", "extra": {"path": "/usr/local/airflow/include/incoming"}}'
```

`include/` is part of the Astro project and already visible in the container.

### 7.4 The Databricks-side variants (explain, optionally try)

- **Sensing the `landing` volume from Airflow** (`/Volumes/lakehouse_dev/bronze/landing`, filled by
  `pipelines/landing.py`): `DatabricksSqlSensor` with `LIST '/Volumes/...'` works, but every poke runs SQL on the
  warehouse, which then **never auto-stops**. Use a long `poke_interval`, or don't.
- **Databricks Workflows has this built in:** a **file arrival trigger** on a Unity Catalog volume starts the job
  when new files land, with no polling compute and nothing to host. For files inside Databricks, this is the strong
  argument for Workflows (section 12).

**Done when:** the DAG sits in `wait_for_day_file` (deferred, purple in the UI), `drop_day.ps1 -Day 4` starts the
load within ~30 seconds, the marker ends up in `done/`, and the next run is already waiting.

## 8. DAG 3: `regnskap_cosmos` (one Airflow task per dbt model)

Same flow as section 5, but the dbt part is a `DbtTaskGroup` from **Astronomer Cosmos**. It reads the dbt project and
turns every model, seed and snapshot into its own task, each followed by its tests.

```python
from cosmos import DbtTaskGroup, ExecutionConfig, ProfileConfig, ProjectConfig, RenderConfig
from cosmos.constants import LoadMode, TestBehavior

dbt = DbtTaskGroup(
    group_id="dbt",
    project_config=ProjectConfig("/usr/local/airflow/repo/dbt"),
    profile_config=ProfileConfig(profile_name="regnskap", target_name="airflow",
                                 profiles_yml_filepath="/usr/local/airflow/include/dbt/profiles.yml"),
    execution_config=ExecutionConfig(dbt_executable_path="/usr/local/airflow/venvs/dbt/bin/dbt"),
    render_config=RenderConfig(
        load_method=LoadMode.DBT_LS,                 # first; see the note on parse cost below
        test_behavior=TestBehavior.AFTER_EACH,       # model -> its tests -> downstream models
        exclude=["resource_type:unit_test"],         # as in the job: unit tests belong in CI
    ),
    operator_args={
        "install_deps": True,
        "vars": {"snapshot_time": "{{ ti.xcom_pull(task_ids='ingest') }}"},
    },
)
ingest >> dbt
```

Check the exact argument names against the docs for the Cosmos version you pin. They have moved between minor
versions.

What to look at and note for the interview:

- **The graph:** every `stg_erp__*`, `int_*`, `fct_*`, `rpt_*` is a box. A failed model is retried **alone**, and
  only its downstream models stop. With `BashOperator`, one bad model fails the whole `dbt build` task. (Databricks'
  `dbt_task` behaves like the BashOperator version. Its *Repair run* reruns the whole dbt task.)
- **Singular tests with several parents** (the reconciliations read many models): see how Cosmos places them. Look
  for the option that detaches multi-parent tests into their own task.
- **Cost of the granularity:** every task starts its own `dbt` process and opens its own warehouse connection. For
  ~20 models that's noticeably slower than one `dbt build`. And `LoadMode.DBT_LS` runs `dbt ls` when the DAG is
  parsed, which makes the DAG processor slow. The fix is `LoadMode.DBT_MANIFEST` with a `manifest.json` from
  `dbt parse`. Try it once and time both.
- **Logic stays in dbt:** Cosmos reads the dependencies from `ref()`. Nothing is duplicated in the DAG.

**Done when:** a green run where the graph shows the models, then break a model on purpose
(`int_ar_open_items.sql`), see which tasks go red or `upstream_failed`, fix it, and *Clear* only the failed task.

## 9. DAG 4: `regnskap_databricks` (Airflow triggers the Databricks job)

The hybrid pattern: Airflow owns **when**, Databricks owns **what**. The job definition stays in Terraform
(`jobs.tf`). Airflow only presses *Run now*.

```python
from airflow.providers.databricks.operators.databricks import DatabricksRunNowOperator

with DAG(dag_id="regnskap_databricks", schedule=None, params={"sim_day": Param("auto", type="string")}, ...):
    DatabricksRunNowOperator(
        task_id="run_regnskap_daily",
        databricks_conn_id="databricks_default",
        job_name="regnskap-daily",              # looked up by name; must be unique in the workspace
        job_parameters={"sim_day": "{{ params.sim_day }}"},
        wait_for_termination=True,
        deferrable=True,                        # waits in the triggerer, not in a worker slot
        repair_run=True,                        # a retry repairs the failed tasks instead of rerunning all
        retries=1,
    )
```

The run page in Databricks shows the Git SHA, the task graph and the logs. Airflow only shows a link and the end
state. That's the point: **one place for the logic and its logs.**

Also look at (read, don't build) `DatabricksWorkflowTaskGroup`: it **creates** a Databricks job from the DAG. Then the
job is defined in Python in Airflow **and** you'd be tempted to keep the one in Terraform. Two definitions of the
same job is exactly what to avoid. Be ready to say why you didn't use it.

Remember `max_concurrent_runs = 1` + `queue { enabled = true }` on the job: a run from Airflow during a scheduled run
**waits**. The Airflow task waits with it, so `execution_timeout` must be longer than the job's.

**Done when:** a run from Airflow with `sim_day = 5` shows up in the job's run history with `sim_day = 5`. Then use the
`contract = freeze-types` failure from STEG5 section 8.6 (`sim_day = 15`): the job goes red, the Databricks email
arrives, Airflow's retry **repairs** the run (check that only `ingest` reruns), and the Mailpit mail arrives.

## 10. Tests for the DAGs

`astro dev init` created `tests/dags/test_dag_example.py`. Replace it with a DAG integrity test:

- every DAG in `dags/` imports with no errors (`DagBag(include_examples=False).import_errors == {}`)
- every DAG has `tags`, `default_args["retries"]` set, and an `on_failure_callback`
- `audit_tests` has `retries == 0` (the decision in section 6.1 as a test)
- `regnskap_bash` has the task order `ingest → dbt_deps → source_freshness → dbt_build → audit_tests`

Run with `astro dev pytest`. Also a unit test for `claim_file`'s parsing (`day_05.ready` → 5) and for the case of
no or garbage files.

Don't add Airflow to GitHub Actions in this step. Installing Airflow in CI is heavy, and this is a local bonus. The
`ruff` and `uv export` checks from section 3.2 are enough. Note it under known compromises.

## 11. Exercise: what Airflow does that Workflows doesn't (as easily)

1. **Backfill:** set `catchup=True` on `regnskap_bash`, or run
   `astro dev run backfill create --dag-id regnskap_bash --from-date 2026-11-17 --to-date 2026-11-21`. Each run gets
   its own `{{ ds }}`, and `resolve_day()` turns it into a simulated day. Logical dates and data intervals are
   built into Airflow. In Workflows you pass a parameter per run yourself. Note: loading an **earlier** day after a
   later one loads nothing new (dlt's cursor is ahead), and that's fine because the load is idempotent. Be able to
   explain that.
2. **Clear and rerun one task** in the past (Cosmos DAG): Airflow's equivalent of *Repair run*.
3. **Cross-system:** sketch (don't build) a DAG that waits for an external SFTP file, loads to Databricks, and then
   calls an external API (a BI refresh, Slack). This is where Airflow earns its keep.

Write down what you saw in each, with timings. That's the material for section 12.

## 12. Things to be able to explain: Airflow vs. Databricks Workflows

| | Databricks Workflows (`regnskap-daily`) | Airflow (this step) |
|---|---|---|
| **Where the logic lives** | In the repo (`daily_load.py`, dbt). The job is a thin definition in Terraform next to the warehouse and catalog it uses | Also in the repo, if you're disciplined. DAGs are Python, so it's tempting to put logic in them. Here they don't contain any |
| **What you host** | Nothing. Orchestration is part of the platform | Scheduler, API server, DAG processor, triggerer, metadata DB (Postgres), workers. Self-hosted (AKS) or a managed service (Astro, MWAA ...) |
| **Cost** | No orchestration fee. You pay compute per task (serverless) | Always-on infrastructure, or a managed-service fee, **plus** the same Databricks compute. Plus the people who run it |
| **Maintenance** | Upgrades are Databricks' problem. Pinned packages per task environment | Airflow upgrades (2 → 3 changed import paths), provider versions, dependency conflicts (why section 3.2 needed separate venvs), DB migrations |
| **Security** | Runs as an identity inside the workspace (`run_as`). No token leaves Databricks | Needs a Databricks credential **outside** Databricks (here a PAT in three places). More secret surface |
| **Triggers** | Cron, file arrival on UC volumes, table update, continuous, *Run job* tasks | Cron, data-aware (assets), sensors for anything, `@continuous`, external events |
| **Retries / repair** | Per task, *Repair run* reruns failed tasks with the same parameters | Per task, *Clear*. `DatabricksRunNowOperator(repair_run=True)` bridges the two |
| **Backfill** | Parameters per run, by hand or scripted | Built in: logical dates, catchup, `backfill create` |
| **Observability and lineage** | Run history, task values, UC lineage and system tables (cost per job) in the same place as the data | Its own UI. Lineage needs OpenLineage. Databricks logs are a link away |
| **Cross-platform** | Strong inside Databricks. Anything outside needs your own code (a Python task calling an API) | The real strength: hundreds of providers. Orchestrates Databricks, Snowflake, ADF, SaaS APIs, on-prem in one DAG |
| **Granularity for dbt** | `dbt_task`: one task for the whole project | Cosmos: one task per model, at the cost of process start-up and parse time |

**Why a company that's all-in on Databricks usually picks Workflows:**

1. **No extra platform.** Nothing to host, upgrade, secure or be on call for. Airflow is a product of its own.
2. **One place.** Code, compute, data, lineage, permissions (Unity Catalog), run history and cost (system tables)
   in the same platform. With Airflow, a failure investigation starts in one UI and ends in another.
3. **No credential leaves the platform.** The job runs as an identity in the workspace. Airflow needs a token or
   service principal secret stored outside it.
4. **The native triggers cover the common cases** (file arrival, table updates) without polling compute.
5. **Two schedulers = two sources of truth.** In this step you had to pause the job's schedule to avoid a race on
   the same tables (section 0).

**When Airflow is the right answer:** many systems that aren't Databricks; an existing Airflow platform and team;
cross-cloud or vendor neutrality as a requirement; complex dependencies between pipelines owned by different teams.
Then the hybrid from section 9 is the sound pattern: Airflow triggers, Databricks executes, and the logic is
defined once.

**A short answer to practise:** "Here everything runs in Databricks, so I used Workflows. The orchestration is free,
there's nothing extra to run or secure, and lineage, permissions and run history are in one place. I've built the
same pipeline in Airflow locally, with Cosmos for dbt and a file sensor, and I'd pick Airflow when the flow spans
several systems. In that case I'd let Airflow trigger the Databricks job and keep the logic in Databricks, so it's
not defined twice."

## 13. README and known compromises

Update the README:

- The folder table: `orchestration/` = "Lokal Airflow (bonus): DAGs som kjører samme dlt/dbt som jobben, og en DAG
  som trigger jobben". The job itself is still in `infra/02-databricks/jobs.tf`.
- A short "Bonus: Airflow" section: how to start it (`astro dev start`), the four DAGs, and a link to section 12 of
  this plan.

Known compromises (write them in the README):

- **Local only.** No HA, no remote logging, the metadata DB disappears with `astro dev kill`.
- **PAT** in `.env`, the same token in three variables. A real setup would use a service principal (OAuth M2M) from
  a secrets backend, and a Cosmos profile mapping from the Airflow connection.
- **Same tables as the job.** Pause the job schedule while Airflow loads. No lock between the two orchestrators.
- **The repo is bind-mounted**, so Airflow runs what's on your disk, not a Git commit. A real deployment would
  bake the code into the image (or git-sync) per release.
- **No Airflow in CI.** DAG tests run locally with `astro dev pytest`.
- The requirement files in `include/requirements/` are generated copies of the lock files (guarded in CI if you did
  section 3.2's optional step).

## 14. Cleanup

- `astro dev stop` when you're done for the day. `astro dev kill` deletes the containers **and** the metadata DB.
- Revoke the PAT `airflow-local` in the workspace (or let it expire after 30 days).
- Put the Databricks job's schedule back the way you want it (`job_schedule_paused`), and if Airflow loaded days the
  job would have loaded, check `SIM_ANCHOR` / `resolve_day()` against what's in bronze.
- Empty `include/incoming/` (gitignored, but OneDrive keeps it).
