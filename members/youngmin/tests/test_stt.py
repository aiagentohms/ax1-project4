"""받아쓰기 시험: 가짜 리턴제로 서버에 녹음을 맡기고, 무엇이 나가고 실패를 어떻게 가르는지 본다. (네트워크 없음)"""
#: 가짜 서버는 문서에서 읽은 대로 흉내 낸 것이다. 실제 서버가 그런지는 docs/ACCOUNTS.md 6절에서 확인한다.
import json
from email import message_from_bytes

import httpx
import pytest

from meeting_note_agent import config, rtzr, stt, stt_run
from meeting_note_agent.people import is_label
from meeting_note_agent.registration import Refused, Unclear
from meeting_note_agent.rtzr import Rtzr
from meeting_note_agent.stt import Line, problem, to_transcript, wait
from meeting_note_agent.transcript import parse_transcript

SAID = [{"start_at": 4737, "duration": 2360, "msg": "안녕하세요.", "spk": 3, "lang": "ko"}, {"start_at": 8197, "duration": 3280, "msg": "네, 3:30 에\n시작해요", "spk": 0, "lang": "ko"}]
DONE = {"status": "completed", "results": {"utterances": SAID}}


class FakeRtzr:
    """answers 에 적어 둔 답이 차례로 나간다. 숫자와 오류 코드의 짝이면 그 오류로, 예외면 그대로 끊는다."""

    def __init__(self, *answers, login=200):
        self.answers, self.login, self.calls, self.logins, self.config, self.audio = list(answers), login, [], 0, None, None

    def __call__(self, request):
        body = request.read()
        if request.url.path == "/v1/authenticate":
            self.logins += 1
            assert body == b"client_id=id&client_secret=secret"
            if isinstance(self.login, Exception):
                raise self.login
            return httpx.Response(self.login, json={"access_token": "토큰".encode().hex(), "expire_at": 1} if self.login == 200 else {"code": "H0002", "msg": "invalid credential"})
        assert request.headers["Authorization"] == "Bearer " + "토큰".encode().hex()
        self.calls.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            parts = message_from_bytes(b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + body).get_payload()
            fields = {p.get_param("name", header="content-disposition"): p for p in parts}
            self.config, self.audio = json.loads(fields["config"].get_payload(decode=True)), fields["file"].get_payload(decode=True)
            self.file_name = fields["file"].get_filename()
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, tuple):
            return httpx.Response(answer[0], json={"code": answer[1], "msg": "x"})
        return httpx.Response(200, json=answer)


def service(*answers, **options):
    net = FakeRtzr(*answers, **options)
    return Rtzr("id", "secret", httpx.Client(transport=httpx.MockTransport(net)), sleep=lambda s: None), net


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "영업 회의.M4A"
    path.write_bytes(b"sound" * 1000)
    return path


def test_submit_sends_the_file_and_asks_for_speakers(audio):
    tool, net = service({"id": "job1"})
    assert tool.submit(audio, ["배수현", "Andy", "배수현", "노"]) == "job1"
    assert net.config == {"model_name": "sommers", "language": "ko", "use_diarization": True, "keywords": ["배수현"]}
    #: 파일 이름에는 회의 제목이 들어 있을 수 있어 확장자만 보낸다.
    assert net.audio == b"sound" * 1000 and net.file_name == "audio.m4a"


def test_no_keywords_are_sent_without_usable_names(audio):
    tool, net = service({"id": "job1"})
    tool.submit(audio)
    assert "keywords" not in net.config


def test_file_is_sent_whole_again_after_too_many_jobs(audio):
    tool, net = service((429, "A0002"), {"id": "job1"})
    assert tool.submit(audio) == "job1" and net.audio == b"sound" * 1000 and len(net.calls) == 2


def test_unanswered_submit_is_not_sent_twice(audio):
    #: 받았는지 모르는 채로 다시 보내면 사용량이 두 번 든다.
    tool, net = service(httpx.ReadTimeout("x"), {"id": "job2"})
    with pytest.raises(Unclear):
        tool.submit(audio)
    assert len(net.calls) == 1


@pytest.mark.parametrize("answer, words", [((429, "A0001"), "사용량을 다"), ((413, "H0006"), "4시간"), ((400, "H0010"), "형식"), ((400, "H0001"), "받지 않음")])
def test_refused_submit_says_why(audio, answer, words):
    with pytest.raises(Refused, match=words):
        service(*[answer] * 3)[0].submit(audio)


def test_login_problems_stop_before_the_file_goes_out(audio):
    for login, words in ((401, "RTZR_CLIENT_ID"), (httpx.ReadTimeout("x"), "로그인하지 못함")):
        tool, net = service(login=login)
        with pytest.raises(Refused, match=words):
            tool.submit(audio)
        assert net.calls == []
    with pytest.raises(Refused, match="키가 없습니다"):
        Rtzr("id", "")


