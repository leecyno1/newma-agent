import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import linked
from server import Server
from workspace import Workspace, uid

CSV = "sample,score\nA,4\nB,8\nA,4\nC,"


class PlatformTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.ws = Workspace(self.root)
        self.addCleanup(lambda: self.ws.close())
        self.project = self.call("project", name="Lab")["project"]
        self.agent = self.call("agent", name="Stats", engine="profile")["agent"]

    def call(self, action, **fields):
        return self.ws.handle({"project": getattr(self, "project", ""), "action": action, **fields})

    def send(self, prompt=CSV, **fields):
        return self.call("dispatch", **{"prompt": prompt, "agents": [self.agent],
                                        "request": uid(), **fields})["job"]

    def wait(self, key, status="pending"):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.call("detail", id=key)
            if job["status"] == status:
                return job
            time.sleep(.01)
        self.fail(f"Expected {status}, got {job['status']} {job['error']}")

    def decision(self, job):
        return {field: job[field] for field in ("id", "filename", "digest", "decision")}

    def restart(self):
        self.ws.close()
        self.ws = Workspace(self.root)

    def test_csv_and_bound_approval(self):
        audit = self.call("agent", name="Quality", engine="audit")["agent"]
        first = self.send(agents=[self.agent, audit])
        second = self.call("state")["jobs"][0]["id"]
        one, two = self.wait(first), self.wait(second)
        self.assertIn("合计 16", one["output"])
        self.assertIn("完全重复 1", two["output"])
        self.assertEqual(list((self.root / self.project).iterdir()), [])
        decision = self.decision(one)
        for field in decision:
            with self.assertRaises(ValueError):
                self.call("approve", **{**decision, field: two[field]})
        self.call("approve", **decision)
        self.call("reject", **self.decision(two))
        self.restart()
        self.assertEqual(self.call("read", id=first)["content"], one["output"])
        self.assertEqual(self.call("detail", id=second)["status"], "rejected")
        for job in (one, two):
            with self.assertRaises(ValueError):
                self.call("approve", **self.decision(job))
        self.assertEqual(len(list((self.root / self.project).iterdir())), 1)

    def test_atomic_cross_project_rejection(self):
        other = self.call("project", name="Other")["project"]
        foreign = self.call("agent", project=other, name="Stats", engine="audit")["agent"]
        with self.assertRaises(ValueError):
            self.send(agents=[self.agent, foreign])
        self.assertEqual(self.call("state")["jobs"], [])
        job = self.wait(self.send())
        for action in ("read", "cancel", "detail", "approve"):
            with self.assertRaises(ValueError):
                self.call(action, project=other, **self.decision(job))
        self.assertEqual(self.call("state", project=other)["jobs"], [])

    def test_failed_retry_keeps_original_snapshot_and_deduplicates(self):
        request = uid()
        key = self.send("bad csv", request=request)
        self.assertEqual(key, self.send("bad csv", request=request))
        self.wait(key, "failed")
        self.call("agent", id=self.agent, name="Renamed", engine="audit")
        retry = self.call("retry", id=key, request=uid())
        self.assertEqual(self.call("retry", id=key, request=uid()), retry)
        self.assertEqual(self.wait(retry["job"], "failed")["name"], "Renamed")
        self.assertEqual(self.wait(key, "failed")["name"], "Stats")
        self.assertEqual(len(self.call("state")["jobs"]), 2)

    def test_concurrent_isolated_workers_and_cancel(self):
        barrier = threading.Barrier(3, timeout=4)
        folders = set()
        released = threading.Event()

        def worker(job, folder, emit, stop):
            folders.add(folder)
            barrier.wait()
            released.wait(4)
            emit(job["name"])

        with patch("agents.run", worker):
            audit = self.call("agent", name="QA", engine="audit")["agent"]
            key = self.send(agents=[self.agent, audit])
            barrier.wait()
            other = self.call("state")["jobs"][0]["id"]
            self.call("cancel", id=key)
            released.set()
            self.assertEqual(self.wait(other)["output"], "QA")
        self.restart()
        self.assertEqual(len(folders), 2)
        self.assertFalse(any(Path(p).exists() for p in folders))
        self.assertEqual(self.wait(key, "canceled")["output"], "")

    def test_no_clobber_and_changed_file(self):
        job = self.wait(self.send())
        path = self.ws.destination(job)
        path.write_text("previous")
        self.call("approve", **self.decision(job))
        self.assertEqual(path.read_text(), "previous")
        self.assertRaises(ValueError, self.call, "approve", **self.decision(job))
        path.unlink()
        self.call("approve", **self.decision(self.wait(job["id"])))
        path.write_text("changed")
        self.assertRaises(ValueError, self.call, "read", id=job["id"])
        self.assertRaises(ValueError, self.send, parent=job["id"])

    def test_reconcile_crash_points(self):
        before, after, midway = [self.wait(self.send()) for _ in range(3)]
        self.ws.destination(after).write_text(after["output"])
        with self.ws.db:
            self.ws.db.execute("UPDATE jobs SET status='saving',decision=NULL")
            self.ws.db.execute("UPDATE jobs SET status='running' WHERE id=?", (midway["id"],))
        # Simulate a process lost after the durable state transitions.
        self.ws.db.close()
        self.ws.owner.close()
        self.ws.pool.shutdown()
        self.ws = Workspace(self.root)
        self.assertEqual(self.call("detail", id=midway["id"])["status"], "interrupted")
        self.assertEqual(self.call("detail", id=before["id"])["status"], "pending")
        self.assertFalse(self.ws.destination(before).exists())
        self.assertEqual(self.call("read", id=after["id"])["content"], after["output"])
        self.assertEqual(len(self.call("state")["jobs"]), 3)

    def test_follow_up_scope(self):
        self.call("agent", id=self.agent, engine="qoder", name="Writer")
        with patch("agents.run", lambda job, folder, emit, stop: emit("sample")):
            source = self.wait(self.send())
        self.assertRaises(ValueError, self.send, parent=source["id"])
        self.call("approve", **self.decision(source))
        other = self.call("agent", name="Other", engine="audit")["agent"]
        self.assertRaises(ValueError, self.send, agents=[other], parent=source["id"])
        with patch("agents.run", lambda job, folder, emit, stop: emit(job["context"])):
            answer = self.wait(self.send(parent=source["id"]))
        self.assertIn(source["output"], answer["output"])
        self.call("agent", id=self.agent, engine="codex", name="Writer")
        self.assertRaises(ValueError, self.send, parent=source["id"])

    def test_same_destination_requires_new_decision(self):
        jobs = [self.wait(self.send()) for _ in range(2)]
        for job in jobs:
            self.call("rename", name="report", **self.decision(job))
            self.assertRaises(ValueError, self.call, "approve", **self.decision(job))
        first, other = [self.wait(j["id"]) for j in jobs]
        self.call("approve", **self.decision(first))
        self.call("approve", **self.decision(other))
        conflict = self.wait(other["id"])
        self.assertTrue(conflict["error"])
        self.assertNotEqual(conflict["decision"], other["decision"])
        self.assertRaises(ValueError, self.call, "rename", name="../report", **self.decision(conflict))
        self.call("rename", name="report-2", **self.decision(conflict))
        self.call("approve", **self.decision(self.wait(other["id"])))
        self.restart()
        self.assertEqual(sorted(p.name for p in (self.root / self.project).iterdir()),
                         ["report-2.txt", "report.txt"])

    def test_catalog_install_enable_disable_and_isolation(self):
        def plugin(operation):
            self.call("plugin", kind="text", operation=operation)

        plugin("install")
        plugin("install")
        p = next(p for p in self.call("state")["plugins"] if p["kind"] == "text")
        self.assertFalse(p["enabled"])
        self.assertRaises(ValueError, self.send, agents=[self.agent, p["agent"]])
        self.assertEqual(self.call("state")["jobs"], [])
        self.assertRaises(ValueError, self.call, "agent", id=p["agent"], name="Wrong", engine="codex")
        self.assertRaises(ValueError, self.call, "plugin", kind="../outside", operation="install")
        plugin("enable")
        key = self.send("# section", agents=[p["agent"]])
        self.assertIn("1 个标题", self.wait(key)["output"])
        other = self.call("project", name="Empty")["project"]
        self.assertRaises(ValueError, self.call, "select", project=other, id=key)
        self.assertFalse(any(i["installed"] for i in self.call("state", project=other)["plugins"]))
        self.call("select", id=key)
        plugin("disable")
        self.restart()
        self.assertEqual(self.call("state", project="")["selected"], key)
        self.assertRaises(ValueError, self.send, agents=[p["agent"]])
        self.assertEqual(self.wait(key)["name"], "插件 · 文本概览")

    def test_disable_while_executing(self):
        for op in ("install", "enable"):
            self.call("plugin", operation=op, kind="audit")
        agent = next(p["agent"] for p in self.call("state")["plugins"] if p["enabled"])
        started = threading.Event()

        def worker(job, folder, emit, stop):
            started.set()
            stop.wait(3)
            emit("late")

        with patch("agents.run", worker):
            key = self.send(agents=[agent])
            self.assertTrue(started.wait(2))
            self.call("plugin", operation="disable", kind="audit")
            self.assertRaises(ValueError, self.call, "retry", id=key, request=uid())
        self.restart()
        self.assertEqual(self.wait(key, "canceled")["output"], "")

    def test_checked_transfer_and_retry(self):
        job = self.wait(self.send())
        writer = self.call("agent", name="Writer", engine="qoder")["agent"]
        args = dict(agents=[writer], transfer=job["id"], sourceDigest=job["digest"])
        self.assertRaises(ValueError, self.send, **args)
        self.call("approve", **self.decision(job))
        self.assertRaises(ValueError, self.send, **{**args, "sourceDigest": "changed"})
        self.assertRaises(ValueError, self.send, **{**args, "agents": [self.agent]})
        foreign = self.call("project", name="Other")["project"]
        self.assertRaises(ValueError, self.send, project=foreign, **args)
        with patch("agents.run", lambda *args: None):
            key = self.send(**args)
            self.wait(key, "failed")
        self.ws.destination(job).write_text("changed")
        self.assertRaises(ValueError, self.send, **args)
        with patch("agents.run", lambda job, folder, emit, stop: emit(job["context"])):
            retry = self.wait(self.call("retry", id=key, request=uid())["job"])
        self.assertIn(job["output"], retry["output"])
        self.assertEqual(retry["transfer"], job["id"])

    def test_project_recipe_is_text_only(self):
        import hashlib
        manifest = dict(format="newma.project-plugin/v1", name="Notes", soul="Check",
                        skills=[dict(name="One", text="Review")], bot=None, page=None)

        def package():
            raw = json.dumps(manifest, separators=(",", ":")).encode()
            return dict(manifest=manifest, digest=hashlib.sha256(raw).hexdigest())

        bundle = package()
        key = bundle["digest"]
        exported = self.call("recipe", operation="export", bundle=bundle)
        self.assertEqual(exported, self.call("recipe", operation="export", bundle=bundle))
        filename = self.root / self.project / exported["filename"]
        self.assertEqual(json.loads(filename.read_text()), bundle)
        self.assertFalse(self.call("state")["recipes"])
        filename.write_text("other")
        self.assertRaises(ValueError, self.call, "recipe", operation="export", bundle=bundle)
        self.assertEqual(filename.read_text(), "other")
        for op in ("preview", "install", "install"):
            self.assertEqual(self.call("recipe", operation=op, bundle=bundle), bundle)
        self.assertRaises(ValueError, self.call, "recipe", operation="open", digest=key)
        self.call("recipe", operation="enable", digest=key)
        self.restart()
        self.assertEqual(self.call("recipe", operation="open", digest=key), bundle)
        self.assertEqual(len(self.call("state")["recipes"]), 1)
        self.assertEqual(self.call("state")["jobs"], [])
        other = self.call("project", name="Other")["project"]
        self.assertRaises(ValueError, self.call, "recipe", operation="open", digest=key, project=other)
        manifest["soul"] = "changed"
        self.assertRaises(ValueError, self.call, "recipe", operation="install", bundle=bundle)
        manifest["command"] = "noop"
        self.assertRaises(ValueError, self.call, "recipe", operation="install", bundle=package())
        del manifest["command"]
        manifest["skills"][0]["name"] = "../outside"
        self.assertRaises(ValueError, self.call, "recipe", operation="install", bundle=package())

    def test_stale_edits_dispatch_and_retry(self):
        current = self.call("state")["agents"][0]
        before = current["revision"]
        failed = self.wait(self.send("bad csv"), "failed")
        self.call("agent", id=self.agent, revision=before, name="Changed", engine="qoder")
        with self.assertRaisesRegex(ValueError, "其他窗口"):
            self.call("agent", id=self.agent, revision=before, name="Stale", engine="audit")
        with patch("agents.run") as runner:
            with self.assertRaisesRegex(ValueError, "成员已更新"):
                self.send(revisions={self.agent: before})
            with self.assertRaisesRegex(ValueError, "成员已更新"):
                self.call("retry", id=failed["id"], request=uid(), revisions={self.agent: before})
            runner.assert_not_called()
        now = self.call("state")
        self.assertEqual(now["agents"][0]["name"], "Changed")
        self.assertEqual(len(now["jobs"]), 1)

    def test_upgrade_is_once_and_rollback_is_independent(self):
        job = self.wait(self.send())
        self.call("approve", **self.decision(job))
        with self.ws.db:
            for table in ("plugins", "selections", "transfers", "recipes"):
                self.ws.db.execute("DROP TABLE " + table)
        self.restart()
        backup, = self.root.glob("backup-v0.1-*")
        self.assertEqual(self.call("read", id=job["id"])["content"], job["output"])
        self.ws.destination(job).write_text("changed")
        self.call("plugin", operation="install", kind="text")
        self.restart()
        self.assertEqual(list(self.root.glob("backup-v0.1-*")), [backup])
        self.assertEqual((backup / self.project / job["filename"]).read_text(), job["output"])
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(backup / "workspace.db")) as db:
            self.assertEqual(db.execute("SELECT status FROM jobs").fetchone(), ("saved",))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='plugins'").fetchone())

    def external(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = self.ws.open_folder(str(root))["project"]
        self.alice = self.call("agent", name="Alice", engine="replace")["agent"]
        self.bob = self.call("agent", name="Bob", engine="replace")["agent"]
        self.file = root / "doc" / "notes.md"
        self.file.parent.mkdir()
        self.file.write_bytes(b"alpha\r\n")
        return root

    def draft(self, agent, path, instruction="alpha => bravo"):
        file = self.ws.pick_file(self.project, str(path))
        return {agent: dict(ticket=file["ticket"], instruction=instruction)}

    def proposals(self, assignments):
        first = self.send("Update", agents=list(assignments), assignments=assignments)
        batch = self.call("detail", id=first)["batch"]
        return [self.wait(j["id"]) for j in reversed(self.call("state")["jobs"]) if j["batch"] == batch]

    def approve_edit(self, job):
        self.call("approve", **self.decision(job), base=job["edit"]["version"])

    def reconcile(self, job, pick, output):
        return self.call("reconcile", **self.decision(job), base=job["edit"]["version"],
                         ticket=pick["ticket"], version=pick["version"], output=output)["job"]

    def test_review_two_proposals_and_undo_only_the_merge(self):
        self.external()
        first, second = self.proposals({**self.draft(self.alice, self.file),
                                        **self.draft(self.bob, self.file, "alpha => delta")})
        self.approve_edit(first)
        conflict = self.call("detail", id=second["id"])
        self.assertEqual(conflict["status"], "conflict")
        self.assertNotEqual(second["decision"], conflict["decision"])
        self.assertEqual(self.call("state")["projects"][-1]["pending"], 0)
        for stale in (second, conflict):
            with self.assertRaises(ValueError):
                self.approve_edit(stale)
        pick = self.ws.pick_file(self.project, str(self.file))
        output = "  bravo + delta  \r\n"
        with patch("agents.run") as runner:
            merged = self.reconcile(conflict, pick, output)
            runner.assert_not_called()
        self.assertNotIn(pick["ticket"], self.ws.picks)
        self.assertEqual(self.file.read_bytes(), b"bravo\r\n")
        with self.assertRaises(ValueError):
            self.reconcile(conflict, pick, output)
        self.restart()
        source = self.wait(second["id"], "superseded")
        self.assertEqual((source["output"], source["successor"]), ("delta\r\n", merged))
        proposal = self.wait(merged)
        self.assertEqual(proposal["merged_from"], second["id"])
        self.assertEqual(proposal["edit"]["original"], "bravo\r\n")
        self.assertEqual(proposal["output"], output)
        with self.assertRaises(ValueError):
            self.call("approve", **self.decision(proposal), base=second["edit"]["version"])
        self.approve_edit(proposal)
        self.assertEqual(self.file.read_bytes(), output.encode())
        self.approve_edit(self.wait(self.call("restore", id=merged)["job"]))
        self.assertEqual(self.file.read_bytes(), b"bravo\r\n")

    def test_review_binds_ticket_file_project_and_latest_disk_version(self):
        root = self.external()
        job, = self.proposals(self.draft(self.alice, self.file))
        self.file.write_bytes(b"outside")
        self.approve_edit(job)
        conflict = self.call("detail", id=job["id"])
        self.assertEqual(conflict["status"], "conflict")
        other = root / self.file.name
        other.write_bytes(b"outside")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            foreign = self.ws.open_folder(str(folder))["project"]
            copy = folder / "doc" / self.file.name
            copy.parent.mkdir()
            copy.write_bytes(b"outside")
            for project, path in ((foreign, copy), (self.project, other)):
                pick = self.ws.pick_file(project, str(path))
                with self.assertRaises(ValueError):
                    self.reconcile(conflict, pick, "outside + bravo")
        pick = self.ws.pick_file(self.project, str(self.file))
        for field in ("decision", "digest", "filename"):
            with self.assertRaises(ValueError):
                self.reconcile(dict(conflict, **{field: "stale"}), pick, "outside + bravo")
        for bad in ("outside", "x" * 64001, "bad\0text", "\ud800"):
            with self.assertRaises(ValueError):
                self.reconcile(conflict, pick, bad)
        with self.assertRaises(ValueError):
            self.reconcile(conflict, dict(pick, version="wrong"), "outside + bravo")
        self.file.write_bytes(b"later")
        with self.assertRaises(ValueError):
            self.reconcile(conflict, pick, "outside + bravo")
        self.assertEqual(len(self.call("state")["jobs"]), 1)
        pick = self.ws.pick_file(self.project, str(self.file))
        proposal = self.wait(self.reconcile(conflict, pick, "later + bravo"))
        self.file.write_bytes(b"another update")
        self.approve_edit(proposal)
        latest = self.wait(proposal["id"], "conflict")
        self.call("reject", **self.decision(latest), base=latest["edit"]["version"])
        self.restart()
        self.wait(proposal["id"], "rejected")
        self.assertEqual(self.file.read_bytes(), b"another update")
        self.assertEqual(other.read_bytes(), b"outside")

    def test_late_proposal_and_legacy_conflicts(self):
        self.external()
        first, = self.proposals(self.draft(self.alice, self.file))
        ready = threading.Event()
        resume = threading.Event()

        def slow_edit(job, folder, emit, stopped):
            ready.set()
            if resume.wait(5):
                emit("late")

        with patch("agents.run", slow_edit):
            second = self.send("Update", agents=[self.bob], assignments=self.draft(self.bob, self.file))
            try:
                self.assertTrue(ready.wait(3))
                self.approve_edit(first)
            finally:
                resume.set()
            conflict = self.wait(second, "conflict")
        next_edit, = self.proposals(self.draft(self.alice, self.file, "bravo => next"))
        # Simulate v0.3 before the second member's first approval attempt.
        with self.ws.db:
            self.ws.db.execute("DROP TABLE merges")
            self.ws.db.execute("UPDATE jobs SET status='pending',error='' WHERE id=?", (second,))
        with patch("linked.snapshot", side_effect=AssertionError("unexpected read on upgrade")):
            self.restart()
            self.restart()
        self.assertEqual(len(list(self.root.glob("backup-v0.3-*"))), 1)
        self.assertNotEqual(self.wait(second, "conflict")["decision"], conflict["decision"])
        self.assertEqual(self.wait(next_edit["id"])["decision"], next_edit["decision"])
        self.assertEqual(self.file.read_bytes(), b"bravo\r\n")

    def test_folder_concurrent_conflict_reopen_and_restore(self):
        root = self.external()
        first, second = self.proposals({**self.draft(self.alice, self.file),
                                        **self.draft(self.bob, self.file, "alpha => delta")})
        self.assertEqual(self.file.read_bytes(), b"alpha\r\n")
        with self.assertRaises(ValueError):
            self.call("approve", **self.decision(first), base="wrong")
        with self.assertRaises(ValueError):
            self.call("rename", **self.decision(first), name="elsewhere", base=first["edit"]["version"])
        self.approve_edit(first)
        self.assertEqual(self.file.read_bytes(), b"bravo\r\n")
        self.restart()
        self.assertEqual(self.project, self.ws.open_folder(str(root))["project"])
        self.assertEqual(self.call("read", id=first["id"])["content"], "bravo\r\n")
        with self.assertRaises(ValueError):
            self.approve_edit(second)
        self.assertIn("冲突", self.wait(second["id"], "conflict")["error"])
        self.assertEqual(self.file.read_bytes(), b"bravo\r\n")
        undo = self.call("restore", id=first["id"])["job"]
        restored = self.call("state")["jobs"][0]
        self.assertTrue(restored["restoring"])
        self.assertEqual(restored["parent"], first["id"])
        self.assertEqual(self.file.read_bytes(), b"bravo\r\n")
        self.approve_edit(self.wait(undo))
        self.assertEqual(self.file.read_bytes(), b"alpha\r\n")
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        with self.assertRaises(ValueError):
            self.approve_edit(self.wait(second["id"], "conflict"))
        self.assertEqual(self.file.read_bytes(), b"alpha\r\n")

    def test_external_editor_and_grant_boundary(self):
        root = self.external()
        other = self.call("project", name="Other")["project"]
        for invalid in (root.parent, self.root, self.file.parent):
            with self.assertRaises(ValueError):
                self.ws.open_folder(str(invalid))
        link = root / "link"
        link.symlink_to(self.file.parent)
        for invalid in (link / self.file.name, self.root / "workspace.db", root / ".env"):
            with self.assertRaises((ValueError, OSError)):
                self.ws.pick_file(self.project, str(invalid))
        with self.assertRaises(ValueError):
            self.call("open_folder", path=str(root))
        grant = self.draft(self.alice, self.file)
        with self.assertRaises(ValueError):
            self.send(project=other, agents=[self.alice], assignments=grant)
        self.file.write_text("edited")
        with self.assertRaises(ValueError):
            self.proposals(grant)
        self.file.write_text("alpha")
        job, = self.proposals(self.draft(self.alice, self.file))
        self.file.write_text("outside edit")
        self.approve_edit(job)
        self.assertEqual(self.file.read_text(), "outside edit")
        conflict = self.wait(job["id"], "conflict")
        self.assertIn("冲突", conflict["error"])
        self.call("reject", **self.decision(conflict), base=conflict["edit"]["version"])
        self.restart()
        self.wait(job["id"], "rejected")
        self.assertEqual(self.file.read_text(), "outside edit")

    def test_file_assignment_isolated_and_saved_once(self):
        root = self.external()
        other = root / "notes.md"
        other.write_text("second")
        one, two = self.proposals({**self.draft(self.alice, self.file),
                                   **self.draft(self.bob, other, "second => updated")})
        self.assertNotIn("second", one["output"])
        self.assertEqual(two["output"], "updated")
        self.approve_edit(one)
        self.approve_edit(two)
        with self.ws.db:
            self.ws.db.execute("UPDATE jobs SET status='saving' WHERE id=?", (one["id"],))
        stamp = self.file.stat().st_ino
        self.restart()
        self.wait(one["id"], "saved")
        self.assertEqual(stamp, self.file.stat().st_ino)
        other.write_text("next revision")
        with self.assertRaises(ValueError):
            self.call("restore", id=two["id"])
        self.assertEqual(other.read_text(), "next revision")

    def test_staging_path_replaced_before_swap(self):
        self.external()
        job, = self.proposals(self.draft(self.alice, self.file))
        folder = self.ws.linked_folder(self.project)

        def replace_stage(_version):
            stage, = self.file.parent.glob(".newma-*")
            stage.unlink()
            stage.write_bytes(b"outside")

        with self.assertRaises(ValueError):
            linked.apply(folder, job["edit"], job["output"], replace_stage)
        self.assertEqual(self.file.read_bytes(), b"alpha\r\n")
        self.assertEqual([p.read_bytes() for p in self.file.parent.glob(".newma-*")], [b"outside"])

    def test_writer_in_swap_window_and_retry(self):
        self.external()
        job, = self.proposals(self.draft(self.alice, self.file))
        swap = linked.exchange
        first = True

        def change_then_swap(fd, stage, name):
            nonlocal first
            if first:
                first = False
                self.file.write_bytes(b"other writer")
            swap(fd, stage, name)

        with patch("linked.exchange", change_then_swap):
            self.approve_edit(job)
        conflict = self.wait(job["id"], "conflict")
        self.assertIn("冲突", conflict["error"])
        self.assertEqual(self.file.read_bytes(), b"other writer")
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        with self.assertRaises(ValueError):
            self.approve_edit(job)
        new, = self.proposals(self.draft(self.alice, self.file, "writer => author"))
        with patch("linked.exchange", side_effect=OSError("unavailable")):
            self.approve_edit(new)
        self.assertEqual(self.file.read_bytes(), b"other writer")
        failure = self.wait(new["id"], "conflict")
        pick = self.ws.pick_file(self.project, str(self.file))
        self.approve_edit(self.wait(self.reconcile(failure, pick, new["output"])))
        self.assertEqual(self.file.read_bytes(), b"other author")

    def test_reparented_folder_cannot_cross_projects(self):
        root = self.external()
        with tempfile.TemporaryDirectory() as tmp:
            second = Path(tmp).resolve() / "second"
            second.mkdir()
            (second / "notes.md").write_text("other project")
            self.ws.open_folder(str(second))
            moved = root / "moved"
            second.rename(moved)
            with self.assertRaises(ValueError):
                self.draft(self.alice, moved / "notes.md")
            with self.assertRaises(ValueError):
                self.ws.open_folder(str(moved))
        other = root / "other"
        other.write_text("other")
        job, = self.proposals(self.draft(self.alice, self.file))
        self.file.unlink()
        self.file.symlink_to(other)
        self.approve_edit(job)
        self.wait(job["id"], "conflict")
        self.assertEqual(other.read_text(), "other")

    def test_edit_retry_and_ticket_scope(self):
        self.external()
        other = self.call("project", name="Other")["project"]
        grant = self.draft(self.alice, self.file)
        with patch("agents.run", side_effect=OSError("interrupted")):
            failed = self.send("Update", agents=[self.alice], assignments=grant)
            self.wait(failed, "failed")
        with self.assertRaises(ValueError):
            self.send("Again", agents=[self.alice], assignments=grant)
        retry = self.call("retry", id=failed, request=uid())["job"]
        self.assertEqual(retry, self.call("retry", id=failed, request=uid())["job"])
        job = self.wait(retry)
        with self.assertRaises(ValueError):
            self.call("approve", project=other, **self.decision(job), base=job["edit"]["version"])
        self.assertEqual(self.file.read_bytes(), b"alpha\r\n")
        self.approve_edit(job)
        self.assertEqual(self.file.read_bytes(), b"bravo\r\n")

    def test_exclusive_owner(self):
        self.assertRaises(ValueError, Workspace, self.root)

    def test_http_boundary(self):
        with Server(self.ws, 0) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                url = "http://" + server.host
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                self.assertIn(b"Newma", opener.open(url).read())
                headers = {"Origin": url, "Content-Type": "application/json", "X-Newma": server.token}

                def post(**extra):
                    req = urllib.request.Request(url + "/api", b'{"action":"state"}', {**headers, **extra})
                    return json.load(opener.open(req, timeout=3))

                self.assertEqual(post()["project"], self.project)
                for key in ("Origin", "Host", "X-Newma"):
                    with self.assertRaises(urllib.error.HTTPError) as result:
                        post(**{key: "invalid"})
                    result.exception.close()
                    self.assertEqual(result.exception.code, 403)
            finally:
                server.shutdown()
                thread.join()
