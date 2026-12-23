# 로컬 승인·예산 기반 확인

실제 Slack·Drive·Notion·Calendar 변경이나 AI 호출 없이 확인하는 안내입니다.
프로젝트 루트에서 실행합니다. actor는 로컬 시연용 식별자이며 운영 Slack 로그인 기능이 아닙니다.

## 무료 승인 시연

아래는 실제 운영 장부와 분리된 demo/ 아래 시연 장부를 사용합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli --data-dir members/myeongseok/demo/approval init --project demo --admin demo-admin
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli --data-dir members/myeongseok/demo/approval allow --project demo --actor demo-admin --user demo-reviewer
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli --data-dir members/myeongseok/demo/approval request --project demo --meeting P1 --approver demo-reviewer
```

init은 같은 프로젝트에 한 번만 실행합니다. request가 출력한 승인 요청 ID를 아래의 `승인ID` 대신 넣습니다.
명령마다 Python이 종료되므로 다음 명령은 새 프로세스에서 저장된 대기를 재개합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli --data-dir members/myeongseok/demo/approval status 승인ID
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli --data-dir members/myeongseok/demo/approval decide 승인ID --actor demo-reviewer --version 1 --decision approve
```

상태가 APPROVED로 바뀌면 성공입니다. reject는 REJECTED입니다. 실제 서비스 등록은 아직 실행하지 않습니다.
같은 결정을 두 번 보내도 중복 처리하지 않고, 다른 사람이나 이전 버전의 승인은 거부합니다.

## 실제 추출 전 운영 예산 초기화

실제 main.py 요청에는 등록된 프로젝트가 필요합니다. 관리자가 로컬 개발 장부를 처음 만들 때 실행합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli init --project dispatch --admin myeongseok
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli import-practice --project dispatch --actor myeongseok
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli budget --project dispatch
```

기본 상한은 한국 날짜 기준 프로젝트 하루 $1입니다.
import-practice는 개인 연습 결과의 기존 OpenAI 비용을 원래 실행 날짜로 이관합니다. 같은 파일을 다시 이관해도 중복 합산하지 않고 기존 결과 파일은 바꾸지 않습니다.
과거 연습 결과가 이 프로젝트에 속할 때 실행합니다. 다른 앱·계정의 호출 비용을 자동으로 가져오는 기능은 아닙니다.
금액은 100만분의 1달러 단위로 올림하므로 기존 두 요청의 장부 금액은 보수적으로 $0.001632입니다.

사용량을 받은 요청은 정산 후 남은 예약액이 풀립니다. 사용량을 모르는 실패는 예약액을 보존합니다.
예약액은 작은 회의의 예상 실제 비용보다 크므로, 남은 예산이 적으면 실제로 저렴할 요청도 차단될 수 있습니다.
예산 확인·승인 시연·테스트는 AI를 호출하지 않습니다. 기존 main.py의 실제 추출 명령은 호출 비용이 발생합니다.

## 알림 검사

현재는 Store.dispatch에 전송 함수를 주입하는 기반입니다. Slack 전송기와 주기적 워커가 없어 실제 자동 DM은 발송하지 않습니다.
1시간·24시간 경계, 승인 후 취소, 승인자 교체, 최대3회 재시도는 테스트의 가상 시간으로 검사합니다.

```powershell
.\.venv\Scripts\python.exe -m pytest members/myeongseok/tests -q -p no:cacheprovider
```
