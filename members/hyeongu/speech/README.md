# 전사 서버

회의 녹음을 글로 옮기고 말한 사람을 나눈다. GPU가 있는 PC에서 따로 켠다. 이름은 붙이지 않고 화자 번호로 돌려주므로, 다른 구현에서도 HTTP로 불러 쓸 수 있다.

| 단계 | 모델 | 라이선스 |
|---|---|---|
| 전사 | `CohereLabs/cohere-transcribe-2.0` (2B) | Apache 2.0 |
| 화자 분리 | `nvidia/Nemotron-3-Diarization` (99.2M) | OpenMDW 1.1 |
| 목소리 특징 (달라고 할 때만) | `Wespeaker/wespeaker-voxceleb-resnet34-LM` (27MB, CPU) | CC BY 4.0 |

> 2026-12-24 RTX 5080에서 이 서버로 86초짜리 합성 음성 1개를 처리했다. 같은 모델과 처리 순서를 쓴 비교 스크립트는 RTX 5080에서 58분 녹음을 30초, GPU 메모리 최대 5.7GB로 끝냈다.

## 설치

NVIDIA GPU가 있는 Windows PC에서 처음 한 번만 한다.

1. NVIDIA 드라이버를 최신으로 올리고, uv와 ffmpeg를 설치한 뒤 터미널을 새로 연다.

   ```powershell
   winget install --id astral-sh.uv -e
   ```
   ```powershell
   winget install --id Gyan.FFmpeg -e
   ```

2. 이 폴더를 그 PC에 두고, 폴더 안에서 패키지를 설치한다. Python 3.12와 CUDA 12.8용 PyTorch도 함께 받는다.

   ```powershell
   uv sync
   ```

3. GPU를 쓸 수 있는지 본다. `True`가 나와야 한다.

   ```powershell
   uv run python -c "import torch; print(torch.cuda.is_available())"
   ```

4. 회의 서버가 다른 PC에 있으면 두 PC를 같은 Tailscale 계정에 연결한다. 전사 서버 PC의 IP는 `tailscale ip -4`로 본다.

모델은 처음 켤 때 약 5GB를 내려받는다. Hugging Face 로그인은 필요 없다.

## 켜기

토큰을 이 PC에 한 번만 저장하고 터미널을 새로 연다. 회의 서버 `.env`의 `SPEECH_TOKEN`과 같은 값이다.

```powershell
[Environment]::SetEnvironmentVariable('SPEECH_TOKEN', '직접 정한 긴 값', 'User')
```

그다음부터는 이 폴더 안에서 아래 명령만 실행한다. Tailscale IP는 스크립트가 찾는다.

```powershell
powershell -ExecutionPolicy Bypass -File start.ps1
```

Windows에 로그인할 때 저절로 켜려면 한 번만 등록한다. 최소화한 창으로 켜지고, 창을 닫으면 꺼진다. 켜져 있는 동안 GPU 메모리를 계속 쓴다. 취소는 `-Unregister`다.

```powershell
powershell -ExecutionPolicy Bypass -File start.ps1 -Register
```

회의 서버와 같은 PC에서만 쓰면 두 명령 모두 뒤에 `-Local`을 붙인다.

### 스크립트 없이 켜기

`SPEECH_HOST`에는 **IP만** 넣는다. `http://`나 포트를 붙이면 `getaddrinfo` 오류가 난다.

```powershell
$env:SPEECH_TOKEN='직접 정한 긴 값'; $env:SPEECH_HOST='이 PC의 Tailscale IP'; uv run python server.py
```

- 토큰은 `.env`에서 읽지 않는다. 저장해 두지 않았으면 터미널을 새로 열 때마다 넣는다.
- `SPEECH_HOST`를 빼면 이 PC에서만 부를 수 있다. 녹음이 오가므로 `0.0.0.0`, 포트 포워딩, 공개 터널은 쓰지 않는다.
- 포트는 8100이다. `SPEECH_PORT`로 바꾼다.
- 회의 서버의 `.env`에 `SPEECH_URL`(`http://주소:8100`)과 같은 `SPEECH_TOKEN`을 넣는다.

회의 서버 PC에서 아래 명령을 실행해 모델과 GPU 이름이 나오면 연결된 것이다. 응답이 없으면 전사 서버가 켜져 있는지, Windows 방화벽이 8100 포트를 막는지 본다.

```powershell
Invoke-RestMethod 'http://주소:8100/health' -Headers @{Authorization='Bearer 직접 정한 긴 값'}
```

## API

모든 요청에 `Authorization: Bearer <SPEECH_TOKEN>`이 필요하다.

| 요청 | 하는 일 |
|---|---|
| `PUT /jobs/{UUID}` | 본문에 녹음 파일을 그대로 넣어 맡긴다. 같은 ID를 다시 보내도 한 번만 처리한다. `?voices=true`를 붙이면 목소리 특징도 만든다 |
| `GET /jobs/{UUID}` | 상태(`waiting`, `running`, `done`, `failed`)와 결과. 없는 작업이면 404 |
| `DELETE /jobs/{UUID}` | 끝난 작업의 결과를 지운다 |
| `GET /health` | 모델과 GPU 이름 |

끝나면 `utterances`에 `{"start": 14.2, "end": 19.8, "speaker": 1, "text": "식당 예약은 제가…"}`가 순서대로 들어 있다. 목소리 특징을 달라고 했으면 `voices`에 `{"model": "…", "speakers": {"1": [숫자 256개]}}`가 있다. 혼자 말한 조각이 모두 10초가 안 되는 화자는 빠진다. 특징도 결과와 함께 메모리에만 둔다.

- 녹음은 하나씩 처리한다. 500MB, 3시간까지 받는다.
- 녹음 파일은 전사가 끝나면 지우고, 전사 내용은 메모리에만 둔다. 서버를 끄면 작업이 사라진다.
- 화자 분리는 녹음 전체를 한 번에 넣는다. 짧게 자르면 말이 적은 사람을 놓친다.
