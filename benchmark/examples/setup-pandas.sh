#!/bin/bash
# Build the before revision even when the task workspace is a subdirectory.
set -euo pipefail
workspace=$PWD
cd /repo

build_pandas() {
    # Keep fresh builds and restored workspaces on the same Python packages.
    python -m pip install numpy==2.2.6 Cython==3.2.4 meson==1.8.2 meson-python==0.19.0 \
        ninja==1.13.2 wheel==0.48.0 'versioneer[toml]==0.29' setuptools==84.2.1 \
        pytest==8.4.2 pytest-xdist==3.9.0 hypothesis==6.179.0 python-dateutil==2.9.0.post0 \
        pytz==2026.6 tzdata==2026.6 pyarrow==20.0.0 execnet==2.1.2 iniconfig==2.3.1 \
        packaging==26.4 pluggy==1.7.0 pygments==2.21.1 pyproject-metadata==0.12.1 \
        six==1.17.0 sortedcontainers==2.4.0

    # The source-only checkout has no release tags. Give Meson a development
    # version from the checkout so PyArrow sees a supported pandas version.
    python - <<'PY'
import re
import site
from pathlib import Path

versions = (
    tuple(map(int, match.groups()))
    for path in Path('doc/source/whatsnew').glob('v*.rst')
    if (match := re.fullmatch(r'v(\d+)\.(\d+)\.(\d+)', path.stem))
)
version = '.'.join(map(str, max(versions))) + '.dev0'
Path(site.getsitepackages()[0], '_version_meson.py').write_text(
    f'__version__ = {version!r}\n__git_version__ = None\n'
)
PY

    python -m pip install --no-build-isolation --no-deps -e . \
        --config-settings="build-dir=$HOME/pandas-build" \
        --config-settings=compile-args=-j2
}

if [[ ${PRSIM_SETUP_CACHE:-0} == zstd ]] && ! command -v zstd >/dev/null; then
    echo 'Install zstd or set PRSIM_SETUP_CACHE to 1 for gzip.' >&2
    exit 1
fi

if [[ -f /benchmark-setup.tar.zst ]]; then
    tar --extract --zstd --file=/benchmark-setup.tar.zst --directory=/ --no-same-owner
elif [[ -f /benchmark-setup.tar.gz ]]; then
    echo 'Restoring the preflight build'
    tar --extract --gzip --file=/benchmark-setup.tar.gz --directory=/ --no-same-owner
else
    build_pandas
fi
python - <<'PY'
from pathlib import Path
import pandas as pd

assert Path(pd.__file__).resolve().is_relative_to('/repo')
assert pd.Series([1, 2]).sum() == 3
PY
(cd "$workspace" && python -m pytest --version)

if [[ -f /benchmark-runtime/save-setup ]]; then
    # Ninja needs matching source and build timestamps, including nanoseconds.
    if [[ $PRSIM_SETUP_CACHE == zstd ]]; then
        archive=setup.tar.zst
        compressor='zstd -1 -T1 -q'
    else
        archive=setup.tar.gz
        compressor='gzip -1'
    fi
    tar --format=posix --exclude=repo/.git -C / -I "$compressor" -cf "$HOME/$archive" \
        repo sandbox-home/.venv sandbox-home/pandas-build
fi
