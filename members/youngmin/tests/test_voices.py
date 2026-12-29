"""화자별 목소리 시험: 어디를 자르는지, 자른 소리가 스레드와 접수 창까지 가는지 본다. (네트워크 없음)"""
import json
import math
import shutil
import sqlite3
import wave
from array import array
from contextlib import closing

import pytest
from slack_sdk.errors import SlackApiError

from meeting_note_agent import slack_view as view, voices
from meeting_note_agent.config import MEMBER_DIR
from meeting_note_agent.store import Store
from meeting_note_agent.transcript import parse_transcript

from test_recording import Booth
from test_slack import BOSS, MEMBER, pick

LONG = "이만하면 삼 초는 넘게 걸리는 말입니다"
CLIPS = {"화자 1": b"one", "화자 2": b"two"}


def said(*rows):
    return parse_transcript("\n".join(f"[{t}] {who}: {text}" for t, who, text in rows))[0]


def test_pieces_come_from_the_whole_meeting():
    rows = [(f"{m:02}:00", "화자 1", LONG) for m in range(9)] + [("1:00:00", "화자 1", LONG), ("1:00:09", "화자 2", "네")]
    places = voices.pick(said(*rows))
    #: 앞 · 가운데 · 뒤에서 하나씩, 앞 사람의 말끝을 피해 1초 뒤부터.
    assert places["화자 1"] == [(1, 4), (181, 4), (361, 4)] and places["화자 2"] == [(3609, 1)]


def test_long_pieces_win_and_short_ones_are_the_last_resort():
    places = voices.pick(said(("00:00", "화자 1", "네"), ("00:20", "화자 2", "네 좋아요"), ("00:22", "화자 1", LONG), ("00:30", "화자 2", "네")))
    #: "네" 뒤로 20초가 비어 있어도 말은 짧다. 그 조용한 곳을 자르지 않는다.
    assert places["화자 1"] == [(23, 4)] and places["화자 2"] == [(20, 2)]


def test_text_without_times_has_nothing_to_cut():
    assert voices.pick(parse_transcript("화자 1: 네\n화자 2: 좋아요")[0]) == {}


