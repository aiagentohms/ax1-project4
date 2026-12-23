"""기존 추출 함수 앞에 요청 전 예산 확보와 요청 후 정산을 연결합니다."""
from __future__ import annotations

from .control import Store
from .workflow import Extractor, Meeting, Reply, cost_usd

# 사용한 모델·요청 조건: gpt-6-luna, Standard, max_output_tokens=8000.
# 입력 전체 컨텍스트 상한과 긴 입력 요율을 사용한 보수적 최대 예약액입니다.
# 1,050,000 * $0.20 / 1M + 8,000 * $0.75 / 1M = $0.216
# https://developers.openai.com/api/docs/models/gpt-6-luna
# https://developers.openai.com/api/docs/pricing
MAXIMUM_REQUEST_USD = "0.216"


def metered(extractor: Extractor, store: Store, project: str, request_key: str) -> Extractor:
    def extract(meeting: Meeting, transcript: str) -> Reply:
        reservation = store.reserve(project, request_key, MAXIMUM_REQUEST_USD)
        try:
            reply = extractor(meeting, transcript)
        except Exception:
            # 응답을 못 받아 실제 청구 여부를 알 수 없으므로 예약을 보존합니다.
            store.settle(reservation, None)
            raise
        store.settle(reservation, cost_usd(reply))
        return reply
    return extract
