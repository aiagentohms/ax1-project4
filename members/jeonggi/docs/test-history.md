# 로컬 테스트 이력

회귀 테스트와 실제 로컬 모델 비교 결과는 **원본 프로젝트의 `members/jeonggi/.runtime/test-history/`** 에 실행별로 보관합니다. 표준 Git worktree에서 실행해도 `.git` 공용 디렉터리를 기준으로 같은 프로젝트 폴더에 모입니다. 별도 clone이나 Git이 없는 복사본은 그 프로젝트 자체의 `.runtime/test-history/`를 사용합니다.

먼저 그 폴더의 **`README.md`** 를 열면 최근 시험 목적, 실행 상태, 보고서·로그·실행 정보 링크를 한눈에 확인할 수 있습니다. 시작과 종료 때 자동 갱신하고, 폴더를 옮겼다면 `qa_cli index`로 현재 경로 기준 목록을 다시 만듭니다. 진단의 `PASSED`는 진단 실행 완료를 뜻하며 모델의 추출 정확도 통과와 다릅니다.

## 실행

저장소 루트에서 아래처럼 실행합니다(Windows Git Bash). Python 환경은 [README](../README.md#실행-방법)에서 설치한 것을 사용합니다.

```bash
PYTHONPATH=members/jeonggi/src members/jeonggi/.venv/Scripts/python.exe -m jeonggi_workflow.qa_cli unit
PYTHONPATH=members/jeonggi/src members/jeonggi/.venv/Scripts/python.exe -m jeonggi_workflow.qa_cli list
PYTHONPATH=members/jeonggi/src members/jeonggi/.venv/Scripts/python.exe -m jeonggi_workflow.qa_cli index
```

실제 로컬 가중치를 비교하려면 설치된 Transformer 실행 환경과 가중치 폴더를 지정합니다. 아래 경로는 예시입니다. 기존 일반 추출 CLI나 Slack·Drive 연동을 변경하지 않는 시험용 어댑터입니다.

```bash
PYTHONPATH=members/jeonggi/src members/jeonggi/.venv/Scripts/python.exe -m jeonggi_workflow.qa_cli llm \
  --case P1 --trial 1 --model-python "D:/models/.venv/Scripts/python.exe" \
  --model exaone "D:/models/exaone" --model kanana "D:/models/kanana"
```

- `--model 별칭 가중치폴더`를 반복해 원하는 모델을 선택합니다. 모델 환경에는 이미 설치된 PyTorch와 Transformers, CUDA BF16 지원이 필요합니다. 가중치는 `config.json`, 토크나이저와 로컬 safetensors가 있는 폴더입니다. 다운로드, 임의 코드 로드, 외부 API 및 게시 호출은 하지 않습니다.
- 원본 응답을 보관하는 이 명령은 저장소의 **가상 연습 대본 P1·P2만** 받습니다. P3은 녹음부터 시험하는 별도 케이스이므로 여기서는 실행하지 않습니다. 실제 회의 원문·음성, API 키와 개인 인증 정보는 이력에 넣지 않습니다.
- 같은 모델·회차로 다시 실행해도 새 실행 폴더를 만듭니다. 결과 재사용 검사는 한 실행 안에서만 수행합니다. `list`는 최근 실행 상태를 보여 줍니다.

### 폴더 이름

- `unit-regression--<UTC 시각>-<짧은 ID>`: 전체 로컬 회귀 검사. 이름을 구분하려면 `unit --label history-index-regression`처럼 지정합니다.
- `P1-exaone-kanana-transcript-r1--<UTC 시각>-<짧은 ID>`: 연습 사례, 모델 별칭, 입력 종류, 회차를 이름 앞에 둡니다. 목적을 따로 표시하려면 `llm --label kanana-prompt-ab`처럼 지정합니다. 모델 이름 전체는 README와 리포트에서 봅니다.
- 이름에 쓰는 별칭은 영문·숫자·하이픈을 사용합니다. 폴더명과 `run.json`의 `run_id`는 별개이므로, 폴더명을 바꿔도 감사 ID나 산출물 참조 키를 바꾸지 않습니다. 보관된 진단 스크립트의 예전 비교 ID는 `find_run_directory(history, run_id)`로 현재 폴더를 조회할 수 있습니다.

## 남기는 파일

| 파일 | 보관 내용 |
|---|---|
| 이력 폴더의 `README.md` | 목적 및 실행 상태와 검증 산출물 링크를 보여 주는 자동 목록. 각 실행의 `run.json`이 원본입니다. |
| `run.json` | 실행 ID, 시작·종료, 종료 코드, 브랜치·커밋과 미커밋 변경 여부. 중단되면 최소한 시작 기록이 남습니다. |
| `console.log` | 회귀 테스트의 표준 출력과 오류 출력. 실패나 시간 초과여도 유지합니다. |
| `report.json`, `audit.sqlite3` | 실제 모델 비교의 입력·프롬프트·스키마 버전, 모델별 형식 검사와 소요 시간·토큰, SQLite 단계 기록. |
| `models/<별칭>/` | 가능한 경우 미가공 응답 `raw-response.txt`, 엔진 진단 로그, 모델별 판정 `attempt.json`, 공용 검사기 로그. 형식 오류나 출력 길이 제한에 걸린 응답도 보관합니다. |
| `outputs/` | 검증을 통과해 생성된 평가 JSON과 `evidence.json`. 검증 실패를 성공 산출물로 저장하지 않습니다. |

모델 시험의 자동 판정은 **실행과 형식 검사**입니다. 빈 JSON이 형식상 맞는 것과 실제 회의 내용의 누락 여부는 다릅니다. 캐시·임시 입력 복제본은 역사에 포함하지 않습니다. 직접 `unittest`만 실행하면 이력에 자동 추가되지 않으므로 보관할 시험은 위 실행기를 사용합니다. 실제 연동 또는 별도 전사 시험을 기록할 때는 합성·마스킹한 결과만 같은 이력 구조에 따로 보관하고 운영 DB나 원본 녹음을 통째로 복제하지 않습니다.

## 기존 이력

이 실행기 적용 전의 P1 실모델 비교는 테스트 이력 README에서 `P1-exaone-kanana-baseline` 항목을 찾아 엽니다. 폴더는 목적이 보이게 바뀌어도, `run.json`의 가져온 파일과 원래 실행 ID는 유지합니다. 당시 `report.json`의 경로는 당시 임시 위치를 보여 주므로 복사본의 실제 결과는 같은 폴더 내 `outputs/`에서 엽니다.

테스트 이력은 **로컬 프로젝트에 보관**되는 자료이며 자동으로 커밋·푸시·정리하지 않습니다. `.runtime/`은 일괄 스테이징하지 않고, Git에 남길 필요가 있을 때는 공유 가능한 합성 증빙만 따로 선별합니다. 공식 평가 제출물 위치 `results/jeonggi/`와 혼용하지 않습니다.
