#!/usr/bin/env python3
"""Pack Dockerctl using the shared local packaging step."""
from pathlib import Path
import subprocess
import sys


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, str(root / 'deploy-plugins.py'), '--select', 'dockerctl',
                    '--pack-only', str(root / 'dockerctl-plugin.zip')], check=True)
