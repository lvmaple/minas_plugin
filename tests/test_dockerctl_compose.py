"""Exercise Compose project updates through the Dockerctl HTTP endpoints."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen


SOURCE = Path(__file__).resolve().parents[1] / "xiaomi-nas-plugin-dockerctl/src/files/httpd.py"
spec = importlib.util.spec_from_file_location("dockerctl_compose_backend", SOURCE)
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


class ComposeUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = root / "compose/demo/docker-compose.yml"
        backend.COMPOSE_DIR = str(root / "compose")
        backend.OPS_LOG_PATH = str(root / "ops.log")
        self.commands = []
        self.calls = []
        self.standalone_only = False
        self.standalone_missing = False
        self.fail_down = False
        self.containers = {}
        self.other_project = False
        self.fail_ownership = False
        self.ignore_rm = False
        self.cleanup = []
        self.fail_cleanup = False
        self.partial = {}
        docker = patch.object(backend.subprocess, "run", side_effect=self.compose_command)
        docker.start()
        self.addCleanup(docker.stop)
        self.server = backend.ThreadingHTTPServer(("127.0.0.1", 0), backend.Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def compose_command(self, args, **kwargs):
        if args[1] == "ps":
            self.assertIn("-a", args)
            self.assertIn("--no-trunc", args)
            self.assertIn("label=com.docker.compose.project=demo", args)
            if args[-1] == '{{.Label "com.docker.compose.project.config_files"}}':
                if self.fail_ownership:
                    return subprocess.CompletedProcess(args, 1, "", "ownership query failed")
                paths = [str(self.config)] * len(self.containers)
                if self.other_project:
                    paths.append("/different/docker-compose.yml")
                return subprocess.CompletedProcess(args, 0, "".join(p + "\n" for p in paths), "")
            self.assertIn("label=com.docker.compose.project.config_files=" + str(self.config), args)
            rows = "".join(f"{cid} {service}\n" for cid, service in self.containers.items())
            return subprocess.CompletedProcess(args, 0, rows, "")
        if args[1] in ("stop", "rm"):
            self.cleanup.append(args[1:])
            if self.fail_cleanup:
                return subprocess.CompletedProcess(args, 1, "", "cleanup denied")
            if args[1] == "rm" and not self.ignore_rm:
                for cid in args[2:]:
                    del self.containers[cid]
            return subprocess.CompletedProcess(args, 0, "", "")
        plugin = args[0] != "docker-compose"
        if args[1:] == ["compose", "version"]:
            return subprocess.CompletedProcess(args, int(self.standalone_only), "v2", "")
        self.calls.append(args)
        if self.standalone_only and plugin:
            return subprocess.CompletedProcess(args, 1, "", "compose unavailable")
        if self.standalone_missing and not plugin:
            raise FileNotFoundError("docker-compose")
        if "ps" in args:
            if plugin:
                return subprocess.CompletedProcess(args, 0, '{"ID":"abc","Service":"app"}\n', "")
            if "-q" not in args or "--format" in args:
                return subprocess.CompletedProcess(args, 1, "", "unknown flag --format")
            return subprocess.CompletedProcess(args, 0, "abc\ndef\n", "")
        path = Path(args[args.index("-f") + 1])
        config = path.read_text(encoding="utf-8")
        self.commands.append((args[0], path, config))
        if self.fail_down and "down" in args:
            return subprocess.CompletedProcess(args, 1, "", "down failed")
        if "down" in args:
            # Plain down removes current services but leaves earlier services behind.
            for cid, service in list(self.containers.items()):
                if service + ":" in config or "--remove-orphans" in args:
                    del self.containers[cid]
        if config == "services: [":
            return subprocess.CompletedProcess(args, 1, "", "invalid YAML")
        if self.partial and "up" in args:
            self.containers.update(self.partial)
            return subprocess.CompletedProcess(args, 1, "", "port already allocated")
        return subprocess.CompletedProcess(args, 0, "ok", "")

    def post(self, route, **body):
        url = f"http://127.0.0.1:{self.server.server_port}/api/{route}"
        request = Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=3) as response:
            return json.load(response)

    def projects(self):
        with urlopen(f"http://127.0.0.1:{self.server.server_port}/api/compose", timeout=3) as response:
            return json.load(response)["items"]

    def test_standalone_project_list_down_and_remove(self):
        self.standalone_only = True
        config = "services:\n  app:\n    image: local/app:1\n"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=config)["ok"])
        services = self.projects()[0]["services"]
        stopped = self.post("compose/demo/down")
        removed = self.post("compose/demo/remove")
        self.assertEqual(([s["ID"] for s in services], stopped["ok"], removed["ok"]),
                         (["abc", "def"], True, True))
        self.assertEqual(self.projects(), [])
        prefix = ["docker-compose", "-p", "demo", "-f", str(self.config)]
        self.assertEqual(self.calls, [prefix + args for args in (
            ["up", "-d"], ["ps", "-q"], ["down"], ["down", "--remove-orphans"])])

    def test_down_after_successful_update_removes_only_confirmed_leftover_ids(self):
        original = "services: {app: {}, retired: {}}"
        updated = "services: {app: {}}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=original)["ok"])
        self.containers = {"a"*64: "app", "b"*64: "retired"}
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=updated)["ok"])
        self.assertTrue(self.post("compose/demo/down")["ok"])
        self.assertEqual(self.cleanup, [["stop", "b"*64], ["rm", "b"*64]])
        self.assertEqual(self.containers, {})
        self.assertEqual(self.config.read_text(encoding="utf-8"), updated)

    def test_down_stays_retryable_when_an_orphan_cannot_be_removed(self):
        config = "services: {app: {}}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=config)["ok"])
        self.containers = {"b"*64: "retired"}
        self.fail_cleanup = True
        self.assertIn("cleanup denied", self.post("compose/demo/down")["error"])
        self.fail_cleanup = False
        self.ignore_rm = True
        self.assertFalse(self.post("compose/demo/down")["ok"])
        self.assertEqual(self.config.read_text(encoding="utf-8"), config)
        self.ignore_rm = False
        self.assertTrue(self.post("compose/demo/down")["ok"])
        self.assertEqual(self.containers, {})

    def test_ownership_checked_before_first_deploy_and_before_replacing_a_config(self):
        self.other_project = True
        failed = self.post("deploy/compose", name="demo", yaml="services: {app: {}}")
        self.assertFalse(failed["ok"])
        self.assertIn("项目归属", failed["error"])
        self.assertFalse(self.config.parent.exists())
        self.assertEqual(self.calls, [])
        self.other_project = False
        self.assertTrue(self.post("deploy/compose", name="demo", yaml="services: {app: {}}")["ok"])
        original = self.config.read_bytes()
        self.calls.clear()
        for collision, unavailable in ((True, False), (False, True)):
            self.other_project = collision
            self.fail_ownership = unavailable
            result = self.post("deploy/compose", name="demo", yaml="services: {changed: {}}")
            self.assertFalse(result["ok"])
            self.assertEqual(self.calls, [])
            self.assertEqual(self.config.read_bytes(), original)

    def test_project_name_collision_blocks_start_down_and_remove(self):
        self.assertTrue(self.post("deploy/compose", name="demo", yaml="services: {app: {}}")["ok"])
        self.containers = {"a"*64: "app"}
        self.other_project = True
        self.calls.clear()
        for action in ("start", "down", "remove"):
            with self.subTest(action=action):
                self.assertFalse(self.post("compose/demo/" + action)["ok"])
                self.assertTrue(self.config.exists())
                self.assertEqual(self.cleanup, [])
                self.assertEqual(self.calls, [])

    def test_start_reuses_saved_yaml_without_overwriting_it_or_accepting_a_new_config(self):
        with self.assertRaises(HTTPError) as failure:
            self.post("compose/demo/start")
        self.assertEqual(failure.exception.code, 404)
        self.assertEqual(self.calls, [])
        config = "services: {app: {image: 'local/app:1'}}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=config)["ok"])
        original = self.config.read_bytes()
        for standalone in (False, True):
            self.standalone_only = standalone
            self.assertTrue(self.post("compose/demo/down")["ok"])
            started = self.post("compose/demo/start", yaml="services: {other: {}}")
            self.assertTrue(started["ok"])
            cli = ["docker-compose"] if standalone else [backend.DOCKER_BIN, "compose"]
            self.assertEqual(self.calls[-1], cli + ["-p", "demo", "-f", str(self.config), "up", "-d"])
            self.assertEqual(self.commands[-1][2], config)
            self.assertEqual(self.config.read_bytes(), original)

    def test_partial_start_keeps_config_and_retries_failed_cleanup_before_starting(self):
        config = "services: {app: {}, db: {}}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=config)["ok"])
        self.containers = {"a"*64: "app"}
        self.partial = {"b"*64: "db"}
        self.fail_cleanup = True
        self.assertIn("cleanup denied", self.post("compose/demo/start")["error"])
        self.assertTrue(self.projects()[0]["deployment_failed"])
        self.fail_cleanup = False
        self.partial = {}
        self.assertTrue(self.post("compose/demo/start")["ok"])
        self.assertEqual(self.containers, {"a"*64: "app"})
        self.assertFalse(self.projects()[0].get("deployment_failed"))
        self.assertEqual(self.config.read_text(encoding="utf-8"), config)

    def test_available_plugin_keeps_service_details_and_does_not_retry_invalid_yaml(self):
        self.assertTrue(self.post("deploy/compose", name="demo", yaml="services: {}")["ok"])
        self.assertEqual(self.projects()[0]["services"], [{"ID": "abc", "Service": "app"}])
        self.assertFalse(self.post("deploy/compose", name="demo", yaml="services: [")["ok"])
        self.assertEqual([args[0] for args in self.calls], [backend.DOCKER_BIN] * 3)

    def test_failed_standalone_remove_preserves_config_and_reports_error(self):
        self.standalone_only = True
        config = "services: {}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=config)["ok"])
        self.fail_down = True
        failed = self.post("compose/demo/remove")
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error"], "down failed")
        self.assertEqual(self.config.read_text(encoding="utf-8"), config)

    def test_remove_reports_incomplete_directory_cleanup_and_allows_retry(self):
        config = "services: {}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=config)["ok"])
        rmdir = os.rmdir

        def deny_project_directory(path, *args, **kwargs):
            if Path(path) == self.config.parent:
                raise PermissionError("directory busy")
            return rmdir(path, *args, **kwargs)

        # Fail the last step after the YAML has already been unlinked.
        with patch.object(os, "rmdir", side_effect=deny_project_directory):
            result = self.post("compose/demo/remove")
        self.assertFalse(result["ok"])
        self.assertIn("directory busy", result["error"])
        self.assertEqual(self.config.read_text(encoding="utf-8"), config)
        self.assertEqual([item["name"] for item in self.projects()], ["demo"])
        self.assertTrue(self.post("compose/demo/remove")["ok"])
        self.assertFalse(self.config.parent.exists())
        self.assertEqual(self.projects(), [])

    def test_missing_both_commands_reports_project_error_and_keeps_config(self):
        config = "services: {}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=config)["ok"])
        self.standalone_only = self.standalone_missing = True
        project = self.projects()[0]
        self.assertIn("docker-compose", project["error"])
        for route in ("deploy/compose", "compose/demo/start", "compose/demo/down", "compose/demo/remove"):
            with self.subTest(route=route):
                result = self.post(route, name="demo", yaml="services: []")
                self.assertFalse(result["ok"])
                self.assertIn("docker-compose", result["error"])
                self.assertEqual(self.config.read_text(encoding="utf-8"), config)

    def test_failed_update_preserves_project_for_stop_and_remove(self):
        original = "services:\n  app:\n    image: local/app:1\n"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=original)["ok"])
        saved = self.config.read_bytes()
        failed = self.post("deploy/compose", name="demo", yaml="services: [")
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error"], "invalid YAML")
        self.assertEqual(self.config.read_bytes(), saved)
        self.assertTrue(self.post("compose/demo/down")["ok"])
        self.assertTrue(self.post("compose/demo/remove")["ok"])
        self.assertFalse(self.config.exists())
        self.assertEqual([text for _, _, text in self.commands[-2:]], [original, original])
        self.assertTrue(all(path == self.config for _, path, _ in self.commands))

    def test_failed_first_deploy_and_successful_standalone_retry(self):
        self.assertFalse(self.post("deploy/compose", name="demo", yaml="services: [")["ok"])
        self.assertFalse(self.config.exists())
        self.standalone_only = True
        for tag in ("1", "2"):
            config = f"services:\n  app:\n    image: local/app:{tag}\n"
            result = self.post("deploy/compose", name="demo", yaml=config)
            self.assertTrue(result["ok"])
            self.assertEqual(self.commands[-1], ("docker-compose", self.config, config))
            self.assertEqual(self.config.read_text(encoding="utf-8"), config)
            self.assertEqual(list(self.config.parent.iterdir()), [self.config])

    def test_first_partial_deploy_cleans_only_new_containers(self):
        self.partial = {"a"*64: "app", "b"*64: "late"}
        result = self.post("deploy/compose", name="demo", yaml="services: {app: {}, late: {}}")
        self.assertFalse(result["ok"])
        self.assertIn("port already allocated", result["error"])
        self.assertEqual(self.cleanup, [[action, *self.partial] for action in ("stop", "rm")])
        self.assertEqual(self.containers, {})
        self.assertFalse(self.config.exists())
        self.assertEqual(self.projects(), [])

    def test_partial_update_keeps_existing_services_and_previous_config(self):
        self.standalone_only = True
        original = "services: {app: {}, db: {}}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=original)["ok"])
        self.containers = {"a"*64: "app", "b"*64: "db"}
        # A replacement of an existing service must not be removed as a new service.
        self.partial = {"c"*64: "app", "d"*64: "extra"}
        result = self.post("deploy/compose", name="demo", yaml="services: {app: {}, db: {}, extra: {}}")
        self.assertFalse(result["ok"])
        self.assertEqual(self.cleanup, [["stop", "d"*64], ["rm", "d"*64]])
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertTrue(self.post("compose/demo/down")["ok"])
        self.assertEqual(self.calls[-1][-1], "down")
        self.assertNotIn("--remove-orphans", self.calls[-1])

    def test_failed_cleanup_stays_visible_and_can_retry_stop(self):
        self.partial = {"a"*64: "app"}
        self.fail_cleanup = True
        result = self.post("deploy/compose", name="demo", yaml="services: {app: {}}")
        self.assertFalse(result["ok"])
        self.assertIn("cleanup denied", result["error"])
        self.assertTrue(self.projects()[0]["deployment_failed"])
        self.assertFalse(self.post("compose/demo/down")["ok"])
        self.assertTrue(self.config.is_file())
        self.fail_cleanup = False
        self.assertTrue(self.post("compose/demo/down")["ok"])
        self.assertEqual(self.containers, {})
        self.assertFalse(self.projects()[0].get("deployment_failed"))

    def test_partial_update_with_failed_cleanup_keeps_previous_yaml_until_retry(self):
        original = "services: {app: {}}"
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=original)["ok"])
        self.containers = {"a"*64: "app"}
        self.partial = {"b"*64: "extra"}
        self.fail_cleanup = True
        self.assertFalse(self.post("deploy/compose", name="demo", yaml="services: {app: {}, extra: {}}")["ok"])
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertTrue(self.projects()[0]["deployment_failed"])
        self.fail_cleanup = False
        self.partial = {}
        self.assertTrue(self.post("deploy/compose", name="demo", yaml=original)["ok"])
        self.assertEqual(self.containers, {"a"*64: "app"})
        self.assertFalse(self.projects()[0].get("deployment_failed"))
