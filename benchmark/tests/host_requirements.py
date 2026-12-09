"""Host prerequisites for benchmark integration tests."""

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest


def require_viewer() -> Path:
    """Return the viewer directory when its optional environment is installed."""
    viewer = Path(__file__).resolve().parents[2] / 'viewer'
    environment = viewer / '.venv'
    try:
        environment.lstat()
    except FileNotFoundError:
        pytest.skip('Viewer conformance requires make -C ../viewer setup PYTHON=python3.12 from benchmark/')
    return viewer


def require_proc_children() -> None:
    """Check that procfs lists a known live child before testing process cleanup."""
    path = Path(f'/proc/{os.getpid()}/task/{threading.get_native_id()}/children')
    command = [sys.executable, '-c', 'import sys; sys.stdin.buffer.read(1)']
    with subprocess.Popen(command, stdin=subprocess.PIPE) as child:
        try:
            children = path.read_text().split()
        except (FileNotFoundError, PermissionError):
            pytest.skip('Process observation requires readable /proc/<pid>/task/<tid>/children')
        if str(child.pid) not in children:
            pytest.skip('procfs does not list a live owned child in /proc/<pid>/task/<tid>/children')
