"""执行叶子任务：带工具的 ReAct 循环，直到调用 finish 或达到动作上限。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from .config import Settings
from .errors import RunCancelled
from .llm import OllamaClient
from .tools import Toolbox


EXEC_SYSTEM = """你是一个专注执行单一子任务的 AI agent。工作目录：{workspace}
可用工具：list_dir、read_file、write_file{shell_tool}、finish。
工作方式：
1. 一次只做一步：先观察（list_dir/read_file），再行动（write_file/run_command），最后验证结果。
2. 不要臆测文件内容或命令输出，一切以工具返回为准；修改前先读取相关文件。
3. 只操作工作目录内的文件，只做与当前子任务直接相关的事情，不要顺手扩大范围。
4. 如果当前子任务已经被前面的步骤完成，先读取验证，确认后直接调用 finish，不要重复创建。
5. 子任务完成后必须调用 finish，success=true，summary 写清楚实际产物和验证证据。
6. 以工具的真实输出为准做判断。涉及数量、退出码、测试结果时，只要最近一次工具输出与完成标准不一致，就必须 success=false，不能假设“应该已经正确”。
7. 若尝试后仍无法完成、缺少信息或工具反复报错，调用 finish，success=false，并说明具体原因，系统会自动把任务拆得更小。
8. 回答保持简短，优先调用工具而不是长篇解释。"""


@dataclass
class ExecResult:
    success: bool = False
    summary: str = ""
    error: str = ""
    actions: int = 0
    tools_used: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    llm_calls: int = 0
    evidence: list[str] = field(default_factory=list)


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1", "成功", "是"}
    return bool(value)


def _clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + f"\n……（已截断，共 {len(text)} 字符）"


class Executor:
    def __init__(self, llm: OllamaClient, toolbox: Toolbox, settings: Settings) -> None:
        self.llm = llm
        self.toolbox = toolbox
        self.settings = settings

    def run(
        self,
        *,
        title: str,
        done_when: str,
        path: str,
        context: str,
        max_actions: int,
        log: Callable[[str, str], None],
        on_token: Callable[[str], None],
        should_cancel: Callable[[], None],
    ) -> ExecResult:
        shell_line = "、run_command" if self.toolbox.allow_shell else ""
        messages: list[dict] = [
            {
                "role": "system",
                "content": EXEC_SYSTEM.format(
                    workspace=str(self.toolbox.workspace), shell_tool=shell_line
                ),
            },
            {
                "role": "user",
                "content": (
                    f"任务路径：{path}\n"
                    f"当前子任务：{title}\n"
                    f"完成标准：{done_when}\n"
                    + (f"已完成步骤的结果：\n{context}\n" if context else "")
                    + "请开始执行。完成后调用 finish。"
                ),
            },
        ]

        result = ExecResult()
        nudges = 0
        rounds = max_actions + 4

        for _ in range(rounds):
            should_cancel()
            log("model", "等待模型响应…")
            response = self.llm.chat(
                messages,
                tools=self.toolbox.schemas(),
                num_predict=self.settings.num_predict_exec,
                temperature=0.2,
                on_token=on_token,
            )
            result.llm_calls += 1
            result.tokens_in += response.prompt_tokens
            result.tokens_out += response.output_tokens
            log(
                "model",
                f"模型返回（{response.duration}s，{response.output_tokens} tok"
                + (f"，tool_calls={len(response.tool_calls)}" if response.tool_calls else "")
                + "）",
            )

            if not response.tool_calls:
                nudges += 1
                if response.content:
                    log("warn", f"模型未调用工具：{_clip(response.content, 200)}")
                if nudges > 2:
                    result.error = "模型连续多次未调用工具，无法推进任务"
                    return result
                messages.append(
                    {"role": "assistant", "content": response.content or "（空）"}
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "请立即调用工具推进当前子任务。"
                            "如果已经完成，请调用 finish(success=true, summary=...)；"
                            "如果确实无法完成，调用 finish(success=false, summary=失败原因)。"
                        ),
                    }
                )
                continue

            assistant_calls = []
            for call in response.tool_calls:
                function = call.get("function") or {}
                assistant_calls.append(
                    {
                        "function": {
                            "name": function.get("name", ""),
                            "arguments": function.get("arguments") or {},
                        }
                    }
                )
            messages.append(
                {
                    "role": "assistant",
                    "content": response.content or "",
                    "tool_calls": assistant_calls,
                }
            )

            for call in assistant_calls:
                function = call["function"]
                name = function["name"]
                arguments = function["arguments"]
                if not isinstance(arguments, dict):
                    arguments = {}

                if name == "finish":
                    success = _bool(arguments.get("success"))
                    summary = str(arguments.get("summary") or "").strip()
                    if success:
                        result.success = True
                        result.summary = summary or "子任务已完成"
                        log("info", f"执行器认为已完成，等待独立复核：{_clip(result.summary, 140)}")
                    else:
                        result.error = summary or "模型报告任务失败"
                        log("warn", f"执行失败：{_clip(result.error, 200)}")
                    return result

                if result.actions >= max_actions:
                    result.error = f"达到单步动作上限（{max_actions} 次工具调用）仍未完成"
                    log("warn", result.error)
                    return result

                should_cancel()
                log("action", f"{name}({_clip(_format_args(arguments), 180)})")
                output, ok = self.toolbox.call(name, arguments)
                result.actions += 1
                result.tools_used += 1
                log("tool" if ok else "error", _clip(output, 300))
                result.evidence.append(
                    f"{name}({_format_args(arguments)})\n{_clip(output, 1200)}"
                )
                result.evidence = result.evidence[-8:]
                messages.append(
                    {
                        "role": "tool",
                        "tool_name": name,
                        "content": _clip(output, 8000),
                    }
                )

            if len(messages) > 40:
                # 保险：避免上下文无限增长（正常流程不会到这里）
                messages = messages[:2] + messages[-24:]

        result.error = f"达到交互轮次上限（{rounds} 轮）仍未完成任务"
        return result


def _format_args(arguments: dict) -> str:
    parts = []
    for key, value in arguments.items():
        text = str(value).replace("\n", "\\n")
        parts.append(f"{key}={text[:80]}")
    return ", ".join(parts)
