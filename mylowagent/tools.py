"""Agent 可用的本地工具：列目录、读文件、写文件、执行命令。

所有文件操作都被限制在 workspace 内；命令执行带有危险命令黑名单和超时。
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
from pathlib import Path


class ToolError(RuntimeError):
    pass


_FINISH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": (
            "报告当前子任务的最终结果。只有确认完成标准已满足时才设置 success=true；"
            "如果反复失败、缺少信息或无法继续，设置 success=false 并说明原因，系统会自动拆分任务。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "success": {"type": "boolean", "description": "子任务是否成功完成"},
                "summary": {
                    "type": "string",
                    "description": "成功时写实际产物和验证证据；失败时写失败原因",
                },
            },
            "required": ["success", "summary"],
        },
    },
}

_DENY_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+(?=/|/\*|~|~/\*)(\s|$)"), "禁止删除根目录/家目录"),
    (re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(\s|$)"), "禁止递归删除根目录"),
    (re.compile(r"--no-preserve-root"), "禁止绕过根目录保护"),
    (re.compile(r":\s*\(\s*\)\s*\{.*\};?\s*:"), "禁止 fork bomb"),
    (re.compile(r"\bmkfs(\.\w+)?\b"), "禁止格式化文件系统"),
    (re.compile(r"\bdd\b.*\bof=/dev/"), "禁止直接写块设备"),
    (re.compile(r">\s*/dev/(sd|nvme|vd|hd)"), "禁止直接写块设备"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff)\b"), "禁止关机/重启"),
    (re.compile(r"\bsudo\b"), "禁止使用 sudo（交互式提权）"),
    (re.compile(r"\bpasswd\b"), "禁止修改系统密码"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sh|bash|zsh)\b"), "禁止管道执行远程脚本"),
    (re.compile(r"\bgit\s+push\b"), "禁止推送远程仓库"),
    (re.compile(r"\b(ssh|scp|sftp)\b"), "禁止远程登录/传输"),
    (re.compile(r"\bsystemctl\b"), "禁止操作系统服务"),
]


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{value:.1f}GB"


class Toolbox:
    def __init__(
        self,
        workspace: Path,
        *,
        allow_shell: bool = True,
        command_timeout: int = 60,
    ) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.allow_shell = allow_shell
        self.command_timeout = command_timeout

    # ------------------------------------------------------------------ 工具声明
    @property
    def names(self) -> set[str]:
        base = {"list_dir", "read_file", "write_file", "finish"}
        return base | ({"run_command"} if self.allow_shell else set())

    def schemas(self) -> list[dict]:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "list_dir",
                    "description": "列出工作目录内某个目录的文件和子目录（相对路径，默认当前目录）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "相对工作目录的路径，例如 '.' 或 'src'",
                            }
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "读取工作目录内文本文件的内容（超长会自动截断）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "相对工作目录的文件路径",
                            }
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "在工作目录内创建或覆盖文本文件，父目录会自动创建。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "相对工作目录的文件路径",
                            },
                            "content": {
                                "type": "string",
                                "description": "要写入的完整文件内容",
                            },
                        },
                        "required": ["path", "content"],
                    },
                },
            },
        ]
        if self.allow_shell:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "run_command",
                        "description": (
                            "在工作目录中执行非交互式 shell 命令并返回退出码和输出。"
                            f"超时 {self.command_timeout} 秒。适合运行测试、构建、查看目录等；"
                            "不要运行需要人工输入的命令（如 vim、less）。"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "command": {
                                    "type": "string",
                                    "description": "要执行的 bash 命令",
                                }
                            },
                            "required": ["command"],
                        },
                    },
                }
            )
        tools.append(_FINISH_SCHEMA)
        return tools

    # ------------------------------------------------------------------ 路径安全
    def _resolve(self, raw_path: str | None) -> Path:
        candidate = Path((raw_path or ".").strip() or ".")
        full = candidate.resolve() if candidate.is_absolute() else (self.workspace / candidate).resolve()
        if full != self.workspace and self.workspace not in full.parents:
            raise ToolError(f"路径超出工作目录，禁止访问：{raw_path}")
        return full

    def _relative(self, path: Path) -> str:
        try:
            rel = path.relative_to(self.workspace)
            return "." if str(rel) == "." else str(rel)
        except ValueError:
            return str(path)

    # ------------------------------------------------------------------ 调用入口
    def call(self, name: str, arguments: dict) -> tuple[str, bool]:
        """返回 (给模型看的文本结果, 是否成功)。"""
        try:
            if name == "list_dir":
                return self._list_dir(arguments), True
            if name == "read_file":
                return self._read_file(arguments), True
            if name == "write_file":
                return self._write_file(arguments), True
            if name == "run_command":
                return self._run_command(arguments), True
            if name == "finish":
                raise ToolError("finish 由执行器直接处理")
            raise ToolError(f"未知工具：{name}")
        except ToolError as exc:
            return f"错误：{exc}", False
        except Exception as exc:  # noqa: BLE001 - 工具失败应反馈给模型，而不是中断运行
            return f"工具执行异常：{type(exc).__name__}: {exc}", False

    # ------------------------------------------------------------------ 具体实现
    def _list_dir(self, arguments: dict) -> str:
        target = self._resolve(arguments.get("path"))
        if not target.exists():
            raise ToolError(f"路径不存在：{self._relative(target)}")
        if target.is_file():
            return f"{self._relative(target)} 是文件（{_human_size(target.stat().st_size)}）"
        entries = []
        try:
            for child in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
                rel = self._relative(child)
                if child.is_dir():
                    entries.append(f"{rel}/")
                else:
                    try:
                        entries.append(f"{rel} ({_human_size(child.stat().st_size)})")
                    except OSError:
                        entries.append(rel)
        except PermissionError as exc:
            raise ToolError(f"没有权限读取目录：{exc}") from exc
        listed = entries[:200]
        text = "\n".join(listed) if listed else "（空目录）"
        if len(entries) > 200:
            text += f"\n…… 共 {len(entries)} 项，仅显示前 200 项"
        return f"{self._relative(target)} 的内容：\n{text}"

    def _read_file(self, arguments: dict) -> str:
        target = self._resolve(arguments.get("path"))
        if not target.exists():
            raise ToolError(f"文件不存在：{self._relative(target)}")
        if not target.is_file():
            raise ToolError(f"不是文件：{self._relative(target)}")
        size = target.stat().st_size
        if size > 2 * 1024 * 1024:
            raise ToolError(f"文件过大（{_human_size(size)}），请改用 run_command 查看片段")
        data = target.read_bytes()
        if b"\x00" in data[:2048]:
            raise ToolError(f"看起来是二进制文件：{self._relative(target)}")
        text = data.decode("utf-8", "replace")
        limit = 12000
        truncated = len(text) > limit
        if truncated:
            text = text[:limit]
        suffix = f"\n\n……（文件共 {len(data)} 字节，已截断到 {limit} 字符）" if truncated else ""
        return f"{self._relative(target)} 的内容：\n{text}{suffix}"

    def _write_file(self, arguments: dict) -> str:
        target = self._resolve(arguments.get("path"))
        content = arguments.get("content")
        if not isinstance(content, str):
            raise ToolError("content 必须是字符串")
        if len(content.encode("utf-8")) > 2 * 1024 * 1024:
            raise ToolError("内容超过 2MB，拒绝写入")
        if target.exists() and target.is_dir():
            raise ToolError(f"目标是目录：{self._relative(target)}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"已写入 {self._relative(target)}（{len(content.encode('utf-8'))} 字节）"

    def _check_command(self, command: str) -> None:
        if not self.allow_shell:
            raise ToolError("本次运行未允许执行 shell 命令")
        if not command.strip():
            raise ToolError("命令为空")
        if len(command) > 4000:
            raise ToolError("命令过长")
        for pattern, reason in _DENY_RULES:
            if pattern.search(command):
                raise ToolError(f"命令被安全策略拒绝（{reason}）：{command[:120]}")
            # 交互式命令检查允许出现在参数里，但首词命中时直接拒绝
        first = command.strip().split()[0]
        if first in {"vim", "vi", "nano", "emacs", "less", "more", "top", "htop", "watch"}:
            raise ToolError(f"不支持交互式命令：{first}")

    def _run_command(self, arguments: dict) -> str:
        command = str(arguments.get("command") or "").strip()
        self._check_command(command)
        env = os.environ.copy()
        env.update({"TERM": "dumb", "GIT_PAGER": "cat", "PAGER": "cat", "NO_COLOR": "1"})
        try:
            process = subprocess.Popen(
                ["bash", "-c", command],
                cwd=str(self.workspace),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            raise ToolError(f"无法启动命令：{exc}") from exc

        try:
            stdout, stderr = process.communicate(timeout=self.command_timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except OSError:
                process.kill()
            process.communicate()
            raise ToolError(f"命令超时（>{self.command_timeout}s）：{command[:120]}")

        limit = 6000
        out = stdout.strip()
        err = stderr.strip()
        if len(out) > limit:
            out = out[:limit] + f"\n……（stdout 已截断，共 {len(stdout)} 字符）"
        if len(err) > limit:
            err = err[:limit] + f"\n……（stderr 已截断，共 {len(stderr)} 字符）"
        parts = [f"$ {command}", f"exit_code: {process.returncode}"]
        if out:
            parts.append(f"--- stdout ---\n{out}")
        if err:
            parts.append(f"--- stderr ---\n{err}")
        if not out and not err:
            parts.append("(无输出)")
        return "\n".join(parts)
