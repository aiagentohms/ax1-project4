"""OpenAI 를 불러 정해 둔 모양의 답을 받는다. 검증, 제한된 재시도, 호출 기록까지 여기서 끝낸다."""
#: ──────────────────────────────────────────────────────────────────────
#: 읽는 순서 6/9 — llm.py
#: 이 파일이 지키는 것은 발제 시험 T3 의 뒷부분이다:
#:   "잘못된 LLM 출력 → 스키마 검증 → 제한된 재시도 → 안전 종료"
#: 흐름은 이렇다.
#:   요청 ─ 응답 못 받음(timeout · 5xx · 429 · 연결 실패) → type=error   → 기다렸다 다시
#:        ─ 응답 받음 ─ 검증 실패(잘림 · JSON 아님 · 스키마 위반) → type=invalid → 오류를 붙여 다시
#:                    ─ 검증 통과 → type=ok(첫 시도) 또는 retry(재시도) → 끝
#:   세 번(첫 호출 + 재시도 2회) 모두 실패 → extraction=None 으로 돌려준다 → 그래프가 FAILED 로 끝낸다
#: 이 단계는 밖에 아무것도 쓰지 않는다. 그래서 실패해도 되돌릴 것이 없고, 멈추기만 하면 안전하다.
#:
#: 확인한 문서
#:   Structured Outputs: https://developers.openai.com/api/docs/guides/structured-outputs
#:   모델 사양:         https://developers.openai.com/api/docs/models/gpt-6-luna
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

import openai
from pydantic import BaseModel, ValidationError

from . import config
from .prompt import SYSTEM_PROMPT, build_user_message
from .schemas import Extraction, extraction_json_schema
from .transcript import Meeting, Utterance
from .usage import cost_usd, usage_row

STEP = "extract"

#: 다시 보내 볼 만한 오류. 잠깐 뒤에 같은 요청이 성공할 수 있는 것들이다.
#:   APIConnectionError  연결 실패 (APITimeoutError 는 이 클래스의 자식이라 함께 잡힌다)
#:   RateLimitError      429 호출 한도
#:   InternalServerError 5xx
#: 400(요청이 틀림) · 401(키가 틀림) · 404(모델 없음) 는 다시 보내도 똑같이 실패하므로 재시도하지 않는다.
_RETRYABLE = (openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError)


@dataclass
class LLMResult:
    """물음 하나(재시도 포함)의 결과."""

    #: 검증을 통과한 답을 dict 로 담는다. 끝까지 실패하면 None 이다.
    extraction: dict | None = None
    #: 요청마다 한 줄. usage.py 의 usage_row 가 만든다.
    usage: list[dict] = field(default_factory=list)
    #: 사람이 읽을 실패 사유. 결과 파일의 run.errors 로 간다.
    errors: list[str] = field(default_factory=list)
    #: 응답에 적혀 온 실제 모델 이름(스냅샷). 결과 파일의 models[].version 으로 간다.
    model_version: str | None = None


def _validation_summary(e: ValidationError) -> str:
    """검증 오류를 짧게 줄인다. 이 글은 기록에 남고, 다음 시도의 입력에도 붙는다."""
    #: pydantic 오류 전체에는 입력값이 통째로 들어 있다. 위치와 사유만 남긴다.
    parts = [f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:8]]
    return "; ".join(parts)


def extract(
    meeting: Meeting,
    utterances: list[Utterance],
    absent_recipients: list[str],
    *,
    client: openai.OpenAI | None = None,
    sleep=time.sleep,
) -> LLMResult:
    """전사본에서 할 일, 결정, 미결을 뽑는다."""
    #: context 로 전사본 줄 수를 넘긴다 → schemas.py 의 _check_lines 가 줄 번호 범위를 본다.
    return ask(
        STEP,
        SYSTEM_PROMPT,
        build_user_message(meeting, utterances, absent_recipients),
        ("meeting_extraction", extraction_json_schema()),
        lambda text: Extraction.model_validate_json(text, context={"n_lines": len(utterances)}),
        client=client,
        sleep=sleep,
    )


