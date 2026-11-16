"""命令行入口：python -m mylowagent"""

from __future__ import annotations

import argparse
import threading
import webbrowser
from pathlib import Path

from .config import Settings
from .server import serve


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mylowagent",
        description="先规划、再执行、失败自动拆分的本地 AI agent（Web 界面）",
    )
    parser.add_argument("--model", help="Ollama 模型名（默认 bonsai-2:latest）")
    parser.add_argument("--ollama-host", help="Ollama 地址（默认 http://192.168.3.39:11434）")
    parser.add_argument("--workspace", help="agent 的工作目录（默认当前目录）")
    parser.add_argument("--bind", help="Web 服务监听地址（默认 127.0.0.1；局域网访问用 0.0.0.0）")
    parser.add_argument("--port", type=int, help="Web 服务端口（默认 8770）")
    parser.add_argument("--token", help="访问口令；设置后打开页面需带 ?token=...（局域网访问建议设置）")
    parser.add_argument("--state-dir", help="运行记录保存目录")
    parser.add_argument("--max-depth", type=int, help="最大拆分深度（默认 3）")
    parser.add_argument("--max-actions", type=int, help="单个叶子任务的最大工具调用次数（默认 8）")
    parser.add_argument("--max-nodes", type=int, help="任务树节点上限（默认 60）")
    parser.add_argument("--think", action="store_true", help="开启模型 thinking（更慢，默认关闭）")
    parser.add_argument("--no-verify", action="store_true", help="关闭成功前的独立复核（更快，但可能误报成功）")
    parser.add_argument("--no-shell", action="store_true", help="禁止 agent 执行 shell 命令")
    parser.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()

    if args.model:
        settings.model = args.model
    if args.ollama_host:
        settings.ollama_host = args.ollama_host.rstrip("/")
    if args.workspace:
        settings.workspace = Path(args.workspace).expanduser().resolve()
    if args.bind:
        settings.bind = args.bind
    if args.port is not None:
        settings.port = args.port
    if args.token:
        settings.auth_token = args.token.strip()
    if args.state_dir:
        settings.state_dir = Path(args.state_dir).expanduser().resolve()
    if args.max_depth is not None:
        settings.max_depth = max(1, min(args.max_depth, 6))
    if args.max_actions is not None:
        settings.max_actions = max(2, min(args.max_actions, 16))
    if args.max_nodes is not None:
        settings.max_nodes = max(3, args.max_nodes)
    if args.think:
        settings.think = True
    if args.no_verify:
        settings.verify = False
    if args.no_shell:
        settings.allow_shell = False
    if args.no_open:
        settings.open_browser = False

    if not settings.workspace.exists():
        print(f"工作目录不存在：{settings.workspace}")
        return 2

    # 监听所有网卡时，浏览器用回环地址打开
    open_host = "127.0.0.1" if settings.bind in {"0.0.0.0", "::", "[::]"} else settings.bind
    url = f"http://{open_host}:{settings.port}"
    if settings.open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        serve(settings)
    except OSError as exc:
        print(f"无法启动 Web 服务：{exc}")
        print("端口可能被占用，可用 --port 指定其他端口。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
