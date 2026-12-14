"""任务树、运行状态与事件总线。

Agent 在后台线程里修改任务树，Web 层通过事件总线把变化实时推给浏览器。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse


def normalize_host(raw, fallback: str = "") -> str:
    """把用户输入的模型服务地址规范化；非法地址返回空字符串。"""
    text = str(raw or "").strip()
    if not text:
        return fallback
    if len(text) > 500:
        return ""
    if "://" not in text:
        text = "http://" + text
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    try:
        parsed.port  # noqa: B018 - 端口非法时 urlparse 会在这里抛错
    except ValueError:
        return ""
    if parsed.query or parsed.fragment:
        return ""
    return text.rstrip("/")


@dataclass
class RunOptions:
    max_depth: int = 3
    max_actions: int = 8
    allow_shell: bool = True
    model: str = ""
    ollama_host: str = ""

    @classmethod
    def from_payload(cls, payload: dict | None, *, settings) -> "RunOptions":
        payload = payload or {}
        try:
            depth = int(payload.get("max_depth", settings.max_depth))
        except (TypeError, ValueError):
            depth = settings.max_depth
        try:
            actions = int(payload.get("max_actions", settings.max_actions))
        except (TypeError, ValueError):
            actions = settings.max_actions
        allow_shell = payload.get("allow_shell", settings.allow_shell)

        if "ollama_host" in payload:
            host = normalize_host(payload.get("ollama_host"))
            if not host:
                raise ValueError(
                    "模型服务地址无效，示例：http://192.168.3.39:11434"
                )
        else:
            host = settings.ollama_host

        model = str(payload.get("model") or "").strip()[:200]
        if not model:
            model = settings.model
        if not model:
            raise ValueError("请填写模型名称")

        return cls(
            max_depth=max(1, min(depth, 6)),
            max_actions=max(2, min(actions, 16)),
            allow_shell=bool(allow_shell),
            model=model,
            ollama_host=host,
        )

    def public(self) -> dict:
        return {
            "max_depth": self.max_depth,
            "max_actions": self.max_actions,
            "allow_shell": self.allow_shell,
            "model": self.model,
            "ollama_host": self.ollama_host,
        }


@dataclass
class Node:
    id: str
    title: str
    done_when: str
    depth: int
    parent: str | None = None
    status: str = "pending"  # pending/planning/running/done/failed/cancelled
    complex: bool = False
    children: list[str] = field(default_factory=list)
    result: str = ""
    error: str = ""
    attempts: int = 0
    actions: int = 0
    tools_used: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    def to_dict(self) -> dict:
        end = self.finished_at or (time.time() if self.status in {"running", "planning"} else None)
        duration = round(max(0.0, end - self.started_at), 1) if (end and self.started_at) else 0.0
        return {
            "id": self.id,
            "title": self.title,
            "done_when": self.done_when,
            "depth": self.depth,
            "parent": self.parent,
            "status": self.status,
            "complex": self.complex,
            "children": list(self.children),
            "result": self.result,
            "error": self.error,
            "attempts": self.attempts,
            "actions": self.actions,
            "tools_used": self.tools_used,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration": duration,
        }


class EventBus:
    """带序号的内存事件流，支持 SSE 断线重放。"""

    def __init__(self, max_events: int = 12000) -> None:
        self._events: list[dict] = []
        self._seq = 0
        self._cond = threading.Condition()
        self._closed = False
        self._max_events = max_events

    def emit(self, event_type: str, **payload) -> dict:
        with self._cond:
            self._seq += 1
            event = {"seq": self._seq, "type": event_type, "ts": time.time(), **payload}
            self._events.append(event)
            if len(self._events) > self._max_events:
                self._events = self._events[-self._max_events :]
            self._cond.notify_all()
            return event

    def after(self, seq: int, timeout: float = 15.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._seq <= seq and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._cond.wait(remaining)
            return [event for event in self._events if event["seq"] > seq]

    @property
    def last_seq(self) -> int:
        with self._cond:
            return self._seq

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class RunState:
    def __init__(self, goal: str, *, model: str, host: str, options: RunOptions) -> None:
        self.id = "run_" + uuid.uuid4().hex[:10]
        self.goal = goal
        self.model = model
        self.host = host
        self.options = options
        self.root_id: str | None = None
        self.nodes: dict[str, Node] = {}
        self.order: list[str] = []
        self.status = "pending"
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.phase = "排队中"
        self.summary = ""
        self.cancel = threading.Event()
        self.bus = EventBus()
        self.lock = threading.RLock()
        self.stats = {
            "llm_calls": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "tool_calls": 0,
        }

    # ------------------------------------------------------------------ 节点操作
    def add_node(
        self,
        *,
        title: str,
        done_when: str = "",
        depth: int = 0,
        parent: str | None = None,
        complex_: bool = False,
    ) -> Node:
        node = Node(
            id="n" + uuid.uuid4().hex[:8],
            title=title.strip() or "未命名任务",
            done_when=done_when.strip(),
            depth=depth,
            parent=parent,
            complex=complex_,
        )
        with self.lock:
            self.nodes[node.id] = node
            self.order.append(node.id)
            if parent and parent in self.nodes:
                self.nodes[parent].children.append(node.id)
        return node

    def emit_node(self, node: Node) -> None:
        self.bus.emit("node", node=node.to_dict())

    # ------------------------------------------------------------------ 统计 / 进度
    def add_usage(self, prompt_tokens: int, output_tokens: int, *, calls: int = 1) -> None:
        with self.lock:
            self.stats["llm_calls"] += calls
            self.stats["tokens_in"] += int(prompt_tokens or 0)
            self.stats["tokens_out"] += int(output_tokens or 0)

    def add_tool_calls(self, count: int = 1) -> None:
        with self.lock:
            self.stats["tool_calls"] += count

    def progress(self) -> dict:
        with self.lock:
            nodes = list(self.nodes.values())
            leaves = [n for n in nodes if not n.children]
            done = sum(1 for n in leaves if n.status == "done")
            failed = sum(1 for n in leaves if n.status == "failed")
            total = len(leaves)
            percent = 100.0 if self.status == "completed" else (done / total * 100.0 if total else 0.0)
            return {
                "percent": round(percent, 1),
                "done_leaves": done,
                "failed_leaves": failed,
                "total_leaves": total,
                "nodes_total": len(nodes),
                "nodes_done": sum(1 for n in nodes if n.status == "done"),
                "nodes_failed": sum(1 for n in nodes if n.status == "failed"),
                "nodes_running": sum(1 for n in nodes if n.status in {"running", "planning"}),
            }

    # ------------------------------------------------------------------ 快照
    def snapshot(self) -> dict:
        with self.lock:
            nodes = {nid: self.nodes[nid].to_dict() for nid in self.order}
            stats = dict(self.stats)
            stats["elapsed"] = round(
                (self.finished_at or time.time()) - self.started_at, 1
            )
            return {
                "id": self.id,
                "goal": self.goal,
                "status": self.status,
                "phase": self.phase,
                "summary": self.summary,
                "model": self.model,
                "host": self.host,
                "root_id": self.root_id,
                "options": self.options.public(),
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "nodes": nodes,
                "order": list(self.order),
                "stats": stats,
                "progress": self.progress(),
            }

    def emit_run(self) -> None:
        self.bus.emit(
            "run",
            status=self.status,
            phase=self.phase,
            summary=self.summary,
            progress=self.progress(),
            stats=dict(self.stats),
        )

    def mark_running(self, phase: str) -> None:
        changed = self.status != "running" or self.phase != phase
        self.status = "running"
        self.phase = phase
        if changed:
            self.emit_run()

    def finish(self, status: str, summary: str = "") -> None:
        self.status = status
        self.summary = summary
        self.phase = {
            "completed": "已完成",
            "failed": "执行失败",
            "cancelled": "已取消",
        }.get(status, status)
        self.finished_at = time.time()
        self.emit_run()
        self.bus.emit(
            "done",
            status=status,
            summary=summary,
            progress=self.progress(),
            stats=dict(self.stats),
            elapsed=round(self.finished_at - self.started_at, 1),
        )
        self.bus.close()