def test_token_is_reused_until_it_gets_old(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rtzr.time, "time", lambda: now[0])
    tool, net = service(*[{"status": "transcribing"}] * 3)
    tool.fetch("j"), tool.fetch("j")
    assert net.logins == 1
    now[0] += 5 * 3600 + 1
    tool.fetch("j")
    assert net.logins == 2


def test_wait_goes_on_through_short_troubles():
    down = httpx.ConnectError("x")
    tool, net = service({"status": "transcribing"}, *[down] * 3, *[(429, "A0003")] * 3, *[(500, "E500")] * 3, DONE)
    slept = []
    assert wait(tool, "j", slept.append) == [Line(4.737, "3", "안녕하세요."), Line(8.197, "0", "네, 3:30 에\n시작해요")]
    assert slept == [5] * 4 and set(net.calls) == {"GET /v1/transcribe/j"}


@pytest.mark.parametrize("answer, words", [((410, "H0007"), "3일"), ((404, "H0004"), "없습니다"), ({"status": "failed", "error": {"code": "E500", "message": "x"}}, "E500")])
def test_wait_stops_when_there_is_nothing_to_wait_for(answer, words):
    with pytest.raises(Refused, match=words):
        wait(service(answer)[0], "j", lambda s: None)


def test_wait_gives_up_after_an_hour():
    clock = iter([0, 3600, 3601])
    with pytest.raises(Unclear, match="한 시간"):
        wait(service(*[{"status": "transcribing"}] * 2)[0], "j", lambda s: None, lambda: next(clock))


def test_transcript_is_read_back_by_the_same_reader():
    lines = [Line(3725.9, "b", "길게 했네요"), Line(4.7, "3", "안녕하세요."), Line(8.1, "0", "네, 3:30 에\n시작해요"), Line(9, "3", "  "), Line(12, "3", "결정: 갑니다")]
    text = to_transcript(lines)
    assert text.splitlines() == ["[00:04] 화자 1: 안녕하세요.", "[00:08] 화자 2: 네, 3:30 에 시작해요", "[00:12] 화자 1: 결정: 갑니다", "[1:02:05] 화자 3: 길게 했네요"]
    utterances, unread = parse_transcript(text)
    assert unread == 0 and [(u["speaker"], u["text"]) for u in utterances][1:3] == [("화자 2", "네, 3:30 에 시작해요"), ("화자 1", "결정: 갑니다")]
    #: 접수 창이 이름표로 알아봐야 사람을 고르는 칸이 뜬다.
    assert all(is_label(u["speaker"]) for u in utterances)


def test_problem_is_known_from_name_and_size():
    tool, _ = service()
    assert problem(tool, "회의.M4A", 10) is None
    assert ".m4a" in problem(tool, "회의.ogg", 10) and "비어" in problem(tool, "회의.m4a", 0)
    assert problem(tool, "회의.m4a", 2_000_000_000) is None and "2000MB" in problem(tool, "회의.m4a", 2_000_000_001)


def test_provider_is_chosen_by_setting(monkeypatch):
    monkeypatch.setattr(config, "RTZR_CLIENT_ID", "id")
    monkeypatch.setattr(config, "RTZR_CLIENT_SECRET", "secret")
    monkeypatch.setattr(config, "STT_PROVIDER", "rtzr")
    assert isinstance(stt.open_transcriber(), Rtzr)
    monkeypatch.setattr(config, "STT_PROVIDER", "다른것")
    with pytest.raises(Refused, match="다른것.*rtzr"):
        stt.open_transcriber()


class OtherService:
    """다른 전사 서비스. 리턴제로를 모르는 클래스로도 나머지가 도는지 본다."""

    name, model, suffixes, max_bytes = "other", "m", frozenset({".ogg"}), 100

    def __init__(self, lines):
        self.lines, self.sent = lines, []

    def submit(self, path, names=()):
        self.sent.append((path.name, list(names)))
        return "작업-1"

    def fetch(self, job):
        assert job == "작업-1"
        return self.lines


def test_runner_works_with_any_service(tmp_path, capsys):
    path = tmp_path / "a.ogg"
    path.write_bytes(b"x")
    other = OtherService([Line(0, "SPEAKER_00", "네")])
    out = stt_run.run(other, path, ["배수현"], None, tmp_path / "out")
    assert out.read_text() == "[00:00] 화자 1: 네\n" and other.sent == [("a.ogg", ["배수현"])] and "작업-1" in capsys.readouterr().out
    stt_run.run(other, tmp_path / "없는파일.ogg", [], "작업-1", tmp_path / "out")
    assert len(other.sent) == 1  # 번호를 주면 다시 맡기지 않는다
    with pytest.raises(SystemExit, match="말소리"):
        stt_run.run(OtherService([]), path, [], None, tmp_path / "out")
    with pytest.raises(SystemExit, match="형식"):
        stt_run.run(other, tmp_path / "out" / "a.txt", [], None, tmp_path / "out")
