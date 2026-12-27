# 본인만 받는 담당자 DM 시험

현재 다른 팀원에게 DM을 보내는 모드는 구현하지 않습니다. 실제 발송 대상은 .env의 SLACK_ADMIN_USER_ID 본인으로 고정하며 메시지에는 원래 수신 담당자 이름을 표시합니다. 담당자는 알림 내용을 묶는 기준이며 실제 수신자 선택에 사용하지 않습니다.

등록 성공 후 담당자별 할 일을 묶어서 알립니다. 보류·제외 항목과 결정·미결은 업무 DM에 포함하지 않습니다. 메시지의 Slack 서식과 링크 미리보기를 끄며 본문에 포함된 멘션을 처리하지 않도록 합니다.

## 자동 테스트 DM

.env에 SLACK_TEST_DM_ENABLED=true를 설정하고 서버를 재시작합니다. 기본값은 false입니다. 기능 도입 전에 완료된 회의는 자동 소급 발송하지 않습니다.

## 최근 완료 회의로 직접 미리보기

다음 명령은 실제로 관리자 본인에게만 메시지를 보냅니다. 반복 실행해도 같은 발송함 항목을 다시 만들지 않습니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.test_dm --preview-latest
```

발송함에 먼저 저장하고 한 메시지씩 처리합니다. 전송 성공은 SENT로 저장합니다. 응답 유실·실패는 MANUAL_REQUIRED로 중단하고 자동 재전송하지 않습니다. 발송 중 재시작해 결과가 불명확한 경우도 수동 확인으로 멈춥니다. DM 실패는 이미 등록한 Notion·Calendar 업무를 되돌리지 않습니다. 현재 수동 재전송 UI는 없습니다.

공식 API: https://docs.slack.dev/reference/methods/chat.postMessage/
