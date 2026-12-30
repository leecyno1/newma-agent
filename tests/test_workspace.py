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
        self.assertFalse((self.root / self.project).exists())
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
