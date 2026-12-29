"""Drive 에 넣는 전사본과 회의록의 이름과 글. 승인된 초안을 그대로 옮기고 LLM 을 부르지 않는다. (네트워크 없음)"""
from __future__ import annotations

import re
import unicodedata
from datetime import date

from .transcript import Meeting, Utterance, decision_makers

#: 폴더 이름: 2026-12-22 스키마 검토 회의 (2). 끝의 (2) 는 날짜와 제목이 같은 회의가 또 있을 때만 붙는다.
_FOLDER = re.compile(r"\d{2}(\d{2})-(\d{2})-(\d{2}) (.+?)( \(\d+\))?")

#: 올린 파일 이름이 이 규칙을 따르면 날짜와 제목으로 가른다: `2026-12-22 제목` (폴더 이름) 이나 `261222 제목` (그 안의 파일 이름).
_DATED = re.compile(r"(?:(\d{4})-(\d{2})-(\d{2})|(\d{2})(\d{2})(\d{2}))[ _]+(.+?)( \(\d+\))?")

#: 종류마다 제목 뒤에 붙는 말. "스키마 검토 회의" 의 회의록은 "스키마 검토 회의록" 이 된다.
_TAILS = {"transcript": "전사본 transcript", "minutes": "회의록"}


def folder_name(meeting: Meeting) -> str:
    """회의 하나를 부르는 이름: `2026-12-22 스키마 검토 회의`. Drive 폴더 · 채널에 올리는 회의록 · Notion 회의록의 제목이 모두 이것이다."""
    return f"{meeting['date']} {' '.join(meeting['title'].split())}"


def read_name(stem: str) -> tuple[str, str | None]:
    """올린 파일의 이름(확장자 뺀 것)에서 (제목, 회의한 날). 날짜로 시작하지 않으면 이름 전체가 제목이고 날짜는 None 이다."""
    #: 맥에서 올린 한글 이름은 자음과 모음이 풀려 올 수 있다. 붙여 놓아야 같은 제목을 같다고 본다.
    stem = unicodedata.normalize("NFC", stem).strip()
    if m := _DATED.fullmatch(stem):
        try:
            return m[7], date(int(m[1] or f"20{m[4]}"), int(m[2] or m[5]), int(m[3] or m[6])).isoformat()
        except ValueError:
            #: `991399 품번` 처럼 날짜가 아닌 숫자다.
            pass
    return stem, None


def file_name(folder: str, kind: str, suffix: str) -> str:
    """폴더 이름에서 파일 이름을 만든다. kind 는 original · transcript · minutes."""
    #: 회의 정보가 아니라 폴더 이름에서 만든다. 같은 녹음을 제목만 바꿔 다시 접수해도 한 폴더 안의 이름이 갈라지지 않는다.
    #: 사람이 폴더 이름을 다른 모양으로 바꿔 놓았으면 그 이름을 통째로 제목으로 본다.
    m = _FOLDER.fullmatch(folder)
    day, title, again = (f"{m[1]}{m[2]}{m[3]}", m[4], m[5] or "") if m else ("", folder, "")
    if kind != "original":
        title = f"{re.sub(r' *회의$', '', title)} {_TAILS[kind]}"
    return " ".join(f"{day} {title}".split()) + again + suffix


def transcript_md(meeting: Meeting, utterances: list[Utterance]) -> str:
    """접수 창에서 고른 이름으로 바꾼 전사본. 시각이 있으면 팀 규약의 `[시작 시각] 이름: 내용` 모양이다."""
    #: 줄 사이를 한 줄 띄운다. 붙여 쓰면 마크다운으로 볼 때 한 문단으로 이어진다. 이 파일을 Slack 에 다시 올려도 봇이 읽는다.
    lines = [f"[{u['time']}] {u['speaker']}: {u['text']}" if u.get("time") else f"{u['speaker']}: {u['text']}" for u in utterances]
    return "\n\n".join([f"## {folder_name(meeting)}", *lines]) + "\n"


def minutes_md(meeting: Meeting, draft: dict, approved_at: str, link: str | None) -> str:
    """승인한 시점의 회의록. Notion 회의록 페이지와 같은 내용이고 그 뒤로 고치지 않는다."""
    now = f"[Notion]({link})" if link else "Notion"

    def section(title: str, rows: list[str]) -> str:
        return f"## {title}\n\n" + ("\n".join(rows) or "없음")

    def task(i: dict) -> str:
        tail = " · 확인 필요" if i["status"] == "확인 필요" else ""
        quote = f"\n  > {i['evidence']}" if i["evidence"] else ""
        return f"- {i['task']} — 담당 {i['owner'] or '없음'} · 기한 {i['due'] or '없음'}{tail}{quote}"

    about = [
        f"- 회의한 날: {meeting['date']}",
        f"- 참석자: {', '.join(a['name'] for a in meeting['attendees'])}",
        f"- 결정권자: {', '.join(decision_makers(meeting)) or '없음'}",
        f"- 승인: {approved_at}",
    ]
    return "\n\n".join([
        f"# {folder_name(meeting)}",
        f"> 승인한 시점의 기록입니다. 그 뒤에 바뀐 담당자 · 기한 · 완료 여부는 옮기지 않습니다. 지금 상태는 {now} 에서 봅니다.",
        "\n".join(about),
        section("결정", [f"- {d['text']}" for d in draft["decisions"]]),
        section("할 일", [task(i) for i in draft["action_items"]]),
        section("미결", [f"- {o['text']}" for o in draft["open_items"]]),
    ]) + "\n"
