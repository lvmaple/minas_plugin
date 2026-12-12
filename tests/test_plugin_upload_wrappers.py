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
if os.environ.get('TEST_LOG'):
    print('已选择插件 系统状态', flush=True)
    print('警告：暂存目录清理未确认', file=sys.stderr)
sys.exit(int(os.environ['TEST_DEPLOY_EXIT']))
"""
PARENT = """
$ErrorActionPreference = "Stop"
if ($env:TEST_CODEPAGE) {
    [Console]::OutputEncoding = [Text.Encoding]::GetEncoding([int]$env:TEST_CODEPAGE)
}
$initialCodePage = [Console]::OutputEncoding.CodePage
try {
    if ($env:TEST_LOG) {
        $log = & $env:TEST_WRAPPER 2>&1
        [IO.File]::WriteAllText($env:TEST_LOG, ($log | Out-String))
        "continued $LASTEXITCODE"
    } else {
        & $env:TEST_WRAPPER
    }
}
catch { "caught $LASTEXITCODE"; exit $LASTEXITCODE }
finally {
    if ([Console]::OutputEncoding.CodePage -ne $initialCodePage) { exit 83 }
}
exit 0
"""


@unittest.skipUnless(SHELLS, "PowerShell is required to exercise the deployment wrappers")
class PluginUploadWrapperTests(unittest.TestCase):
    def run_wrapper(self, shell, plugin, arguments, expected_options, exit_code=0,
                    *, via_parent=False, capture_log=False, codepage=None, interpreters=("python", "python3")):
        with tempfile.TemporaryDirectory(prefix="plugin 测试 & ") as temp:
            root = Path(temp)
            plugin_dir = root / ("xiaomi-nas-plugin-" + plugin)
            relative = Path(plugin_dir.name) / "deploy" / "package-and-upload.ps1"
            wrapper = root / relative
            wrapper.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / relative, wrapper)
            shutil.copyfile(ROOT / "deploy-plugin-common.ps1", root / "deploy-plugin-common.ps1")
            (root / "deploy-plugins.py").write_text(STUB, encoding="utf-8")

            # Use an unrelated working directory and keep SSH, SCP and WSL off PATH.
            paths = [str(root)]
            options = ["-NoProfile", "-NonInteractive"]
            if os.name == "nt":
                options.extend(["-ExecutionPolicy", "RemoteSigned"])
                if "python" in interpreters:
                    paths.insert(0, str(Path(sys.executable).parent))
                if "python3" in interpreters:
                    (root / "python3.cmd").write_text('@"%TEST_PYTHON%" %*\n', encoding="ascii")
            else:
                for name in interpreters:
                    (root / name).symlink_to(sys.executable)
            workdir = root / "working"
            workdir.mkdir()
            command = ["-Command", PARENT] if via_parent else ["-File", str(wrapper), *arguments]
            log = root / "captured.log"
            env = dict(os.environ, PATH=os.pathsep.join(paths), TEST_DEPLOY_EXIT=str(exit_code),
                       TEST_PYTHON=sys.executable, TEST_WRAPPER=str(wrapper),
                       TEST_LOG=str(log) if capture_log else "", TEST_CODEPAGE=str(codepage or ""))
            # Give the test its own console so changing code pages cannot affect the caller.
            result = subprocess.run(
                [shell, *options, *command], cwd=workdir, env=env, capture_output=True, timeout=20,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.assertEqual(result.returncode, exit_code, result)
            if not interpreters:
                self.assertIn(b"python3", result.stderr)
                self.assertFalse((root / "calls.jsonl").exists())
                return
            if via_parent and not exit_code:
                captured = log.read_text(encoding="utf-8")
                self.assertIn("已选择插件 系统状态", captured)
                self.assertIn("警告：暂存目录清理未确认", captured)
                self.assertIn(b"continued 0", result.stdout)
            elif via_parent:
                self.assertEqual(result.stdout.strip(), f"caught {exit_code}".encode())
            elif exit_code:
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

    def test_python3_alone_is_sufficient_for_offline_packaging(self):
        for shell in SHELLS:
            for plugin in PLUGINS:
                with self.subTest(shell=shell, plugin=plugin):
                    self.run_wrapper(shell, plugin, ["-OnlyPack"], None, interpreters=("python3",))

    def test_missing_interpreter_fails_before_deployment(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.run_wrapper(shell, "sysmon", [], [], exit_code=1, interpreters=())

    def test_parent_powershell_can_catch_deployment_failure(self):
        for shell in SHELLS:
            for plugin in PLUGINS:
                with self.subTest(shell=shell, plugin=plugin):
                    self.run_wrapper(shell, plugin, [], [], exit_code=17, via_parent=True)

    def test_capturing_logs_keeps_warnings_and_propagates_only_real_failures(self):
        for shell in SHELLS:
            for codepage in ((936, 65001) if os.name == "nt" else (None,)):
                for code in (0, 17):
                    with self.subTest(shell=shell, codepage=codepage, exit_code=code):
                        self.run_wrapper(shell, "sysmon", [], [], exit_code=code, via_parent=True,
                                         capture_log=True, codepage=codepage)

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
