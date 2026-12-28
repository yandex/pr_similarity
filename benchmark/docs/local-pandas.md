# Test a pandas change locally

[Benchmark](../README.md) / Local pandas setup

The [pandas example](../examples/pandas-luna.yaml) runs GPT-6 Luna at medium
effort with OpenCode v1.19.6. Use it when the agent needs to import the
checkout or run pytest. Each attempt starts with a private Python 3.12 venv.
The [setup script](../examples/setup-pandas.sh) installs dependencies, builds
an editable pandas from the task's before revision and checks the import
location and pytest. It uses two compiler jobs per worker. The default
benchmark profile is unchanged.

## Check the environment before signing in

Start in `benchmark/`. On Ubuntu 24.04, install the build tools once.

```bash
sudo apt install python3.12-venv python3.12-dev build-essential git bubblewrap pkg-config ca-certificates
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

Preflight checks each distinct repository, before commit and workspace once.
It runs the declared setup with `agent.env` in bubblewrap, checks the venv
again and fails if setup leaves a source diff, even for excluded paths.
A setup failure prints the path to its private log. No agent, scoring, OAuth
profile, provider credentials or run directory is needed. A setup that relies
on OpenCode, agent resources or secret bindings needs a separate integration
check. Preflight cannot validate model access.

## Run and compare

These commands use your ChatGPT subscription. Authenticate once and start a
single task. The first run downloads the pinned OpenCode version.

```bash
make auth CONFIG="$config" AUTH_FLOW=headless
make run CONFIG="$config" DATASET="$basket" OUTPUT=./output
make history OUTPUT=./output
```

For more tasks, change `basket` to another [frozen export](../examples/baskets/README.md)
and pass `WORKERS=2` to run two attempts at a time. Watch the terminal rows
for setup, agent activity and scoring. Press Ctrl+C once to save progress.
Use the printed resume command with the original basket and config.

To inspect a run, substitute the printed directory name for `RUN_ID` in
`make visualize RUN=./output/RUN_ID`. Open the resulting `report.html`.
The [report guide](results.md) explains how to locate setup logs and
interpret partial results.
