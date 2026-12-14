"""编排器：规划 → 执行 → 失败自动拆分 → 汇总。"""

from __future__ import annotations

import time
from pathlib import Path

from .config import Settings
from .errors import RunCancelled
from .executor import Executor
from .llm import OllamaClient
from .planner import Planner
from .tasktree import Node, RunState
from .tools import Toolbox
from .verifier import Verifier


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


class Agent:
    def __init__(self, state: RunState, settings: Settings) -> None:
        self.state = state
        self.settings = settings
        self.options = state.options
        self.max_depth = min(self.options.max_depth, settings.max_depth)
        self.max_nodes = settings.max_nodes
        self.llm = OllamaClient(
            self.options.ollama_host or settings.ollama_host,
            self.options.model or settings.model,
            timeout=settings.request_timeout,
            think=settings.think,
            num_ctx=settings.num_ctx,
            keep_alive=settings.keep_alive,
        )
        self.toolbox = Toolbox(
            settings.workspace,
            allow_shell=self.options.allow_shell,
            command_timeout=settings.command_timeout,
        )
        self.planner = Planner(self.llm, settings)
        self.executor = Executor(self.llm, self.toolbox, settings)
        self.verifier = Verifier(self.llm, settings)
        self.recent: list[str] = []
        self._hint = self._workspace_hint()
        self._token_buf: list[str] = []
        self._last_token = 0.0

    # ------------------------------------------------------------------ 入口
    def run(self) -> bool:
        state = self.state
        state.mark_running("规划中")
        root = state.add_node(
            title=state.goal,
            done_when="用户目标被完整达成",
            depth=0,
            parent=None,
        )
        state.root_id = root.id
        state.emit_node(root)
        self.log("info", f"目标：{state.goal}", root)
        self.log("info", f"模型 {state.model} ｜ 工作目录 {self.settings.workspace}", root)

        self.update(root, status="planning", started_at=time.time())
        self.log("plan", "正在生成执行计划…", root)
        expanded = self._expand(root, reason="", is_root=True)
        if not expanded:
            self.log("warn", "规划未产出有效步骤，直接尝试执行整个目标", root)
            self.update(root, status="pending", error="")

        ok = self._process(root)
        self.check_cancel()
        return ok

    # ------------------------------------------------------------------ 事件 / 状态
    def log(self, level: str, text: str, node: Node | None = None) -> None:
        self.state.bus.emit(
            "log",
            level=level,
            text=text,
            node_id=node.id if node else None,
        )

    def update(self, node: Node, **fields) -> None:
        with self.state.lock:
            for key, value in fields.items():
                setattr(node, key, value)
        self.state.emit_node(node)

    def _emit_stats(self) -> None:
        elapsed = round(time.time() - self.state.started_at, 1)
        self.state.bus.emit("stats", stats=dict(self.state.stats), elapsed=elapsed)

    def check_cancel(self) -> None:
        if self.state.cancel.is_set():
            raise RunCancelled()

    # ------------------------------------------------------------------ 递归处理
    def _process(self, node: Node) -> bool:
        self.check_cancel()
        if node.status == "done":
            return True

        if node.children:
            return self._process_children(node)

        # 规划阶段被标记为 complex：执行前先拆小
        if node.complex and node.depth < self.max_depth and self._has_budget():
            self.log("plan", f"该步骤较大，执行前自动拆分：{node.title}", node)
            if self._expand(node, reason="规划时标记为复杂步骤", is_root=False):
                return self._process_children(node)

        if self._execute_leaf(node):
            return True

        # 执行失败 / 未完成：继续拆分，直到达到深度上限
        if node.depth < self.max_depth and self._has_budget():
            self.log(
                "plan",
                f"步骤未完成，自动拆分后重试：{node.title}",
                node,
            )
            if self._expand(node, reason=node.error or "子任务未能完成", is_root=False):
                if self._process_children(node):
                    return True
                self.update(
                    node,
                    status="failed",
                    finished_at=time.time(),
                    error=node.error or "拆分后的子任务未全部完成",
                )
                return False

        if node.status != "failed":
            self.update(
                node,
                status="failed",
                finished_at=time.time(),
                error=node.error or "任务未完成",
            )
        elif node.finished_at is None:
            self.update(node, finished_at=time.time())
        return False

    def _process_children(self, node: Node) -> bool:
        self.check_cancel()
        self.state.mark_running("执行计划" if node.depth == 0 else "执行子任务")
        self.update(
            node,
            status="running",
            started_at=node.started_at or time.time(),
        )
        ok_all = True
        children = list(node.children)
        for child_id in children:
            self.check_cancel()
            child = self.state.nodes.get(child_id)
            if child is None:
                continue
            if not self._process(child):
                ok_all = False

        if ok_all:
            summary = f"{len(children)}/{len(children)} 个子任务完成"
            self.update(
                node,
                status="done",
                result=summary,
                error="",
                finished_at=time.time(),
            )
            if node.depth > 0:
                self.recent.append(f"{node.title} → {summary}")
                self.recent = self.recent[-8:]
            return True

        failed = sum(
            1
            for cid in children
            if (child := self.state.nodes.get(cid)) and child.status == "failed"
        )
        error = node.error or f"{failed}/{len(children)} 个子任务失败"
        self.update(
            node,
            status="failed",
            error=error,
            finished_at=time.time(),
        )
        return False

    # ------------------------------------------------------------------ 规划
    def _expand(self, node: Node, *, reason: str, is_root: bool) -> bool:
        self.check_cancel()
        previous_status = node.status
        self.update(node, status="planning", started_at=node.started_at or time.time())
        self.state.mark_running("规划中" if is_root else "拆分任务")
        self._emit_stats()

        plan = self.planner.plan(
            goal=self.state.goal,
            focus=node.title,
            path=self._path_of(node),
            reason=reason,
            is_root=is_root,
            workspace_hint=self._hint if is_root else "",
            context=self._context_text(),
        )
        self.state.add_usage(plan.prompt_tokens, plan.output_tokens, calls=plan.calls)
        self._emit_stats()

        if not plan.steps:
            self.update(
                node,
                status=previous_status if previous_status != "planning" else "pending",
                error=plan.error,
            )
            self.log("error", f"规划失败：{plan.error or '没有可用步骤'}", node)
            return False

        created: list[Node] = []
        skipped = 0
        for step in plan.steps:
            if len(self.state.nodes) >= self.max_nodes:
                skipped += 1
                continue
            child = self.state.add_node(
                title=step.title,
                done_when=step.done_when,
                depth=node.depth + 1,
                parent=node.id,
                complex_=step.complex,
            )
            created.append(child)
            self.state.emit_node(child)

        if not created:
            self.update(node, status=previous_status, error="")
            self.log("error", f"达到节点数量上限（{self.max_nodes}），无法继续拆分", node)
            return False

        complex_count = sum(1 for child in created if child.complex)
        self.update(node, status="running", error="", result="")
        detail = f"，其中 {complex_count} 个复杂步骤将在执行前继续拆分" if complex_count else ""
        if skipped:
            detail += f"，{skipped} 个步骤因节点上限被忽略"
        self.log(
            "plan",
            f"规划出 {len(created)} 个步骤（{plan.duration}s，"
            f"{plan.output_tokens} tok）{detail}",
            node,
        )
        return True

    # ------------------------------------------------------------------ 执行
    def _execute_leaf(self, node: Node) -> bool:
        self.check_cancel()
        self.state.mark_running("执行任务")
        self.update(
            node,
            status="running",
            attempts=node.attempts + 1,
            started_at=time.time(),
            error="",
            result="",
        )
        self.log("run", f"开始执行：{node.title}", node)
        self._emit_stats()
        self._reset_stream(node)

        def log(level: str, text: str) -> None:
            self.log(level, text, node)

        started = time.time()
        result = self.executor.run(
            title=node.title,
            done_when=node.done_when,
            path=self._path_of(node),
            context=self._context_text(),
            max_actions=self.options.max_actions,
            log=log,
            on_token=lambda text: self._stream_token(node, text),
            should_cancel=self.check_cancel,
        )
        self._flush_stream(node)

        self.state.add_usage(
            result.tokens_in, result.tokens_out, calls=result.llm_calls
        )
        self.state.add_tool_calls(result.tools_used)

        node.tokens_in += result.tokens_in
        node.tokens_out += result.tokens_out
        node.actions += result.actions
        node.tools_used += result.tools_used

        # 独立复核：防止模型在没有满足完成标准时自报成功
        if (
            result.success
            and self.settings.verify
            and result.tools_used > 0
        ):
            self.log("verify", "正在进行独立复核…", node)
            verification = self.verifier.verify(
                done_when=node.done_when,
                summary=result.summary,
                evidence=result.evidence,
                log=log,
            )
            if not verification.skipped:
                verdict = "通过" if verification.done else "未通过"
                self.log(
                    "verify",
                    f"独立复核{verdict}：{verification.reason or '（无说明）'}",
                    node,
                )
                self.state.add_usage(
                    verification.prompt_tokens,
                    verification.output_tokens,
                    calls=verification.calls,
                )
                node.tokens_in += verification.prompt_tokens
                node.tokens_out += verification.output_tokens
                if not verification.done:
                    result.success = False
                    result.error = "独立复核未通过：" + (
                        verification.reason or "工具证据与完成标准不一致"
                    )

        self._emit_stats()

        if result.success:
            self.update(
                node,
                status="done",
                result=result.summary,
                error="",
                finished_at=time.time(),
            )
            self.log(
                "success",
                f"完成：{node.title}（{round(time.time() - started, 1)}s）",
                node,
            )
            self.recent.append(f"{node.title} → {_clip(result.summary, 240)}")
            self.recent = self.recent[-8:]
            return True

        error = result.error or _clip(result.summary, 300) or "任务未完成"
        self.update(
            node,
            status="failed",
            error=error,
            finished_at=time.time(),
        )
        self.log("warn", f"未完成：{node.title}｜{_clip(error, 200)}", node)
        return False

    # ------------------------------------------------------------------ 流式输出
    def _reset_stream(self, node: Node) -> None:
        self._token_buf.clear()
        self._last_token = 0.0
        self.state.bus.emit("token", node_id=node.id, text="", reset=True)

    def _stream_token(self, node: Node, text: str) -> None:
        self._token_buf.append(text)
        now = time.monotonic()
        if now - self._last_token >= 0.35:
            self._flush_stream(node)

    def _flush_stream(self, node: Node) -> None:
        if not self._token_buf:
            return
        text = "".join(self._token_buf)
        self._token_buf.clear()
        self._last_token = time.monotonic()
        self.state.bus.emit("token", node_id=node.id, text=text)

    # ------------------------------------------------------------------ 辅助
    def _path_of(self, node: Node) -> str:
        titles: list[str] = []
        current: Node | None = node
        seen: set[str] = set()
        while current and current.id not in seen:
            seen.add(current.id)
            titles.append(current.title)
            current = (
                self.state.nodes.get(current.parent) if current.parent else None
            )
        return _clip(" / ".join(reversed(titles)), 400)

    def _context_text(self) -> str:
        if not self.recent:
            return ""
        return "\n".join(f"- {_clip(item, 260)}" for item in self.recent[-6:])

    def _workspace_hint(self) -> str:
        workspace = Path(self.settings.workspace)
        try:
            entries = sorted(
                workspace.iterdir(), key=lambda p: (p.is_file(), p.name.lower())
            )
        except OSError:
            return ""
        lines = []
        for path in entries:
            if path.name in {".git", "__pycache__", "node_modules", ".venv"}:
                continue
            if path.is_dir():
                lines.append(f"{path.name}/")
            else:
                try:
                    lines.append(f"{path.name} ({path.stat().st_size}B)")
                except OSError:
                    lines.append(path.name)
            if len(lines) >= 25:
                lines.append("……")
                break
        return "、".join(lines)

    def _has_budget(self) -> bool:
        return len(self.state.nodes) < self.max_nodes

    def cancel_pending(self) -> None:
        now = time.time()
        with self.state.lock:
            pending = [
                node
                for node in self.state.nodes.values()
                if node.status in {"pending", "planning", "running"}
            ]
        for node in pending:
            self.update(node, status="cancelled", finished_at=now)
