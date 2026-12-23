# 개인 Google Drive 연결

확정 방식: 개인 Google 계정의 데스크톱 OAuth + 앱 전용 폴더. 권한은 `drive.file`만 요청합니다.
현재는 Slack 업로드 경로의 승인 후 보관만 연결합니다. Drive 직접 업로드 감지는 후속 단계입니다.

## 1. Google Cloud 준비

1. https://console.cloud.google.com/ 에서 보관에 사용할 계정으로 로그인합니다.
2. 프로젝트 선택 → 새 프로젝트 → `Dispatch-Myeongseok`을 만듭니다.
3. API 및 서비스 → 라이브러리 → Google Drive API 검색 → 사용을 누릅니다.
4. Google Auth 플랫폼 → 시작하기 → 앱 이름 `Dispatch-Myeongseok`, 지원 이메일과 연락 이메일을 설정합니다.
5. 개인 Gmail 계정이라면 대상(Audience)을 외부(External)로 설정하고 테스트 사용자에 본인 계정을 추가합니다.
6. 데이터 액세스(Data Access) → 범위 추가 → `https://www.googleapis.com/auth/drive.file`만 선택합니다.
7. 클라이언트(Clients) → 클라이언트 만들기 → **데스크톱 앱** → 이름 `Dispatch Local` → 만들기.
8. 클라이언트 ID와 클라이언트 보안 비밀번호를 아래 환경파일에 직접 입력합니다. 키나 다운로드한 JSON을 Git 또는 대화에 올리지 않습니다.

파일: `members/myeongseok/.env`

```dotenv
GOOGLE_CLIENT_ID=클라이언트_ID
GOOGLE_CLIENT_SECRET=클라이언트_보안_비밀번호
GOOGLE_REFRESH_TOKEN=
GOOGLE_DRIVE_FOLDER_ID=
```

## 2. 로컬 로그인과 폴더 생성

저장소 루트의 PowerShell에서 실행합니다. 기존 OpenAI·Slack 설정은 유지합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.drive_setup login
.\.venv\Scripts\python.exe -m members.myeongseok.src.drive_setup init-folder
.\.venv\Scripts\python.exe -m members.myeongseok.src.drive_setup check
```

첫 명령은 Google 로그인 브라우저를 엽니다. 갱신 토큰은 `.env`에만 저장합니다.
두 번째 명령은 본인 Drive에 `Dispatch 회의 전사본` 폴더를 만들고 ID를 `.env`에 기록합니다. 재실행해도 같은 폴더를 사용합니다.
세 번째 명령은 인증과 폴더 접근만 확인합니다. 설정 후 Slack 서버를 재시작하면 이미 승인한 접수도 자동 처리합니다.

## 3. 저장 완료 기준

- 첫 사람 승인 이전에는 다운로드·Drive 저장을 실행하지 않습니다.
- Slack에 직접 올린 UTF-8 `.txt`·`.md`, 0바이트 초과 5MB 이하만 지원합니다. 원본 바이트 그대로 저장합니다.
- 미리 발급한 Drive 파일 ID를 내부 DB에 저장한 후 생성합니다. 응답 유실·재시작에도 같은 ID를 사용하고 원격 내용의 체크섬·보관 폴더·접수 ID를 대조합니다.
- 네트워크·429·5xx 실패는 최초 포함 최대 4회입니다. 실패 원문·파일 내용·토큰은 로그에 남기지 않습니다.
- 보관 성공 시 상태는 `ARCHIVED`입니다. 별도 완료 안내 실패는 보관을 취소하지 않으며 안내만 최대 4회입니다.
- 현재 한 PC·단일 서버 워커 사용 범위입니다. 안내 전송 직후 DB 기록 전 종료되면 안내가 중복될 수 있습니다.
- Google 로그인 취소·만료·접근 차단은 설정을 확인한 뒤 다시 로그인합니다. 실제 분석과 업무 등록은 이 단계에서 실행하지 않습니다.
- 공유 드라이브와 기존 폴더 선택, Drive 직접 업로드 감지, M4A 전사는 아직 지원하지 않습니다.

공식 참고:

- https://developers.google.com/workspace/drive/api/quickstart/python
- https://developers.google.com/identity/protocols/oauth2/native-app
- https://developers.google.com/workspace/drive/api/guides/api-specific-auth
- https://developers.google.com/workspace/drive/api/guides/manage-uploads
- https://developers.google.com/workspace/drive/api/reference/rest/v3/files/generateIds
