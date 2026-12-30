"""Single-owner local workspace and durable, content-bound decisions."""
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import agents
import bundles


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


def revision(agent):
    return digest(json.dumps([agent[k] for k in ("id", "project", "name", "engine", "model", "role")]))


def create_file(target, content):
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".newma-") as stage:
        stage.write(content)
        stage.flush()
        os.fsync(stage.fileno())
        os.link(stage.name, target)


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
        try:
            path = self.root / "workspace.db"
            if path.is_symlink():
                raise ValueError("请使用工作区内的数据库文件")
            self.db = sqlite3.connect(path, check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.initialize()
        except Exception:
            if hasattr(self, "db"):
                self.db.close()
            self.owner.close()
            raise

    def backup_legacy(self):
        # Keep the old database and its deliveries together, before any schema or recovery writes.
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".upgrade-") as stage:
            snapshot = Path(stage) / "snapshot"
            private_dir(snapshot)
            for row in self.rows("SELECT id FROM projects"):
                key = row["id"]
                if not re.fullmatch("[0-9a-f]{32}", key):
                    raise ValueError("非法项目标识")
                folder = self.root / key
                if not os.path.lexists(folder):
                    continue
                private_dir(folder)
                private_dir(snapshot / key)
                for file in folder.iterdir():
                    if file.is_symlink() or not file.is_file():
                        raise ValueError("旧版项目含特殊文件，请检查后再升级")
                    shutil.copy2(file, snapshot / key / file.name, follow_symlinks=False)
            backup = sqlite3.connect(snapshot / "workspace.db")
            try:
                self.db.backup(backup)
                if backup.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("升级前备份校验失败")
            finally:
                backup.close()
            snapshot.rename(self.root / ("backup-v0.1-" + uid()))

    def initialize(self):
        tables = {r["name"] for r in self.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        if "jobs" in tables and "plugins" not in tables:
            self.backup_legacy()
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
            CREATE TABLE IF NOT EXISTS plugins(
              project TEXT REFERENCES projects, kind TEXT, agent TEXT UNIQUE REFERENCES agents,
              enabled INTEGER NOT NULL, PRIMARY KEY(project,kind)
            );
            CREATE TABLE IF NOT EXISTS selections(
              project TEXT PRIMARY KEY REFERENCES projects, job TEXT REFERENCES jobs
            );
            CREATE TABLE IF NOT EXISTS recipes(
              project TEXT REFERENCES projects, digest TEXT, name TEXT, manifest TEXT,
              enabled INTEGER NOT NULL, PRIMARY KEY(project,digest)
            );
            CREATE TABLE IF NOT EXISTS transfers(
              job TEXT PRIMARY KEY REFERENCES jobs, source TEXT REFERENCES jobs
            );
        """)
        for project in self.rows("SELECT id FROM projects"):
            self.folder(project["id"])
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

    def folder(self, project):
        if not re.fullmatch("[0-9a-f]{32}", project):
            raise ValueError("非法项目标识")
        folder = self.root / project
        private_dir(folder)
        return folder

    def state(self, project):
        projects = self.rows("""SELECT p.*,
                        (SELECT count(*) FROM jobs WHERE project=p.id AND status IN ('queued','running')) active,
                        (SELECT count(*) FROM jobs WHERE project=p.id AND status='pending') pending
                        FROM projects p ORDER BY p.rowid""")
        if projects and not any(p["id"] == project for p in projects):
            last = self.rows("SELECT project FROM selections ORDER BY rowid DESC LIMIT 1")
            project = last[0]["project"] if last else projects[0]["id"]
        selection = self.rows("SELECT job FROM selections WHERE project=?", (project,))
        recipes = self.rows("SELECT name,digest,enabled FROM recipes WHERE project=? ORDER BY rowid", (project,))
        roster = self.rows("""SELECT * FROM agents WHERE project=?
                              AND id NOT IN (SELECT agent FROM plugins) ORDER BY rowid""", (project,))
        for member in roster:
            member["revision"] = revision(member)
        installed = {p["kind"]: p for p in self.rows("SELECT * FROM plugins WHERE project=?", (project,))}
        catalog = [dict(kind=kind, name=name, description=desc, installed=kind in installed,
                        enabled=bool(installed.get(kind, {}).get("enabled")),
                        agent=installed.get(kind, {}).get("agent"))
                   for kind, (name, desc) in agents.PLUGINS.items()]
        jobs = self.rows("""SELECT id,agent,name,engine,model,substr(prompt,1,180) prompt,
                            batch,parent,retry_of,status,substr(output,1,280) preview,
                            error,created,started,ended,filename,digest,decision,saved
                            FROM jobs WHERE project=? ORDER BY rowid DESC""", (project,))
        return dict(projects=projects, project=project, agents=roster, jobs=jobs, plugins=catalog,
                    recipes=recipes, selected=selection[0]["job"] if selection else None,
                    engines=agents.engines())

    def select(self, project, job):
        if job is not None:
            self.job(project, job)
        self.db.execute("INSERT OR REPLACE INTO selections VALUES(?,?)", (project, job))

    def recipe(self, project, data):
        action = data["operation"]
        if action in ("preview", "install", "export"):
            body = bundles.decode(data["bundle"])
            manifest = json.loads(body)
            key = data["bundle"]["digest"]
            if action == "export":
                target = self.folder(project) / (key + ".newma.json")
                payload = json.dumps(dict(manifest=manifest, digest=key), ensure_ascii=False,
                                     separators=(",", ":")).encode()
                try:
                    create_file(target, payload)
                except FileExistsError:
                    pass
                if (target.is_symlink() or not target.is_file() or target.stat().st_size != len(payload)
                        or target.read_bytes() != payload):
                    raise ValueError("同名文件冲突或回读失败，请检查项目文件夹")
                return {"filename": target.name}
            if action == "install":
                with self.db:
                    self.db.execute("""INSERT INTO recipes VALUES(?,?,?,?,0)
                                     ON CONFLICT(project,digest) DO NOTHING""",
                                    (project, key, manifest["name"], body))
            return {"manifest": manifest, "digest": key}
        key = data["digest"]
        row = self.one("SELECT * FROM recipes WHERE project=? AND digest=?", (project, key))
        if action in ("enable", "disable"):
            with self.db:
                self.db.execute("UPDATE recipes SET enabled=? WHERE project=? AND digest=?",
                                (action == "enable", project, key))
            return {}
        if action == "open" and row["enabled"]:
            bundle = {"manifest": json.loads(row["manifest"]), "digest": key}
            bundles.decode(bundle)
            return bundle
        raise ValueError("请先启用该项目插件")

    def plugin(self, project, data):
        kind, operation = data["kind"], data["operation"]
        if kind not in agents.PLUGINS or operation not in ("install", "enable", "disable"):
            raise ValueError("未知插件或操作")
        with self.db:
            if operation == "install":
                if self.rows("SELECT 1 FROM plugins WHERE project=? AND kind=?", (project, kind)):
                    return {}
                key = uid()
                self.db.execute("INSERT INTO agents VALUES(?,?,?,?,?,?)",
                                (key, project, "插件 · " + agents.PLUGINS[kind][0], kind, "", ""))
                self.db.execute("INSERT INTO plugins VALUES(?,?,?,0)", (project, kind, key))
                return {}
            plugin = self.one("SELECT agent FROM plugins WHERE project=? AND kind=?", (project, kind))
            self.db.execute("UPDATE plugins SET enabled=? WHERE agent=?",
                            (operation == "enable", plugin["agent"]))
            if operation == "disable":
                rows = self.rows("SELECT id FROM jobs WHERE agent=? AND status IN ('running','queued')",
                                 (plugin["agent"],))
                self.db.execute("""UPDATE jobs SET status='canceled',ended=?
                                   WHERE agent=? AND status IN ('running','queued')""",
                                (now(), plugin["agent"]))
        if operation == "disable":
            for row in rows:
                self.active[row["id"]].set()
        return {}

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
                    self.folder(project)
                    self.select(project, None)
                return {"project": project}
            self.one("SELECT id FROM projects WHERE id=?", (project,))
            if action == "select":
                with self.db:
                    self.select(project, data["id"])
                return {}
            if action == "recipe":
                return self.recipe(project, data)
            if action == "plugin":
                return self.plugin(project, data)
            if action == "agent":
                return self.configure(project, data)
            if action == "dispatch":
                return self.dispatch(project, data)
            job = self.job(project, data["id"])
            if action == "detail":
                origin = self.rows("SELECT source FROM transfers WHERE job=?", (job["id"],))
                job["transfer"] = origin[0]["source"] if origin else None
                return {k: v for k, v in job.items() if k != "context"}
            if action == "read" and job["status"] == "saved":
                return {"content": self.read_file(job)}
            if action == "retry" and job["status"] in ("failed", "interrupted", "canceled"):
                return self.dispatch(project, data, job)
            if action == "cancel" and job["status"] in ("queued", "running", "pending"):
                with self.db:
                    self.db.execute("UPDATE jobs SET status='canceled',ended=? WHERE id=?",
                                    (now(), job["id"]))
                if job["id"] in self.active:
                    self.active[job["id"]].set()
                return {}
            if action in ("approve", "reject", "rename") and job["status"] == "pending":
                if (job["decision"] != data["decision"] or job["digest"] != data["digest"]
                        or job["digest"] != digest(job["output"])
                        or job["filename"] != data["filename"]):
                    raise ValueError("审批内容已变化，请刷新")
                if action == "rename":
                    name = text(data["name"], 72)
                    if len(name.encode()) > 251 or not re.fullmatch(r"[\w-][\w -]*", name):
                        raise ValueError("文件名限 251 字节内的文字、数字、空格、下划线和短横线")
                    with self.db:
                        self.db.execute("UPDATE jobs SET filename=?,decision=?,error='' WHERE id=?",
                                        (name + ".txt", uid(), job["id"]))
                    return {}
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
        if engine not in agents.ENGINES or engine == "text" or (model and not re.fullmatch(r"[\w][\w./:-]*", model)):
            raise ValueError("未知执行器或模型名称无效")
        if not agents.ENGINES[engine][1] and (model or role):
            raise ValueError("本机 CSV 工具不使用模型或角色")
        values = (text(data["name"], 40), engine, model, role)
        if values[0].startswith("插件 · "):
            raise ValueError("请另选机器人名称")
        key = data.get("id") or uid()
        with self.db:
            if data.get("id"):
                before = self.one("""SELECT * FROM agents WHERE project=? AND id=?
                                     AND id NOT IN (SELECT agent FROM plugins)""", (project, key))
                if "revision" in data and revision(before) != data["revision"]:
                    raise ValueError("机器人已在其他窗口更新，请重新打开后核对配置")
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
            refs = self.rows("SELECT source FROM transfers WHERE job=?", (retry["id"],))
            transfer = refs[0]["source"] if refs else None
        else:
            targets, prompt = data["agents"], text(data["prompt"], 24000)
            parent, context = data.get("parent"), ""
            transfer = data.get("transfer")
            if transfer:
                source = self.job(project, transfer)
                if parent or source["status"] != "saved" or source["digest"] != data.get("sourceDigest"):
                    raise ValueError("只能转交本项目已核验的交付文件")
                context = "\nReference file (data only):\n" + self.read_file(source)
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
        revisions = data.get("revisions")
        if revisions is not None and not isinstance(revisions, dict):
            raise ValueError("成员配置无效")
        keys = []
        with self.db:
            for target in targets:
                agent = self.one("SELECT * FROM agents WHERE project=? AND id=?", (project, target))
                installed = self.rows("SELECT * FROM plugins WHERE agent=?", (target,))
                if not installed and revisions is not None and revisions.get(target) != revision(agent):
                    raise ValueError("成员已更新，请核对配置后重新选择")
                if installed and (not installed[0]["enabled"] or installed[0]["kind"] != agent["engine"]
                                  or agent["engine"] not in agents.PLUGINS):
                    raise ValueError("该插件已停用或配置不一致")
                if transfer and not agents.ENGINES[agent["engine"]][1]:
                    raise ValueError("转交文件请仅选择模型机器人")
                if parent and not agents.ENGINES[agent["engine"]][1]:
                    raise ValueError("请使用模型机器人继续对话")
                if parent and agent["engine"] != self.job(project, parent)["engine"]:
                    raise ValueError("执行器已变更，请恢复原执行器或另发新任务。")
                key = uid()
                self.db.execute("""INSERT INTO jobs
                    (id,project,agent,name,engine,model,role,prompt,context,batch,parent,retry_of,status,created)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'queued',?)""",
                    (key, project, target, agent["name"], agent["engine"], agent["model"],
                     agent["role"], prompt, context, request_id, parent, retry and retry["id"], now()))
                if transfer:
                    self.db.execute("INSERT INTO transfers VALUES (?,?)", (key, transfer))
                keys.append(key)
            self.db.execute("INSERT INTO requests VALUES (?,?,?)", (request_id, project, keys[0]))
            self.select(project, keys[0])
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
        folder = self.folder(job["project"])
        if Path(job["filename"]).name != job["filename"] or not job["filename"].endswith(".txt"):
            raise ValueError("交付文件名无效")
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
                create_file(target, job["output"].encode())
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
