"""Normal incremental backups and recovery through the actual service contract."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen


SOURCE = Path(__file__).resolve().parents[1] / "xiaomi-nas-plugin-pcbackup/src/files/httpd.py"
spec = importlib.util.spec_from_file_location("pcbackup_workflow_backend", SOURCE)
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pcbackup-workflow-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        backend.DATA_DIR = str(self.root / "etc")
        backend.JOBS_DIR = str(self.root / "etc/jobs")
        backend.JOBS_FILE = str(self.root / "etc/jobs.json")
        backend.HISTORY_FILE = str(self.root / "etc/history.json")
        backend.USER_DATA_ROOT = str(self.root / "pool")
        for name in ("_MANIFEST_CACHE", "_MANIFEST_PATH_CACHE", "_RUN_CURRENT", "_RESUME_ID_CACHE", "_SCAN_STATE"):
            getattr(backend, name).clear()
        self.job = {"id": "1234abcd", "name": "workflow", "exclude": [], "pc_path": r"D:\docs",
                    "destination": str(self.root / "pool/backup")}
        Path(self.job["destination"]).mkdir(parents=True)
        backend.save_jobs({self.job["id"]: self.job})
        backend.manifest_meta(self.job, "docs")
        self.mtime = 1700000000000

    def seed(self, rel, data=b"hello"):
        path = Path(self.job["destination"]) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, ns=(self.mtime * 1000000, self.mtime * 1000000))
        backend.manifest_upsert(self.job, [(rel, {"s": len(data), "m": self.mtime})])
        return path

    def scan(self, files, **options):
        code, out = backend.build_plan(self.job, dict({"folder": "docs", "files": files}, **options))
        self.assertEqual(code, 200, out)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = backend._SCAN_STATE[self.job["id"]]
            if state["phase"] in ("done", "error"):
                self.assertEqual(state["phase"], "done", state.get("error"))
                return state["plan"]
            time.sleep(.001)
        self.fail("scan did not complete")

    def checkpoint(self, plan, browser=False, prune=False):
        code, info = backend.start_resume(self.job, {
            "scan_id": plan["scan_id"], "generation": plan["generation"],
            "source_path": "" if browser else self.job["pc_path"],
            "source_kind": "browser" if browser else "native",
            "del_mode": "del", "prune_excluded": prune})
        self.assertEqual(code, 200, info)
        return info

    def request(self, route, body=None, method="POST"):
        if not getattr(self, "server", None):
            class QuietHandler(backend.Handler):
                def log_message(self, *args):
                    pass
            self.server = backend.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
            self.addCleanup(self.server.server_close)
            self.addCleanup(self.server.shutdown)
        req = Request("http://127.0.0.1:%d/api/jobs/%s/%s" % (
            self.server.server_port, self.job["id"], route), method=method,
            data=(body if isinstance(body, bytes) else json.dumps(body).encode()) if body is not None else None,
            headers={"Content-Type": "application/octet-stream" if isinstance(body, bytes) else "application/json"})
        try:
            with urlopen(req, timeout=3) as stream:
                return stream.status, json.load(stream)["data"]
        except HTTPError as error:
            return error.code, json.load(error)

    def native(self, rel, data=b"hello", mtime=None, finish=True):
        body = {"p": rel, "s": len(data), "m": mtime or self.mtime,
                "source": self.job["pc_path"] + "\\" + rel.replace("/", "\\")}
        code, info = backend.prepare_native_upload(self.job, body)
        self.assertEqual(code, 200, info)
        if finish:
            (Path(backend.USER_DATA_ROOT) / ".temp_upload_dir" / info["ready_name"]).write_bytes(data)
            self.assertEqual(backend.finalize_native_upload(self.job, {"p": rel, "token": info["token"]})[0], 200)
        return info

    def stats(self, info, **kwargs):
        return dict({"run_id": info["run_id"], "generation": info["generation"],
                     "request_id": uuid.uuid4().hex, "failed": 0}, **kwargs)

    def test_adoption_tracks_both_mtimes_without_touching_existing_files(self):
        files = []
        for name, drift in (("unchanged", 1500), ("pc", -1500), ("nas", 2000)):
            path = Path(self.job["destination"]) / name
            path.write_bytes(b"hello")
            stamp = (self.mtime + drift) * 1000000
            os.utime(path, ns=(stamp, stamp))
            files.append({"p": name, "s": 5, "m": self.mtime})
        first = self.scan(files)
        self.assertEqual((first["adopted"], first["upload"]), (3, []))
        info = self.checkpoint(first)
        self.assertEqual(backend.finish_run(self.job, self.stats(info, adopted=3))[1]["status"], "ok")
        backend._MANIFEST_CACHE.clear()  # Rebuild from the journal after a restart.
        second = self.scan(files)
        self.assertEqual((second["skipped"], second["upload"]), (3, []))
        unchanged = Path(self.job["destination"]) / "unchanged"
        self.assertEqual(unchanged.stat().st_mtime_ns, (self.mtime + 1500) * 1000000)

        # Neither side gets the initial two-second tolerance on later scans.
        backend._MANIFEST_CACHE.clear()  # Now read the compacted manifest.
        files[1]["m"] += 5
        stamp = (self.mtime + 1995) * 1000000
        os.utime(unchanged.parent / "nas", ns=(stamp, stamp))
        third = self.scan(files)
        self.assertEqual(third["upload"], [["nas", 5], ["pc", 5]])
        self.assertEqual((third["skipped"], third["repaired"]), (1, 1))

    def test_create_and_edit_cannot_share_a_backup_directory(self):
        original = self.seed("first-PC.txt")
        backend.compact_manifest(self.job)
        for destination in ({"dest_sub": "/backup/"}, {"destination": str(original.parent)}):
            code, message = backend.create_job({"name": "other", **destination})
            self.assertEqual(code, 409)
            self.assertIn(self.job["name"], message)
        self.assertEqual(list(backend.load_jobs()), [self.job["id"]])

        code, result = backend.create_job({"name": "other", "dest_sub": "separate"})
        self.assertEqual(code, 200)
        other = result["id"]
        self.assertEqual(backend.update_job(other, {"dest_sub": "separate"})[0], 200)
        before = backend.load_jobs()
        self.assertEqual(backend.update_job(other, {"dest_sub": "backup"})[0], 409)
        self.assertEqual(backend.load_jobs(), before)
        self.job = before[other]
        plan = self.scan([{"p": "second-PC.txt", "s": 5, "m": self.mtime}])
        self.assertEqual(plan["deleted"], [])
        self.assertEqual(original.read_bytes(), b"hello")

    def test_destination_edit_keeps_old_files_out_of_new_deletion_plan(self):
        old = self.seed("report.doc")
        self.seed("excluded.txt")
        backend.manifest_exclude(self.job, ["excluded.txt"])
        backend.compact_manifest(self.job)
        self.seed("journal-only.txt")
        target = self.root / "pool/new"
        target.mkdir()
        for name in ("report.doc", "journal-only.txt", "excluded.txt"):
            (target / name).write_bytes(b"unrelated")
        self.assertEqual(backend.update_job(self.job["id"], {"dest_sub": "new"})[0], 200)
        self.job = backend.load_jobs()[self.job["id"]]
        self.assertEqual(backend.job_summary(self.job)["files"], 0)
        backend._MANIFEST_CACHE.clear()
        plan = self.scan([{"p": "keep", "m": self.mtime, "s": 5}])
        self.assertEqual((plan["deleted"], plan["excluded_kept"]), ([], 0))
        info = self.checkpoint(plan)
        paths = ["report.doc", "journal-only.txt"]
        code, result = self.request("deleted", {"generation": info["generation"], "mode": "delete", "paths": paths})
        self.assertEqual((code, [r["status"] for r in result]), (200, ["ignored"] * 2))
        self.assertEqual(old.read_bytes(), b"hello")
        for name in paths:
            self.assertEqual((target / name).read_bytes(), b"unrelated")

    def test_mirror_recovers_only_its_own_job_after_recreation(self):
        self.seed("original.txt")
        backend.compact_manifest(self.job)
        self.assertEqual(backend.delete_job(self.job["id"], False)[0], 200)
        for index in range(2):
            code, result = backend.create_job({"name": "new", "dest_sub": "backup"})
            self.assertEqual(code, 200)
            self.job = backend.load_jobs()[result["id"]]
            self.assertEqual(backend.job_summary(self.job)["files"], 0)
            self.assertEqual(self.scan([])["deleted"], [])
            self.seed("now.txt")
            backend.compact_manifest(self.job)
            # Remove local copies to exercise recovery from the data directory alone.
            Path(backend.manifest_paths(self.job)[0]).unlink()
            for path in Path(backend.runs_dir(self.job)).glob("*"):
                path.unlink()
            backend._MANIFEST_CACHE.clear()
            self.assertEqual(set(backend.load_manifest(self.job)["files"]), {"now.txt"})
            self.assertEqual(backend.delete_job(self.job["id"], False)[0], 200)
        self.assertTrue((self.root / "pool/backup/original.txt").is_file())

    def test_confirmed_source_change_starts_a_fresh_manifest_even_for_same_leaf(self):
        old = self.seed("report.doc")
        self.scan([{"p": "report.doc", "s": 5, "m": self.mtime}])
        code, result = backend.update_job(self.job["id"], {
            "pc_path": r"E:\docs", "expected_pc_path": r"D:\docs", "reset_source_manifest": True})
        self.assertEqual(code, 200, result)
        self.job = backend.load_jobs()[self.job["id"]]
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(self.scan([])["deleted"], [])
        self.assertEqual(old.read_bytes(), b"hello")
        self.seed("new.txt")
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(self.scan([])["deleted"], ["new.txt"])

    def test_switch_same_leaf_uploads_changed_bytes_even_within_adoption_tolerance(self):
        target = self.seed("config.txt", b"mode=A")
        old_only = self.seed("old.txt")
        backend.compact_manifest(self.job)
        source = self.root / "other/docs/config.txt"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"mode=B")
        stamp = (self.mtime + 1000) * 1000000
        os.utime(source, ns=(stamp, stamp))
        files = [{"p": source.name, "s": source.stat().st_size, "m": source.stat().st_mtime_ns // 1000000}]

        code, result = backend.update_job(self.job["id"], {
            "pc_path": r"E:\docs", "expected_pc_path": r"D:\docs", "reset_source_manifest": True})
        self.assertEqual(code, 200, result)
        self.job = backend.load_jobs()[self.job["id"]]
        backend._MANIFEST_CACHE.clear()
        plan = self.scan(files)
        self.assertEqual((plan["upload"], plan["adopted"], plan["deleted"]), ([["config.txt", 6]], 0, []))
        info = self.checkpoint(plan)
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "partial")
        self.assertEqual(target.read_bytes(), b"mode=A")
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(backend.resume_status(self.job)[1]["plan"]["upload"], [["config.txt", 6]])
        self.native(source.name, source.read_bytes(), files[0]["m"])
        self.assertEqual(backend.finish_run(self.job, self.stats(info, uploaded=1))[1]["status"], "ok")
        self.assertEqual(target.read_bytes(), b"mode=B")
        self.assertTrue(old_only.is_file())
        backend._MANIFEST_CACHE.clear()
        again = self.scan(files)
        self.assertEqual((again["skipped"], again["upload"], again["deleted"]), (1, [], []))

    def test_source_switch_only_blocks_adopting_previously_managed_files(self):
        code, created = backend.create_job({"name": "another", "dest_sub": "another", "pc_path": r"D:\docs"})
        self.assertEqual(code, 200, created)
        self.job = backend.load_jobs()[created["id"]]
        managed = self.seed("managed.txt")
        unrelated = managed.with_name("unmanaged.txt")
        unrelated.write_bytes(b"hello")
        os.utime(unrelated, ns=(self.mtime * 1000000,) * 2)
        files = [{"p": p.name, "s": 5, "m": self.mtime} for p in (managed, unrelated)]
        for path in (r"E:\docs", r"F:\docs"):
            code, result = backend.update_job(self.job["id"], {"pc_path": path, "reset_source_manifest": True})
            self.assertEqual(code, 200, result)
            self.job = backend.load_jobs()[self.job["id"]]
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(self.scan([])["deleted"], [])
        backend._MANIFEST_CACHE.clear()
        plan = self.scan(files)
        self.assertEqual((plan["upload"], plan["adopted"]), ([["managed.txt", 5]], 1))
        self.assertEqual(plan["excluded_kept"], 0)

    def test_browser_folder_change_cannot_adopt_old_source_after_rescan(self):
        target = self.seed("report.doc")
        files = [{"p": target.name, "s": 5, "m": self.mtime + 1000}]
        self.assertEqual(backend.build_plan(self.job, {"folder": "other", "files": files})[0], 409)
        plan = self.scan(files, folder="other", confirm=True)
        self.assertEqual((plan["upload"], plan["adopted"]), ([["report.doc", 5]], 0))
        backend._MANIFEST_CACHE.clear()
        retry = self.scan(files, folder="other")
        self.assertEqual((retry["upload"], retry["adopted"]), ([["report.doc", 5]], 0))
        self.assertEqual(target.read_bytes(), b"hello")

    def test_source_switch_preserves_upload_requirement_in_mirror_without_inheriting_deletions(self):
        old = self.seed("old.txt")
        excluded = self.seed("excluded.txt")
        backend.manifest_exclude(self.job, [excluded.name])
        code, result = backend.update_job(self.job["id"], {"pc_path": r"E:\docs", "reset_source_manifest": True})
        self.assertEqual(code, 200, result)
        self.job = backend.load_jobs()[self.job["id"]]
        backend.compact_manifest(self.job)
        Path(backend.manifest_paths(self.job)[0]).unlink()
        for path in Path(backend.runs_dir(self.job)).glob("*"):
            path.unlink()
        backend._MANIFEST_CACHE.clear()
        plan = self.scan([{"p": excluded.name, "s": 5, "m": self.mtime}])
        self.assertEqual((plan["upload"], plan["adopted"]), ([[excluded.name, 5]], 0))
        self.assertEqual((plan["deleted"], plan["excluded_kept"]), ([], 0))
        self.assertEqual(backend.prune_excluded(self.job)[1]["removed"], 0)
        self.assertTrue(old.is_file() and excluded.is_file())

    def test_folder_change_warning_distinguishes_overwrites_from_deletions(self):
        self.seed("report.txt")
        code, warning = backend.build_plan(self.job, {"folder": "other", "files": []})
        self.assertEqual(code, 409)
        self.assertEqual(warning["reason"], "folder_mismatch")
        self.assertIn("相对路径", warning["message"])
        self.assertIn("覆盖", warning["message"])

    def test_edited_job_skips_revoked_checkpoint_but_protects_the_next_one(self):
        files = [{"p": "a.txt", "s": 5, "m": self.mtime}]
        for edit in ({"exclude": ["*.tmp"]}, {"dest_sub": "new"}, {"pc_path": r"E:\docs"}):
            with self.subTest(edit=edit):
                old = self.checkpoint(self.scan(files))
                self.assertTrue(backend.job_summary(self.job)["resume_available"])
                self.assertEqual(backend.update_job(self.job["id"], edit)[0], 200)
                self.job = backend.load_jobs()[self.job["id"]]
                backend._RESUME_ID_CACHE.clear()  # Simulate a service restart.
                self.assertFalse(backend.job_summary(self.job)["resume_available"])
                self.assertEqual(backend.resume_status(self.job)[0], 409)
                self.assertEqual(backend.load_resume(self.job)["run_id"], old["run_id"])
                new = self.checkpoint(self.scan(files))
                self.assertNotEqual(old["run_id"], new["run_id"])
                self.assertTrue(backend.job_summary(self.job)["resume_available"])
                code, error = backend.build_plan(self.job, {"folder": "docs", "files": []})
                self.assertEqual((code, error["reason"]), (409, "resume_pending"))
                self.assertEqual(backend.load_resume(self.job)["run_id"], new["run_id"])
                self.scan(files, replace_resume=True)

    def test_rename_preserves_browser_resume_and_repeated_summaries_do_not_reload_plan(self):
        info = self.checkpoint(self.scan([{"p": "a.txt", "s": 5, "m": self.mtime}]), browser=True)
        self.assertEqual(backend.update_job(self.job["id"], {"name": "renamed"})[0], 200)
        self.job = backend.load_jobs()[self.job["id"]]
        backend._RESUME_ID_CACHE.clear()
        with patch.object(backend, "load_resume", wraps=backend.load_resume) as load:
            for _ in range(3):
                self.assertTrue(backend.job_summary(self.job)["resume_available"])
            self.assertLessEqual(load.call_count, 1)
        self.assertEqual(backend.resume_status(self.job)[1]["run_id"], info["run_id"])

    def test_parent_child_conflict_on_create_edit_and_legacy_writes(self):
        original = self.seed("child/report.txt")
        self.assertEqual(backend.create_job({"name": "child", "dest_sub": "backup/child"})[0], 409)
        code, result = backend.create_job({"name": "neighbor", "dest_sub": "backup2/sub"})
        self.assertEqual(code, 200)
        self.assertEqual(backend.create_job({"name": "parent", "dest_sub": "backup2"})[0], 409)
        self.assertEqual(backend.update_job(result["id"], {"dest_sub": "backup/child"})[0], 409)
        plan = self.scan([])
        self.checkpoint(plan)
        jobs = backend.load_jobs()
        jobs[result["id"]]["destination"] = str(original.parent)
        backend.save_jobs(jobs)
        self.assertEqual(self.request("deleted", {"generation": plan["generation"],
                                                 "paths": plan["deleted"], "mode": "del"})[0], 409)
        self.assertEqual(backend.build_plan(jobs[result["id"]], {"folder": "docs", "files": []})[0], 409)
        self.assertEqual(original.read_bytes(), b"hello")

    def test_legacy_shared_destination_blocks_scan_and_pending_writes_until_edited(self):
        original = self.seed("first-PC.txt")
        plan = self.scan([])
        checkpoint = self.checkpoint(plan)
        second = dict(self.job, id="5678abcd", name="other")
        backend.save_jobs({self.job["id"]: self.job, second["id"]: second})
        code, error = self.request("scan", {"folder": "docs", "files": [], "replace_resume": True})
        self.assertEqual(code, 409)
        self.assertIn(second["name"], error["message"])
        self.assertEqual(self.request("resume", method="GET")[0], 409)
        self.assertTrue(Path(backend.resume_path(self.job)).exists())
        self.assertEqual(self.request("deleted", {"paths": plan["deleted"], "mode": "del",
                                                  "generation": plan["generation"]})[0], 409)
        self.assertEqual(original.read_bytes(), b"hello")
        self.assertEqual(backend.job_summary(second)["files"], 0)
        self.assertEqual(backend.update_job(second["id"], {"dest_sub": "separate"})[0], 200)
        code, resumed = self.request("resume", method="GET")
        self.assertEqual(code, 200)
        self.assertEqual(resumed["run_id"], checkpoint["run_id"])
        self.job = backend.load_jobs()[second["id"]]
        self.assertEqual(self.scan([])["deleted"], [])

    def test_latest_source_confirmation_fences_delayed_change_back_to_original(self):
        session = uuid.uuid4().hex
        plan = self.scan([{"p": "a.txt", "s": 5, "m": self.mtime}])
        self.checkpoint(plan)
        with patch.object(backend, "save_jobs", wraps=backend.save_jobs) as save:
            code, out = backend.update_job(self.job["id"], {
                "pc_path": r"D:\docs", "expected_pc_path": r"D:\docs",
                "selection_session": session, "selection_seq": 2})
            self.assertEqual(code, 200, out)
            save.assert_not_called()
        code, out = backend.update_job(self.job["id"], {
            "pc_path": r"E:\docs", "expected_pc_path": r"D:\docs",
            "selection_session": session, "selection_seq": 1})
        self.assertEqual(code, 409, out)
        self.assertEqual(out["reason"], "selection_stale")
        self.assertEqual(backend.load_jobs()[self.job["id"]]["pc_path"], r"D:\docs")
        self.assertEqual(backend._native_generation(self.job), plan["generation"])

    def test_source_conflict_still_fences_older_selection_and_allows_same_sequence_retry(self):
        session = uuid.uuid4().hex
        args = {"pc_path": r"F:\docs", "expected_pc_path": r"C:\old",
                "selection_session": session, "selection_seq": 3}
        self.assertEqual(backend.update_job(self.job["id"], args)[1]["reason"], "source_changed")
        older = dict(args, pc_path=r"E:\docs", expected_pc_path=r"D:\docs", selection_seq=2)
        self.assertEqual(backend.update_job(self.job["id"], older)[0], 409)
        args["expected_pc_path"] = r"D:\docs"
        self.assertEqual(backend.update_job(self.job["id"], args)[0], 200)
        self.assertEqual(backend.load_jobs()[self.job["id"]]["pc_path"], r"F:\docs")

    def test_successfully_read_empty_source_marks_last_file_deleted(self):
        path = self.seed("last.txt")
        plan = self.scan([])
        self.assertEqual(plan["deleted"], ["last.txt"])
        info = self.checkpoint(plan)
        self.assertEqual(backend.tombstone(self.job, plan["deleted"], "del")[0], 200)
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.assertFalse(path.exists())
        self.assertEqual(Path(str(path) + ".del").read_bytes(), b"hello")

    def test_delete_marker_preserves_live_same_size_del_file_and_survives_retry(self):
        source = self.seed("sub/notes", b"first")
        active = self.seed("sub/notes.del", b"other")
        files = [{"p": "sub/notes.del", "s": 5, "m": self.mtime}]
        plan = self.scan(files)
        self.assertEqual((plan["skipped"], plan["deleted"]), (1, ["sub/notes"]))
        info = self.checkpoint(plan)
        args = {"paths": plan["deleted"], "generation": plan["generation"], "mode": "del"}
        code, result = self.request("deleted", args)
        self.assertEqual(code, 200)
        self.assertEqual(active.read_bytes(), b"other")
        self.assertFalse(source.exists())
        archive = result[0]["archive"]
        self.assertRegex(archive, r"^sub/notes\.[0-9a-f]{8}\.del$")
        self.assertEqual((Path(self.job["destination"]) / archive).read_bytes(), b"first")
        self.assertEqual(self.request("deleted", args)[1][0]["status"], "ignored")
        self.assertEqual(len(list(active.parent.iterdir())), 2)
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.assertEqual(self.scan(files)["skipped"], 1)
        self.assertEqual(active.read_bytes(), b"other")

    def test_delete_marker_does_not_overwrite_an_unmanaged_file(self):
        source = self.seed("report")
        protected = source.with_suffix(".del")
        protected.write_bytes(b"private")
        code, result = backend.tombstone(self.job, ["report"])
        self.assertEqual(code, 200)
        self.assertEqual(protected.read_bytes(), b"private")
        self.assertEqual((protected.parent / result[0]["archive"]).read_bytes(), b"hello")

    def test_delete_marker_keeps_only_latest_after_reupload_and_mirror_recovery(self):
        sources = ["sub/plain", "sub/managed", "sub/unmanaged"]
        for rel in sources:
            self.seed(rel, b"first")
        managed = self.seed("sub/managed.del", b"other")
        unmanaged = managed.parent / "unmanaged.del"
        unmanaged.write_bytes(b"saved")
        live = [{"p": "sub/managed.del", "s": 5, "m": self.mtime}]

        def remove_sources():
            plan = self.scan(live)
            self.assertCountEqual(plan["deleted"], sources)
            info = self.checkpoint(plan)
            code, results = backend.tombstone(self.job, plan["deleted"])
            self.assertEqual(code, 200)
            self.assertEqual([r["status"] for r in results], ["renamed"] * len(sources))
            self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
            self.assertEqual(managed.read_bytes(), b"other")
            self.assertEqual(unmanaged.read_bytes(), b"saved")
            return {r["p"]: r.get("archive", r["p"] + ".del") for r in results}

        archives = remove_sources()
        self.assertEqual(archives["sub/plain"], "sub/plain.del")
        root = Path(self.job["destination"])
        for name in archives.values():
            self.assertEqual((root / name).read_bytes(), b"first")
        backend.compact_manifest(self.job)
        Path(backend.manifest_paths(self.job)[0]).unlink()
        for path in Path(backend.runs_dir(self.job)).glob("*"):
            path.unlink()
        backend._MANIFEST_CACHE.clear()
        plan = self.scan(live + [{"p": rel, "s": 5, "m": self.mtime} for rel in sources])
        self.assertCountEqual(plan["upload"], [[rel, 5] for rel in sources])
        info = self.checkpoint(plan)
        for rel in sources:
            self.native(rel, b"again")
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(remove_sources(), archives)
        self.assertEqual(len(list(managed.parent.iterdir())), len(sources) + 2)
        for name in archives.values():
            self.assertEqual((root / name).read_bytes(), b"again")

    def test_delete_marker_without_live_files_survives_direct_delete_and_mirror_recovery(self):
        source = self.seed("notes.txt", b"first")
        archive = source.with_name("notes.txt.del")
        self.assertEqual(backend.tombstone(self.job, ["notes.txt"])[0], 200)
        # No active file remains. The data directory mirror alone must be sufficient.
        backend.compact_manifest(self.job)
        Path(backend.manifest_paths(self.job)[0]).unlink()
        for path in Path(backend.runs_dir(self.job)).glob("*"):
            path.unlink()
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(self.scan([])["deleted"], [])
        self.seed("notes.txt", b"second")
        self.assertEqual(backend.tombstone(self.job, ["notes.txt"], "delete")[0], 200)
        self.assertFalse(source.exists())
        self.assertEqual(archive.read_bytes(), b"first")
        self.seed("notes.txt", b"third")
        self.assertEqual(backend.tombstone(self.job, ["notes.txt"])[0], 200)
        self.assertEqual(list(source.parent.glob("notes.txt*.del")), [archive])
        self.assertEqual(archive.read_bytes(), b"third")

    def test_delete_marker_protects_user_changes_even_with_same_size_and_mtime(self):
        for rel in ("replaced", "edited", "large"):
            with self.subTest(rel=rel):
                prefix = b"x" * (128 * 1024) if rel == "large" else b""
                source = self.seed(rel, prefix + b"first")
                self.assertEqual(backend.tombstone(self.job, [rel])[0], 200)
                archive = source.with_suffix(".del")
                mtime = archive.stat().st_mtime_ns
                if rel == "replaced":
                    source.write_bytes(b"local")
                    os.replace(source, archive)
                else:
                    archive.write_bytes(prefix + b"local")
                os.utime(archive, ns=(mtime, mtime))
                self.seed(rel, b"again")
                backend._MANIFEST_CACHE.clear()
                code, results = backend.tombstone(self.job, [rel])
                self.assertEqual(code, 200)
                self.assertEqual(archive.read_bytes(), prefix + b"local")
                self.assertEqual((source.parent / results[0]["archive"]).read_bytes(), b"again")

    def test_delete_marker_cannot_be_adopted_as_a_new_pc_file_with_same_metadata(self):
        source = self.seed("notes", b"first")
        self.assertEqual(backend.tombstone(self.job, ["notes"])[0], 200)
        self.seed("notes", b"again")
        plan = self.scan([{"p": "notes.del", "s": 5, "m": self.mtime}])
        self.assertEqual((plan["adopted"], plan["upload"]), (0, [["notes.del", 5]]))
        info = self.checkpoint(plan)
        self.assertEqual(plan["deleted"], ["notes"])
        code, results = backend.tombstone(self.job, plan["deleted"])
        self.assertEqual(code, 200)
        self.native("notes.del", b"other")
        self.assertEqual(source.with_suffix(".del").read_bytes(), b"other")
        self.assertEqual((source.parent / results[0]["archive"]).read_bytes(), b"again")
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")

    def check_delete_marker_collision(self, rel, *, previous=True, browser=False):
        root = self.seed("notes", b"first").parent
        if previous:
            plan = self.scan([])
            info = self.checkpoint(plan)
            self.assertEqual(backend.tombstone(self.job, plan["deleted"])[0], 200)
            self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
            self.assertEqual((root / "notes.del").read_bytes(), b"first")

        files = [{"p": rel, "s": 5, "m": self.mtime}]
        plan = self.scan(files)
        self.assertEqual(plan["deleted"], [] if previous else ["notes"])
        self.assertEqual(plan["upload"], [[rel, 5]])
        info = self.checkpoint(plan, browser=browser)
        backend._SCAN_STATE.clear()
        backend._MANIFEST_CACHE.clear()
        backend._RESUME_ID_CACHE.clear()
        resumed = backend.resume_status(self.job)[1]["plan"]
        if resumed["deleted"]:
            self.assertEqual(backend.tombstone(self.job, resumed["deleted"])[0], 200)
        if resumed["type_archives"]:
            self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"])[0], 200)
        if browser:
            self.assertEqual(backend.put_chunk(self.job, rel, 0, b"other")[0], 200)
            self.assertEqual(backend.commit_file(self.job, rel, 5, self.mtime)[0], 200)
        else:
            self.assertEqual(self.request("mkdirs", {"paths": [rel], "generation": info["generation"]})[0], 200)
            self.native(rel, b"other")
        if resumed["type_archives"]:
            backend._MANIFEST_CACHE.clear()
            self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"]), (200, {"archived": 0}))
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.assertEqual((root / rel).read_bytes(), b"other")
        archives = list(root.glob("notes.*.del"))
        self.assertEqual([p.read_bytes() for p in archives], [b"first"])

        # The next deletion must replace the relocated archive, not the PC file.
        backend._MANIFEST_CACHE.clear()
        self.seed("notes", b"again")
        plan = self.scan(files)
        self.assertEqual((plan["deleted"], plan["skipped"]), (["notes"], 1))
        info = self.checkpoint(plan)
        self.assertEqual(backend.tombstone(self.job, plan["deleted"])[0], 200)
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.assertEqual(list(root.glob("notes.*.del")), archives)
        self.assertEqual(archives[0].read_bytes(), b"again")
        self.assertEqual((root / rel).read_bytes(), b"other")

    def test_delete_marker_moves_aside_for_later_native_file(self):
        self.check_delete_marker_collision("notes.del")

    def test_delete_marker_moves_aside_for_later_browser_file(self):
        self.check_delete_marker_collision("notes.del", browser=True)

    def test_delete_marker_moves_aside_for_later_directory(self):
        self.check_delete_marker_collision("notes.del/hello")

    def test_delete_marker_reserves_pending_directory_after_restart(self):
        self.check_delete_marker_collision("notes.del/hello", previous=False)

    def test_delete_marker_repeated_deletion_frees_directory_and_keeps_only_latest(self):
        root = self.seed("notes", b"first").parent
        self.assertEqual(backend.tombstone(self.job, ["notes"])[0], 200)
        self.seed("notes", b"again")
        rel = "notes.del/sub/file"
        plan = self.scan([{"p": rel, "s": 5, "m": self.mtime}])
        info = self.checkpoint(plan, browser=True)
        archive = root / plan["type_archives"]["notes.del"]
        self.assertEqual(backend.tombstone(self.job, plan["deleted"])[0], 200)
        self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"]), (200, {"archived": 0}))
        self.assertEqual(backend.put_chunk(self.job, rel, 0, b"other")[0], 200)
        self.assertEqual(backend.commit_file(self.job, rel, 5, self.mtime)[0], 200)
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.assertEqual(list(root.glob("notes.*.del")), [archive])
        self.assertEqual((archive.read_bytes(), (root / rel).read_bytes()), (b"again", b"other"))

    def test_delete_marker_recovers_rename_before_journal_without_dropping_live_source(self):
        source = self.seed("notes", b"first")
        self.assertEqual(backend.tombstone(self.job, ["notes"])[0], 200)
        self.seed("notes", b"again")
        files = [{"p": p, "s": 5, "m": self.mtime} for p in ("notes", "notes.del")]
        plan = self.scan(files)
        info = self.checkpoint(plan)
        archive = source.parent / plan["type_archives"]["notes.del"]
        self.assertEqual(source.with_suffix(".del").read_bytes(), b"first")
        with patch.object(backend, "_run_append", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                backend.prepare_type_conflicts(self.job, info["run_id"])
        self.assertEqual(archive.read_bytes(), b"first")
        backend._MANIFEST_CACHE.clear()
        backend._SCAN_STATE.clear()
        self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"]), (200, {"archived": 0}))
        self.native("notes.del", b"other")
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(self.scan(files)["skipped"], 2)
        self.assertEqual(source.read_bytes(), b"again")
        self.assertEqual(list(source.parent.glob("notes.*.del")), [archive])
        self.assertEqual(backend.load_manifest(self.job)["delete_archives"]["notes"]["path"], archive.name)

    def test_delete_marker_cannot_be_overwritten_by_unprepared_uploads(self):
        source = self.seed("notes", b"first")
        self.assertEqual(backend.tombstone(self.job, ["notes"])[0], 200)
        plan = self.scan([{"p": "notes.del", "s": 5, "m": self.mtime}])
        plan["type_archives"] = {}  # A checkpoint saved before archive migration was supported.
        self.checkpoint(plan)
        upload = self.native("notes.del", finish=False)
        stage = Path(backend.USER_DATA_ROOT) / ".temp_upload_dir" / upload["ready_name"]
        stage.write_bytes(b"other")
        code, _ = backend.finalize_native_upload(self.job, {"p": "notes.del", "token": upload["token"]})
        self.assertEqual(code, 409)
        self.assertEqual(backend.put_chunk(self.job, "notes.del", 0, b"other")[0], 200)
        self.assertEqual(backend.commit_file(self.job, "notes.del", 5, self.mtime)[0], 409)
        self.assertEqual(source.with_suffix(".del").read_bytes(), b"first")

    def test_delete_marker_rejects_modified_archive_or_occupied_migration_target(self):
        source = self.seed("notes", b"first")
        self.assertEqual(backend.tombstone(self.job, ["notes"])[0], 200)
        plan = self.scan([{"p": "notes.del", "s": 5, "m": self.mtime}])
        info = self.checkpoint(plan)
        marker = source.with_suffix(".del")
        target = source.parent / plan["type_archives"]["notes.del"]
        target.write_bytes(b"local")
        self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"])[0], 409)
        self.assertEqual((marker.read_bytes(), target.read_bytes()), (b"first", b"local"))
        target.unlink()
        marker.write_bytes(b"saved")
        os.utime(marker, ns=(self.mtime * 1000000, self.mtime * 1000000))
        self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"])[0], 409)
        self.assertEqual(marker.read_bytes(), b"saved")
        self.assertFalse(target.exists())

    def test_delete_marker_reserves_a_pending_upload_before_renaming(self):
        source = self.seed("report", b"first")
        plan = self.scan([{"p": "report.del", "s": 5, "m": self.mtime}])
        self.assertEqual((plan["deleted"], plan["upload"]), (["report"], [["report.del", 5]]))
        info = self.checkpoint(plan)
        # Restart between checkpoint and the first deletion batch.
        backend._SCAN_STATE.clear()
        backend._MANIFEST_CACHE.clear()
        backend._RESUME_ID_CACHE.clear()
        code, results = self.request("deleted", {
            "paths": plan["deleted"], "generation": info["generation"], "mode": "del"})
        self.assertEqual(code, 200)
        self.native("report.del", b"other")
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.assertEqual(source.with_suffix(".del").read_bytes(), b"other")
        archive = source.parent / results[0].get("archive", "report.del")
        self.assertEqual(archive.read_bytes(), b"first")

    def set_excludes(self, patterns):
        code, result = backend.update_job(self.job["id"], {"exclude": patterns})
        self.assertEqual(code, 200, result)
        self.job = backend.load_jobs()[self.job["id"]]

    def test_unexcluded_files_require_upload_without_disabling_unrelated_adoption(self):
        kept = [self.seed("old%d.tmp" % i, b"first") for i in (0, 2, 1500, 2000)]
        self.set_excludes(["*.tmp"])
        info = self.checkpoint(self.scan([]))
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.set_excludes([])
        existing = Path(self.job["destination"]) / "new.txt"
        existing.write_bytes(b"other")
        os.utime(existing, (self.mtime / 1000, self.mtime / 1000))
        files = [{"p": p.name, "s": 5, "m": self.mtime + delta}
                 for p, delta in zip(kept + [existing], (0, 2, 1500, 2000, 1500))]
        backend._MANIFEST_CACHE.clear()
        plan = self.scan(files)
        self.assertEqual((plan["adopted"], plan["deleted"]), (1, []))
        self.assertEqual({p for p, _ in plan["upload"]}, {p.name for p in kept})
        info = self.checkpoint(plan, prune=True)
        for file in files[:-1]:
            self.native(file["p"], b"after", file["m"])
        self.assertEqual(backend.finish_run(self.job, self.stats(info, prune_excluded=True))[1]["status"], "ok")
        self.assertTrue(all(p.read_bytes() == b"after" for p in kept))
        self.assertEqual(existing.read_bytes(), b"other")
        self.assertEqual(self.scan(files)["skipped"], len(files))

    def test_directory_globs_keep_matches_out_of_deletions(self):
        for name in ("sub/build-release/a", "tmp8/b", "x/[tmp]1/c", "normal/d"):
            self.seed(name)
        self.set_excludes(["build*/", "tmp?/", "[tmp]?/"])
        plan = self.scan([])
        self.assertEqual(plan["deleted"], ["normal/d"])
        self.assertEqual(plan["excluded_kept"], 3)
        for name in ("sub/build-release", "tmp88/b", "m1/c", "BUILD-release/a"):
            self.assertFalse(backend._match_excludes(name, self.job["exclude"]))

    def test_excluded_file_blocking_directory_moves_once_and_remains_prunable(self):
        old = self.seed("cache", b"old")
        self.set_excludes(["cache"])
        info = self.checkpoint(self.scan([]))
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.set_excludes([])
        files = [{"p": rel, "s": 3, "m": self.mtime} for rel in ("cache/a", "cache/sub/b")]
        plan = self.scan(files)
        self.assertEqual((plan["deleted"], list(plan["type_archives"])), ([], ["cache"]))
        archive = plan["type_archives"]["cache"]
        self.assertEqual(old.read_bytes(), b"old")
        info = self.checkpoint(plan, prune=True)
        with patch.object(backend, "_run_append", side_effect=OSError("journal unavailable")):
            with self.assertRaises(OSError):
                backend.prepare_type_conflicts(self.job, info["run_id"])
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"]), (200, {"archived": 0}))
        archived = old.parent / archive
        self.assertEqual(archived.read_bytes(), b"old")
        self.assertEqual(backend.load_manifest(self.job)["excluded"], [archive])
        self.assertEqual(backend.mkdirs_for_job(self.job, [f["p"] for f in files])[0], 200)
        for f in files:
            self.native(f["p"], b"new")
        self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"]), (200, {"archived": 0}))
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(backend.load_manifest(self.job)["excluded"], [archive])
        self.assertEqual(backend.finish_run(self.job, self.stats(info, prune_excluded=True))[1]["status"], "ok")
        self.assertFalse(archived.exists())
        self.assertEqual((old / "a").read_bytes(), b"new")
        self.assertEqual((old / "sub/b").read_bytes(), b"new")

    def test_excluded_file_can_become_directory_with_rule_still_active(self):
        old = self.seed("cache", b"old")
        self.set_excludes(["cache"])
        info = self.checkpoint(self.scan([]))
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        plan = self.scan([{"p": "cache/data", "s": 5, "m": self.mtime}])
        info = self.checkpoint(plan)
        self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"]), (200, {"archived": 1}))
        self.native("cache/data")
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        backend._MANIFEST_CACHE.clear()
        archive = plan["type_archives"]["cache"]
        self.assertEqual(backend.load_manifest(self.job)["excluded"], [archive])
        self.assertEqual((old.parent / archive).read_bytes(), b"old")
        self.assertEqual((old / "data").read_bytes(), b"hello")

    def test_revoked_native_upload_is_collectible_after_exclusion_but_not_on_cancel(self):
        files = [{"p": "movie.bin", "s": 8, "m": self.mtime}]
        plan = self.scan(files)
        info = self.checkpoint(plan)
        upload = self.native("movie.bin", b"original", finish=False)
        temp = Path(backend.USER_DATA_ROOT) / ".temp_upload_dir" / upload["temp_name"]
        temp.write_bytes(b"part")
        self.assertEqual(backend.finish_run(self.job, self.stats(info, cancelled=True))[1]["status"], "cancelled")
        self.assertEqual(backend.cleanup_native_uploads(time.time() + 9 * 86400), 0)
        self.assertTrue(temp.exists())
        self.set_excludes(["*.bin"])
        again = self.checkpoint(self.scan([]))
        self.assertEqual(backend.finish_run(self.job, self.stats(again))[1]["status"], "ok")
        self.assertEqual(backend.finalize_native_upload(self.job, {"p": "movie.bin", "token": upload["token"]})[0], 409)
        self.assertEqual(backend.cleanup_native_uploads(time.time() + 6 * 86400), 0)
        self.assertTrue(temp.exists())
        self.assertEqual(backend.cleanup_native_uploads(time.time() + 8 * 86400), 1)
        self.assertFalse(temp.exists())

    def test_native_retirement_retries_if_ledger_write_fails(self):
        self.checkpoint(self.scan([{"p": "old", "s": 5, "m": self.mtime}]))
        upload = self.native("old", finish=False)
        stage = Path(backend.USER_DATA_ROOT) / ".temp_upload_dir" / upload["temp_name"]
        stage.write_bytes(b"part")
        self.scan([], replace_resume=True)
        later = time.time() + 8 * 86400
        receipt = Path(backend._native_record_path(self.job, "old"))
        with patch.object(backend, "_save_json", side_effect=OSError("ledger unavailable")) as save:
            self.assertEqual(backend.cleanup_native_uploads(later), 0)
            self.assertIn("native-retired", save.call_args[0][0])
        self.assertEqual(stage.read_bytes(), b"part")
        self.assertTrue(receipt.is_file())
        self.assertEqual(backend.cleanup_native_uploads(later), 1)
        self.assertFalse(receipt.exists())
        self.assertFalse(stage.exists())

    def test_rescan_without_abandoned_file_preserves_new_upload_and_backup(self):
        kept = self.seed("keep")
        files = [{"p": rel, "s": 5, "m": self.mtime} for rel in ("keep", "old")]
        self.checkpoint(self.scan(files))
        old = self.native("old", finish=False)
        stage = Path(backend.USER_DATA_ROOT) / ".temp_upload_dir"
        (stage / old["ready_name"]).write_bytes(b"hello")
        new = self.scan([files[0], dict(files[1], p="new")], replace_resume=True)
        self.checkpoint(new)
        current = self.native("new", finish=False)
        (stage / current["ready_name"]).write_bytes(b"world")
        self.assertEqual(backend.cleanup_native_uploads(time.time() + 8 * 86400), 1)
        self.assertFalse((stage / old["ready_name"]).exists())
        self.assertEqual((stage / current["ready_name"]).read_bytes(), b"world")
        self.assertEqual(kept.read_bytes(), b"hello")
        self.assertEqual(backend.finalize_native_upload(self.job, {"p": "new", "token": current["token"]})[0], 200)

    def test_all_source_files_excluded_can_still_be_cleaned(self):
        path = self.seed("old.tmp")
        self.job["exclude"] = ["*.tmp"]
        backend.save_jobs({self.job["id"]: self.job})
        plan = self.scan([])
        self.assertEqual(plan["deleted"], [])
        self.assertEqual(plan["excluded_kept"], 1)
        info = self.checkpoint(plan, prune=True)
        self.assertEqual(backend.finish_run(self.job, self.stats(info, prune_excluded=True))[1]["status"], "ok")
        self.assertFalse(path.exists())

    def test_bracket_exclusions_keep_matching_files_out_of_both_deletion_modes(self):
        path = self.seed("sub/[draft]note.txt")
        ordinary = self.seed("sub/done.txt")
        self.job["exclude"] = ["[draft]*"]
        backend.save_jobs({self.job["id"]: self.job})
        plan = self.scan([{"p": "sub/done.txt", "s": 5, "m": self.mtime}])
        self.assertEqual(plan["deleted"], [])
        self.assertEqual(plan["excluded_kept"], 1)
        self.assertEqual(plan["skipped"], 1)
        for mode in ("del", "delete"):
            code, results = backend.tombstone(self.job, ["sub/[draft]note.txt"], mode)
            self.assertEqual((code, results[0]["status"]), (200, "ignored"))
            self.assertEqual(path.read_bytes(), b"hello")
        self.assertEqual(ordinary.read_bytes(), b"hello")

    def test_excludes_match_literal_brackets_and_keep_wildcards_and_directory_rules(self):
        for pattern, path, expected in (
            ("[draft]*", "sub/[draft]a.txt", True), ("[draft]*", "sub/abc.txt", False),
            ("docs/[01]?.*", "docs/[01]a.md", True), ("docs/[01]?.*", "docs/0a.md", False),
            ("[tmp]/", "data/[tmp]/a", True), ("*.tmp", "data/X.TMP", False),
            ("node_modules/", "src/node_modules/index.js", True),
        ):
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(backend._match_excludes(path, [pattern]), expected)

    def test_browser_cancel_reopen_preserves_plan_and_partial_bytes(self):
        plan = self.scan([{"p": "a.txt", "s": 5, "m": self.mtime}])
        info = self.checkpoint(plan, browser=True)
        backend.put_chunk(self.job, "a.txt", 0, b"he", expected_generation=plan["generation"])
        self.assertEqual(backend.finish_run(self.job, self.stats(info, cancelled=True))[1]["status"], "cancelled")
        backend._RESUME_ID_CACHE.clear()
        code, reopened = backend.resume_status(self.job)
        self.assertEqual(code, 200)
        self.assertEqual(reopened["source_kind"], "browser")
        self.assertEqual(reopened["run_id"], info["run_id"])
        self.assertEqual(backend.part_size(self.job, "a.txt")[1]["size"], 2)
        backend.put_chunk(self.job, "a.txt", 2, b"llo", expected_generation=plan["generation"])
        self.assertEqual(backend.commit_file(self.job, "a.txt", 5, self.mtime)[0], 200)
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.assertEqual((Path(self.job["destination"]) / "a.txt").read_bytes(), b"hello")

    def test_source_switch_archives_blocking_file_before_native_mkdirs(self):
        old = self.seed("assets", b"old")
        kept = self.seed("assets-old")
        existing = old.with_suffix(".del")
        existing.write_bytes(b"earlier")
        code, out = backend.update_job(self.job["id"], {
            "pc_path": r"E:\docs", "expected_pc_path": r"D:\docs", "reset_source_manifest": True})
        self.assertEqual(code, 200, out)
        self.job = backend.load_jobs()[self.job["id"]]
        files = [{"p": rel, "s": 5, "m": self.mtime}
                 for rel in ("assets/js/main.js", "assets/logo.png", "other.txt")]
        plan = self.scan(files)
        self.assertEqual(plan["deleted"], [])
        self.assertEqual(set(plan["type_archives"]), {"assets"})
        info = self.checkpoint(plan)
        self.assertEqual(old.read_bytes(), b"old", "planning must not move files")
        args = {"run_id": info["run_id"], "generation": plan["generation"]}
        self.assertEqual(self.request("prepare-paths", args), (200, {"archived": 1}))
        archive = old.parent / plan["type_archives"]["assets"]
        self.assertEqual(archive.read_bytes(), b"old")
        paths = [item["p"] for item in files]
        self.assertEqual(self.request("mkdirs", {"paths": paths, "generation": plan["generation"]})[0], 200)
        self.native(paths[0])
        backend._MANIFEST_CACHE.clear()
        resumed = backend.resume_status(self.job)[1]["plan"]
        self.assertEqual(resumed["type_archives"], plan["type_archives"])
        self.assertEqual(resumed["previous_uploaded"], 1)
        self.assertEqual(self.request("prepare-paths", args), (200, {"archived": 0}))
        for rel in paths[1:]:
            self.native(rel)
        self.assertEqual(backend.finish_run(self.job, self.stats(info, uploaded=3))[1]["status"], "ok")
        for rel in paths:
            self.assertEqual((old.parent / rel).read_bytes(), b"hello")
        self.assertEqual((archive.read_bytes(), existing.read_bytes(), kept.read_bytes()),
                         (b"old", b"earlier", b"hello"))
        again = self.scan(files)
        self.assertEqual((again["skipped"], again["type_archives"], again["deleted"]), (3, {}, []))

    def test_source_switch_archives_excluded_file_for_browser_chunks(self):
        old = self.seed("docs/assets", b"retained")
        backend.manifest_exclude(self.job, ["docs/assets"])
        rel = "docs/assets/a.txt"
        files = [{"p": rel, "s": 5, "m": self.mtime}]
        plan = self.scan(files, folder="other", confirm=True)
        self.assertEqual((plan["deleted"], plan["excluded_kept"]), ([], 0))
        self.assertEqual(set(plan["type_archives"]), {"docs/assets"})
        info = self.checkpoint(plan, browser=True, prune=True)
        args = {"run_id": info["run_id"], "generation": plan["generation"]}
        archive = Path(self.job["destination"]) / plan["type_archives"]["docs/assets"]
        archive.write_bytes(b"occupied")
        self.assertEqual(self.request("prepare-paths", args)[0], 409)
        self.assertEqual((old.read_bytes(), archive.read_bytes()), (b"retained", b"occupied"))
        archive.unlink()
        self.assertEqual(self.request("prepare-paths", args)[0], 200)
        self.assertEqual(self.request("prepare-paths", args), (200, {"archived": 0}))
        route = "data?path=docs%2Fassets%2Fa.txt&offset=0&generation=" + plan["generation"]
        self.assertEqual(self.request(route, b"hello", "PUT")[0], 200)
        self.assertEqual(self.request("commit", dict(files[0], generation=plan["generation"]))[0], 200)
        stats = self.stats(info, uploaded=1, prune_excluded=True)
        self.assertEqual(backend.finish_run(self.job, stats)[1]["status"], "ok")
        self.assertEqual((old / "a.txt").read_bytes(), b"hello")
        self.assertEqual(archive.read_bytes(), b"retained")

    def test_source_switch_does_not_archive_unmanaged_parent_files(self):
        managed = self.seed("assets")
        unrelated = managed.with_name("local")
        unrelated.write_bytes(b"unmanaged")
        files = [{"p": rel, "s": 5, "m": self.mtime} for rel in ("assets/a", "local/b")]
        plan = self.scan(files, folder="other", confirm=True)
        self.assertEqual(set(plan["type_archives"]), {"assets"})
        info = self.checkpoint(plan, browser=True)
        self.assertEqual(backend.prepare_type_conflicts(self.job, info["run_id"])[0], 200)
        self.assertEqual(unrelated.read_bytes(), b"unmanaged")

    def test_directory_to_file_preserves_old_backup_and_retries_preparation(self):
        self.seed("foo/bar.txt", b"old backup")
        plan = self.scan([{"p": "foo", "s": 5, "m": self.mtime + 1000}])
        info = self.checkpoint(plan)
        backend.tombstone(self.job, plan["deleted"], "del")
        args = {"run_id": info["run_id"], "generation": plan["generation"]}
        code, out = self.request("prepare-paths", args)
        self.assertEqual(code, 200, out)
        archive = plan["type_archives"]["foo"]
        self.assertEqual((Path(self.job["destination"]) / archive / "bar.txt.del").read_bytes(), b"old backup")
        self.native("foo", b"world", self.mtime + 1000)
        self.assertEqual(self.request("prepare-paths", args)[0], 200, "a lost ACK must be safe to retry")
        self.assertEqual(backend.finish_run(self.job, self.stats(info))[1]["status"], "ok")
        self.assertEqual((Path(self.job["destination"]) / "foo").read_bytes(), b"world")

    def test_type_archive_preserves_existing_del_and_excluded_cleanup(self):
        self.seed("foo/bar.txt")
        self.seed("foo/ignored.tmp")
        backend.manifest_exclude(self.job, ["foo/ignored.tmp"])
        existing = Path(self.job["destination"]) / "foo.del"
        existing.write_bytes(b"previous retained backup")
        plan = self.scan([{"p": "foo", "s": 5, "m": self.mtime + 1000}])
        info = self.checkpoint(plan, prune=True)
        backend.tombstone(self.job, plan["deleted"], "del")
        args = {"run_id": info["run_id"], "generation": plan["generation"]}
        code, out = self.request("prepare-paths", args)
        self.assertEqual(code, 200, out)
        archive = plan["type_archives"]["foo"]
        self.assertEqual(backend.load_manifest(self.job)["excluded"], [archive + "/ignored.tmp"])
        self.native("foo", b"world", self.mtime + 1000)
        self.assertEqual(backend.finish_run(self.job, self.stats(info, prune_excluded=True))[1]["status"], "ok")
        self.assertEqual(existing.read_bytes(), b"previous retained backup")
        self.assertFalse((Path(self.job["destination"]) / archive / "ignored.tmp").exists())

    def test_cleanup_failure_retains_retry_paths_and_never_reports_success(self):
        self.seed("kept.txt")
        target = self.seed("old.tmp")
        backend.manifest_exclude(self.job, ["old.tmp"])
        plan = self.scan([{"p": "kept.txt", "s": 5, "m": self.mtime}])
        info = self.checkpoint(plan, prune=True)
        stats = self.stats(info, prune_excluded=True)
        original = backend.os.remove
        def fail(path):
            if os.fspath(path) == str(target):
                raise OSError("temporarily unable to delete")
            return original(path)
        with patch.object(backend.os, "remove", side_effect=fail):
            with self.assertRaises(OSError):
                backend.finish_run(self.job, stats)
        self.assertEqual(backend.load_manifest(self.job)["excluded"], ["old.tmp"])
        self.assertTrue(Path(backend.resume_path(self.job)).exists())
        self.assertEqual(backend.finish_run(self.job, stats)[1]["status"], "ok")
        self.assertFalse(target.exists())
        self.assertEqual(len(backend.load_history()), 1)

    def test_normal_native_modification_does_not_write_empty_retirement_records(self):
        self.native("a.txt")
        original = backend._save_json
        writes = []
        def track(path, value):
            writes.append(os.fspath(path))
            return original(path, value)
        with patch.object(backend, "_save_json", side_effect=track):
            self.native("a.txt", mtime=self.mtime + 1000, finish=False)
        self.assertFalse(any("native-retired" in path for path in writes), writes)
        self.assertEqual(len(writes), 1)

    def test_late_source_patch_cannot_override_a_newer_selection(self):
        original = self.job["pc_path"]
        self.assertEqual(backend.update_job(self.job["id"], {
            "pc_path": r"E:\docs", "expected_pc_path": original})[0], 200)
        code, out = backend.update_job(self.job["id"], {
            "pc_path": r"F:\docs", "expected_pc_path": original})
        self.assertEqual(code, 409)
        self.assertEqual(out["reason"], "source_changed")
        self.assertEqual(backend.load_jobs()[self.job["id"]]["pc_path"], r"E:\docs")

    def test_empty_source_still_uses_the_existing_mass_deletion_confirmation(self):
        for n in range(10):
            self.seed("%d.txt" % n)
        code, out = backend.build_plan(self.job, {"folder": "docs", "files": []})
        self.assertEqual(code, 409)
        self.assertEqual(out["reason"], "deleted_ratio")
        self.assertEqual(len(self.scan([], force=True)["deleted"]), 10)

    def test_type_preparation_recovers_a_rename_before_journal_failure(self):
        self.seed("foo/bar.txt")
        self.seed("foo/ignored.tmp")
        backend.manifest_exclude(self.job, ["foo/ignored.tmp"])
        plan = self.scan([{"p": "foo", "s": 5, "m": self.mtime + 1000}])
        info = self.checkpoint(plan)
        backend.tombstone(self.job, plan["deleted"], "del")
        args = {"run_id": info["run_id"], "generation": plan["generation"]}
        original = backend._run_append
        def fail(job, lines):
            if any(line["op"] == "excl_move" for line in lines):
                raise OSError("temporary journal failure")
            return original(job, lines)
        with patch.object(backend, "_run_append", side_effect=fail):
            self.assertEqual(self.request("prepare-paths", args)[0], 500)
        self.assertEqual(backend.load_manifest(self.job)["excluded"], ["foo/ignored.tmp"])
        self.assertEqual(self.request("prepare-paths", args)[0], 200)
        archived = plan["type_archives"]["foo"] + "/ignored.tmp"
        backend._MANIFEST_CACHE.clear()
        self.assertEqual(backend.load_manifest(self.job)["excluded"], [archived])
        self.assertEqual((Path(self.job["destination"]) / archived).read_bytes(), b"hello")

    def test_browser_http_scan_cancel_reopen_retry_commit_and_finish(self):
        code, out = self.request("scan", {"folder": "docs", "files": [{"p": "a.txt", "s": 5, "m": self.mtime}]})
        self.assertEqual(code, 200, out)
        def poll(route):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                code, result = self.request(route, method="GET")
                self.assertEqual(code, 200, result)
                if result["phase"] == "done":
                    return result
                time.sleep(.001)
            self.fail("operation did not settle: " + route)
        plan = poll("scan-status")["plan"]
        code, info = self.request("resume", {"generation": plan["generation"], "scan_id": plan["scan_id"],
                                            "source_kind": "browser", "source_path": "", "del_mode": "del"})
        self.assertEqual(code, 200, info)
        suffix = "&generation=" + plan["generation"]
        self.assertEqual(self.request("data?path=a.txt&offset=0" + suffix, b"he", "PUT")[0], 200)
        cancelled = self.stats(info, cancelled=True, **{"async": True})
        self.assertEqual(self.request("finish", cancelled)[0], 200)
        self.assertEqual(poll("finish-status?request_id=" + cancelled["request_id"])["result"]["status"], "cancelled")
        reopened = poll("resume?async=1&request_id=" + uuid.uuid4().hex)["result"]
        self.assertEqual(reopened["run_id"], info["run_id"])
        self.assertEqual(self.request("part?path=a.txt" + suffix, method="GET")[1]["size"], 2)
        for _ in range(2):
            self.assertEqual(self.request("data?path=a.txt&offset=2" + suffix, b"llo", "PUT")[0], 200)
        self.assertEqual(self.request("commit", {"p": "a.txt", "s": 5, "m": self.mtime, "generation": plan["generation"]})[0], 200)
        completed = self.stats(info, uploaded=1, **{"async": True})
        self.assertEqual(self.request("finish", completed)[0], 200)
        self.assertEqual(poll("finish-status?request_id=" + completed["request_id"])["result"]["status"], "ok")
        with urlopen("http://127.0.0.1:%d/api/jobs/%s/download?path=a.txt" % (self.server.server_port, self.job["id"]), timeout=2) as stream:
            self.assertEqual(stream.read(), b"hello")


if __name__ == "__main__":
    unittest.main()
