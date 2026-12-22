# results/

워크플로우 실행 결과를 모읍니다. 형식과 규칙은 `CONVENTION.md` C4·C6을 보세요.

```
results/
├── example/M1_transcript_r1.json      ← 형식 견본 (정답을 옮긴 것, 실제 결과 아님)
└── youngmin/
    ├── M1_transcript_r1.json           ← 최종용: <회의ID>_<audio|transcript>_r<1~3>.json
    ├── M1_audio_r1.json
    ├── M1_audio_r1.transcript.txt      ← 녹음부터 돌렸을 때: [시작 시각] 이름: 내용
    └── practice/P2_transcript_r1.json  ← 연습용(P1~P3)
```

- 커밋 전: `python shared/tools/validate.py results/<이름>/*.json results/<이름>/practice/*.json`
- 실패한 실행 결과도 지우지 않습니다. 시험 기록이 됩니다.
