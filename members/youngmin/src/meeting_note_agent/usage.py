"""LLM 호출 수, 토큰, 비용을 팀 규약의 형식으로 센다."""
#: ──────────────────────────────────────────────────────────────────────
#: 읽는 순서 5/9 — usage.py
#: 팀 규약 C4 "metrics 재는 법" 을 코드로 옮긴 파일이다.
#:   - llm_calls     : 실제로 보낸 요청 수 전부 (재시도, 검증 실패 뒤 재요청 포함)
#:   - input_tokens  : API 응답의 실제 사용량 합. 캐시된 입력도 입력에 포함
#:   - output_tokens : reasoning 토큰 포함
#:   - cost_usd      : 2026-12-22 기준 공식 가격표의 정가 (무료 크레딧을 써도 정가로 적는다)
#:   - usage[]       : (단계, 종류, 제공사, 모델, type) 묶음마다 한 줄
#: 요청 하나의 type 은 넷 중 하나다. 위에서부터 먼저 맞는 것으로 정한다.
#:   error   응답을 받지 못함 (timeout, 5xx, 429, 연결 실패)
#:   invalid 응답은 받았지만 출력이 스키마 검증에 실패함
#:   ok      첫 시도에서 응답을 받고 검증도 통과함
#:   retry   재시도로 보낸 요청이 응답을 받고 검증도 통과함
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import math
from dataclasses import dataclass

from . import config  # noqa: F401  (저장소 루트를 sys.path 에 넣는다. shared import 보다 먼저 와야 한다)
from shared.schemas.result import Metrics, UsageItem


@dataclass(frozen=True)
class Price:
    """100만 토큰당 달러."""

    input: float
    cached_input: float
    cache_write: float
    output: float


#: 가격표 — 2026-12-23 에 공식 문서에서 확인한 값이다. 추측한 값이 아니다.
#:   모델 문서: https://developers.openai.com/api/docs/models/gpt-6-luna
#:   가격표:   https://developers.openai.com/api/docs/pricing
#: 입력이 272,000 토큰을 넘는 요청은 그 요청 전체에 LONG 가격이 붙는다.
#: (L2 한 시간 회의도 수만 토큰이라 이 프로젝트에서 LONG 에 닿을 일은 없다. 그래도 표에 있는 대로 옮긴다)
#: cache_write 는 기본 보관(30분) 기준이다.
LONG_INPUT_TOKENS = 272_000
PRICES = {"gpt-6-luna": Price(input=0.10, cached_input=0.01, cache_write=0.125, output=0.50)}
LONG_PRICES = {"gpt-6-luna": Price(input=0.20, cached_input=0.02, cache_write=0.25, output=0.75)}


#: 전사 가격 — 2026-12-29 에 확인했다. 한 시간에 1,000원(부가세 별도, 한 달 1,000시간까지의 단가), 초 단위로 세고 파일 하나는 적어도 10초다.
#:   https://developers.rtzr.ai/docs/pricing/
#: 가입할 때 주는 무료 600분으로 돌려도 정가로 적는다 (팀 규약 C4).
STT_WON_PER_HOUR = {("rtzr", "sommers"): 1000}
_STT_MIN_SECONDS = 10
#: 원 → 달러. 팀의 가격표 기준일(2026-12-22)의 유럽중앙은행 고시 환율이다. https://api.frankfurter.dev/v1/2026-12-22?base=USD&symbols=KRW
#: 실행한 날의 환율을 쓰면 같은 녹음의 비용이 날마다 달라져 회차끼리 견줄 수 없다.
WON_PER_USD = 1338.88


def stt_row(provider: str, model: str, seconds: float) -> dict:
    """녹음 하나를 맡긴 것을 usage 한 줄로 만든다. 가격을 모르는 서비스면 멈춘다."""
    if (provider, model) not in STT_WON_PER_HOUR:
        raise SystemExit(f"usage.py 의 전사 가격표에 '{provider} {model}' 이 없습니다. 공식 가격을 확인해 STT_WON_PER_HOUR 에 더한 뒤 실행하세요.")
    won = max(math.ceil(seconds), _STT_MIN_SECONDS) / 3600 * STT_WON_PER_HOUR[provider, model]
    #: 토큰이 없는 호출이라 0 이 아니라 None 이다 (팀 스키마: "STT는 null").
    return {"step": "stt", "kind": "stt", "provider": provider, "model": model, "type": "ok", "calls": 1, "input_tokens": None, "output_tokens": None, "cost_usd": round(won / WON_PER_USD, 8)}


