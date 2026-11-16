"""全局配置。所有项都可以通过环境变量覆盖。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _default_state_dir() -> Path:
    raw = os.environ.get("MYLOWAGENT_STATE_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    base = os.environ.get("XDG_STATE_HOME")
    if base:
        return Path(base).expanduser().resolve() / "mylowagent"
    return Path.home() / ".local" / "state" / "mylowagent"


@dataclass
class Settings:
    # Ollama
    ollama_host: str = field(
        default_factory=lambda: os.environ.get(
            "MYLOWAGENT_OLLAMA_HOST", "http://192.168.3.39:11434"
        ).rstrip("/")
    )
    model: str = field(
        default_factory=lambda: os.environ.get("MYLOWAGENT_MODEL", "bonsai-2:latest")
    )
    # think 会显著增加生成 token（本机模型约 3-4 tok/s），默认关闭
    think: bool = field(default_factory=lambda: _env_bool("MYLOWAGENT_THINK", False))
    temperature: float = field(
        default_factory=lambda: _env_float("MYLOWAGENT_TEMPERATURE", 0.15)
    )
    request_timeout: int = field(
        default_factory=lambda: _env_int("MYLOWAGENT_REQUEST_TIMEOUT", 900)
    )
    num_ctx: int = field(default_factory=lambda: _env_int("MYLOWAGENT_NUM_CTX", 16384))
    keep_alive: str = field(
        default_factory=lambda: os.environ.get("MYLOWAGENT_KEEP_ALIVE", "30m")
    )

    # 规划 / 执行预算
    max_depth: int = field(default_factory=lambda: _env_int("MYLOWAGENT_MAX_DEPTH", 3))
    max_steps: int = field(default_factory=lambda: _env_int("MYLOWAGENT_MAX_STEPS", 6))
    max_split_steps: int = field(
        default_factory=lambda: _env_int("MYLOWAGENT_MAX_SPLIT_STEPS", 4)
    )
    max_actions: int = field(default_factory=lambda: _env_int("MYLOWAGENT_MAX_ACTIONS", 8))
    max_nodes: int = field(default_factory=lambda: _env_int("MYLOWAGENT_MAX_NODES", 60))
    num_predict_plan: int = field(
        default_factory=lambda: _env_int("MYLOWAGENT_NUM_PREDICT_PLAN", 512)
    )
    num_predict_exec: int = field(
        default_factory=lambda: _env_int("MYLOWAGENT_NUM_PREDICT_EXEC", 900)
    )
    verify: bool = field(
        default_factory=lambda: _env_bool("MYLOWAGENT_VERIFY", True)
    )
    num_predict_verify: int = field(
        default_factory=lambda: _env_int("MYLOWAGENT_NUM_PREDICT_VERIFY", 200)
    )

    # 工作目录与工具
    workspace: Path = field(
        default_factory=lambda: Path(
            os.environ.get("MYLOWAGENT_WORKSPACE", os.getcwd())
        ).expanduser().resolve()
    )
    allow_shell: bool = field(
        default_factory=lambda: _env_bool("MYLOWAGENT_ALLOW_SHELL", True)
    )
    command_timeout: int = field(
        default_factory=lambda: _env_int("MYLOWAGENT_COMMAND_TIMEOUT", 60)
    )

    # Web 服务
    bind: str = field(default_factory=lambda: os.environ.get("MYLOWAGENT_BIND", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("MYLOWAGENT_PORT", 8770))
    open_browser: bool = field(
        default_factory=lambda: _env_bool("MYLOWAGENT_OPEN_BROWSER", True)
    )
    debug_http: bool = field(
        default_factory=lambda: _env_bool("MYLOWAGENT_DEBUG_HTTP", False)
    )

    state_dir: Path = field(default_factory=_default_state_dir)

    # 局域网访问口令；为空表示不校验
    auth_token: str = field(
        default_factory=lambda: os.environ.get("MYLOWAGENT_TOKEN", "").strip()
    )

    def public(self) -> dict:
        """暴露给前端的配置（不含任何密钥）。"""
        return {
            "model": self.model,
            "host": self.ollama_host,
            "workspace": str(self.workspace),
            "max_depth": self.max_depth,
            "max_steps": self.max_steps,
            "max_actions": self.max_actions,
            "max_nodes": self.max_nodes,
            "allow_shell": self.allow_shell,
            "command_timeout": self.command_timeout,
            "think": self.think,
            "verify": self.verify,
            "auth_required": bool(self.auth_token),
        }
