"""Exercise the four PowerShell launchers against an offline deployment stub."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ("dockerctl", "motrix", "pcbackup", "sysmon")
# WSL may expose powershell.exe on PATH, but it cannot open Linux script paths.
SHELL_NAMES = ("powershell.exe", "pwsh") if os.name == "nt" else ("pwsh",)
SHELLS = [path for name in SHELL_NAMES if (path := shutil.which(name))]
STUB = """\
import json
import os
from pathlib import Path
import sys

with Path(__file__).with_name('calls.jsonl').open('a', encoding='utf-8') as log:
    print(json.dumps(sys.argv[1:]), file=log)
sys.exit(int(os.environ['TEST_DEPLOY_EXIT']))
"""


@unittest.skipUnless(SHELLS, "PowerShell is required to exercise the deployment wrappers")
class PluginUploadWrapperTests(unittest.TestCase):
    def run_wrapper(self, shell, plugin, arguments, expected_options, exit_code=0):
        with tempfile.TemporaryDirectory(prefix="plugin 测试 & ") as temp:
            root = Path(temp)
            plugin_dir = root / ("xiaomi-nas-plugin-" + plugin)
            relative = Path(plugin_dir.name) / "deploy" / "package-and-upload.ps1"
            wrapper = root / relative
            wrapper.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / relative, wrapper)
            (root / "deploy-plugins.py").write_text(STUB, encoding="utf-8")

            # Use an unrelated working directory and keep SSH, SCP and WSL off PATH.
            python_dir = Path(sys.executable).parent
            options = ["-NoProfile", "-NonInteractive"]
            if os.name != "nt":
                (root / "python").symlink_to(sys.executable)
                python_dir = root
            else:
                options.extend(["-ExecutionPolicy", "RemoteSigned"])
            workdir = root / "working"
            workdir.mkdir()
            result = subprocess.run(
                [shell, *options, "-File", str(wrapper), *arguments],
                cwd=workdir, env=dict(os.environ, PATH=str(python_dir), TEST_DEPLOY_EXIT=str(exit_code)),
                capture_output=True, timeout=20)
            self.assertEqual(result.returncode, exit_code, result)
            if exit_code:
                self.assertEqual(result.stdout.strip(), b"", "wrapper announced success after failure")
            calls = (root / "calls.jsonl").read_text(encoding="utf-8").splitlines()
            if expected_options is None:
                destination = plugin_dir if plugin == "motrix" else root
                expected_options = ["--pack-only", str(destination / (plugin + "-plugin.zip"))]
            self.assertEqual([json.loads(line) for line in calls],
                             [["--select", plugin, *expected_options]])

    def test_defaults_leave_all_connection_settings_to_the_shared_tool(self):
        for shell in SHELLS:
            for plugin in PLUGINS:
                with self.subTest(shell=shell, plugin=plugin):
                    self.run_wrapper(shell, plugin, [], [])

    def test_only_pack_needs_no_connection_settings_and_keeps_the_old_zip_path(self):
        for shell in SHELLS:
            for plugin in PLUGINS:
                with self.subTest(shell=shell, plugin=plugin):
                    self.run_wrapper(shell, plugin, ["-OnlyPack"], None)

    def test_explicit_settings_and_deployment_failure_reach_the_caller(self):
        for shell in SHELLS:
            for plugin, channel in zip(PLUGINS, ("auto", "socat", "ssh", "SSH")):
                with self.subTest(shell=shell, plugin=plugin):
                    self.run_wrapper(
                        shell, plugin, ["nas.example", "0123", "-User", "admin", "-Channel", channel],
                        ["--host=nas.example", "--uid=0123", "--user=admin", "--channel=" + channel.lower()],
                        exit_code=17)


if __name__ == "__main__":
    unittest.main()