@pytest.mark.skipif(not shutil.which("afconvert"), reason="afconvert 는 맥에만 있다")
def test_each_clip_holds_that_speaker(tmp_path):
    #: 화자 1 은 낮은 소리(200Hz), 화자 2 는 높은 소리(800Hz)로 말하는 20초짜리 녹음.
    rate, path = 16000, tmp_path / "회의.wav"
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, rate, 0, "NONE", ""))
        f.writeframes(array("h", [int(9000 * math.sin(2 * math.pi * (200 if n < 10 * rate else 800) * n / rate)) for n in range(20 * rate)]).tobytes())
    clips = voices.cut(path, said(("00:00", "화자 1", LONG), ("00:10", "화자 2", LONG)))
    heard = {}
    for who, sound in clips.items():
        (tmp_path / "a.m4a").write_bytes(sound)
        voices._convert(tmp_path / "a.m4a", tmp_path / "a.wav", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1")
        with wave.open(str(tmp_path / "a.wav")) as f:
            wave_ = array("h", f.readframes(f.getnframes()))
        #: 소리가 0 을 지나는 횟수의 절반이 1초에 떨리는 횟수다.
        heard[who] = sum(a < 0 <= b for a, b in zip(wave_, wave_[1:])) / (len(wave_) / rate)
        assert 3 < len(wave_) / rate < 5
    assert heard["화자 1"] == pytest.approx(200, rel=0.1) and heard["화자 2"] == pytest.approx(800, rel=0.1)


@pytest.fixture
def booth(tmp_path):
    booth = Booth(tmp_path)
    booth.clips = CLIPS
    return booth


def transcribed(booth):
    booth.record()
    run_id = booth.last_button("transcribe")
    booth.click("transcribe", run_id)
    return run_id


def listen_buttons(booth, run_id):
    booth.click("open_accept", run_id)
    blocks = booth.slack.calls("views.open")[-1]["view"]["blocks"]
    return blocks, {b["text"]["text"]: b["accessory"]["url"] for b in blocks if "accessory" in b}


def test_voices_go_to_the_thread_and_the_window(booth):
    run_id = transcribed(booth)
    posted = booth.slack.calls("files.completeUploadExternal")
    assert booth.slack.uploaded == [b"one", b"two"] and len(posted) == 1
    assert (posted[0]["channel_id"], posted[0]["thread_ts"]) == (booth.door.channel, "100.0")
    #: 부르는 글보다 목소리가 먼저 올라가 있어야 바로 들을 수 있다.
    order = [m for m, a in booth.slack.sent if m == "files.completeUploadExternal" or "다 받아썼습니다" in str(a.get("text"))]
    assert order == ["files.completeUploadExternal", "chat.postMessage"]

    blocks, links = listen_buttons(booth, run_id)
    assert list(links) == ["🔊 *화자 1* 의 목소리", "🔊 *화자 2* 의 목소리"] and len(set(links.values())) == 2
    #: 글로 된 도움말은 그대로 있고, 듣기 줄이 고르는 칸 바로 위에 있다.
    ids = [b.get("block_id") for b in blocks]
    assert "accessory" in blocks[ids.index("who:0") - 1] and "식당 예약은 제가 할게요" in blocks[ids.index("who:0")]["hint"]["text"]
    assert booth.click("listen", "0").status == 200
    assert booth.accept(**{"who:0": pick(MEMBER), "who:1": pick(BOSS), "name:0": {"value": "나래"}, "name:1": {"value": "본혁"}}) == {}
    assert "식당" not in booth.store.path.with_suffix(".audit.jsonl").read_text()


@pytest.mark.parametrize("trouble, words", [
    (OSError("afconvert 가 없음"), "준비하지 못했습니다. 접수 창"),
    (SlackApiError("x", {"ok": False, "error": "missing_scope"}), "`files:write` 권한이 없습니다"),
])
def test_without_voices_the_meeting_goes_on(booth, trouble, words):
    def broken(*_):
        raise trouble
    booth.door.cut = broken
    run_id = transcribed(booth)
    assert words in booth.slack.said() and booth.shown()[1] == ["접수", "접수 안 함"]
    blocks, links = listen_buttons(booth, run_id)
    assert links == {} and "식당 예약은 제가 할게요" in json.dumps(blocks, ensure_ascii=False)


def test_same_recording_again_gets_voices_in_the_new_thread(booth):
    booth.click("decline", transcribed(booth))
    booth.record()
    again = booth.last_button("open_accept")
    assert len(booth.stt.submitted) == 1 and len(booth.slack.calls("files.completeUploadExternal")) == 2
    assert len(listen_buttons(booth, again)[1]) == 2


def test_declined_meeting_gets_no_voices(booth):
    fetch = booth.stt.fetch
    booth.stt.fetch = lambda job: booth.click("decline", booth.last_button("transcribe")) and fetch(job)
    transcribed(booth)
    assert booth.slack.uploaded == []


def test_window_stays_within_the_limit():
    for people in (23, 24, view.MAX_SPEAKERS):
        names = [f"화자 {n}" for n in range(1, people + 1)]
        blocks = view.intake_modal("r", "회의", "2026-12-29", [{"no": 1, "speaker": n, "text": "네"} for n in names], [], {}, {}, dict.fromkeys(names, "https://x"))["blocks"]
        assert len(blocks) <= view.MAX_MODAL_BLOCKS and any("accessory" in b for b in blocks) == (people == 23)


def test_storage_made_before_this_gets_the_new_column(tmp_path):
    booth = Booth(tmp_path)
    run_id = transcribed(booth)
    with closing(sqlite3.connect(booth.store.path)) as db, db:
        db.execute("ALTER TABLE recordings DROP COLUMN voices")
    Store(booth.store.path)
    rec = Store(booth.store.path).recording(run_id)
    assert rec["voices"] is None and rec["state"] == "done" and listen_buttons(booth, run_id)[1] == {}


def test_manifest_asks_for_what_the_upload_needs():
    assert "- files:write" in (MEMBER_DIR / "slack-manifest.yaml").read_text()
