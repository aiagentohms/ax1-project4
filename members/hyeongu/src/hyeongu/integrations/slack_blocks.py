"""Slack 메시지를 이루는 블록 만들기. 승인, 접수, 업무 메시지가 함께 쓴다."""

from typing import Any

Block = dict[str, Any]

MAX_BLOCKS = 50  # 메시지 하나의 블록 수
MAX_TEXT = 2900  # 글 하나는 3,000자까지
SLACK_TEXT = 3000  # 넘으면 Slack이 메시지 전체를 거절한다
MAX_CHILDREN = 4  # 접는 칸 하나에 넣는 section 수. Slack은 10개까지지만 전체 50개를 나눠 쓴다


def header(text: str) -> Block:
    """큰 글씨 한 줄. 멘션과 굵게는 쓸 수 없다."""
    return {"type": "header", "text": plain(text)}


def section(text: str) -> Block:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:SLACK_TEXT]}}


def context(text: str) -> Block:
    """작은 회색 글씨."""
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text[:MAX_TEXT]}]}


def divider() -> Block:
    return {"type": "divider"}


def folded(title: str, items: list[str], opened: bool = False, gap: str = "\n\n") -> Block:
    """접었다 펼치는 칸. 다 들어가지 않으면 나머지는 개수만 적는다.

    제목의 이모지는 Slack에서 `:new:` 같은 글자로 보이므로 넣지 않는다.
    """
    texts = [""]

    for shown, item in enumerate(items):
        item = item[:MAX_TEXT]
        if texts[-1] and len(texts[-1]) + len(gap) + len(item) > MAX_TEXT:
            if len(texts) == MAX_CHILDREN:
                texts[-1] += f"\n외 {len(items) - shown}개"  # MAX_TEXT와 3,000자 사이에 들어간다
                break
            texts.append("")
        texts[-1] += gap + item if texts[-1] else item

    return {
        "type": "container",
        "title": plain(title),
        "width": "full",
        "is_collapsible": True,
        "default_collapsed": not opened,
        "child_blocks": [section(text) for text in texts],
    }


def with_note(block: Block, note: str | None, compact: bool) -> list[Block]:
    """section 아래에 작은 글씨로 설명을 붙인다. compact면 블록을 아끼려고 section 안에 넣는다."""
    if note is None:
        return [block]
    if not compact:
        return [block, context(note)]

    text = f"{block['text']['text']}\n{note}"[:MAX_TEXT]

    return [block | {"text": {"type": "mrkdwn", "text": text}}]


def count(blocks: list[Block]) -> int:
    """접는 칸 안의 블록까지 센 수."""
    return sum(1 + len(block.get("child_blocks", [])) for block in blocks)


def plain(text: str) -> dict[str, str]:
    return {"type": "plain_text", "text": text}


def source(project: str | None, meeting: str) -> str:
    """어디서 나온 업무인지: `프로젝트 › 회의`. 프로젝트가 없으면 회의만."""
    return " › ".join(escape(name) for name in (project, meeting) if name)


def escape(text: str) -> str:
    """대본에 있는 <, >, &가 멘션이나 링크로 바뀌지 않게 한다."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
