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
#: 연습(slack_door --dry, approval_run)의 저장소. 진짜와 나눈 까닭: 연습으로 끝낸 회의가 진짜 등록을 막지 않고,
#: 연습 중에 멈춘 실행을 진짜 봇이 이어받아 Notion 에 쓰지 않게 하려는 것이다.
DRY_DB_PATH = MEMBER_DIR / "data" / "dry.db"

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
SLACK_CANVAS_ID = os.getenv("SLACK_CANVAS_ID", "")
SLACK_APPROVERS = {u.strip() for u in os.getenv("SLACK_APPROVERS", "").split(",") if u.strip()}

NOTION_TOKEN = os.getenv("NOTION_TOKEN", "")
NOTION_MINUTES_ID = os.getenv("NOTION_MINUTES_ID", "")
NOTION_TASKS_ID = os.getenv("NOTION_TASKS_ID", "")

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REFRESH_TOKEN = os.getenv("GOOGLE_REFRESH_TOKEN", "")

#: 녹음을 받아쓰는 서비스의 이름. 바꾸는 법은 stt.py 맨 위에 있다.
STT_PROVIDER = os.getenv("STT_PROVIDER", "rtzr")
RTZR_CLIENT_ID = os.getenv("RTZR_CLIENT_ID", "")
RTZR_CLIENT_SECRET = os.getenv("RTZR_CLIENT_SECRET", "")
