# Dispatch — 회의 음성·전사본 승인 워크플로우

회의 파일에서 할 일·결정·미결을 추출하고, 사람이 확인한 내용만 Notion·Google Calendar에 등록합니다. 입력은 Slack 또는 전용 Google Drive 폴더이며 음성은 이 PC에서 전사합니다.

## 실행하기

1. 파일 탐색기에서 **[Start_Dispatch.cmd](Start_Dispatch.cmd)**를 더블클릭합니다.
2. 준비 완료 안내 후 `#test-oms`에 파일을 올립니다.
3. 회의정보·처리 시작을 승인합니다. 음성이면 전사 후 화자 이름을 확인합니다.
4. 추출 결과를 검토하고 최종 등록 승인 또는 전체 거절을 선택합니다.

문제가 있으면 **[Check_Dispatch.cmd](Check_Dispatch.cmd)**로 서버·공개 연결·작업 대기를 확인합니다. 준비 완료 뒤 실행 창은 닫아도 되지만, PC 재부팅 후에는 다시 실행해야 합니다. 로그인 자동 실행·클라우드 상시 배포는 설정하지 않았습니다.

처음 설치하는 환경은 [설치·서비스 설정 안내](docs/README.md#설치와-연결)를 따릅니다. `.env`·API 키·토큰은 로컬에서만 관리하며 Git에 넣지 않습니다.

## 사용한 도구·모델·기술 스택

- Python, LangGraph, SQLite 체크포인트·실행 기록, Pydantic 검증
- FastAPI·Uvicorn과 ngrok 고정 개발 주소로 Slack 이벤트·버튼 요청 수신
- OpenAI Responses API의 `gpt-6-luna`로 할 일·결정·미결 추출
- 로컬 Cohere Transcribe 2.0·NVIDIA Nemotron 화자 분리, FFmpeg 음성 변환·샘플 생성
- Google OAuth, Drive API, Calendar API, Notion API, Slack Web API
- Langfuse 수동 계측으로 원문 없이 운영 추출의 시간·오류·토큰·예상 비용 관측

## 워크플로우

1. Slack 파일 업로드 또는 전용 Drive 폴더 조회로 접수합니다.
2. 사람이 회의정보·처리 시작을 승인하면 원본을 보관하고, 음성은 로컬 전사 후 화자를 확인합니다.
3. AI 추출 결과의 형식·원문 근거를 검사하고 사람이 항목을 수정·보류·제외합니다.
4. 최종 승인된 항목만 Notion·Calendar에 등록하며 중간 실패 시 등록 내용을 되돌립니다.
5. 본인 전용 Slack DM에서 결과와 후속 확인·이의 제기·변경을 관리합니다.

## 입력과 승인

- 전사본: UTF-8 `.txt`·`.md`, 최대 5MB
- 음성: `.m4a`·`.mp3`·`.wav`·`.flac`·`.ogg`·`.webm`·`.mp4`, 상한 500MB·3시간
- 상한은 모든 파일의 성공 보장이 아닙니다. 실제 57분55초 WAV 1건의 전사 완료를 확인했고 인식 정확도는 사람 검토가 필요합니다.
- 업로드만으로 분석·업무 등록을 자동 승인하지 않습니다. 기존 예산·형식·근거·명단·날짜 검증과 실패 보상을 유지합니다.
- DM은 관리자 본인에게만 보내며 무료 Slack의 Canvas는 비활성화합니다.
- Notion의 `등록 시각(한국시간)`은 새 프로그램 등록부터 초 단위로 기록합니다. 기존 항목의 복원할 수 없는 초는 미확인으로 표시합니다.

## 어디부터 읽을까

| 목적 | 문서 |
|---|---|
| 실행·시각 표시·서버 관리 | [실행 안내](docs/start_and_timestamps.md) |
| 프로그램이 어떻게 연결되는지 | [코드 지도와 읽는 순서](docs/CODE_MAP.md) |
| 어떤 검사를 했고 한계는 무엇인지 | [최종 검증 후보](docs/release_candidate.md) · [누적 검증](docs/verification.md) |
| 처리 중·사람 확인 대기 표시 | [진행 상태 안내](docs/progress_status.md) |
| AI 호출·토큰·예상 비용·추출 시간 | [Langfuse 연결과 지표](docs/langfuse.md) |
| 모든 문서 찾아보기 | [문서 목록](docs/README.md) |

## 폴더 구성

| 경로 | 용도 |
|---|---|
| `src/` | 접수·전사·추출·검토·등록·후속 관리 |
| `tools/` | 설치·실행·진단·명시적 승인 재처리·평가 도구 |
| `speech_service/` | 정현구 팀원의 로컬 전사 엔진을 출처 보존 후 재사용 |
| `tests/` | 실제 서비스 변경 없이 회귀·오류 주입 검사 |
| `examples/` | 재현 가능한 가상 입력·응답 예제 |
| `docs/` | 현재 안내·개발 기록·검증 자료, 이전 점검은 `docs/history/` |
| `data/` | 실행 환경·모델·DB·체크포인트·로그·원격 연결 기록. Git 제외 |

실제 평가 출력은 저장소의 `results/myeongseok/`에 보존합니다. 테스트·증빙·개발 기록은 사용하지 않는 파일로 취급해 지우지 않습니다.

## 아직 안 되는 것·검증 한계

- 클라우드 상시 운영은 설정하지 않았습니다. 로컬 PC와 서버·ngrok이 켜져 있어야 동작합니다.
- 현재 명단은 설정한 4명이며, 새 이름과 Slack 계정을 화면에서 추가하는 확장은 롤백했습니다.
- 실제 팀원 DM은 발송하지 않습니다. 본인에게만 전달하는 테스트 정책을 유지합니다.
- 화자 구분은 실명 식별이 아니며 사람이 이름을 확인해야 합니다. 음성 샘플은 Drive 미리보기로 열며 Slack 안에서 바로 재생하지 않습니다.
- 무료 Slack의 Canvas는 사용하지 않고 DM 현황 화면으로 대체합니다. 음성 입력 상한·평가 결과는 성공률 보장이 아닙니다.

## 개발·검사

프로젝트 루트 PowerShell에서:

```powershell
.\.venv\Scripts\python.exe -m pytest members/myeongseok/tests -q -p no:cacheprovider
.\.venv\Scripts\python.exe -m members.myeongseok.tools.verify_freeze
uvx --from ruff==0.14.0 ruff format --check --no-cache members/myeongseok/src members/myeongseok/tools members/myeongseok/tests
```

Ruff는 개발용 도구이며 실행 환경의 필수 패키지가 아닙니다. 평가 동결 파일 `workflow.py`·`budget.py`·`final_eval.py`·`prompt.txt`, 팀원 엔진·모델·가상환경은 정리·포맷 대상에서 제외합니다. 최종 평가 27회 중 12회 출력 검증 실패를 포함한 원본을 보존하며 이 결과로 프롬프트를 튜닝하지 않습니다.
