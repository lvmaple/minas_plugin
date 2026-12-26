"""Exercise Compose project updates through the Dockerctl HTTP endpoints."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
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
        self.standalone_only = False
        docker = patch.object(backend.subprocess, "run", side_effect=self.compose_command)
        docker.start()
        self.addCleanup(docker.stop)
        self.server = backend.ThreadingHTTPServer(("127.0.0.1", 0), backend.Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def compose_command(self, args, **kwargs):
        path = Path(args[args.index("-f") + 1])
        config = path.read_text(encoding="utf-8")
        self.commands.append((args[0], path, config))
        if self.standalone_only and args[0] != "docker-compose":
            return subprocess.CompletedProcess(args, 1, "", "compose unavailable")
        if config == "services: [":
            return subprocess.CompletedProcess(args, 1, "", "invalid YAML")
        return subprocess.CompletedProcess(args, 0, "ok", "")

    def post(self, route, **body):
        url = f"http://127.0.0.1:{self.server.server_port}/api/{route}"
        request = Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=3) as response:
            return json.load(response)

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
