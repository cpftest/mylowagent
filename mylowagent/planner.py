"""任务规划：把目标拆成模型能完成的步骤，并按需继续拆分。"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from .llm import OllamaClient, OllamaError
from .config import Settings


@dataclass
class Step:
    title: str
    done_when: str
    complex: bool = False


@dataclass
class PlanResult:
    steps: list[Step] = field(default_factory=list)
    prompt_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    duration: float = 0.0
    error: str = ""


PLAN_SYSTEM = """你是一个严格的任务规划器。你唯一的输出是一个 JSON 对象，不要输出解释或 Markdown。
规则：
1. 把给定目标拆成不超过 {n} 个按顺序执行的步骤；任务很简单时 1~2 步即可，不要为了凑数而拆分。
2. 每个步骤必须足够小：一个能力有限的模型用不超过 {actions} 次工具调用就能完成，并产生可验证的结果。
3. 步骤之间必须互不重复、互不覆盖。前面的步骤已经产生的文件或结果，后面的步骤不要再重复创建。
4. 如果某个步骤需要多个文件、多个阶段或多个验收点，把它标记 "complex": true，系统会在执行前自动再拆分。
5. 禁止空泛步骤，例如“研究一下”“优化代码”“确保正确”。每一步都要有明确产物。
6. 输出格式严格为：
{{"steps":[{{"title":"具体动作","done_when":"可验证的完成标准","complex":false}}]}}"""


def _extract_json(text: str) -> dict | None:
    text = text.strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            return {"steps": parsed}
    except json.JSONDecodeError:
        pass

    # 找到第一个平衡的 {...}
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(text[start : index + 1])
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    return None


def _normalize_steps(payload: dict | None, limit: int) -> list[Step]:
    if not payload:
        return []
    raw = payload.get("steps")
    if raw is None:
        for key in ("substeps", "tasks", "plan", "subtasks"):
            if isinstance(payload.get(key), list):
                raw = payload[key]
                break
    if raw is None and isinstance(payload.get("title"), str):
        raw = [payload]
    if not isinstance(raw, list):
        return []

    steps: list[Step] = []
    for item in raw[:limit]:
        if isinstance(item, str):
            title = item.strip()
            done_when = ""
            complex_ = False
        elif isinstance(item, dict):
            title = str(
                item.get("title")
                or item.get("task")
                or item.get("step")
                or item.get("name")
                or ""
            ).strip()
            done_when = str(
                item.get("done_when")
                or item.get("done")
                or item.get("criteria")
                or item.get("acceptance")
                or ""
            ).strip()
            raw_complex = item.get("complex", False)
            if isinstance(raw_complex, str):
                complex_ = raw_complex.strip().lower() in {"true", "yes", "1", "复杂"}
            else:
                complex_ = bool(raw_complex)
        else:
            continue
        title = re.sub(r"^\s*(\d+[.、)]|[-*])\s*", "", title).strip()
        if not title:
            continue
        if len(title) > 300:
            title = title[:300] + "…"
        if not done_when:
            done_when = f"「{title}」已产生可验证的结果"
        steps.append(Step(title=title, done_when=done_when[:400], complex=complex_))
    return steps


class Planner:
    def __init__(self, llm: OllamaClient, settings: Settings) -> None:
        self.llm = llm
        self.settings = settings

    def plan(
        self,
        *,
        goal: str,
        focus: str,
        path: str,
        reason: str,
        is_root: bool,
        workspace_hint: str,
        context: str = "",
    ) -> PlanResult:
        limit = self.settings.max_steps if is_root else self.settings.max_split_steps
        system = PLAN_SYSTEM.format(n=limit, actions=max(3, self.settings.max_actions))
        user = (
            f"总目标：{goal}\n"
            + (f"当前任务路径：{path}\n" if path else "")
            + f"需要规划的任务：{focus}\n"
            + (f"工作目录内容：\n{workspace_hint}\n" if workspace_hint else "")
            + (f"已完成步骤的结果：\n{context}\n" if context else "")
            + (f"拆分原因：{reason}\n" if reason and not is_root else "")
            + ("请把总目标拆成不超过 "
               f"{limit} 个顺序步骤。"
               if is_root
               else f"请把当前任务继续拆成不超过 {limit} 个更小、更具体的顺序子步骤。")
        )
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

        result = PlanResult()
        started = time.monotonic()
        for attempt in range(2):
            response = self.llm.chat(
                messages,
                json_mode=True,
                num_predict=self.settings.num_predict_plan,
                temperature=0.1,
            )
            result.calls += 1
            result.prompt_tokens += response.prompt_tokens
            result.output_tokens += response.output_tokens
            payload = _extract_json(response.content)
            steps = _normalize_steps(payload, limit)
            if steps:
                result.steps = steps
                result.duration = round(time.monotonic() - started, 2)
                return result
            if attempt == 0:
                messages = messages + [
                    {"role": "assistant", "content": response.content[:2000]},
                    {
                        "role": "user",
                        "content": (
                            '你的输出无法解析为计划。请只输出合法 JSON，'
                            '格式：{"steps":[{"title":"...","done_when":"...","complex":false}]}'
                        ),
                    },
                ]
            else:
                result.error = "模型输出无法解析为任务计划"

        result.duration = round(time.monotonic() - started, 2)
        return result
