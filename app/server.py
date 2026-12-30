"""Loopback-only control surface for a single local operator."""
import argparse
import json
import os
import secrets
import signal
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from workspace import Workspace

UI = Path(__file__).parent / "ui"
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
VERSION = "0.4.0"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def respond(self, status, body, mime="application/json"):
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != self.server.host or self.path not in ASSETS:
            return self.respond(404, {"error": "找不到页面"})
        name, mime = ASSETS[self.path]
        self.respond(200, (UI / name).read_bytes(), mime)

    def do_POST(self):
        if (self.path != "/api" or self.headers.get("Host") != self.server.host
                or self.headers.get("Origin") != "http://" + self.server.host
                or not secrets.compare_digest(self.headers.get("X-Newma", "").encode(),
                                              self.server.token.encode())):
            return self.respond(403, {"error": "请使用终端中本次启动的完整链接重新打开。"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1100000 or self.headers.get_content_type() != "application/json":
                raise ValueError("请求格式或长度无效")
            data = json.loads(self.rfile.read(size).decode())
            if not isinstance(data, dict):
                raise ValueError("请求格式无效")
            result = self.server.workspace.handle(data)
            if data.get("action") == "state":
                result.update(version=VERSION, desktop=self.server.desktop)
        except sqlite3.IntegrityError:
            return self.respond(409, {"error": "名称或请求已存在"})
        except (TypeError, KeyError, RecursionError, sqlite3.ProgrammingError,
                UnicodeError, json.JSONDecodeError, OverflowError):
            return self.respond(400, {"error": "请求字段无效"})
        except ValueError as exc:
            return self.respond(400, {"error": str(exc)})
        except (OSError, sqlite3.Error):
            return self.respond(500, {"error": "读写失败，请检查本机数据目录。"})
        self.respond(200, result)


class Server(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, workspace, port, desktop=False):
        self.desktop = desktop
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.token = secrets.token_urlsafe(32)
        self.workspace = workspace


def desktop_pipe(server):
    # Native selection travels on the inherited pipe, outside the HTTP API.
    workspace = server.workspace
    try:
        for line in sys.stdin.buffer:
            try:
                data = json.loads(line)
                with workspace.lock:
                    if data["action"] == "open":
                        result = workspace.open_folder(data["path"])
                    elif data["action"] == "folder":
                        result = {"path": workspace.linked_folder(data["project"])["path"]}
                    elif data["action"] == "pick":
                        result = workspace.pick_file(data["project"], data["path"])
                    else:
                        raise ValueError("未知操作")
            except (OSError, sqlite3.Error, KeyError, TypeError):
                result = {"error": "请核对目录、文件类型及访问权限"}
            except ValueError as exc:
                result = {"error": str(exc)}
            print(json.dumps(result), flush=True)
    finally:
        server.shutdown()


def main():
    parser = argparse.ArgumentParser(description="Newma Agent")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--desktop", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data", type=Path, default=Path.home() / ".local/share/newma-agent")
    args = parser.parse_args()
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    workspace = Workspace(args.data.expanduser())
    try:
        with Server(workspace, args.port, args.desktop) as server:
            if args.desktop:
                threading.Thread(target=desktop_pipe, args=(server,), daemon=True).start()
            print(f"http://{server.host}/#{server.token}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        workspace.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise SystemExit(f"启动失败，请检查数据目录或端口。{exc}") from None
