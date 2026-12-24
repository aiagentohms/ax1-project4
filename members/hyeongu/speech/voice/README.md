# 목소리 기억 실험

다른 회의에서 같은 사람의 목소리를 알아보는지 재는 스크립트다. **제품에는 붙이지 않았다.** GPU가 있는 PC에서 돌린다.

```powershell
# speech 폴더에서
uv run --with onnxruntime --with scipy python voice/voice_test.py split <녹음 폴더> <작업 폴더>
# names.html을 열어 화자 이름을 적고, names.json을 작업 폴더에 둔다
uv run --with onnxruntime --with scipy python voice/voice_test.py score <작업 폴더>
uv run --with onnxruntime --with scipy python voice/voice_test.py clean <작업 폴더>
```

- **통과 기준(돌리기 전에 정함):** 틀린 이름이 0번이고, 기억한 사람의 80% 이상을 맞힌다.
- **기준값:** 시험하는 녹음을 뺀 나머지 녹음으로 정한다. 그래서 녹음이 3개 이상 필요하다.
- **모델:** ReDimNet2 B6(MIT), WeSpeaker ResNet34(CC BY 4.0). 받은 파일이 정해 둔 것과 같은지 확인하고 쓴다.
- **개인정보:** 목소리 특징은 파일로 남기지 않는다. `names.html`과 `turns.json`, `names.json`에는 실제 목소리와 이름이 들어 있으니 끝나면 `clean`으로 지운다.
- **한계:** `섞임`으로 적은 화자는 점수에서 뺀다. 같은 날 같은 기기의 녹음이면 결과가 좋게 나올 수 있다.

## 결과 (12-24, RTX 5080)

실제 회의 녹음 3개(58분, 81분, 11분), 4명. 틀린 이름 0번, 80% 이상이라는 기준을 두 모델 모두 넘었다.

| | ReDimNet2 B6 | WeSpeaker ResNet34 |
|---|---|---|
| 기억한 사람 20번 | 모두 맞힘 | 모두 맞힘 |
| 기억하지 않은 사람 22번 | 모두 모름 | 모두 모름 |
| 같은 사람의 가장 낮은 점수 | 0.92 | 0.82 |
| 다른 사람의 가장 높은 점수 | 0.57 | 0.49 |

- 사람과 녹음이 적고, 같은 날 같은 기기의 녹음인지 확인하지 않았다. 다른 날 녹음으로 다시 봐야 한다.
- 혼자 말한 조각이 10초가 안 되는 화자 1명은 빠졌다. 말이 적은 사람과, 한 화자에 여러 사람이 섞인 경우는 시험하지 못했다.

## 모델을 받다가 인증서 오류가 나면

`CERTIFICATE_VERIFY_FAILED`가 한 번 났다. 원인은 확인하지 못했다. 인증서 검증을 끄지 말고 `curl.exe -L`로 직접 받아 `%USERPROFILE%\.cache\voice-test`에 `redimnet2-b6.pt`, `resnet34.onnx`로 둔다. 주소는 `voice_test.py`의 `REDIMNET`, `RESNET`에 있고, 스크립트가 파일이 맞는지 확인한다.
