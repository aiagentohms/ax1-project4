"""승인한 회의 제목으로 새 보관 파일의 이름을 만든다."""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import PurePath
from typing import Any


def archive_name(row: dict[str, Any], intake: str, *, transcript: bool = False) -> str:
    details = json.loads(row.get("details") or "{}")
    title = details.get("title") or PurePath(row.get("filename") or "회의").stem
    # Drive에서 내려받아 Windows에서도 열 수 있도록 경로·제어 문자를 제거한다.
    title = "".join(c for c in title if not unicodedata.category(c).startswith("C"))
    title = re.sub(r'[<>:"/\\|?*]', "_", title)
    title = re.sub(r"\s+", " ", title).strip(" .")[:100].rstrip(" .") or "회의"
    suffix = ".txt" if transcript else PurePath(row.get("filename") or "").suffix.lower()
    kind = "전사본" if transcript else "원본"
    return f"{title}_{kind}_{intake}{suffix}"


def meeting_folder_name(row: dict[str, Any], intake: str) -> str:
    details = json.loads(row.get("details") or "{}")
    title_name = archive_name(row, intake, transcript=True)
    title = title_name.removesuffix(f"_전사본_{intake}.txt")
    return f"{details.get('date') or '날짜미확인'}_{title}_{intake}"
