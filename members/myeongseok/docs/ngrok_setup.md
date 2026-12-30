# ngrok 계정 고정 개발 주소

Cloudflare 임시 터널이 반복해서 사라지는 문제를 줄이기 위해 ngrok 무료 계정의 개발 주소로 전환합니다.
공식 무료 플랜은 자동 배정한 개발 주소 1개를 제공하며 에이전트 재실행 후에도 같은 주소를 사용합니다. 유료 맞춤 도메인을 구입하는 방식은 아닙니다.

## 최초 연결

1. https://dashboard.ngrok.com/signup 에서 본인 계정을 만들고 이메일 등 필요한 본인 확인을 마칩니다.
2. https://dashboard.ngrok.com/get-started/your-authtoken 에서 본인 에이전트 인증 토큰을 복사합니다.
3. `members/myeongseok/.env`의 `NGROK_AUTHTOKEN=` 뒤에 넣고 저장합니다. 채팅·커밋·명령 인수로 전달하지 않습니다.
4. 서버가 포트8000에서 실행 중일 때 저장소 루트에서 아래 명령을 실행합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.tunnel
```

계정의 주소를 감지해 공개 `/healthz`를 확인한 뒤 `NGROK_DEV_URL`과 `PUBLIC_BASE_URL`을 `.env`에 저장합니다.
출력된 두 URL을 Slack 앱의 Event Subscriptions와 Interactivity Request URL에 각각 넣고 저장합니다. Event URL은 Verified를 확인합니다.
연결 확인 후 사용하던 Cloudflare 임시 터널을 종료합니다. 전환 전에는 기존 주소를 자동 변경하지 않습니다.

## 실행 방식

- 공식 다운로드 페이지가 제공하는 ngrok Windows 64비트 실행 파일을 무시된 `data/bin/ngrok.exe`에 준비합니다. 현재 PC는 ngrok 3.39.17, 유효한 ngrok Inc. Authenticode 서명을 확인했습니다.
- 토큰은 `.env`에서만 읽어 자식 프로세스 환경으로 전달합니다. 일반 ngrok 전역 설정 파일이나 프로세스 명령 인수에 토큰을 쓰지 않습니다.
- 별도 로그와 HTTP 본문 검사 저장을 끄고 로컬 API는 127.0.0.1:4040에만 둡니다.
- 공식 로컬 API `/api/endpoints`에서 실제 주소를 확인합니다. 기존에 저장한 ngrok 주소와 다른 계정 주소라면 자동 변경하지 않고 중단합니다.
- Ctrl+C로 종료하면 해당 ngrok 자식 프로세스도 종료합니다. 다시 같은 명령을 실행하면 같은 계정 개발 주소로 연결합니다.
- PC·Slack 서버·ngrok은 켜져 있어야 합니다. 고정 주소는 항상 켜진 서버나 장애 없는 연결을 뜻하지 않습니다.
- 무료 플랜의 월 요청 수·전송량 제한이 있습니다. 대시보드에서 사용량을 확인합니다. 유료 가입·OS 서비스 등록·자동 시작 설정은 수행하지 않았습니다.

현재 상태: 계정 토큰 연결 및 실제 공개 health·서명된 Slack 이벤트 요청200 확인 완료. 터널 종료 후 재실행해도 같은 계정 개발 주소가 유지되는 것을 확인했습니다. 사용자가 Slack 앱의 두 Request URL 변경을 완료했다고 보고했으며 Slack 이벤트 검증 요청200도 확인했습니다.

공식 문서:

- https://ngrok.com/docs/pricing-limits/free-plan-limits
- https://ngrok.com/download/windows
- https://ngrok.com/docs/gateway/agent/config
- https://ngrok.com/docs/gateway/agent/api
- https://ngrok.com/docs/gateway/agent/cli
