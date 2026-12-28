#!/bin/bash
# Build the before revision even when the task workspace is a subdirectory.
set -euo pipefail
cd /repo

python -m pip install 'numpy==2.2.6' 'Cython==3.2.4' 'meson==1.8.2' \
    'meson-python==0.19.0' ninja wheel 'versioneer[toml]==0.29' setuptools \
    'pytest==8.4.2' pytest-xdist 'hypothesis>=6.116,<7' 'python-dateutil>=2.8.2,<3' \
    pytz tzdata 'pyarrow==20.0.0'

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
python -c 'from pathlib import Path; import pandas; assert Path(pandas.__file__).resolve().is_relative_to("/repo")'
python -m pytest --version
