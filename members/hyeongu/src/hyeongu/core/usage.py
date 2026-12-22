"""LLM 호출 횟수·토큰·비용 기록 (CONVENTION C4 "metrics 재는 법").

요청 하나를 UsageItem 한 줄(calls=1)로 만들어 State에 쌓고, 끝날 때 build_metrics로 합친다.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from shared.schemas.result import Metrics, UsageItem


@dataclass(frozen=True)
class Price:
    """100만 토큰당 달러. 캐시 쓰기는 기본값인 30분 보관 기준."""

    input: float
    cached_input: float
    cache_write: float
    output: float


# 2026-12-22 공식 정가: https://developers.openai.com/api/docs/pricing
LONG_INPUT_TOKENS = 272_000  # 입력이 이보다 많으면 그 요청 전체에 LONG_PRICES 적용
PRICES = {"gpt-6-luna": Price(0.10, 0.01, 0.125, 0.50)}
LONG_PRICES = {"gpt-6-luna": Price(0.20, 0.02, 0.25, 0.75)}


def error_call(step: str, model: str) -> UsageItem:
    """응답을 받지 못한 요청."""
    return UsageItem(
        step=step,
        kind="llm",
        provider="openai",
        model=model,
        type="error",
        calls=1,
        input_tokens=0,
        output_tokens=0,
        cost_usd=0,
    )


def received_call(
    step: str, model: str, attempt: int, usage: Mapping[str, Any] | None
) -> UsageItem:
    """응답을 받은 요청. usage는 응답 JSON의 usage 값이다.

    검증을 통과했다고 보고 ok/retry로 만든다. 나중에 검증에서 막히면 as_invalid로 바꾼다.
    """
    usage = usage or {}
    return UsageItem(
        step=step,
        kind="llm",
        provider="openai",
        model=model,
        type="ok" if attempt == 1 else "retry",
        calls=1,
        input_tokens=usage.get("input_tokens", 0),
        output_tokens=usage.get("output_tokens", 0),
        cost_usd=_cost(model, usage),
    )


def as_invalid(call: UsageItem) -> UsageItem:
    """응답은 받았지만 검증에 실패한 요청으로 바꾼다. 토큰과 비용은 그대로 남는다."""
    return call.model_copy(update={"type": "invalid"})


def build_metrics(calls: list[UsageItem], total_seconds: float) -> Metrics:
    """같은 (step, kind, provider, model, type)끼리 한 줄로 합치고 합계를 낸다."""
    groups: dict[tuple[str, ...], list[UsageItem]] = {}
    for c in calls:
        groups.setdefault((c.step, c.kind, c.provider, c.model, c.type), []).append(c)

    usage = [
        group[0].model_copy(
            update={
                "calls": sum(c.calls for c in group),
                "input_tokens": _sum_tokens([c.input_tokens for c in group]),
                "output_tokens": _sum_tokens([c.output_tokens for c in group]),
                "cost_usd": round(sum(c.cost_usd for c in group), 8),
            }
        )
        for group in groups.values()
    ]
    return Metrics(
        total_seconds=total_seconds,
        llm_calls=sum(u.calls for u in usage if u.kind == "llm"),
        input_tokens=_sum_tokens([u.input_tokens for u in usage]),
        output_tokens=_sum_tokens([u.output_tokens for u in usage]),
        cost_usd=round(sum(u.cost_usd for u in usage), 6),
        usage=usage,
    )


def _sum_tokens(values: list[int | None]) -> int | None:
    """null(STT)은 빼고 더한다. 모두 null이면 null."""
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _cost(model: str, usage: Mapping[str, Any]) -> float:
    total_input = usage.get("input_tokens", 0)
    prices = LONG_PRICES if total_input > LONG_INPUT_TOKENS else PRICES
    if model not in prices:
        raise ValueError(f"{model}의 단가가 core/usage.py에 없음")
    price = prices[model]

    # input_tokens에 캐시 읽기와 쓰기가 이미 들어 있으므로 빼서 나눠 계산한다
    details = usage.get("input_tokens_details") or {}
    cached = details.get("cached_tokens", 0)
    written = details.get("cache_write_tokens", 0)
    normal = total_input - cached - written

    # output_tokens에는 reasoning 토큰이 이미 들어 있다
    dollars = (
        normal * price.input
        + cached * price.cached_input
        + written * price.cache_write
        + usage.get("output_tokens", 0) * price.output
    )
    return dollars / 1_000_000
