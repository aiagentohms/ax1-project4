# 로컬 음성 전사 확장 — 2026-12-28

장시간 후속 확인: 사용자가 올린 57분55초·111225678바이트 WAV 1건의 원본 보관과 로컬 전사가 완료됐다. 화자 구분4개·발언279개, 마지막 발언 종료3474.1초로 화자 확인 대기에 진입했다. 최초 무반응 원인은 파일 크기가 아니라 Slack·전사·ngrok 프로세스가 모두 꺼져 이벤트를 받지 못한 것이었고, 기존 파일을 복구 접수해 재업로드 없이 처리했다. 약4분 뒤 완료 상태를 관측했으나 정확한 GPU 처리 초는 저장하지 않아 성능 측정치로 간주하지 않는다. 인식 내용·화자 정답·후속 추출 정확도는 사람 검토가 필요하며 다른 길이/크기의 성공을 보증하지 않는다. 상세는 `long_wav_recovery_report.json`에 기록했다. 아래 최초 검증 기록의 ‘장시간 미검증’은 이 후속 시험 이전 범위이다.

## 흐름과 지원 범위

Slack 또는 전용 Drive 폴더 음성 → Slack 회의정보·처리 승인 → Drive 원본 보관 → 이 PC에서 전사·화자 구분 → 사람의 화자 이름 확인 → Drive 전사본 저장 → 기존 gpt-6-luna 추출 → 사람의 최종 등록 승인 또는 거절.

전사·화자 구분은 로컬 모델로 처리한다. 업무 추출은 기존 모델·예산·검증 규칙을 그대로 적용한다. 회의정보 승인 전에는 다운로드·전사·추출하지 않는다. 화자 확인 전에도 업무를 추출하지 않는다. 실제 참석자 또는 ‘이름 미확인’을 사람이 선택하며 목소리만으로 실명을 추측하지 않는다. 업무 등록과 본인 전용 DM 정책은 기존과 같다.

지원: `.m4a`, `.mp3`, `.wav`, `.flac`, `.ogg`, `.webm`, `.mp4`. 파일 상한 **500MB**, 엔진 길이 상한 **3시간**. 이는 접수 제한이며 장시간 처리 성능을 보증하지 않는다. 1GB 입력·실제 다중 화자 정확도·장시간 GPU 메모리·속도는 미검증이다. 먼저 짧은 녹음으로 시연한다.

## 설치·실행

프로젝트 루트 PowerShell에서 기존 앱 `.venv`와 `uv`가 준비된 상태로:

```powershell
.\.venv\Scripts\python.exe members/myeongseok/tools/install_speech.py
.\.venv\Scripts\python.exe members/myeongseok/tools/start_speech.py
```

첫 명령은 `data/speech-venv`에 GPU 패키지와 `data/bin`에 FFmpeg를 설치하며 기존 `.venv`를 바꾸지 않는다. 두 번째 명령은 실제 `.env`에 전용 토큰을 생성하고 모델을 처음 내려받아 `127.0.0.1:8100`에서 기동한다. 약 5GB 모델 외에 GPU 패키지·캐시 공간도 필요하다. 서버 창은 실행 상태로 유지한다. 모델·바이너리·토큰·회의 자료는 Git에서 제외한다.

