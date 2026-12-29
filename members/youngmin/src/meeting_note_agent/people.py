"""채널 참여자: Slack 에서 누가 있는지 읽고, 전사본의 이름과 맞는 사람을 찾는다."""
from __future__ import annotations

import logging
import re
import unicodedata

from slack_sdk.errors import SlackApiError

log = logging.getLogger(__name__)

#: 전사 도구가 이름 대신 붙이는 표시. 같은 "화자 1" 이라도 회의마다 다른 사람이라 기억하거나 이름으로 맞추지 않는다.
_LABEL = re.compile(r"(화자|참석자|발언자|발화자|speaker|spk)([\s_\-]*(\d{1,3}|[a-z]))?", re.IGNORECASE)


def is_label(name: str) -> bool:
    """이름이 아니라 "화자 1" 같은 표시인가."""
    return bool(_LABEL.fullmatch(name.strip()))


def norm(name: str) -> str:
    """이름을 견줄 모양으로 바꾼다: 앞의 @ 와 띄어쓰기, 끝의 "님" 을 떼고 소문자로."""
    #: NFC: 맥에서 온 글은 한글이 자모로 풀려 있을 수 있다. 눈에는 같아도 컴퓨터에는 다른 글자다.
    text = "".join(unicodedata.normalize("NFC", name).split()).lstrip("@").lower()
    return text[:-1] if len(text) > 2 and text.endswith("님") else text


_FIRST = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
#: 자음만 이어서 치면 입력기가 받침 모양 한 글자로 묶기도 한다 (ㄱㅅ → ㄳ). 다시 둘로 푼다.
_PAIRS = str.maketrans({"ㄳ": "ㄱㅅ", "ㄵ": "ㄴㅈ", "ㄶ": "ㄴㅎ", "ㄺ": "ㄹㄱ", "ㄻ": "ㄹㅁ", "ㄼ": "ㄹㅂ", "ㄽ": "ㄹㅅ", "ㄾ": "ㄹㅌ", "ㄿ": "ㄹㅍ", "ㅀ": "ㄹㅎ", "ㅄ": "ㅂㅅ"})


def _first(char: str) -> str:
    """한글 한 글자의 첫 자음. 한글이 아니면 빈 글이다."""
    #: 한글 글자는 첫 자음마다 588자씩 (모음 21 × 받침 28) 차례로 놓여 있다.
    return _FIRST[(ord(char) - ord("가")) // 588] if "가" <= char <= "힣" else ""


def place(query: str, text: str) -> int:
    """친 글자가 text 의 몇 번째부터 맞는가. 없으면 -1. 자음만 쳐도 맞는다: "ㅇㅁ" 과 "영ㅁ" 은 "이영민" 의 1번째다."""
    key, name = norm(query).translate(_PAIRS), norm(text)
    return next((i for i in range(len(name) - len(key) + 1) if all(k in (c, _first(c)) for k, c in zip(key, name[i:]))), -1)


def find(name: str, people: list[dict]) -> tuple[list[dict], list[dict]]:
    """(이름이 똑같은 사람들, 일부만 같은 사람들). 실명과 표시 이름을 모두 본다."""
    key = norm(name)
    if not key:
        return [], []
    same = [p for p in people if key in (norm(p["name"]), norm(p["shown"]))]
    #: 한 글자는 너무 많은 이름에 들어 있어 견주지 않는다.
    near = [p for p in people if p not in same and any(min(len(key), len(n)) > 1 and (key in n or n in key) for n in (norm(p["name"]), norm(p["shown"])))]
    return same, near


def guess(name: str, people: list[dict], before: str | None) -> str | None:
    """창에 미리 채울 값. 확실하지 않으면 None 이고 사람이 고른다. before 는 지난 회의에서 이 이름에 고른 값이다."""
    if is_label(name):
        return None
    same, near = find(name, people)
    found = {p["id"] for p in same or near}
    if before:
        #: 지난번 사람과 지금 채널에서 찾은 사람이 어긋나면 채우지 않는다. 이름만 같은 다른 사람일 수 있다.
        here = before in {p["id"] for p in people} or not before.startswith(("U", "W"))
        return before if here and found <= {before} else None
    return same[0]["id"] if len(same) == 1 else None


def search(query: str, people: list[dict]) -> list[dict]:
    """친 글자가 이름 · 표시 이름 · 직함에 들어 있는 사람. 자음만 쳐도 된다. 비어 있으면 모두."""
    #: 이름이 그 글자로 시작하는 사람을 앞에 둔다. sorted 는 같은 것끼리의 순서를 바꾸지 않는다.
    hits = [p for p in people if any(place(query, p[k]) >= 0 for k in ("name", "shown", "title"))]
    return sorted(hits, key=lambda p: all(place(query, p[k]) for k in ("name", "shown")))


class Roster:
    """채널에 있는 사람들. 봇과 탈퇴한 사람은 뺀다."""

    def __init__(self, client, channel: str):
        self.client, self.channel = client, channel
        self.people: list[dict] = []
        #: ponytail: 사람의 이름과 직함은 봇을 켠 동안 한 번만 묻는다. Slack 에서 이름을 바꾸면 봇을 다시 켜야 보인다.
        self._seen: dict[str, dict | None] = {}

    def refresh(self) -> list[dict]:
        """채널의 참여자를 다시 읽는다. 읽지 못하면 SlackApiError 를 그대로 낸다."""
        ids, cursor = [], None
        while True:
            #: 한 번에 200명까지 권한다 (docs.slack.dev/reference/methods/conversations.members).
            page = self.client.conversations_members(channel=self.channel, limit=200, **({"cursor": cursor} if cursor else {}))
            ids += page["members"]
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        for user in ids:
            if user not in self._seen:
                self._seen[user] = self._read(user)
        self.people = sorted((p for i in ids if (p := self._seen[i])), key=lambda p: p["name"])
        return self.people

    def _read(self, user: str) -> dict | None:
        """한 사람의 이름과 직함 (docs.slack.dev/reference/methods/users.info). 봇이나 볼 수 없는 사람이면 None."""
        try:
            info = self.client.users_info(user=user)["user"]
        except SlackApiError as e:
            if e.response["error"] not in ("user_not_found", "user_not_visible"):
                raise
            return None
        if info.get("is_bot") or info.get("deleted"):
            return None
        profile = info.get("profile") or {}
        shown = profile.get("display_name") or profile.get("real_name") or info.get("real_name") or info.get("name") or user
        name = profile.get("real_name") or info.get("real_name") or shown
        return {"id": user, "name": " ".join(name.split()), "shown": " ".join(shown.split()), "title": " ".join((profile.get("title") or "").split())}
