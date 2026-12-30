"""Single-owner local workspace and durable, content-bound decisions."""
import fcntl
import hashlib
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import agents


def uid():
    return uuid.uuid4().hex


def now():
    return time.time_ns() // 1_000_000


def text(value, limit, required=True):
    if (not isinstance(value, str) or len(value) > limit or "\x00" in value
            or re.search(r"[\ud800-\udfff]", value)):
        raise ValueError("字段无效或超长")
    if required and not value.strip():
        raise ValueError("请填写必填项")
    return value.strip()


def digest(content):
    return hashlib.sha256(content.encode()).hexdigest()


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise ValueError("工作目录必须由当前用户独占")


class Workspace:
    def __init__(self, root):
        self.root = Path(root).absolute()
        private_dir(self.root)
        self.owner = open(self.root / "owner.lock", "a")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.owner.close()
            raise ValueError("该数据目录已有运行中的 Newma 实例") from None
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.active = {}
        self.db = sqlite3.connect(self.root / "workspace.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS agents(
              id TEXT PRIMARY KEY, project TEXT REFERENCES projects, name TEXT,
              engine TEXT, model TEXT, role TEXT, UNIQUE(project, name)
            );
            CREATE TABLE IF NOT EXISTS jobs(
              id TEXT PRIMARY KEY, project TEXT REFERENCES projects, agent TEXT REFERENCES agents,
              name TEXT, engine TEXT, model TEXT, role TEXT, prompt TEXT, context TEXT,
              batch TEXT, parent TEXT, retry_of TEXT UNIQUE, status TEXT, output TEXT DEFAULT '',
              error TEXT DEFAULT '', created INTEGER, started INTEGER, ended INTEGER,
              filename TEXT, digest TEXT, decision TEXT, saved INTEGER
            );
            CREATE INDEX IF NOT EXISTS history ON jobs(project,created);
            CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, project TEXT, job TEXT);
        """)
        with self.db:
            self.db.execute("""UPDATE jobs SET status='interrupted', ended=?
                               WHERE status IN ('running','queued')""", (now(),))
        for row in self.rows("SELECT * FROM jobs WHERE status='saving'"):
            self.publish(row, recover=True)

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args)]

    def one(self, sql, args):
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise ValueError("记录不存在或不属于该项目")
        return dict(row)

    def job(self, project, job_id):
        return self.one("SELECT * FROM jobs WHERE project=? AND id=?", (project, job_id))

    def state(self, project):
        projects = self.rows("SELECT * FROM projects ORDER BY rowid")
        if projects and not project:
            project = projects[0]["id"]
        roster = self.rows("SELECT * FROM agents WHERE project=? ORDER BY rowid", (project,))
        jobs = self.rows("""SELECT id,agent,name,engine,model,substr(prompt,1,180) prompt,
                            batch,parent,retry_of,status,substr(output,1,280) preview,
                            error,created,started,ended,filename,digest,decision,saved
                            FROM jobs WHERE project=? ORDER BY rowid DESC""", (project,))
        return dict(projects=projects, project=project, agents=roster, jobs=jobs,
                    engines=agents.engines())

    def handle(self, data):
        project = data.get("project", "")
        action = data["action"]
        with self.lock:
            if action == "state":
                return self.state(project)
            if action == "project":
                project = uid()
                with self.db:
                    self.db.execute("INSERT INTO projects VALUES (?,?)",
                                    (project, text(data["name"], 48)))
                return {"project": project}
            self.one("SELECT id FROM projects WHERE id=?", (project,))
            if action == "agent":
                return self.configure(project, data)
            if action == "dispatch":
                return self.dispatch(project, data)
            job = self.job(project, data["id"])
            if action == "detail":
                return {k: v for k, v in job.items() if k != "context"}
            if action == "read" and job["status"] == "saved":
                return {"content": self.read_file(job)}
            if action == "retry" and job["status"] in ("failed", "interrupted", "canceled"):
                return self.dispatch(project, data, job)
            if action == "cancel" and job["status"] in ("queued", "running", "pending"):
                if job["id"] in self.active:
                    self.active[job["id"]].set()
                with self.db:
                    self.db.execute("UPDATE jobs SET status='canceled',ended=? WHERE id=?",
                                    (now(), job["id"]))
                return {}
            if action in ("approve", "reject") and job["status"] == "pending":
                if (job["decision"] != data["decision"] or job["digest"] != data["digest"]
                        or job["digest"] != digest(job["output"])
                        or job["filename"] != data["filename"]):
                    raise ValueError("审批内容已变化，请刷新")
                with self.db:
                    status = "saving" if action == "approve" else "rejected"
                    self.db.execute("UPDATE jobs SET status=?,decision=NULL WHERE id=?",
                                    (status, job["id"]))
                if action == "approve":
                    self.publish(job)
                return {}
            raise ValueError("操作已处理或状态已变化")

    def configure(self, project, data):
        engine = data["engine"]
        model = text(data.get("model", ""), 96, False)
        role = text(data.get("role", ""), 2400, False)
        if engine not in agents.ENGINES or (model and not re.fullmatch(r"[\w][\w./:-]*", model)):
            raise ValueError("未知执行器或模型名称无效")
        if not agents.ENGINES[engine][1] and (model or role):
            raise ValueError("本机 CSV 工具不使用模型或角色")
        values = (text(data["name"], 40), engine, model, role)
        key = data.get("id") or uid()
        with self.db:
            if data.get("id"):
                self.one("SELECT id FROM agents WHERE project=? AND id=?", (project, key))
                self.db.execute("UPDATE agents SET name=?,engine=?,model=?,role=? WHERE id=?",
                                (*values, key))
            else:
                self.db.execute("INSERT INTO agents VALUES(?,?,?,?,?,?)", (key, project, *values))
        return {"agent": key}

    def dispatch(self, project, data, retry=None):
        request_id = text(data["request"], 64)
        prior = self.rows("SELECT job FROM requests WHERE id=? AND project=?", (request_id, project))
        if prior:
            return prior[0]
        if retry:
            previous = self.rows("SELECT id AS job FROM jobs WHERE retry_of=?", (retry["id"],))
            if previous:
                return previous[0]
            targets, prompt = [retry["agent"]], retry["prompt"]
            parent, context = retry["parent"], retry["context"]
        else:
            targets, prompt = data["agents"], text(data["prompt"], 24000)
            parent, context = data.get("parent"), ""
            if parent:
                source = self.job(project, parent)
                if source["status"] != "saved" or targets != [source["agent"]]:
                    raise ValueError("只能沿同一 Agent 的已保存对话继续")
                context = (source["context"] + "\nUser:\n" + source["prompt"]
                           + "\nAssistant:\n" + self.read_file(source))[-32000:]
        if (not isinstance(targets, list) or not 1 <= len(targets) <= 4
                or len(set(targets)) != len(targets)):
            raise ValueError("请选 1 至 4 个不同的 Agent")
        if len(self.active) + len(targets) > 24:
            raise ValueError("队列已满，请稍后再试")
        keys = []
        with self.db:
            for target in targets:
                agent = self.one("SELECT * FROM agents WHERE project=? AND id=?", (project, target))
                if parent and agent["engine"] != self.job(project, parent)["engine"]:
                    raise ValueError("执行器已变更，请恢复原执行器或另发新任务。")
                key = uid()
                self.db.execute("""INSERT INTO jobs
                    (id,project,agent,name,engine,model,role,prompt,context,batch,parent,retry_of,status,created)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'queued',?)""",
                    (key, project, target, agent["name"], agent["engine"], agent["model"],
                     agent["role"], prompt, context, request_id, parent, retry and retry["id"], now()))
                keys.append(key)
            self.db.execute("INSERT INTO requests VALUES (?,?,?)", (request_id, project, keys[0]))
        for key in keys:
            self.active[key] = threading.Event()
            self.pool.submit(self.execute, project, key, self.active[key])
        return {"job": keys[0]}

    def execute(self, project, key, stop):
        def emit(chunk):
            with self.lock, self.db:
                if stop.is_set():
                    return
                content = self.job(project, key)["output"] + chunk
                if len(content) > agents.LIMIT:
                    raise agents.RunError("输出超过 64,000 字，请缩小任务范围。")
                self.db.execute("UPDATE jobs SET output=? WHERE id=?", (content, key))

        error = ""
        try:
            with self.lock, self.db:
                if stop.is_set():
                    return
                self.db.execute("UPDATE jobs SET status='running',started=? WHERE id=?", (now(), key))
                job = self.job(project, key)
            with tempfile.TemporaryDirectory(prefix="newma-run-") as folder:
                agents.run(job, folder, emit, stop)
        except agents.RunError as exc:
            error = str(exc)
        except Exception:
            error = "执行器异常，请检查本机环境和工具版本。"
        finally:
            with self.lock, self.db:
                self.active.pop(key, None)
                if not stop.is_set():
                    output = self.job(project, key)["output"]
                    if not error and not output.strip():
                        error = "没有收到有效结果"
                    self.db.execute("""UPDATE jobs SET status=?,error=?,ended=?,filename=?,
                                    digest=?,decision=? WHERE id=? AND status='running'""",
                                    ("failed" if error else "pending", error, now(),
                                     None if error else key + ".txt", digest(output),
                                     None if error else uid(), key))

    def destination(self, job):
        folder = self.root / job["project"]
        private_dir(folder)
        return folder / job["filename"]

    def read_file(self, job):
        path = self.destination(job)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > agents.LIMIT * 4:
            raise ValueError("交付文件缺失或类型异常")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != job["digest"]:
            raise ValueError("交付文件和审批版本不一致")
        return content.decode()

    def publish(self, job, recover=False):
        # Commit intent first. A crash after linking can be reconciled by digest.
        try:
            target = self.destination(job)
            if recover:
                self.read_file(job)
            else:
                with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".newma-") as stage:
                    stage.write(job["output"].encode())
                    stage.flush()
                    os.fsync(stage.fileno())
                    os.link(stage.name, target)
                self.read_file(job)
        except (OSError, ValueError):
            with self.db:
                self.db.execute("""UPDATE jobs SET status='pending',decision=?,error=?
                                   WHERE id=?""", (uid(), "未核实写入，请检查目录权限和文件冲突后重新审批。",
                                                   job["id"]))
            return
        with self.db:
            self.db.execute("UPDATE jobs SET status='saved',saved=?,error='' WHERE id=?",
                            (now(), job["id"]))

    def close(self):
        with self.lock, self.db:
            for event in self.active.values():
                event.set()
            self.db.execute("""UPDATE jobs SET status='interrupted',ended=?
                               WHERE status IN ('queued','running')""", (now(),))
        self.pool.shutdown(wait=True)
        self.db.close()
        self.owner.close()
