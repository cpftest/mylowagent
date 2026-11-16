"""极简 Ollama 客户端：流式输出、JSON 模式、原生 tool calling、用量统计。

不依赖第三方库，便于在没有网络/包管理器的机器上直接运行。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class OllamaError(RuntimeError):
    pass


@dataclass
class ChatResult:
    content: str = ""
    thinking: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    prompt_tokens: int = 0
    output_tokens: int = 0
    duration: float = 0.0
    done_reason: str = ""


def _as_arguments(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"value": raw}
    return {}


class OllamaClient:
    def __init__(
        self,
        host: str,
        model: str,
        *,
        timeout: int = 900,
        think: bool = False,
        num_ctx: int = 16384,
        keep_alive: str = "30m",
    ) -> None:
        self.host = host.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.think = think
        self.num_ctx = num_ctx
        self.keep_alive = keep_alive
        self._lock = threading.Lock()
        self._response = None
        self._abort = False

    def abort(self) -> None:
        """中止正在进行的流式请求（用户取消时调用）。"""
        with self._lock:
            self._abort = True
            response = self._response
        if response is not None:
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 公共接口
    def chat(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        json_mode: bool = False,
        num_predict: int = 512,
        temperature: float = 0.15,
        on_token=None,
    ) -> ChatResult:
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "think": self.think,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": temperature,
                "num_predict": num_predict,
                "num_ctx": self.num_ctx,
            },
        }
        if tools:
            payload["tools"] = tools
        if json_mode:
            payload["format"] = "json"

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{self.host}/api/chat",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._lock:
            self._abort = False

        started = time.monotonic()
        content_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls: dict[int, dict] = {}
        result = ChatResult()

        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                with self._lock:
                    self._response = response
                    aborted = self._abort
                if aborted:
                    raise OllamaError("请求已取消")
                for raw_line in response:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("error"):
                        raise OllamaError(str(chunk["error"]))

                    message = chunk.get("message") or {}
                    delta = message.get("content") or ""
                    if delta:
                        content_parts.append(delta)
                        if on_token:
                            on_token(delta)
                    thought = message.get("thinking") or ""
                    if thought:
                        thinking_parts.append(thought)

                    for index, call in enumerate(message.get("tool_calls") or []):
                        idx = call.get("index", index)
                        entry = tool_calls.setdefault(
                            idx, {"function": {"name": "", "arguments": {}}}
                        )
                        function = call.get("function") or {}
                        if function.get("name"):
                            entry["function"]["name"] = function["name"]
                        if function.get("arguments") is not None:
                            entry["function"]["arguments"] = _as_arguments(
                                function["arguments"]
                            )
                        if call.get("id"):
                            entry["id"] = call["id"]

                    if chunk.get("done"):
                        result.done_reason = chunk.get("done_reason") or ""
                        result.prompt_tokens = int(chunk.get("prompt_eval_count") or 0)
                        result.output_tokens = int(chunk.get("eval_count") or 0)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            if exc.code == 404:
                raise OllamaError(
                    f"模型不存在：{self.model}（请先在 Ollama 中 pull）" + (f"：{body}" if body else "")
                ) from exc
            raise OllamaError(f"Ollama HTTP {exc.code}：{body or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError) as exc:
            if self._abort:
                raise OllamaError("请求已取消") from exc
            reason = getattr(exc, "reason", exc)
            raise OllamaError(f"无法连接 Ollama（{self.host}）：{reason}") from exc
        finally:
            with self._lock:
                self._response = None

        result.content = "".join(content_parts).strip()
        result.thinking = "".join(thinking_parts).strip()
        result.tool_calls = [tool_calls[i] for i in sorted(tool_calls)]
        result.duration = round(time.monotonic() - started, 2)
        return result

    def list_models(self, timeout: float = 5.0) -> list[str]:
        request = urllib.request.Request(f"{self.host}/api/tags", method="GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        return [m.get("name", "") for m in data.get("models", [])]

    def health(self) -> dict:
        try:
            models = self.list_models()
            return {
                "ok": True,
                "host": self.host,
                "model": self.model,
                "model_present": self.model in models,
                "models": models,
            }
        except Exception as exc:  # noqa: BLE001 - 健康检查不应抛错
            return {
                "ok": False,
                "host": self.host,
                "model": self.model,
                "model_present": False,
                "models": [],
                "error": str(exc),
            }
