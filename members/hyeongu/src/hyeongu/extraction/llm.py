import json

from openai import (
    APIConnectionError,
    InternalServerError,
    OpenAI,
    OpenAIError,
    RateLimitError,
)
from pydantic import BaseModel

from hyeongu.core.config import settings
from hyeongu.core.meetings import DECIDER
from hyeongu.core.usage import as_invalid, error_call, received_call
from hyeongu.models import Extraction, Meeting
from shared.schemas.result import UsageItem

INSTRUCTIONS = """회의 대본에서 할 일, 결정, 미결을 뽑는다.

# 할 일 (action_items)
- 본인이 하겠다고 했거나 부탁을 받아들였으면 status는 "확정"이다. 기한이 없어도 확정이다.
- 하기로 했지만 맡을 사람이 없거나, 맡을 사람이 자리에 없어 수락하지 않았으면 "확인 필요"이다.
- "시간 되면", "한번 찾아볼게요"처럼 할지 분명하지 않은 약속도 "확인 필요"이다. 이때도 owner는 말한 사람으로 적는다. "언제까지 확인하겠습니다"처럼 분명한 약속은 "확정"이다.
- 이미 끝난 일, 취소된 일, "있으면 좋겠네요" 같은 의견, 답을 미룬 부탁은 할 일이 아니다.
- 이미 맡은 일에 덧붙인 내용은 새 할 일로 만들지 않고 그 할 일에 합친다.
- task는 대본을 안 읽은 사람도 알 수 있게 무엇에 대한 일인지까지 적는다.

# 담당자와 기한 (owner, due)
- owner는 참석자 명단의 이름과 똑같이 적는다. 명단에 없거나 모르면 null이다.
- due는 회의 날짜를 기준으로 계산한다. 한 주는 월요일에 시작한다. 화요일에 말한 "다음 주 목요일"은 9일 뒤이다. "첫째 주"는 그 달 1일이 들어 있는 주이다.
- "다음 주쯤"처럼 하루로 정해지지 않는 기한은 null이다.

# 결정 (decisions)
- 역할에 결정권자가 있으면 결정권자가 정했다고 말한 것만 적는다. 다른 사람들의 의견이 모였거나 마음에 든다고 한 것은 결정이 아니다.
- 결정권자가 없는 회의에서는 다른 참석자가 반대하지 않은 말을 결정으로 본다.

# 미결 (open_items)
- 회의에서 다뤘지만 나중에 정하기로 했거나, 다른 정보가 있어야 정할 수 있다고 한 문제를 적는다.

# 공통
- 담당자, 기한, 할지 말지가 바뀌면 마지막에 한 말을 따른다.
- 한 가지 일은 한 곳에만 적는다. 할 일로 적은 일을 "~하기로 했다"고 결정에 적거나, "확인한 뒤 정한다"고 미결에 적지 않는다. 답하기 전에 decisions와 open_items를 action_items와 비교해 같은 일이면 뺀다.
- 담당자나 기한을 바꾼 말도 결정이 아니라 그 할 일의 값이다.
- 다음 회의 날짜 안내는 어디에도 적지 않는다.
- 모르는 값은 추측하지 않는다.
- evidence는 대본에서 한 사람의 발언 일부를 글자 그대로 복사한다. 이름을 붙이거나, 요약하거나, 여러 발언을 합치지 않는다.
- 담당자나 기한이 바뀌었으면 evidence는 바뀐 값을 말한 발언으로 적는다.
"""


class ExtractionError(Exception):
    def __init__(self, message: str, retryable: bool, call: UsageItem):
        super().__init__(message)
        self.retryable = retryable  # 다시 해 볼 만한 오류인가
        self.call = call  # 실패한 요청의 사용량


def build_input(meeting: Meeting) -> str:
    lines = [f"회의 날짜: {meeting.date}", f"참석자와 역할: {meeting.attendees}"]

    # 적지 않으면 LLM이 팀장 같은 직위를 결정권자로 여겨 다른 사람의 결정을 빠뜨린다
    if not any(DECIDER in role for role in meeting.attendees.values()):
        lines.append(f"{DECIDER}: 없음 (직위가 높아도 {DECIDER}가 아니다)")

    return "\n".join([*lines, "", "대본:", meeting.transcript])


def extract_with_llm(meeting: Meeting, attempt: int) -> tuple[Extraction, UsageItem]:
    return request("extract", INSTRUCTIONS, build_input(meeting), Extraction, attempt)


def request[T: BaseModel](
    step: str, instructions: str, text: str, answer: type[T], attempt: int
) -> tuple[T, UsageItem]:
    """LLM에 한 번 요청하고 answer 모양의 답과 사용량을 돌려준다. 실패하면 ExtractionError."""
    model = settings.openai_model
    client = OpenAI(
        api_key=settings.openai_api_key.get_secret_value(),
        timeout=settings.openai_timeout,
        max_retries=0,
    )

    # 1. 요청 보내기. 여기서 실패하면 응답을 못 받은 것
    try:
        raw = client.responses.with_raw_response.parse(
            model=model,
            instructions=instructions,
            input=text,
            text_format=answer,
        )
    except (APIConnectionError, RateLimitError, InternalServerError) as e:
        raise ExtractionError(
            f"일시적인 API 오류: {type(e).__name__}", True, error_call(step, model)
        ) from e

    except OpenAIError as e:
        raise ExtractionError(
            f"API 오류: {type(e).__name__}", False, error_call(step, model)
        ) from e

    # 2. 답을 해석하기 전에 사용량부터 챙기기
    call = received_call(step, model, attempt, json.loads(raw.text)["usage"])

    # 3. 답 해석
    try:
        parsed = raw.parse().output_parsed
    except ValueError as e:  # 답이 잘렸거나 형식이 깨짐
        raise ExtractionError(
            "LLM 답이 형식에 맞지 않음", True, as_invalid(call)
        ) from e

    if parsed is None:
        raise ExtractionError("LLM이 추출하지 않음", True, as_invalid(call))

    return parsed, call


if __name__ == "__main__":
    import sys

    from hyeongu.evaluation.loader import load_meeting

    extraction, call = extract_with_llm(load_meeting(sys.argv[1]), attempt=1)
    print(extraction.model_dump_json(indent=2))
    print(call.model_dump_json(indent=2))
