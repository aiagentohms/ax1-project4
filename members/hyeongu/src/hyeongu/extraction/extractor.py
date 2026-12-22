"""할 일·결정·미결 추출. 지금은 고정 출력을 돌려주는 가짜 LLM이다."""

from hyeongu.models import Extraction, Meeting

FAKE_OUTPUTS = {
    "P1": {
        "action_items": [
            {
                "task": "회사 앞 한식집 예약",
                "owner": "임준혁",
                "due": "2027-02-05",
                "status": "확정",
                "evidence": "식당 예약은 제가 2월 5일 금요일까지 해 두겠습니다.",
            },
            {
                "task": "새로 입사하는 다른 한 분께 못 드시는 음식이 있는지 확인",
                "owner": "배수현",
                "due": "2027-02-10",
                "status": "확정",
                "evidence": "그럼 그분께는 제가 여쭤볼게요. 입사 서류 때문에 어차피 연락드려야 해서, 2월 10일 수요일까지 확인하겠습니다.",
            },
        ],
        "decisions": [
            {
                "text": "환영 점심 장소는 회사 앞 한식집",
                "evidence": "그럼 장소는 회사 앞 한식집으로 정할게요.",
            }
        ],
        "open_items": [],
    },
    "P2": {
        "action_items": [
            {
                "task": "워크숍 장소 후보 세 곳의 견적을 하루와 1박 두 가지로 받아 공유",
                "owner": "홍나래",
                "due": "2027-03-02",  # 2월 26일에서 번복
                "status": "확정",
                "evidence": "견적은 3월 2일 화요일까지로 바꿔 주세요.",
            },
            {
                "task": "하루가 좋은지 1박이 좋은지 묻는 설문 올리기",
                "owner": "구본혁",
                "due": "2027-02-24",  # 내일
                "status": "확정",
                "evidence": "하루가 좋은지 1박이 좋은지 묻는 설문은 제가 내일까지 올리겠습니다.",
            },
            {
                "task": "지난번 강사에게 워크숍 날 시간이 되는지 물어보고 알리기",
                "owner": "안소희",
                "due": "2027-03-04",  # 다음 주 목요일
                "status": "확정",
                "evidence": "그날 시간이 되시는지는 제가 다음 주 목요일까지 여쭤보고 알려 드릴게요.",
            },
            {
                "task": "워크숍 간식 준비",
                "owner": None,
                "due": None,
                "status": "확인 필요",
                "evidence": "간식은 준비하기로 합시다. 누가 맡을지는, 음, 나중에 정하죠.",
            },
            {
                "task": "작년 워크숍 사진 찾아보기",
                "owner": "서정우",
                "due": None,
                "status": "확인 필요",
                "evidence": "작년 사진은 제가 시간 되면 한번 찾아볼게요.",
            },
        ],
        "decisions": [
            {
                "text": "워크숍 날짜는 3월 26일 금요일",
                "evidence": "그럼 워크숍은 3월 26일 금요일로 확정할게요.",
            },
            {
                "text": "티셔츠는 이번에 맞추지 않음",
                "evidence": "그럼 티셔츠는 이번에 안 하는 걸로 하죠.",
            },
        ],
        "open_items": [
            {
                "text": "워크숍을 하루로 할지 1박으로 할지",
                "evidence": "하루로 할지 1박으로 할지는 오늘 정하지 않겠습니다.",
            },
            {
                "text": "워크숍 장소 (견적을 보고 결정)",
                "evidence": "장소는 견적을 보고 정하죠.",
            },
        ],
    },
}


def extract(meeting: Meeting) -> Extraction:
    if meeting.meeting_id not in FAKE_OUTPUTS:
        raise ValueError(
            f"{meeting.meeting_id}의 가짜 출력이 없음 (있는 것: {', '.join(FAKE_OUTPUTS)})"
        )
    return Extraction.model_validate(FAKE_OUTPUTS[meeting.meeting_id])
