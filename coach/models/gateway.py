"""The only point at which the coach sends data to an external model."""

import base64
import json
import logging
import time
from functools import lru_cache
from pathlib import Path

from coach.domain.contracts import CoachError
from coach.services.common import check_model

logger = logging.getLogger("coach.models")
SYSTEM = (Path(__file__).resolve().parents[1] / "prompts" / "coach.zh-CN.v1.md").read_text(encoding="utf-8")


def unavailable(vision=False):
    return CoachError(
        503,
        "VISION_UNAVAILABLE" if vision else "CHAT_UNAVAILABLE",
        "视频分析暂不可用" if vision else "文字教练暂不可用，请稍后再试",
    )


class Gateway:
    def __init__(self, config):
        self.config = config
        self._client = lru_cache(maxsize=8)(self._client)

    def _client(self, model, vision, training=False):
        from langchain_openai import ChatOpenAI

        c = self.config
        return ChatOpenAI(
            api_key=c.vision_key if vision else c.chat_key,
            base_url=c.vision_base if vision else c.chat_base,
            model=model,
            max_retries=0,
            timeout=80 if training else 50,
            temperature=0.15 if vision else 0.3 if training else 0.45,
            max_tokens=6200 if training else 3200,
        )

    def invoke(self, *, instruction, context, model=None, frames=None, system=SYSTEM, training=False):
        from httpx import HTTPError
        from langchain_core.messages import HumanMessage, SystemMessage
        from langsmith import tracing_context
        from openai import OpenAIError

        vision = frames is not None
        if vision:
            if not self.config.vision_configured or not frames:
                raise unavailable(True)
            model = self.config.vision_model
        else:
            if not self.config.text_ready:
                raise unavailable()
            model = check_model(self.config, "openai", model)
        content = [{"type": "text", "text": json.dumps(context, ensure_ascii=False, allow_nan=False)}]
        for identifier, image in frames or []:
            encoded = base64.b64encode(image).decode("ascii")
            content.extend(
                [
                    {"type": "text", "text": f"frame_id={identifier}"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}},
                ]
            )
        start = time.monotonic()
        try:
            client = self._client(model, vision, True) if training else self._client(model, vision)
            with tracing_context(enabled=False):
                result = client.invoke(
                    [SystemMessage(content=system + "\n" + instruction), HumanMessage(content=content)]
                )
        except (OpenAIError, HTTPError, ValueError, TimeoutError) as exc:
            status = getattr(exc, "status_code", None)
            retryable = status in (408, 429) or (isinstance(status, int) and status >= 500)
            retryable |= type(exc).__name__ in ("APIConnectionError", "APITimeoutError", "TimeoutError")
            headers = getattr(getattr(exc, "response", None), "headers", {})
            raw = headers.get("retry-after", "")
            delay = min(3600, int(raw)) if raw.isdecimal() and len(raw) < 8 else 0
            logger.warning("model=%s status=%s error=%s", model, status, type(exc).__name__)
            raise CoachError(
                503, "MODEL_ERROR", "教练服务未能完成本次请求，请稍后重试", retryable, delay
            ) from None
        usage = result.usage_metadata or {}
        logger.info(
            "model=%s frames=%d elapsed_ms=%d tokens=%s",
            model,
            len(frames or []),
            int((time.monotonic() - start) * 1000),
            usage.get("total_tokens"),
        )
        if not isinstance(result.content, str) or not result.content.strip():
            raise CoachError(502, "EMPTY_REPLY", "模型未返回有效内容", True)
        return result.content.strip()


def parse_object(raw):
    if raw.startswith(chr(96) * 3) and raw.endswith(chr(96) * 3):
        raw = raw.split("\n", 1)[-1][:-3].strip()
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise TypeError("Expected object")
    return obj
