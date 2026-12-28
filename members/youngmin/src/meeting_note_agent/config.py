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
DB_PATH = MEMBER_DIR / "data" / "runs.db"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

load_dotenv(MEMBER_DIR / ".env")

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6-luna")

OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "medium")

#: 요청 하나가 응답을 기다리는 최대 시간(초)
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "300"))

#: 재시도 횟수 2회, 따라서 최대 3번 호출(첫 호출 + 2회 재시도)
LLM_MAX_RETRIES = 2
LLM_MAX_OUTPUT_TOKENS = 16000

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "")
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN", "")
SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID", "")
SLACK_APPROVERS = {u.strip() for u in os.getenv("SLACK_APPROVERS", "").split(",") if u.strip()}
