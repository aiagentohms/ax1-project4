# 목소리 기억 실험

다른 회의에서 같은 사람의 목소리를 알아보는지 재는 스크립트다. **제품에는 붙이지 않았다.** GPU가 있는 PC에서 돌린다.

```powershell
# speech 폴더에서
uv run --with onnxruntime python voice/voice_test.py split <녹음 폴더> <작업 폴더>
# names.html을 열어 화자 이름을 적고, names.json을 작업 폴더에 둔다
uv run --with onnxruntime python voice/voice_test.py score <작업 폴더>
uv run --with onnxruntime python voice/voice_test.py clean <작업 폴더>
```

- **통과 기준(돌리기 전에 정함):** 틀린 이름이 0번이고, 기억한 사람의 80% 이상을 맞힌다.
- **기준값:** 시험하는 녹음을 뺀 나머지 녹음으로 정한다. 그래서 녹음이 3개 이상 필요하다.
- **모델:** ReDimNet2 B6(MIT), WeSpeaker ResNet34(CC BY 4.0). 받은 파일이 정해 둔 것과 같은지 확인하고 쓴다.
- **개인정보:** 목소리 특징은 파일로 남기지 않는다. `names.html`과 `turns.json`, `names.json`에는 실제 목소리와 이름이 들어 있으니 끝나면 `clean`으로 지운다.
- **한계:** `섞임`으로 적은 화자는 점수에서 뺀다. 같은 날 같은 기기의 녹음이면 결과가 좋게 나올 수 있다.