def require_price(model: str) -> None:
    """가격표에 없는 모델이면 실행 전에 멈춘다."""
    #: 가격을 모르는 모델로 돌리면 cost_usd 를 지어내게 된다. 돈을 쓰기 전에 멈추는 편이 낫다.
    if model not in PRICES:
        raise SystemExit(
            f"usage.py 의 가격표에 '{model}' 이 없습니다. 공식 가격표를 확인해 PRICES 와 LONG_PRICES 에 더한 뒤 실행하세요."
        )


def cost_usd(model: str, input_tokens: int, cached_tokens: int, cache_write_tokens: int, output_tokens: int) -> float:
    """요청 하나의 정가."""
    #: API 가 주는 input_tokens 는 캐시된 입력과 캐시에 쓴 입력을 포함한 전체다.
    #: 그래서 셋으로 나눠 각자의 단가를 곱한다: 일반 입력 / 캐시에서 읽은 입력 / 캐시에 쓴 입력.
    p = (LONG_PRICES if input_tokens > LONG_INPUT_TOKENS else PRICES)[model]
    plain = input_tokens - cached_tokens - cache_write_tokens
    total = (
        plain * p.input + cached_tokens * p.cached_input + cache_write_tokens * p.cache_write + output_tokens * p.output
    )
    #: 100만 토큰당 가격이라 1_000_000 으로 나눈다. 소수 8자리에서 끊어 부동소수점 꼬리를 없앤다.
    return round(total / 1_000_000, 8)


def usage_row(step: str, model: str, call_type: str, *, input_tokens: int = 0, output_tokens: int = 0, cost: float = 0.0) -> dict:
    """요청 하나를 usage 한 줄(calls=1)로 만든다."""
    #: 여기서는 UsageItem 객체가 아니라 dict 를 만든다. 이 줄들이 그래프 상태에 쌓이기 때문이다
    #: (상태는 순수한 dict · list 로 둔다 — transcript.py 의 설명 참고).
    #: error 인 요청은 토큰과 비용이 0 이다 (규약: "응답을 못 받은 요청은 0").
    return {
        "step": step,
        "kind": "llm",
        "provider": "openai",
        "model": model,
        "type": call_type,
        "calls": 1,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost,
    }


def build_metrics(rows: list[dict], total_seconds: float, stt_seconds: float | None = None) -> Metrics:
    """요청별 줄을 묶음별로 합치고 합계 칸을 채운다."""
    #: 팀 검사기는 두 가지를 본다.
    #:   1) usage 에 (step, kind, provider, model, type) 이 같은 줄이 둘이면 안 된다 → 여기서 합친다
    #:   2) 합계 칸(llm_calls, 토큰, cost_usd)이 usage 의 합과 같아야 한다 → 합친 줄에서 다시 더한다
    merged: dict[tuple, dict] = {}
    for row in rows:
        key = (row["step"], row["kind"], row["provider"], row["model"], row["type"])
        if key not in merged:
            merged[key] = dict(row)
            continue
        m = merged[key]
        for field in ("calls", "input_tokens", "output_tokens"):
            m[field] += row[field]
        m["cost_usd"] = round(m["cost_usd"] + row["cost_usd"], 8)

    usage = [UsageItem(**m) for m in merged.values()]
    return Metrics(
        total_seconds=round(total_seconds, 3),
        stt_seconds=None if stt_seconds is None else round(stt_seconds, 3),
        llm_calls=sum(u.calls for u in usage if u.kind == "llm"),
        #: LLM 을 한 번도 부르지 않고 끝난 실행(입력 검증 실패)은 usage 가 비어 있다. 그때 토큰 합은 0 이다.
        input_tokens=sum(u.input_tokens or 0 for u in usage),
        output_tokens=sum(u.output_tokens or 0 for u in usage),
        #: 검사기는 round(usage 합, 6) 과 1e-6 안에서 같은지 본다. 같은 방법으로 반올림한다.
        cost_usd=round(sum(u.cost_usd for u in usage), 6),
        usage=usage,
    )
