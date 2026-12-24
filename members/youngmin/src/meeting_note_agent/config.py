"""
config.py: 경로와 설정값을 모으는 역할(다른 모듈은 여기서만 가져다 씀)
1) 저장소 안 위치(평가셋, 결과 폴더) 계산
2) 팀 공용코드 `shared/` 를 import 할 수 있게 저장소 루트를 sys.path 에 넣음
3) .env 를 읽고, 모델 이름 같은 설정값을 상수로 내놓음
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

MEMBER = "youngmin"

MEMBER_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = MEMBER_DIR.parents[1]
EVAL_SET_DIR = REPO_ROOT / "shared" / "eval-set"
RESULTS_DIR = REPO_ROOT / "results" / MEMBER
#: 2단계: 실행 상태 · 초안 · 누름 기록과 체크포인트가 함께 들어가는 SQLite 파일.
#: data/ 는 .gitignore 에 있어 커밋되지 않는다. 지우면 지금까지의 실행 기록이 모두 사라진다.
DB_PATH = MEMBER_DIR / "data" / "runs.db"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

load_dotenv(MEMBER_DIR / ".env")

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6-luna")

OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "medium")

#: 요청 하나가 응답을 기다리는 최대 시간(초)
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "300"))

#: 재시도 횟수 2회, 따라서 최대 3번 호출(첫 호출 + 2회 재시도)
#: 팀 규칙(AGENTS.md): 재시도는 횟수 제한을 둡니다. 무한 반복과 무제한 LLM 호출은 금지
LLM_MAX_RETRIES = 2

#: 출력 토큰 상한. reasoning 토큰도 출력에 들어가므로 실제 JSON 보다 크게 잡음
#: 상한에 걸려 잘린 응답은 llm.py 가 "검증 실패" 로 다뤄 재시도
LLM_MAX_OUTPUT_TOKENS = 16000
