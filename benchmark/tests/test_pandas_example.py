"""Offline checks for the optional pandas environment."""

import subprocess
from pathlib import Path

from benchmark.config import load_config
from benchmark.execution.setup_cache import wheel_entry


def test_pandas_example(tmp_path: Path) -> None:
    """Resolve the setup script through the normal loader without credentials or network."""
    examples = Path(__file__).resolve().parents[1] / 'examples'
    agent = load_config(examples / 'pandas-luna.yaml').data.agent
    assert agent.auth.mode == 'chatgpt_oauth'
    assert agent.runtime == 'opencode:v1.19.6'
    assert agent.config.opencode_json['model'] == 'openai/gpt-6-luna'
    options = agent.config.opencode_json['provider']['openai']['models']['gpt-6-luna']['options']
    assert options == {'reasoningEffort': 'medium', 'serviceTier': 'default'}
    assert agent.env == {'PRSIM_SETUP_CACHE': '1', 'PRSIM_SETUP_WHEELS': '1', 'PYTHONSAFEPATH': '1'}
    assert agent.setup and Path(agent.setup.script) == examples / 'setup-pandas.sh'
    assert not agent.diff_excludes
    subprocess.run(['bash', '-n', agent.setup.script], check=True)
    config = tmp_path / 'cold.yaml'
    text = (examples / 'pandas-luna.yaml').read_text().replace('./setup-pandas.sh', str(agent.setup.script))
    config.write_text(text.replace("PRSIM_SETUP_CACHE: '1'", "PRSIM_SETUP_CACHE: '0'"))
    cold = load_config(config)
    assert cold.data.agent.env['PRSIM_SETUP_CACHE'] == '0'
    assert wheel_entry(cold, None) is None
