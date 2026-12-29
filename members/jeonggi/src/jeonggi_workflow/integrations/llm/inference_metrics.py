"""Basalt의 개별 채팅 응답에서 허용된 수치만 읽는다."""
from typing import Any

_GEMMA_31B = "google/gemma-4-31B-it"
_MAX_INT = 2**63 - 1

# https://github.com/jesdga95/basalt/blob/v0.11.0/serve/service_core.py (request_timings)
# prompt는 전체 프리필, read는 엔진이 별도로 잰 순수 읽기다. 둘을 대체하지 않는다.
# 밀리초는 마이크로초로, 초당 토큰 수는 천 배로 변환한다.
_SCALED = {
    "prompt_ms": "llm_prefill_us",
    "predicted_ms": "llm_decode_us",
    "prompt_per_second": "llm_prefill_milli_tps",
    "predicted_per_second": "llm_decode_milli_tps",
    "read_per_second": "llm_read_milli_tps",
}


def basalt_metrics(requested: str, reply: dict[str, Any]) -> dict[str, int]:
    # https://github.com/jesdga95/basalt/blob/v0.11.0/serve/api/openai.py
    # 비스트리밍 응답에 첫 토큰 지연은 없다. 서버 이력이나 prompt_ms로 추정하지 않는다.
    metrics = {"llm_requested_gemma4_31b": int(requested == _GEMMA_31B)}
    actual = reply.get("model")
    if isinstance(actual, str) and actual:
        metrics["llm_actual_gemma4_31b"] = int(actual == _GEMMA_31B)

    timings = reply.get("timings")
    if not isinstance(timings, dict):
        timings = {}
    for field, key in _SCALED.items():
        value = timings.get(field)
        if (type(value) is int or type(value) is float) and 0 <= value <= _MAX_INT // 1000:
            metrics[key] = round(value * 1000)

    usage = reply.get("usage")
    if isinstance(usage, dict):
        for field in ("prompt_tokens", "completion_tokens"):
            count = usage.get(field)
            if type(count) is int and 0 < count <= _MAX_INT:
                metrics["llm_" + field] = count
        details = usage.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if cached is None:
            cached = timings.get("cache_n")
        if type(cached) is int and 0 <= cached <= metrics.get("llm_prompt_tokens", -1):
            metrics["llm_cached_tokens"] = cached
    return metrics
