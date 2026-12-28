# Test a pandas change locally

[Benchmark](../README.md) / Local pandas setup

The [pandas example](../examples/pandas-luna.yaml) runs GPT-6 Luna at medium
effort with OpenCode v1.19.6. Use it when the agent needs to import the
checkout or run pytest. Each attempt starts with a private Python 3.12 venv.
The [setup script](../examples/setup-pandas.sh) installs dependencies, builds
an editable pandas from the task's before revision, checks the import location
and starts pytest from the task directory. It uses two compiler jobs per
worker. The default benchmark profile is unchanged.

## Check the environment before signing in

The pinned wheels require CPython 3.12 on Linux x86-64 with glibc 2.28
or newer. Start in `benchmark/`. On Ubuntu 24.04, install the build tools once.

```bash
sudo apt install python3 python3.12-venv python3.12-dev build-essential git bubblewrap pkg-config ca-certificates
make setup PYTHON=python3.12
```

Check one task first. Use a host with [working user namespaces](../README.md#prerequisites).
The setup needs network access to PyPI and to the dependency archives named
by the checkout's Meson wrap files. Only run setup scripts you trust.

```bash
config=examples/pandas-luna.yaml
basket=examples/baskets/pandas/pandas-2026H1-1.json
make preflight CONFIG="$config" DATASET="$basket"
```

Preflight checks each distinct repository, before commit, tree and workspace once.
It runs the declared setup with `agent.env` in bubblewrap, checks the venv
again and fails if setup leaves a source diff, even for excluded paths.
For setup process or Python probe failures, it prints a private log directory.
No agent, scoring, OAuth profile, provider credentials or run directory
is needed. A setup that relies
on OpenCode, agent resources or secret bindings needs a separate integration
check. Preflight cannot validate model access.

For a larger basket, start with two workers. Allow enough memory and disk
for both builds and their verification copies. Git downloads for the same
repository share a lock. Each build has its own checkout and home directory.

```bash
make preflight CONFIG="$config" DATASET=examples/baskets/pandas/pandas-2026H1-5.json WORKERS=2
```

By default, preflight uses `workers` from the configuration. Ctrl+C or a
failed check stops the other workers. Rerun the same command after fixing
the problem. Preflight keeps verified entries and discards unfinished builds.

## Reuse a build

The example sets `agent.env.PRSIM_SETUP_CACHE` to `'1'` for gzip. For faster
compression and extraction, install `zstd` on the host and set it to `'zstd'`.
Set it to `'0'` to disable both the build and wheel caches. Choose the mode
before starting a run.

The example also sets `agent.env.PRSIM_SETUP_WHEELS` to `'1'`. On the first
build, one worker downloads 23 pinned Python packages in a separate sandbox
with an empty checkout and a private venv. Other builds with the same setup,
environment and Python runtime can install those wheels across revisions.
Pip verifies the hashes in the setup script on download and installation.
Meson may still need the network. To cache only complete builds, set
`PRSIM_SETUP_WHEELS` to `'0'`.

A cold preflight builds pandas, saves the venv, source timestamps and Meson
build, then tests a restore in a fresh sandbox. Only a successful restore
publishes an archive. Repeating preflight verifies the saved build. Budget
space for two working copies during verification and an archive per workspace.

During `make run`, look for `setup cache hit` or `setup cache miss` in the
terminal or `run.log`. A miss runs the usual setup. In either case, a
cache-enabled setup must leave a clean source diff. Only preflight writes
the cache. A hit mounts a single verified archive read-only for setup.
The script extracts it inside the sandbox and repeats the import and pytest
checks. Each attempt keeps its own writable files and fresh Git metadata.
The agent has no mount of the archive or the cache directory.
On a build miss, setup gets a read-only mount of the verified wheels when
available. Otherwise the pandas script downloads dependencies as usual.

Keep the cache private on the build machine. The key covers the source URL,
before commit and tree, workspace, Python content, architecture, libc,
setup identity and declared environment. After changing compilers, system
libraries or remote dependencies, use a fresh `provisioning.cache_dir` and
repeat preflight. Changing the setup script or switching compression modes
creates a different cache key and requires a new run. Existing gzip entries
remain usable with the original script and configuration.

Other setup scripts can opt in using the same flag. When
`/benchmark-runtime/save-setup` exists, write a regular file at
`$HOME/setup.tar.gz` containing only reproducible build inputs and outputs.
When `/benchmark-setup.tar.gz` exists, restore it instead. For zstd, use
`$HOME/setup.tar.zst` and `/benchmark-setup.tar.zst`. Otherwise build normally.
Keep Git metadata, credentials and transient state out of archives.

Only enable `PRSIM_SETUP_WHEELS` for scripts that also handle
`--download-wheels`. In that mode, write only regular `.whl` files to the
empty `/repo` and exit. During a cold build, install from `/benchmark-wheels`
if present. The directory is mounted only for setup.

## Run and compare

These commands use your ChatGPT subscription. Authenticate once and start a
single task. Authentication downloads the pinned OpenCode version if needed.

```bash
make auth CONFIG="$config" AUTH_FLOW=headless
make run CONFIG="$config" DATASET="$basket" OUTPUT=./output
make history OUTPUT=./output
```

For more tasks, change `basket` to another [frozen export](../examples/baskets/README.md)
and repeat preflight to warm its cache. Pass `WORKERS=2` to run two attempts
at a time. The terminal shows setup, agent activity and scoring.
Press Ctrl+C once to save progress.
After an interruption or quota stop, use the printed [resume command](reference.md#resume-retries-progress-and-logging)
with the original basket and config. You can change the worker count.

```bash
make run CONFIG="$config" DATASET="$basket" RESUME=./output/RUN_ID WORKERS=2
```

To inspect a run, substitute the printed directory name for `RUN_ID` in
`make visualize RUN=./output/RUN_ID`. Open the resulting `report.html`.
The [report guide](results.md) explains how to locate setup logs and
interpret partial results.
