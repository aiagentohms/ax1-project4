# Slack 파일 접수·회의정보 화면 연결

첫 연결 대상은 .env에 지정한 워크스페이스 한 곳, 접수 채널 한 곳, 프로젝트 한 곳입니다.
파일 공유 → 영속 접수 → 봇 메시지 → 회의정보 입력창 → 보관·분석 시작 승인 저장을 구현했습니다.
Drive 저장·전사본 다운로드·LLM·최종 업무 승인·Notion·Calendar 반영까지 연결한 것은 아닙니다.

## 1. Slack 앱과 .env

기존 테스트 앱의 Bot Token Scopes: files:read, chat:write.
권한 변경 후 재설치하고 봇을 테스트 채널에 초대합니다.
필수 설정: SLACK_BOT_TOKEN, SLACK_SIGNING_SECRET, SLACK_TEAM_ID, SLACK_INTAKE_CHANNEL_ID, SLACK_ADMIN_USER_ID.
SLACK_PROJECT_ID 기본값은 dispatch입니다. 값은 .env에만 입력하고 출력·커밋하지 않습니다.
PUBLIC_BASE_URL은 Slack 설정에 사용할 주소 기록용입니다. 서버 설정을 자동 변경하는 값은 아닙니다.

명석님의 문서 폴더에 08_Slack앱_연결준비.md로 입력 위치 안내를 저장했습니다.
워크스페이스 주소 ax-4-hq.slack.com과 T로 시작하는 워크스페이스 ID는 구분합니다.

## 2. 봇 인증과 관리자 명단 준비

프로젝트 루트에서 실행합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.slack_setup check
.\.venv\Scripts\python.exe -m members.myeongseok.src.slack_setup admin --name "오명석" --role "팀장"
```

check는 auth.test 읽기 요청만 보내고 메시지를 작성하지 않습니다. token이 연결된 워크스페이스와 .env의 팀 ID가 일치하는지 확인합니다.
admin은 .env의 관리자 ID를 이용해 로컬 프로젝트 명단을 초기화합니다. 실제 Slack 계정의 권한을 바꾸지 않습니다.
이미 만든 프로젝트의 관리자 ID가 .env와 다르면 자동 교체하지 않고 중단합니다. 기존 DB를 삭제하지 말고 먼저 확인합니다.

다른 참여자는 프로필의 멤버 ID를 확인한 뒤 추가합니다. 아래 U_TEAM_MEMBER는 실제 사용자 ID로 바꿉니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.slack_setup member --user U_TEAM_MEMBER --name "참여자이름" --role "개발"
```

승인 가능자도 함께 등록하려면 --approver를 붙입니다. 이 CLI는 로컬 관리자용 도구이며 공개 HTTP 관리자 API는 아닙니다.

## 3. 서버 실행

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.slack_server --port 8000
```

http://127.0.0.1:8000/healthz 에서 상태를 확인합니다.
Slack은 PC의 localhost에 직접 접근할 수 없으므로 실제 요청을 받으려면 HTTPS 공개 주소가 필요합니다.

개발용 후보는 Cloudflare Quick Tunnel입니다. cloudflared 설치 후 별도 터미널에서 다음 형태로 연결할 수 있습니다.

```powershell
cloudflared tunnel --url http://127.0.0.1:8000
```

생성된 HTTPS 주소는 프로세스를 중단하면 사용할 수 없는 테스트용 주소입니다. 상시 배포가 아닙니다.
이번 작업에서 터널 설치·실행이나 유료 배포를 수행하지 않았습니다.

## 4. Slack Request URL

생성된 HTTPS 주소를 BASE라고 할 때:

- Event Subscriptions Request URL: BASE/slack/events
- Subscribe to bot events: file_shared
- Interactivity Request URL: BASE/slack/interactions

Slack URL 확인 요청도 Signing Secret으로 검증합니다. 401이면 Signing Secret과 해당 앱을 확인합니다.
BASE를 바꾸면 Slack의 두 URL도 직접 바꿔야 합니다.

## 5. 실제 확인 순서

1. 등록된 참여자가 지정 테스트 채널에 .txt 또는 .md 파일을 공유합니다.
2. 봇의 회의정보 확인 버튼을 누릅니다. 업로더와 관리자만 열고 제출할 수 있습니다.
3. 제목·실제 날짜·참석자·결정권자·추가 수행 후보·최종 승인자를 확인합니다.
4. 보관·분석 시작을 누릅니다. 이 버튼은 저장·분석을 승인하지만 실제 후속 처리기는 아직 연결하지 않았습니다.
5. 현재는 입력창에 처리 연결 대기 안내가 표시되고 DB에 APPROVED_FOR_PROCESSING으로 남습니다.

회의 날짜는 업로드 날짜로 자동 채우지 않습니다. 결정권자는 실제 참석자 중 선택해야 합니다.
추가 수행 후보는 참석자와 분리하고, 계정 없는 후보 이름은 기록만 하며 자동 배정하지 않습니다.

상태 집계:

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.slack_setup status
```

## 검증 범위와 한계

- 서명·시간 검증, 워크스페이스·채널·등록 업로더 제한.
- 이벤트 ID와 Slack 파일 ID를 DB에서 중복 제거. 재전송이 새 접수를 만들지 않음.
- 외부 API 호출은 수신 응답 뒤 별도 워커에서 수행. HTTP 처리에 2.6초 제한.
- 접수 워커는 파일정보 조회·메시지 전송만 수행하고 파일 원문을 내려받지 않음.
- 작업은 최초 외 최대3회 재시도. 중간 종료된 작업의 임대 만료 후 복구 경로 포함.
- 봇 메시지를 보낸 직후 DB 기록 전에 종료되면 접수 메시지가 중복될 수 있음. 서비스의 정확히1회 반영을 보장했다고 설명하지 않음.
- 입력창은 정적 명단100명까지, 현재 프로젝트1개/채널1개 구성. 프로젝트 선택 UI는 후속 확장.
- 승인 후 Drive 보관은 [Drive 연결 안내](drive_setup.md)를 따라 별도로 설정함. 실제 테스트 전사본의 보관과 완료 안내까지 확인했으며 AI 분석·업무 등록은 아직 연결하지 않음.
- 실제 Slack 자격 증명을 넣기 전에는 모의 HTTP 테스트 결과와 실연동 결과를 구분함.

공식 문서:
- https://docs.slack.dev/authentication/verifying-requests-from-slack/
- https://docs.slack.dev/reference/events/file_shared/
- https://docs.slack.dev/reference/methods/files.info/
- https://docs.slack.dev/reference/methods/chat.postMessage/
- https://docs.slack.dev/reference/methods/views.open/
- https://docs.slack.dev/reference/methods/auth.test/
- https://docs.slack.dev/surfaces/modals/
- https://docs.slack.dev/reference/block-kit/block-elements/multi-select-menu-element/
- https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/
