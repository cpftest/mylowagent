"""独立复核：在执行器自报成功时，用一次轻量 LLM 调用核对完成标准与工具证据。"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from .config import Settings
from .llm import OllamaClient, OllamaError


VERIFY_SYSTEM = """你是一个严格但务实的任务验收员。你只输出一个 JSON 对象，不要解释。
根据“完成标准”和“工具真实输出”，判断执行者是否真的完成了任务。
判定规则：
- 工具输出与完成标准明确冲突（数量不符、退出码非 0、内容不一致、文件不存在）时，done=false。
- 执行者只有口头声明、没有任何工具证据时，done=false。
- 完成标准比较含糊，但产物合理且没有明显矛盾时，done=true，避免误伤。
- 证据不足以证明失败时，倾向于 done=true。
输出格式严格为：{"done": true 或 false, "reason": "一句话原因"}"""


@dataclass
class VerifyResult:
    done: bool = True
    reason: str = ""
    skipped: bool = False
    prompt_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    duration: float = 0.0


def _extract_json(text: str) -> dict | None:
    text = (text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, re.S)
    if match:
        try:
            value = json.loads(match.group(0))
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _as_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1", "是", "完成"}:
            return True
        if lowered in {"false", "no", "0", "否", "未完成"}:
            return False
    return None


class Verifier:
    def __init__(self, llm: OllamaClient, settings: Settings) -> None:
        self.llm = llm
        self.settings = settings

    def verify(
        self,
        *,
        done_when: str,
        summary: str,
        evidence: list[str],
        log=None,
    ) -> VerifyResult:
        result = VerifyResult()
        if not (done_when or "").strip():
            result.skipped = True
            result.reason = "没有完成标准"
            return result
        if not evidence:
            result.done = False
            result.reason = "没有任何工具证据"
            return result

        evidence_text = "\n\n".join(evidence[-6:])
        if len(evidence_text) > 5000:
            evidence_text = evidence_text[-5000:]
        messages = [
            {"role": "system", "content": VERIFY_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"完成标准：{done_when}\n\n"
                    f"执行者总结：{summary or '（无）'}\n\n"
                    f"工具真实输出（最近几次）：\n{evidence_text}\n\n"
                    "请判断完成标准是否满足，只输出 JSON。"
                ),
            },
        ]

        started = time.monotonic()
        try:
            response = self.llm.chat(
                messages,
                json_mode=True,
                num_predict=self.settings.num_predict_verify,
                temperature=0.0,
            )
        except OllamaError as exc:
            result.skipped = True
            result.reason = f"复核请求失败：{exc}"
            if log:
                log("warn", f"独立复核跳过（{exc}），沿用模型自报结果")
            return result

        result.calls = 1
        result.prompt_tokens = response.prompt_tokens
        result.output_tokens = response.output_tokens
        result.duration = round(time.monotonic() - started, 2)
        payload = _extract_json(response.content)
        if not payload:
            result.skipped = True
            result.reason = "复核输出无法解析"
            if log:
                log("warn", "独立复核输出无法解析，沿用模型自报结果")
            return result

        done = _as_bool(payload.get("done"))
        if done is None:
            result.skipped = True
            result.reason = "复核输出缺少 done 字段"
            if log:
                log("warn", "独立复核输出缺少 done 字段，沿用模型自报结果")
            return result

        result.done = done
        result.reason = str(payload.get("reason") or "").strip()[:300]
        return result
