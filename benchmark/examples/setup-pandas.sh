#!/bin/bash
# Build the before revision even when the task workspace is a subdirectory.
set -euo pipefail
workspace=$PWD
cd /repo

# Pin the CPython 3.12 Linux x86-64 wheels in the frozen setup itself.
pandas_packages() {
    python -I -m pip --disable-pip-version-check "$@" --only-binary=:all: --require-hashes -r /dev/stdin <<'PINS'
Cython==3.2.4 --hash=sha256:55b6c44cd30821f0b25220ceba6fe636ede48981d2a41b9bbfe3c7902ce44ea7
execnet==2.1.2 --hash=sha256:67fba928dd5a544b783f6056f449e5e3931a5c378b128bc18501f7ea79e296ec
hypothesis==6.179.0 --hash=sha256:5612390fe2b4096d9dc48a3d63dbe18d02fca5acae89aceda72223b648b961a9
iniconfig==2.3.1 --hash=sha256:9121e2c1fdb355232495be3194c8dfe87ccc2d5dee45947b78e68f499790d7a7
meson-python==0.19.0 --hash=sha256:67b5906c37404396d23c195e12c8825506074460d4a2e7083266b845d14f0298
meson==1.8.2 --hash=sha256:274b49dbe26e00c9a591442dd30f4ae9da8ce11ce53d0f4682cd10a45d50f6fd
ninja==1.13.2 --hash=sha256:65a24341b5ac09fcadcc37082660be40a94174e51a937fabf6e2cae26225fa2c
numpy==2.2.6 --hash=sha256:fd83c01228a688733f1ded5201c678f0c53ecc1006ffbc404db9f7a899ac6249
packaging==26.4 --hash=sha256:81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2
pluggy==1.7.0 --hash=sha256:7dd7b0d8832ba3cb632c306926ded123429211b83641b35dc5c41ad2d34f9bec
pyarrow==20.0.0 --hash=sha256:4250e28a22302ce8692d3a0e8ec9d9dde54ec00d237cff4dfa9c1fbf79e472a8
pygments==2.21.1 --hash=sha256:25abec17e464ad42ce80606a0f2f9d9097c59868e168ec41f28620c1d74f15e6
pyproject-metadata==0.12.1 --hash=sha256:f7162d580a96386a8eb096da06215f981f547d1490f03055ef99e323bc2da427
pytest-xdist==3.9.0 --hash=sha256:e382b84c0dbd00d6183b03ca2e10a1f39778e0fadc9f36a50096417bbb577186
pytest==8.4.2 --hash=sha256:872f880de3fc3a5bdc88a11b39c9710c3497a547cfa9320bc3c5e62fbf272e79
python-dateutil==2.9.0.post0 --hash=sha256:a8b2bc7bffae282281c8140a97d3aa9c14da0b136dfe83f850eea9a5f7470427
pytz==2026.6 --hash=sha256:7fed3fee8fd6bd4a2b7b75a8d56021d0624127bf69bd5691f115db929ac570b3
setuptools==84.2.1 --hash=sha256:ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2
six==1.17.0 --hash=sha256:4721f391ed90541fddacab5acf947aa0d3dc7d27b2e1e8eda2be8970586c3274
sortedcontainers==2.4.0 --hash=sha256:a163dcaede0f1c021485e957a39245190e74249897e2ae4b2aa38595db237ee0
tzdata==2026.6 --hash=sha256:0a10eec6e13ef16b627fabed9a5f2ba61a62b1c67f327305f4e7e412a70b4aec
versioneer[toml]==0.29 --hash=sha256:0f1a137bb5d6811e96a79bb0486798aeae9b9c6efc24b389659cebb0ee396cb9
wheel==0.48.0 --hash=sha256:3217dcc807155e45db462d7ef2431f5ddda0d7273b700d05a67b271ceb1287ab
PINS
}

if [[ ${1:-} == --download-wheels ]]; then
    pandas_packages download --dest /repo
    exit 0
fi

build_pandas() {
    if [[ -d /benchmark-wheels ]]; then
        pandas_packages install --no-index --find-links=/benchmark-wheels
    else
        pandas_packages install
    fi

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