def ask(
    step: str,
    instructions: str,
    base_message: str,
    shape: tuple[str, dict],
    parse: Callable[[str], BaseModel],
    *,
    client: openai.OpenAI | None = None,
    sleep=time.sleep,
) -> LLMResult:
    """shape(이름, JSON 스키마)의 답을 받아 parse 로 검증한다. 최대 1 + LLM_MAX_RETRIES 번 호출한다."""
    #: 추출(위의 extract)과, 녹음 평가의 이름 붙이기(naming.py)가 함께 쓴다. 재시도와 비용 세는 법이 한 곳에만 있게 하려는 것이다.
    #: client 와 sleep 을 인자로 받는 이유는 시험 때문이다.
    #: tests/test_llm.py 가 가짜 client 를 넣어 "검증 실패 → 재시도" 를 API 호출 없이, 기다림 없이 확인한다.
    #: 서비스 코드는 둘 다 넘기지 않고 기본값을 쓴다.
    if client is None:
        #: max_retries=0 : SDK 가 몰래 다시 보내지 못하게 끈다. 기본값은 자동 재시도라
        #: 켜 두면 우리가 세는 llm_calls 와 실제 요청 수가 어긋난다. 재시도는 아래 for 문 하나만 한다.
        #: 키는 넘기지 않는다. SDK 가 환경 변수 OPENAI_API_KEY 를 읽는다 (config.py 가 .env 를 올려 둔다).
        client = openai.OpenAI(max_retries=0, timeout=config.LLM_TIMEOUT_SECONDS)

    model = config.OPENAI_MODEL
    result = LLMResult()
    message = base_message

    for attempt in range(1, config.LLM_MAX_RETRIES + 2):
        #: attempt 는 1, 2, 3 이다 (LLM_MAX_RETRIES 가 2 일 때).
        if attempt > 1:
            #: 다시 보내기 전에 잠깐 기다린다: 2초, 4초. 429 나 순간 장애는 바로 다시 보내면 또 실패한다.
            #: 이 기다림도 total_seconds 에 들어간다 (팀 규약: "재시도 대기 포함").
            sleep(2 ** (attempt - 1))
        try:
            #: Responses API 호출.
            #:   instructions : 모든 회의에 같은 규칙 (추출이면 prompt.py 의 SYSTEM_PROMPT)
            #:   input        : 이 회의의 정보와 전사본
            #:   text.format  : Structured Outputs. strict=True 면 모델 출력이 이 JSON 스키마를 따른다
            #:   store=False  : 요청과 응답을 OpenAI 쪽에 보관하지 않는다. 실제 회의 내용이 들어갈 자리라서 끈다
            response = client.responses.create(
                model=model,
                instructions=instructions,
                input=message,
                reasoning={"effort": config.OPENAI_REASONING_EFFORT},
                text={
                    "format": {
                        "type": "json_schema",
                        "name": shape[0],
                        "schema": shape[1],
                        "strict": True,
                    }
                },
                max_output_tokens=config.LLM_MAX_OUTPUT_TOKENS,
                store=False,
            )
        except _RETRYABLE as e:
            #: 응답을 받지 못했다 → type=error, 토큰과 비용은 0.
            #: 오류 "글" 은 기록하지 않고 종류와 상태 코드만 적는다. 오류 글에는 요청 내용이나
            #: 키의 일부가 섞여 나올 수 있다 (팀 규칙: 키를 로그에 넣지 않는다).
            code = getattr(e, "status_code", None)
            result.usage.append(usage_row(step, model, "error"))
            result.errors.append(f"{attempt}번째 호출: 응답 없음 ({type(e).__name__}{f' {code}' if code else ''})")
            continue
        except openai.APIStatusError as e:
            #: 400 · 401 · 403 · 404 등. 다시 보내도 같은 결과라 바로 끝낸다.
            result.usage.append(usage_row(step, model, "error"))
            result.errors.append(f"{attempt}번째 호출: 요청 거부 ({type(e).__name__} {e.status_code}) — 재시도하지 않음")
            return result

        #: 여기부터는 응답을 받은 경우다. 검증에 실패해도 토큰은 쓴 것이므로 먼저 센다.
        u = response.usage
        tokens_in = u.input_tokens if u else 0
        tokens_out = u.output_tokens if u else 0
        details = u.input_tokens_details if u else None
        cost = cost_usd(
            model,
            tokens_in,
            getattr(details, "cached_tokens", 0) or 0,
            getattr(details, "cache_write_tokens", 0) or 0,
            tokens_out,
        )
        result.model_version = response.model

        try:
            #: status 가 completed 가 아니면 (예: max_output_tokens 에 걸려 incomplete) JSON 이 중간에 끊겼다.
            if response.status != "completed":
                raise ValueError(f"응답이 끝나지 않음 (status={response.status})")
            #: output_text 는 모델이 낸 글 전체다. 거절(refusal)했다면 빈 글이 와서 아래 검증에서 걸린다.
            parsed = parse(response.output_text)
        except (ValidationError, ValueError) as e:
            #: 응답은 받았지만 쓸 수 없다 → type=invalid. 토큰과 비용은 그대로 센다.
            summary = _validation_summary(e) if isinstance(e, ValidationError) else str(e)
            result.usage.append(usage_row(step, model, "invalid", input_tokens=tokens_in, output_tokens=tokens_out, cost=cost))
            result.errors.append(f"{attempt}번째 호출: 출력 검증 실패 ({summary})")
            #: 다음 시도에는 무엇이 틀렸는지 붙여서 묻는다. 같은 입력을 그대로 다시 보내는 것보다 고쳐질 가능성이 높다.
            message = f"{base_message}\n\n# 앞선 출력이 검증에 실패했습니다\n{summary}\n같은 실수를 고쳐서 다시 내 주세요."
            continue

        #: 검증 통과. 첫 시도면 ok, 재시도였으면 retry.
        result.usage.append(
            usage_row(step, model, "ok" if attempt == 1 else "retry", input_tokens=tokens_in, output_tokens=tokens_out, cost=cost)
        )
        result.extraction = parsed.model_dump()
        return result

    #: for 문을 다 돌고도 return 하지 못했다 = 세 번 모두 실패. extraction 은 None 인 채로 돌려준다.
    return result
