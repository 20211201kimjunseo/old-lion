"""Claude API 공용 클라이언트.

문제 생성(generator)과 서술형 채점(monitor)이 같이 쓴다.
ANTHROPIC_API_KEY 가 없으면 is_live() 가 False 이고, 각 기능은 '데모 모드' 대체 로직을 쓴다.
"""
from __future__ import annotations

import json
from typing import Any

import anthropic

from . import config

_client: anthropic.AsyncAnthropic | None = None


class LLMError(Exception):
    pass


def is_live() -> bool:
    return bool(config.ANTHROPIC_API_KEY)


def mode_label() -> str:
    if not is_live():
        return "AI 미연결 · 샘플 모드"
    via = " (타임리)" if "timely" in config.LLM_BASE_URL else ""
    return f"Claude · {config.LLM_MODEL}{via}"


def client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        # base_url 을 항상 직접 넘긴다 (None 이면 공식 주소). 셸의 ANTHROPIC_BASE_URL 에 끌려가지 않게.
        _client = anthropic.AsyncAnthropic(
            api_key=config.ANTHROPIC_API_KEY,
            base_url=config.LLM_BASE_URL or "https://api.anthropic.com",
            max_retries=3,
        )
    return _client


def cached_text(text: str) -> dict:
    """여러 번 반복해서 보내는 긴 텍스트(강의자료 등)는 프롬프트 캐시를 건다.
    학생 40명 시험지를 만들 때 강의자료는 매번 같으므로 두 번째부터 싸고 빨라진다."""
    return {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}


async def complete_json(
    *,
    system: list[dict] | str,
    user: str,
    schema: dict,
    effort: str | None = None,
    max_tokens: int = 32000,
) -> dict[str, Any]:
    """JSON 스키마를 지키는 응답을 받아 dict 로 돌려준다.

    - 구조화 출력(output_config.format)으로 형식을 강제
    - 적응형 사고(adaptive thinking) + effort 로 품질 조절
    - 길 수 있으므로 스트리밍으로 받고 최종 메시지만 쓴다
    - 안전 분류기가 거절하면 서버측 fallback 모델이 이어서 처리
    """
    if not is_live():
        raise LLMError("ANTHROPIC_API_KEY 가 설정되지 않았습니다")

    params: dict[str, Any] = dict(
        model=config.LLM_MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        thinking={"type": "adaptive"},
        output_config={
            "effort": effort or config.LLM_EFFORT,
            "format": {"type": "json_schema", "schema": schema},
        },
    )

    try:
        try:
            async with client().beta.messages.stream(
                **params, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
            ) as stream:
                message = await stream.get_final_message()
        except (TypeError, anthropic.BadRequestError) as exc:
            # fallback 을 지원하지 않는 모델/계정이면 일반 요청으로 다시
            if isinstance(exc, anthropic.BadRequestError) and "fallback" not in str(exc).lower():
                raise
            async with client().messages.stream(**params) as stream:
                message = await stream.get_final_message()
    except anthropic.AuthenticationError as exc:
        raise LLMError("API 키가 올바르지 않습니다") from exc
    except anthropic.RateLimitError as exc:
        raise LLMError("API 사용량 한도에 걸렸습니다. 잠시 후 다시 시도하세요") from exc
    except anthropic.APIStatusError as exc:
        raise LLMError(f"API 오류 {exc.status_code}: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError("API 서버에 연결할 수 없습니다") from exc

    if message.stop_reason == "refusal":
        raise LLMError("모델이 요청을 거절했습니다 (안전 정책)")
    if message.stop_reason == "max_tokens":
        raise LLMError("응답이 너무 길어 잘렸습니다. 한 번에 만드는 문항 수를 줄여 보세요")

    text = "".join(block.text for block in message.content if getattr(block, "type", "") == "text")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"JSON 파싱 실패: {text[:200]}") from exc