실제 `.env`의 `SPEECH_URL=http://127.0.0.1:8100`, 자동 생성된 `SPEECH_TOKEN`, `STT_ENABLED=true`를 사용한다. 토큰은 채팅·문서에 복사하지 않는다. 설정 변경 후 Slack 서버를 다시 시작한다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.slack_server --port 8000
```

ngrok은 기존 Slack 서버 8000번에만 연결한다. **전사 서버 8100번은 공개하지 않는다.** GPU 서버·Slack 서버·ngrok이 실행돼야 자동 처리되며 상시 배포가 아니다. 음성을 끄려면 `STT_ENABLED=false`로 바꾸고 Slack 서버를 재시작한다. 텍스트 전사본 경로는 유지된다.

## 파일별 역할·출처

| 파일 | 역할 |
|---|---|
| `speech_service/engine.py`, `server.py`, `voices.py`, `uv.lock` | 정현구 팀원의 전사 서버 재사용. 출처·커밋은 `UPSTREAM.txt` |
| `tools/install_speech.py`, `start_speech.py` | 분리 설치·FFmpeg SHA256 확인·토큰 생성·로컬 실행 |
| `src/speech_api.py` | 로컬 인증 호출·전사 출력 검사. 목소리 임베딩 요청 없음 |
| `audio_config.py`, `audio_transfer.py` | 활성화·형식·크기 제한·디스크 다운로드·Drive 8MB 조각 업로드 |
| `audio_store.py` | 원본·전사 응답·화자 확인·재시도·게시 ID를 SQLite에 보존 |
| `audio_ui.py` | 사용자·실제 화면·유효기간에 묶인 화자 확인 입력창 |
| `audio_worker.py` | 전사 제출·조회·응답 보존·확인된 전사본 게시·기존 추출 연결 |
| 기존 접수·보관·감시 파일 | 음성 접수와 텍스트 추출 전 승인 경계 연결 |

팀 원본 폴더와 `shared/`는 수정하지 않았다. 복사한 엔진에 8GB용 배치 1과 필요한 모델 파일만 받는 제한을 적용했다. 가상 시험에서 필수 `.jinja` 템플릿 누락을 발견해 수정했다. `voices.py`는 상류 호환을 위해 보존했으며 목소리 특징 생성은 요청하지 않는다.

## 보관·실패 처리

- 원본 음성과 확인한 전사본은 서로 다른 Drive 파일로 보존한다. 최종 업무 등록 거절은 보관 파일을 삭제하지 않는다.
- `audio_jobs`는 원본·전사본 ID와 MD5를 구분한다. 전사본 게시 완료 후에만 기존 추출의 참조를 전사본으로 바꾼다.
- 디스크로 다운로드하고 Drive에 최대 8MB씩 업로드한다. 재시작 후 부분 업로드는 같은 파일 ID로 새 세션에서 다시 보낼 수 있다. 이미 완료한 ID를 원격 확인해 중복 생성을 막는다.
- 승인한 원본의 내용·폴더가 바뀌면 중단한다. 고정 작업 ID로 전사 제출 최대 2회, 연결 실패 최대 4회, 조회 최대 720회·1시간으로 제한한다. 한도 도달 뒤 자동 반복하지 않는다.
- 전사 응답을 영속 저장한 뒤 GPU 서버의 메모리 결과를 삭제한다. 전사본 게시 성공 후 로컬 작업 원본 캐시를 지운다. 실패·확인 대기 자료는 비공개 `data/`에 남을 수 있다. 자동 영구 삭제 정책은 별도 설정하지 않았다.
- 최종 평가 원본·프롬프트·동결 설정은 변경하지 않았다.

## 실제 검증

1. 별도 Python 3.12 환경, PyTorch `2.11.0+cu128`, RTX 5060 Laptop 8GB 인식 확인.
2. 한국어 Windows TTS로 만든 약 21.88초 가상 M4A를 실제 GPU에서 2.6초에 전사. 한 화자와 원문 반영 확인. 다중 화자 정확도 시험은 아님.
3. 사용자가 승인한 가상 음성 1개를 Drive에 생성. 실제 Slack 감지 → 사용자 회의정보 승인 → 로컬 전사 → 사용자 화자 확인 → 기존 LLM 추출 → 사용자 전체 등록 거절 확인.
4. 장부에서 음성 DONE, 접수·추출·검토 REJECTED, 해당 등록 배치 0개 확인. 원격 원본·전사본 별도 존재와 MD5, 로컬 작업 원본 정리 확인.
5. Slack 직접 음성 경로는 코드·자동 검사로 확인한다. 이번 실제 전체 시험의 출발점은 **Drive 직접 입력**이다. 장시간·다중 화자·500MB 실전 성공으로 확대해 말하지 않는다.

검증 요약: `audio_live_report.json`. 코드 검사: `tests/test_audio.py`와 기존 접수·감시 검사.

## 공식 자료

- [Cohere 전사 모델](https://huggingface.co/CohereLabs/cohere-transcribe-2.0), [Nemotron 화자 구분](https://huggingface.co/nvidia/Nemotron-3-Diarization)
- [PyTorch CUDA 설치](https://pytorch.org/get-started/locally/)
- [FFmpeg 공식 다운로드](https://ffmpeg.org/download.html), [연결된 Windows 빌드](https://www.gyan.dev/ffmpeg/builds/)
- [Drive 업로드](https://developers.google.com/workspace/drive/api/guides/manage-uploads), [Slack 파일](https://docs.slack.dev/reference/objects/file-object/)
## 회의 제목·폴더별 보관

새로 승인하는 Slack 음성은 전용 Drive 폴더 아래 `회의날짜_회의제목_접수ID` 폴더를 만들고, 그 안에 `회의제목_원본_접수ID.m4a`와 `회의제목_전사본_접수ID.txt`를 함께 저장한다. 원본 확장자는 유지한다. 제목의 경로·제어 문자는 제거하며 동일 제목도 접수ID로 구분한다. 생성 전에 폴더ID를 장부에 저장하여 재시도 시 같은 폴더를 사용한다.

이미 저장된 파일·폴더는 자동 이동/변경하지 않는다. Drive 직접 입력 원본은 감시 폴더에 유지하고 전사본도 같은 위치에 제목 기반 이름으로 저장한다. 이 경로의 기존 원본 이동·이름 변경은 포함하지 않는다. 폴더 생성은 기존 회의정보의 보관·분석 승인 이후에만 실행한다.
## 화자별 음성 샘플로 이름 확인

새 음성의 전사가 끝나면 화자별 발언 하나에서 최대10초를 FFmpeg로 잘라 MP3 샘플을 만든다. 샘플은 원본과 같은 Drive 폴더에 저장하며 파일·폴더의 공유 권한은 변경하지 않는다. Slack 화자 확인 모달에는 기존 텍스트와 샘플 구간, ‘음성 듣기’ 링크 버튼을 함께 표시한다. 버튼은 별도 브라우저의 Drive 미리보기를 열며 Slack 모달 내부 재생기가 아니다. 해당 Drive 파일에 접근 가능한 Google 계정으로 로그인해야 한다.

- 새 LLM·음성 모델 호출은 하지 않는다. 로컬 절단과 작은 Drive 파일 저장만 추가한다.
- 화자별 샘플 파일 ID·해시를 업로드 전에 장부에 저장하고 최대2회만 시도한다. 응답 유실 후 동일 ID를 재사용한다.
- 샘플 생성 실패는 본 전사·화자 확인 상태와 분리한다. 실패하면 텍스트 또는 이름 미확인으로 진행할 수 있다.
- 샘플 준비가 끝나거나 시도 한도에 도달하면 화자 확인 안내를 보낸다. 기존 버튼을 먼저 연 경우 준비 중 표시 후 다시 열 수 있다.
- 이미 화자 확인·추출을 마친 과거 DONE 작업은 자동 소급 생성하지 않는다. MAPPING 대기 건과 새 음성이 대상이다.
- 원본과 마찬가지로 샘플도 최종 등록 거절 시 자동 삭제하지 않는다. 생성 후 로컬 MP3 임시 파일은 정리하며 원격 샘플의 보관 정책은 기존 Drive 관리 범위를 따른다.

관련 코드: src/audio_previews.py, src/audio_ui.py, src/audio_store.py, src/audio_worker.py, src/slack_server.py. Slack 버튼 계약: https://docs.slack.dev/reference/block-kit/block-elements/button-element/ . Drive 조각 업로드는 기존 audio_transfer.py의 공식 업로드 API 경로를 재사용한다.
