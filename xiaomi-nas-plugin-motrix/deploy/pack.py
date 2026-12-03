#!/usr/bin/env python3
"""Pack Motrix using the shared local packaging step."""
from pathlib import Path
import subprocess
import sys


if __name__ == '__main__':
    plugin = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, str(plugin.parent / 'deploy-plugins.py'), '--select', 'motrix',
                    '--pack-only', str(plugin / 'motrix-plugin.zip')], check=True)
