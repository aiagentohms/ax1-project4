# AI 코딩 도구 공통 규칙

이 저장소에서 코드를 작성하는 AI 도구(Claude, ChatGPT, Codex 등)는 아래 규칙을 따릅니다.

## 프로젝트
- 회의 전사본 → 안건·결정·할 일 추출 → 사람 승인 → Notion·Google Calendar·Slack 등록 워크플로우
- 팀원마다 `members/<이름>/`에 각자 구현합니다. 다른 사람 폴더와 `shared/`는 수정하지 않습니다.
- 입력은 `shared/data/<회의ID>/transcript.json`, 결과는 `results/<이름>_<회의ID>_<YYYYMMDD-HHMM>.json`
- 형식은 `shared/schemas/models.py`를 따르고, 결과는 `python shared/tools/validate.py`로 검사합니다.

## 반드시 지킬 것
- `shared/data/*/ground_truth.json`(정답지)은 워크플로우 코드나 프롬프트에 사용하지 않습니다.
- 외부 서비스 변경(등록·수정·삭제)은 **사람 승인 뒤에만** 실행합니다.
- 여러 서비스에 등록하다 중간에 실패하면 이미 한 등록을 되돌리는 코드를 둡니다.
- 재시도는 횟수 제한을 둡니다. 무한 반복과 무제한 LLM 호출은 금지입니다.
- LLM 출력은 스키마로 검증하고, 검증에 실패하면 외부 변경 없이 종료합니다.
- 상대 날짜는 전사본의 `meeting_date` 기준으로 계산합니다.
- API 키·토큰은 `.env`에서만 읽습니다. 코드·로그·커밋에 넣지 않습니다.
- 외부 서비스 API 사용법은 추측하지 말고 공식 문서 기준으로 작성하고, 확인한 문서 링크를 주석에 남깁니다.

## 스타일
- Python 3.11+, 타입 힌트 사용
- 주석과 커밋 메시지는 한국어
