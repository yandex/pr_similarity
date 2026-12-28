"""Offline checks for the optional pandas environment."""

import subprocess
from pathlib import Path

from benchmark.config import load_config


def test_pandas_example() -> None:
    """Resolve the setup script through the normal loader without credentials or network."""
    examples = Path(__file__).resolve().parents[1] / 'examples'
    agent = load_config(examples / 'pandas-luna.yaml').data.agent
    assert agent.auth.mode == 'chatgpt_oauth'
    assert agent.config.opencode_json['model'] == 'openai/gpt-6-luna'
    assert agent.setup and Path(agent.setup.script) == examples / 'setup-pandas.sh'
    assert not agent.diff_excludes
    subprocess.run(['bash', '-n', agent.setup.script], check=True)
