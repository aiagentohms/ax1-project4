# Notion·Calendar 등록 연결

현재 등록 기능은 기본적으로 꺼져 있습니다. 연결 검사 후 활성화해도 과거 승인 건은 자동 등록하지 않습니다. 새 최종 승인 화면에서 사용자가 등록을 승인한 건만 처리합니다.

## 1. Notion 개인 테스트 공간

1. 개인 Notion 공간에 일반 페이지 `Dispatch 테스트 공간`을 만듭니다. DB는 프로그램이 그 안에 만듭니다.
2. Notion 개발자 포털에서 해당 개인 워크스페이스를 선택하고 내부 연결을 만듭니다. 연결 이름은 `Dispatch`, 인증 방식은 API token으로 지정합니다.
3. 콘텐츠 읽기·추가·수정 권한을 설정합니다. 사용자 정보 조회는 필요하지 않습니다.
4. Configuration의 토큰을 `members/myeongseok/.env`의 `NOTION_TOKEN=` 뒤에 저장합니다. 토큰을 채팅·소스·커밋에 넣지 않습니다.
5. 연결의 Content access에서 위 일반 페이지를 허용하거나, 페이지 우측 상단 `··· → 연결 → 연결 추가`로 Dispatch를 연결합니다.
6. 페이지 링크를 복사합니다. 저장소 루트 PowerShell에서 실행합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.service_setup notion-init --parent '여기에_페이지_링크'
```

전용 DB `Dispatch 테스트`를 만들고 데이터 소스 ID를 .env에 저장합니다. 항목명·구분·담당자·Slack ID·기한·상태·근거·회의 ID·항목 ID를 사용합니다. 구분은 할 일·결정·미결이며, 사람 검토에서 등록 대상으로 승인한 항목만 저장합니다.

생성 응답이 유실되면 중복 생성을 피하려고 자동 재생성을 중단합니다. 이 경우 실제 생성 여부를 확인한 뒤 복구해야 합니다.

공식 안내: https://developers.notion.com/guides/connections-and-tokens/internal-connections

## 2. Google Calendar

기존 Google Cloud 프로젝트에서 Google Calendar API를 사용 설정합니다. OAuth 동의 화면에서 필요하면 앱이 만든 캘린더 접근 범위를 추가합니다. 기존 데스크톱 OAuth 클라이언트를 그대로 사용하며 Drive 갱신 토큰은 덮어쓰지 않습니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.service_setup calendar-login
.\.venv\Scripts\python.exe -m members.myeongseok.src.service_setup calendar-init
```

Google 로그인 화면에서 허용하면 별도 Calendar 갱신 토큰을 .env에 저장합니다. `Dispatch 테스트 업무` 전용 캘린더를 만들며 기본 개인 캘린더는 사용하지 않습니다. 팀원에게 캘린더를 공유하는 설정은 별도로 필요합니다.

기한이 있는 할 일만 `[담당자] 할 일` 종일 일정으로 만듭니다. 기한 없는 할 일과 결정·미결은 Notion에만 기록합니다. 개인별 초대 일정은 만들지 않습니다.

공식 안내: https://developers.google.com/workspace/calendar/api/v3/reference/calendars/insert

## 3. 연결 검사와 활성화

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.service_setup check
.\.venv\Scripts\python.exe -m members.myeongseok.src.service_setup enable
```

검사를 통과한 뒤 서버를 재시작합니다. 새 최종 승인 화면에 실제 등록 안내가 표시되는지 확인합니다. 승인 화면을 연 이후 등록 대상 DB·캘린더 설정이 달라지면 해당 승인을 거부하고 새 화면을 열도록 합니다.

## 실패 처리

- 승인 전에는 업무를 등록하지 않습니다.
- 항목별 처리 기록을 SQLite에 남기고 재시도 횟수를 제한합니다.
- 중간에 확정 실패하면 이번 배치에서 완료한 등록을 역순으로 되돌립니다.
- 응답 유실로 성공 여부가 불명확하면 먼저 조회합니다. 특히 Notion에서는 확인 없이 같은 항목을 다시 생성하지 않습니다.
- 되돌리기도 실패하거나 외부 상태를 확인할 수 없으면 수동 확인 상태로 멈춥니다.
- 등록 후 Slack 완료 안내만 실패한 경우 업무를 되돌리지 않고 안내만 제한 재시도합니다.

테스트는 실제 외부 서비스를 변경하지 않는 대역을 사용합니다. 실서비스 연결 성공과 동일한 의미는 아닙니다.
