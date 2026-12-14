"""本地 Web 服务：静态页面 + JSON API + SSE 实时进度。"""

from __future__ import annotations

import hmac
import json
import mimetypes
import threading
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from .agent import Agent
from .config import Settings
from .errors import RunCancelled
from .llm import OllamaClient, OllamaError
from .tasktree import RunOptions, RunState, normalize_host

WEB_DIR = Path(__file__).resolve().with_name("web")


class App:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.runs: dict[str, RunState] = {}
        self.agents: dict[str, Agent] = {}
        self.lock = threading.Lock()

    # ------------------------------------------------------------------ 运行管理
    def start_run(self, task: str, options_payload: dict | None) -> RunState:
        options = RunOptions.from_payload(options_payload, settings=self.settings)
        state = RunState(
            task,
            model=options.model,
            host=options.ollama_host,
            options=options,
        )
        with self.lock:
            self.runs[state.id] = state
            # 只保留最近 20 次运行的内存记录
            if len(self.runs) > 20:
                oldest = sorted(self.runs.values(), key=lambda r: r.started_at)[0]
                if oldest.status != "running":
                    self.runs.pop(oldest.id, None)
                    self.agents.pop(oldest.id, None)
        thread = threading.Thread(
            target=self._run_thread, args=(state,), name=f"agent-{state.id}", daemon=True
        )
        thread.start()
        return state

    def cancel(self, run_id: str) -> bool:
        state = self.runs.get(run_id)
        if not state or state.status not in {"pending", "running"}:
            return False
        state.cancel.set()
        state.bus.emit("log", level="warn", text="收到取消请求，正在中止…")
        agent = self.agents.get(run_id)
        if agent is not None:
            agent.llm.abort()
        return True

    def _run_thread(self, state: RunState) -> None:
        agent: Agent | None = None
        try:
            agent = Agent(state, self.settings)
            with self.lock:
                self.agents[state.id] = agent
            ok = agent.run()
            root = state.nodes.get(state.root_id or "")
            if ok:
                summary = (root.result if root else "") or "全部步骤已完成"
            else:
                failed = [
                    node
                    for node in state.nodes.values()
                    if node.status == "failed" and not node.children
                ]
                summary = (
                    f"{len(failed)} 个步骤失败"
                    + (f"：{failed[0].error}" if failed and failed[0].error else "")
                    if failed
                    else "任务未完成"
                )
            state.finish("completed" if ok else "failed", summary)
        except RunCancelled:
            if agent is not None:
                agent.cancel_pending()
            state.finish("cancelled", "运行已被用户取消")
        except OllamaError as exc:
            if agent is not None:
                agent.cancel_pending()
            if state.cancel.is_set():
                state.finish("cancelled", "运行已被用户取消")
            else:
                state.bus.emit("log", level="error", text=str(exc))
                state.finish("failed", str(exc))
        except Exception as exc:  # noqa: BLE001 - 后台线程必须兜底
            if agent is not None:
                agent.cancel_pending()
            state.bus.emit(
                "log",
                level="error",
                text="内部错误：" + "".join(
                    traceback.format_exception_only(type(exc), exc)
                ).strip(),
            )
            state.finish("failed", f"内部错误：{exc}")
        finally:
            with self.lock:
                self.agents.pop(state.id, None)
            self._save_run(state)

    def _save_run(self, state: RunState) -> None:
        try:
            runs_dir = self.settings.state_dir / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)
            path = runs_dir / f"{state.id}.json"
            path.write_text(
                json.dumps(state.snapshot(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            state.bus.emit("log", level="info", text=f"运行记录已保存：{path}")
        except OSError:
            pass


class Handler(BaseHTTPRequestHandler):
    server_version = "MyLowAgent/0.1"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - 覆盖父类
        if self.app.settings.debug_http:  # type: ignore[attr-defined]
            super().log_message(fmt, *args)

    # ------------------------------------------------------------------ 访问口令
    def _cookies(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                result[key.strip()] = unquote(value.strip())
        return result

    @staticmethod
    def _query_token(parsed) -> str:
        values = parse_qs(parsed.query).get("token") or []
        return values[0].strip() if values else ""

    def _authorized(self, parsed) -> bool:
        expected = self.app.settings.auth_token
        if not expected:
            return True
        supplied = (self.headers.get("X-Auth-Token") or "").strip()
        if not supplied:
            header = (self.headers.get("Authorization") or "").strip()
            if header.lower().startswith("bearer "):
                supplied = header[7:].strip()
        if not supplied:
            supplied = self._query_token(parsed)
        if not supplied:
            supplied = self._cookies().get("mla_token", "")
        return hmac.compare_digest(supplied, expected)

    def _unauthorized(self) -> None:
        message = "需要访问口令：请用启动时设置的 --token 打开页面，或通过 X-Auth-Token 请求头访问。"
        if self.path.startswith("/api/"):
            self._json({"error": message}, status=401)
            return
        body = (
            "<!doctype html><meta charset=\"utf-8\">"
            "<title>需要访问口令</title>"
            "<body style=\"margin:0;display:grid;place-items:center;height:100vh;"
            "background:#0b1015;color:#dbe6f1;font-family:system-ui,sans-serif\">"
            f"<div style=\"max-width:520px;padding:24px;border:1px solid #223041;"
            f"border-radius:14px;background:#131c26\"><h1 style=\"font-size:16px;"
            f"margin:0 0 10px\">需要访问口令</h1><p style=\"margin:0;color:#7f91a6;"
            f"font-size:13px;line-height:1.7\">{message}</p></div></body>"
        ).encode("utf-8")
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------ HTTP 入口
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if not self._authorized(parsed):
            self._unauthorized()
            return

        # 口令出现在 URL 中时，转存为 HttpOnly Cookie 并重定向，避免口令留在地址栏
        if self.app.settings.auth_token and self._query_token(parsed):
            rest = {
                key: value
                for key, value in parse_qs(parsed.query, keep_blank_values=True).items()
                if key != "token"
            }
            location = path or "/"
            if rest:
                location += "?" + urlencode(rest, doseq=True)
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", location)
            self.send_header(
                "Set-Cookie",
                "mla_token="
                + quote(self.app.settings.auth_token, safe="")
                + "; HttpOnly; SameSite=Lax; Path=/",
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/api/info":
            self._json(
                {
                    **self.app.settings.public(),
                    "running": sum(
                        1 for run in self.app.runs.values() if run.status == "running"
                    ),
                }
            )
            return
        if path == "/api/health":
            query = parse_qs(parsed.query)
            raw_host = (query.get("host") or [""])[0]
            host = normalize_host(raw_host, self.app.settings.ollama_host)
            if not host:
                self._json(
                    {"ok": False, "host": "", "error": "模型服务地址无效"},
                    status=400,
                )
                return
            model = (query.get("model") or [""])[0].strip() or self.app.settings.model
            client = OllamaClient(host, model, timeout=8)
            self._json(client.health())
            return
        if path == "/api/models":
            raw_host = (parse_qs(parsed.query).get("host") or [""])[0]
            host = normalize_host(raw_host, self.app.settings.ollama_host)
            if not host:
                self._json(
                    {
                        "ok": False,
                        "host": "",
                        "models": [],
                        "error": "模型服务地址无效，示例：http://192.168.3.39:11434",
                    },
                    status=400,
                )
                return
            try:
                client = OllamaClient(host, "", timeout=8)
                models = client.list_models(timeout=8)
                self._json({"ok": True, "host": host, "models": models})
            except Exception as exc:  # noqa: BLE001 - 地址不可达要反馈给页面
                self._json(
                    {
                        "ok": False,
                        "host": host,
                        "models": [],
                        "error": f"无法获取模型列表：{exc}",
                    }
                )
            return
        if path.startswith("/api/runs/"):
            parts = path.strip("/").split("/")  # ["api", "runs", "<id>", ...]
            if len(parts) >= 3:
                run_id = parts[2]
                suffix = parts[3] if len(parts) > 3 else None
                state = self.app.runs.get(run_id)
                if state is None:
                    self._json({"error": "运行不存在"}, status=404)
                    return
                if suffix == "events":
                    self._sse(state, parsed.query)
                    return
                if suffix is None:
                    self._json(state.snapshot())
                    return
            self._json({"error": "未知接口"}, status=404)
            return
        self._static(path)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._authorized(parsed):
            self._unauthorized()
            return
        if parsed.path == "/api/runs":
            payload = self._read_json()
            if payload is None:
                return
            task = str(payload.get("task") or "").strip()
            if not task:
                self._json({"error": "任务描述不能为空"}, status=400)
                return
            if len(task) > 4000:
                self._json({"error": "任务描述过长（上限 4000 字）"}, status=400)
                return
            if not self.app.settings.workspace.exists():
                self._json({"error": "工作目录不存在"}, status=500)
                return
            options = payload.get("options") or {}
            if not isinstance(options, dict):
                self._json({"error": "options 必须是 JSON 对象"}, status=400)
                return
            try:
                state = self.app.start_run(task, options)
            except ValueError as exc:
                self._json({"error": str(exc)}, status=400)
                return
            self._json(
                {
                    "run_id": state.id,
                    "snapshot": state.snapshot(),
                },
                status=201,
            )
            return

        if parsed.path.startswith("/api/runs/") and parsed.path.endswith("/cancel"):
            parts = parsed.path.strip("/").split("/")
            run_id = parts[2] if len(parts) > 2 else ""
            if self.app.cancel(run_id):
                self._json({"ok": True})
            else:
                self._json({"error": "运行不存在或已结束"}, status=404)
            return

        self._json({"error": "未知接口"}, status=404)

    # ------------------------------------------------------------------ SSE
    def _sse(self, state: RunState, query: str) -> None:
        since = 0
        header_id = self.headers.get("Last-Event-ID")
        if header_id:
            try:
                since = int(header_id)
            except ValueError:
                since = 0
        else:
            raw = parse_qs(query).get("after", ["0"])[0]
            try:
                since = int(raw)
            except ValueError:
                since = 0

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                events = state.bus.after(since, timeout=10.0)
                if events:
                    for event in events:
                        since = int(event["seq"])
                        data = json.dumps(event, ensure_ascii=False)
                        self.wfile.write(
                            f"id: {since}\ndata: {data}\n\n".encode("utf-8")
                        )
                    self.wfile.flush()
                else:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                if state.bus.closed and state.bus.last_seq <= since:
                    break
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            pass
        finally:
            self.close_connection = True

    # ------------------------------------------------------------------ 静态资源
    def _static(self, path: str) -> None:
        relative = "index.html" if path in {"", "/", "/index.html"} else path.lstrip("/")
        candidate = (WEB_DIR / relative).resolve()
        web_root = WEB_DIR.resolve()
        if web_root not in candidate.parents and candidate != web_root:
            self._json({"error": "禁止访问"}, status=403)
            return
        if not candidate.is_file():
            self._json({"error": "页面不存在"}, status=404)
            return
        content_type = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {
            "application/javascript",
            "application/json",
        }:
            content_type += "; charset=utf-8"
        data = candidate.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ------------------------------------------------------------------ 工具
    def _read_json(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json({"error": "请求体为空"}, status=400)
            return None
        if length > 2 * 1024 * 1024:
            self._json({"error": "请求体过大"}, status=413)
            return None
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "请求体不是合法 JSON"}, status=400)
            return None
        if not isinstance(payload, dict):
            self._json({"error": "请求体必须是 JSON 对象"}, status=400)
            return None
        return payload

    def _json(self, payload: dict, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class AgentHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, app: App, handler=Handler) -> None:
        self.app = app
        super().__init__(address, handler)


def create_server(settings: Settings) -> AgentHTTPServer:
    app = App(settings)
    server = AgentHTTPServer((settings.bind, settings.port), app)
    return server


def _lan_addresses() -> list[str]:
    """尽力枚举本机局域网 IPv4 地址，用于打印访问提示。"""
    addresses: list[str] = []
    try:
        import socket

        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for info in infos:
            address = info[4][0]
            if address not in addresses and not address.startswith("127."):
                addresses.append(address)
    except OSError:
        pass
    if not addresses:
        # 无法解析主机名时，用一个不会真正发包的 UDP connect 获取默认出口地址
        try:
            import socket

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("192.168.3.1", 80))
                address = probe.getsockname()[0]
                if not address.startswith("127."):
                    addresses.append(address)
        except OSError:
            pass
    return addresses


def serve(settings: Settings) -> None:
    server = create_server(settings)
    host, port = server.server_address[0], server.server_address[1]
    wildcard = host in {"0.0.0.0", "::", "[::]"}
    local = "127.0.0.1" if wildcard else host
    print(f"MyLowAgent 已启动：http://{local}:{port}", flush=True)
    if wildcard:
        lan = _lan_addresses()
        if lan:
            for address in lan:
                print(f"局域网访问：http://{address}:{port}", flush=True)
        else:
            print("局域网访问：http://<本机局域网IP>:%d" % port, flush=True)
        print(
            "警告：服务已监听所有网卡"
            + ("，请把 --token 口令告知使用者。" if settings.auth_token else "，且没有设置访问口令，请只在可信网络中这样运行。"),
            flush=True,
        )
    if settings.auth_token:
        print("访问口令已启用：打开页面时使用 http://<地址>:%d/?token=<口令>" % port, flush=True)
    print(f"模型：{settings.model} @ {settings.ollama_host}", flush=True)
    print(f"工作目录：{settings.workspace}", flush=True)
    print("按 Ctrl+C 停止", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n正在关闭…")
    finally:
        server.shutdown()
        server.server_close()
