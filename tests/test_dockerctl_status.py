"""Dockerctl HTTP regressions without a Docker daemon."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen


SOURCE = Path(__file__).resolve().parents[1] / "xiaomi-nas-plugin-dockerctl/src/files/httpd.py"
spec = importlib.util.spec_from_file_location("dockerctl_status", SOURCE)
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


class DockerStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = backend.ThreadingHTTPServer(("127.0.0.1", 0), backend.Handler)
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    def get(self, endpoint):
        url = f"http://127.0.0.1:{self.server.server_port}/api/{endpoint}"
        with urlopen(url, timeout=5) as response:
            return json.load(response)

    def post(self, endpoint, **body):
        url = f"http://127.0.0.1:{self.server.server_port}/api/{endpoint}"
        request = Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def test_run_by_image_id_passes_full_id_to_docker(self):
        image = "sha256:" + "b" * 64
        with patch.object(backend, "run_docker", return_value=(0, "abc", "")) as run, \
                patch.object(backend, "log_op"):
            self.assertTrue(self.post("deploy/run", image=image)["ok"])
            run.assert_called_once_with(["run", "-d", image], timeout=60)

    def test_run_rejects_partial_mounts_and_invalid_arguments_before_starting_a_container(self):
        with patch.object(backend, "run_docker", return_value=(0, "abc", "")) as run, \
                patch.object(backend, "log_op"):
            for body, message in [
                ({"volumes": [{"host": "/data"}]}, "挂载"),
                ({"volumes": [{"host": " ", "container": "/app"}]}, "挂载"),
                ({"extra": '--label "missing'}, "额外参数"),
                ({"extra": "--label dangling\\"}, "额外参数"),
                ({"command": "/bin/sh -c 'echo incomplete"}, "启动命令"),
                ({"command": "echo dangling\\"}, "启动命令"),
            ]:
                with self.subTest(body=body):
                    with self.assertRaises(HTTPError) as failure:
                        self.post("deploy/run", image="demo:local", **body)
                    self.assertEqual(failure.exception.code, 400)
                    self.assertIn(message, json.load(failure.exception)["error"])
            run.assert_not_called()
            result = self.post("deploy/run", image="demo:local", volumes=[
                {}, {"host": " /data ", "container": "/app", "readonly": True}
            ], extra='--label "name=two words"', command='/bin/sh -c "echo two words"')
            self.assertTrue(result["ok"])
            run.assert_called_once_with(["run", "-d", "-v", "/data:/app:ro",
                                         "--label", "name=two words", "demo:local",
                                         "/bin/sh", "-c", "echo two words"], timeout=60)

    @unittest.skipIf(os.name == "nt", "shell helper requires Linux or WSL")
    def test_proxy_helper_reports_missing_pinned_image_without_pulling_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "skopeo-container"
            helper.write_text((SOURCE.parents[2] / "scripts/skopeo-container").read_text(encoding="utf-8"))
            docker = Path(tmp) / "docker"
            docker.write_text('#!/bin/sh\necho "$*" >> "$CALLS"\n'
                              'if [ "$1" = image ]; then exit "$INSPECT_STATUS"; fi\n')
            docker.chmod(0o755)
            calls = Path(tmp) / "calls"
            env = dict(os.environ, DOCKER_BIN=str(docker), CALLS=str(calls))
            result = subprocess.run(["sh", str(helper), "copy"], env=dict(env, INSPECT_STATUS="1"),
                                    capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Skopeo", result.stderr)
            inspect, = calls.read_text().splitlines()
            self.assertTrue(inspect.startswith("image inspect quay.io/skopeo/stable@sha256:"))
            image = inspect.split()[-1]
            self.assertIn(image, result.stderr)
            calls.write_text("")
            subprocess.run(["sh", str(helper), "copy"], env=dict(env, INSPECT_STATUS="0"), check=True)
            checked, run = calls.read_text().splitlines()
            self.assertEqual(checked, inspect)
            self.assertIn("run --rm --pull=never", run)
            self.assertIn(image + " copy", run)

    def test_image_removal_preserves_the_requested_tag_or_id_and_legacy_route(self):
        with patch.object(backend, "run_docker", return_value=(0, "removed", "")) as run, \
                patch.object(backend, "log_op"), patch.object(backend, "_forget_pull_time") as forget:
            for ref in ("registry.test:5000/org/app:v1", "sha256:" + "c" * 64):
                self.assertTrue(self.post("images/remove", image=ref)["ok"])
                self.assertEqual(run.call_args.args[0], ["rmi", ref])
                forget.assert_called_with(ref)
            self.assertTrue(self.post("images/app%3Av1/remove")["ok"])
            self.assertEqual(run.call_args.args[0], ["rmi", "app:v1"])

    def test_registry_list_and_logout_use_docker_config_and_hub_key(self):
        hub = "https://index.docker.io/v1/"
        with tempfile.TemporaryDirectory() as tmp, patch.object(backend, "log_op"), \
                patch.object(backend, "run_docker", return_value=(0, "", "")) as run:
            config = Path(tmp) / "cli"
            config.mkdir()
            (config / "config.json").write_text(json.dumps({
                "auths": {hub: {}, "example.test:5000": {}}
            }), encoding="utf-8")
            default = Path(tmp) / ".docker"
            default.mkdir()
            (default / "config.json").write_text('{"auths":{"local.test":{}}}', encoding="utf-8")
            with patch.dict(os.environ, DOCKER_CONFIG=str(config), HOME=tmp, USERPROFILE=tmp):
                registries = self.get("registry/auth")["registries"]
                self.assertEqual(sorted(registries), ["example.test:5000", hub])
                for name in registries + ["docker.io"]:
                    self.assertTrue(self.post("registry/logout", server=name)["ok"])
                    expected = hub if name == "docker.io" else name
                    self.assertEqual(run.call_args.args[0], ["logout", expected])
                del os.environ["DOCKER_CONFIG"]
                self.assertEqual(self.get("registry/auth")["registries"], ["local.test"])

    def test_unavailable_daemon_and_empty_daemon_are_distinct(self):
        with patch.object(backend, "run_docker", return_value=(1, "", "daemon unavailable")):
            health = self.get("health")
            self.assertTrue(health["ok"])
            self.assertFalse(health["docker_connected"])
            self.assertFalse(self.get("info")["docker_connected"])
            overview = self.get("overview")
            self.assertTrue(overview["error"])
            self.assertIsNone(overview["containers_total"])
            self.assertIsNone(overview["images"])
            for endpoint in ("containers", "images", "networks", "volumes"):
                self.assertTrue(self.get(endpoint)["error"])
        def empty_daemon(args, **kwargs):
            if args[0] == "info":
                return 0, '{"ServerVersion":"20.10.17"}', ""
            if args[0] == "version":
                return 0, '{"Server":{"Version":"20.10.17"}}', ""
            return 0, "", ""

        with patch.object(backend, "run_docker", side_effect=empty_daemon):
            self.assertTrue(self.get("info")["docker_connected"])
            self.assertEqual(self.get("overview")["containers_total"], 0)
            self.assertEqual(self.get("containers"), {"items": [], "error": ""})

    def test_info_requires_server_data_even_if_client_returns_zero(self):
        failed = (1, "", "daemon unavailable")
        client_only = (0, '{"ClientInfo":{},"ServerErrors":["daemon unavailable"]}', "")
        version = (0, '{"Server":{"Version":"20.10.17"}}', "")
        info = (0, '{"ServerVersion":"20.10.17"}', "")
        for results, connected in [([failed, client_only], False),
                                   ([version, failed], True), ([failed, info], True)]:
            with self.subTest(results=results), patch.object(backend, "run_docker", side_effect=results):
                self.assertEqual(self.get("info")["docker_connected"], connected)

    def test_log_streams_keep_order_and_command_failures_remain_errors(self):
        run = subprocess.run
        for script, logs, error in (
            ("import os; os.write(2, b'warning')", "warning", ""),
            ("import os; os.write(1, b'a'); os.write(2, b'b'); os.write(1, b'c')", "abc", ""),
            ("import os; os.write(2, b'failed'); sys.exit(1)", "", "failed"),
        ):
            def invoke(cmd, **options):
                self.assertEqual(cmd[1:], ["logs", "--tail", "300", "demo"])
                return run([sys.executable, "-c", "import sys; " + script], **options)

            with self.subTest(script=script), patch.object(backend.subprocess, "run", side_effect=invoke):
                self.assertEqual(self.get("containers/demo/logs?tail=300"), {"logs": logs, "error": error})

    def test_detail_queries_distinguish_invalid_or_failed_inspect_from_empty_mounts(self):
        for endpoint in ("containers/demo", "images/demo"):
            for result in ((1, "", "timeout"), (1, "", ""), (0, "[]", ""), (0, "invalid", "")):
                with self.subTest(endpoint=endpoint, result=result), patch.object(
                        backend, "run_docker", return_value=result):
                    self.assertTrue(self.get(endpoint)["error"])
            detail = {"Name": "example", "Mounts": []}
            with patch.object(backend, "run_docker", return_value=(0, json.dumps([detail]), "")):
                self.assertEqual(self.get(endpoint), {"detail": detail, "error": ""})

    def test_silent_pull_times_out_and_reaps_the_process(self):
        task = {"id": "slow", "frames": [], "status": "running"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(backend.PULL_TASK, task=task):
            finished = Path(tmp) / "finished"
            script = "import sys,time; time.sleep(1); open(sys.argv[1],'w').close()"
            code, _, error = backend._stream_pull(
                ["-c", script, str(finished)], "slow", binary=sys.executable, timeout=0.1)
            self.assertNotEqual(code, 0)
            self.assertEqual(error, "timeout")
            self.assertIsNotNone(task["proc"].returncode)
            self.assertFalse(finished.exists())

    def test_successful_pull_keeps_rolling_frames_and_all_output(self):
        task = {"id": "done", "frames": [], "status": "running"}
        with patch.dict(backend.PULL_TASK, task=task):
            result = backend._stream_pull(["-c", "for i in range(16): print(i)"],
                                          "done", binary=sys.executable, timeout=5)
        frames = [str(i) for i in range(16)]
        self.assertEqual(result, (0, "\n".join(frames), ""))
        self.assertEqual(task["frames"], frames[-12:])

    def test_proxy_timeout_stops_the_helper_and_does_not_tag_the_image(self):
        task = {"id": "proxy", "frames": [], "status": "running"}
        stream = backend._stream_pull

        def run_helper(args, task_id, binary, env):
            self.assertEqual(env["DOCKERCTL_CONTAINER_NAME"], "dockerctl-skopeo-proxy")
            return stream(["-c", "import time; time.sleep(1)"], task_id,
                          binary=sys.executable, timeout=0.1)

        with patch.dict(backend.PULL_TASK, task=task), patch.object(backend, "log_op"), \
                patch.object(backend, "_stream_pull", side_effect=run_helper), \
                patch.object(backend, "run_docker", return_value=(0, "", "")) as docker, \
                patch.object(backend, "_record_pull_time") as record:
            backend._run_pull_task("demo", "alias", "proxy", "http://proxy.test:8000", "skopeo-container")
            self.assertEqual((task["status"], task["error"]), ("error", "timeout"))
            docker.assert_called_once_with(["stop", "-t", "1", "dockerctl-skopeo-proxy"], timeout=10)
            record.assert_not_called()

    def test_manual_pull_cancel_keeps_its_status_and_streamed_progress(self):
        task = {"id": "manual", "image": "demo", "frames": [], "status": "running"}
        stream = backend._stream_pull

        def run_cli(args, task_id):
            return stream(["-c", "import time; print('started',flush=True); time.sleep(8)"],
                          task_id, binary=sys.executable, timeout=6)

        with patch.dict(backend.PULL_TASK, task=task), patch.object(backend, "log_op"), \
                patch.object(backend, "_stream_pull", side_effect=run_cli):
            worker = threading.Thread(target=backend._run_pull_task, args=("demo", "", "manual"))
            worker.start()
            try:
                deadline = time.monotonic() + 4
                while not backend._pull_snapshot()["frames"] and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(backend._pull_snapshot()["frames"], ["started"])
                self.assertTrue(self.post("images/pull/cancel")["ok"])
                worker.join(3)
                self.assertFalse(worker.is_alive())
                self.assertEqual((task["status"], task["error"]), ("error", "已手动取消"))
            finally:
                if task.get("proc") and task["proc"].poll() is None:
                    task["proc"].kill()
                worker.join(3)
