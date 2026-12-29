"""가짜 Slack이 실제 Slack처럼 거절할 메시지를 가려낸다."""

from collections.abc import Iterator
from typing import Any

Block = dict[str, Any]


def problem(blocks: list[Block]) -> str | None:
    """Slack이 받지 않을 이유. 문제가 없으면 None."""
    every = list(walk(blocks))
    ids = [block["block_id"] for block in every if "block_id" in block]

    if len(every) > 50:  # 접는 칸 안의 블록까지 센다. 문서에 없어 엄격한 쪽으로 정했다
        return f"블록 {len(every)}개"
    if len(ids) != len(set(ids)):
        return "block_id 중복"

    return next((found for block in every if (found := block_problem(block))), None)


def walk(blocks: list[Block]) -> Iterator[Block]:
    for block in blocks:
        yield block
        yield from walk(block.get("child_blocks", []))


def block_problem(block: Block) -> str | None:
    kind = block["type"]

    if kind == "container":
        if not 1 <= len(block["child_blocks"]) <= 10:
            return f"접는 칸의 블록 {len(block['child_blocks'])}개"
        if any(ord(char) > 0x2000 and not char.isalpha() for char in block["title"]["text"]):
            return "접는 칸 제목의 이모지는 글자로 깨져 보임"
        texts, limit = [block["title"]], 150
    elif kind == "context":
        texts, limit = block["elements"], 3000
    else:
        texts, limit = [block["text"]] if "text" in block else [], 150 if kind == "header" else 3000

    for text in texts:
        if not 1 <= len(text["text"]) <= limit:
            return f"{kind} 글 {len(text['text'])}자"
        if "<!" in text["text"]:
            return "대본의 멘션 문자가 그대로 있음"

    return None
