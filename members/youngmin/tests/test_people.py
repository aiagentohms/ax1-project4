"""접수할 때 전사본의 이름과 채널 참여자를 잇는 것의 시험. (네트워크 없음)"""
import json

import pytest
from slack_sdk.errors import SlackApiError

from meeting_note_agent import slack_view as view
from meeting_note_agent.people import find, guess, is_label, norm, place, search

from test_slack import BOSS, MEMBER, World, pick


def person(user, name, shown="", title=""):
    return {"id": user, "name": name, "shown": shown or name, "title": title}


LEE = person("U1", "이영민", "Andy", "마케팅팀")
KIM, KIM2 = person("U2", "김민수", title="영업"), person("U3", "김민수", title="디자인")
PARK = person("U4", "박지은")
ALL = [LEE, KIM, KIM2, PARK]


def ids(people):
    return [p["id"] for p in people]


def test_search_finds_people_the_way_they_are_typed():
    for typed in ("@이영민", "이영민", "이 영민", "영민", "이영민님", "@andy", "마케팅", "\u110b\u1175\u110b\u1167\u11bc\u1106\u1175\u11ab"):
        assert ids(search(typed, ALL)) == ["U1"], typed
    assert ids(search("@", ALL)) == ids(ALL) and search("없는이름", ALL) == []
    #: 이름이 친 글자로 시작하는 사람이 앞에 온다.
    assert ids(search("민", [person("U8", "강민"), person("U9", "민서")])) == ["U9", "U8"]


def test_first_consonants_are_enough():
    assert [place(q, "이영민") for q in ("ㅇㅇㅁ", "ㅇㅁ", "영ㅁ", "@ㅇㅇ", "ㅇㅎ", "ㅏ", "이영민ㄱ")] == [0, 1, 1, 0, -1, -1, -1]
    #: 입력기가 ㄱㅅ 을 ㄳ 으로 묶어도 찾고, 영문은 전처럼 찾는다. 짝자음은 서로 다른 글자다.
    assert place("ㄳ", "김수진") == 0 and place("nd", "Andy") == 1 and place("ㄱ", "까치") == -1 and place("ㄲ", "까치") == 0
    assert ids(search("ㅇㅁ", ALL)) == ["U1"] and ids(search("ㄱㅁㅅ", ALL)) == ["U2", "U3"] and ids(search("ㅁㅋ", ALL)) == ["U1"]


def test_only_a_sure_match_is_filled_in():
    assert guess("이영민", ALL, None) == "U1" and guess("andy", ALL, None) == "U1"
    #: 동명이인, 일부만 같은 이름, 없는 이름, 화자 번호는 사람이 고른다.
    assert [guess(n, ALL, None) for n in ("김민수", "지은", "최하나", "화자 1")] == [None] * 4
    assert ids(find("지은", ALL)[1]) == ["U4"] and find("은", ALL) == ([], [])


def test_last_meeting_counts_only_while_nobody_else_fits():
    assert guess("지은", ALL, "U4") == "U4"
    assert guess("영민 대표", [person("U7", "Olivia")], "U7") == "U7"
    #: 이름만 같은 다른 사람이 들어왔다 · 그 사람이 채널에서 나갔다 · 지난번에는 외부였는데 같은 이름이 채널에 있다.
    assert guess("김민수", ALL, "U2") is None
    assert guess("김민수", [KIM2], "U2") is None and guess("최하나", ALL, "U0GONE") is None
    assert guess("박지은", ALL, "외부") is None and guess("최하나", ALL, "외부") == "외부"
    assert guess("화자 1", ALL, "U1") is None
    #: 일부만 같은 사람이 둘이 됐다.
    assert guess("지은", [*ALL, person("U5", "이지은")], "U4") is None


def test_labels_are_not_names():
    assert all(is_label(n) for n in ("화자 1", "화자2", "참석자 A", "Speaker 3", "SPEAKER_00", "발언자"))
    assert not any(is_label(n) for n in ("이영민", "화자연", "Speakerson", "참석자 대표님들"))
    assert norm(" @이 영민님") == "이영민" and norm("하님") == "하님"


def options(world, typed, block_id="who:0"):
    body = {"type": "block_suggestion", "user": {"id": BOSS}, "action_id": "v", "block_id": block_id, "value": typed, "view": {"type": "modal"}}
    return json.loads(world.send(body).body)["options"]


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    world.slack.users |= {"U0BOT": ("봇", "", ""), "U0LEE": ("이영민", "Andy", "마케팅팀"), "U0KIM1": ("김민수", "", "영업"), "U0KIM2": ("김민수", "", "디자인")}
    return world


def window(world):
    world.click("open_accept", world.last_button("open_accept"))
    return {b.get("block_id"): b for b in world.slack.calls("views.open")[-1]["view"]["blocks"]}


def accept(world, **changes):
    return world.accept(people="", silent_text={"value": None}, **changes)


def material(world, run_id):
    return json.loads(world.store.get_run(run_id)["material"])


def test_typing_in_the_window_searches_the_channel(world):
    world.upload()
    #: 창은 3초 안에 떠야 해서, 파일이 올라왔을 때 이름을 미리 읽어 둔다.
    assert len(world.slack.calls("users.info")) == len(world.slack.users)
    found = options(world, "@이영민")
    assert found[0] == {"text": {"type": "plain_text", "text": "@Andy (이영민) · 마케팅팀"}, "value": "U0LEE"}
    #: 말한 사람의 칸에는 채널에 없는 사람을 위한 둘이 늘 있고, 다른 칸에는 없다. 봇은 나오지 않는다.
    assert [o["value"] for o in found[1:]] == ["외부", view.NO_SLACK]
    assert options(world, "이영민", "absent") == found[:1] and options(world, "없는이름", "silent") == []
    assert "U0BOT" not in [o["value"] for o in options(world, "")]
    #: 봇을 막 켜서 아직 읽은 것이 없어도 찾는다.
    world.door.roster.people = []
    assert options(world, "이영민", "absent") == found[:1]


def test_at_most_a_hundred_choices():
    many = [person(f"U{n}", f"사람{n}", title="직" * 90) for n in range(150)]
    found = view.who_options("who:0", "", many, {})
    assert len(found) == 100 and found[-1]["value"] == view.NO_SLACK and max(len(o["text"]["text"]) for o in found) == 75
    assert len(view.who_options("absent", "", many, {})) == 100


def test_window_fills_only_sure_people(world):
    world.content = "이영민: 시작하죠\n김민수: 네\n민수: 저도요\n화자 4: 네\n화자 4: 예산은 제가 정리해서 보내겠습니다".encode()
    world.upload()
    blocks = window(world)
    first = {n: blocks[f"who:{n}"]["element"].get("initial_option", {}).get("value") for n in range(4)}
    assert first == {0: "U0LEE", 1: None, 2: None, 3: None}
    assert blocks["role:0"]["element"]["initial_value"] == "마케팅팀"
    hint = lambda n: blocks[f"who:{n}"]["hint"]["text"]
    assert "2명" in hint(1) and "비슷한 사람: @김민수, @김민수" in hint(2) and "예산은 제가" in hint(3)
    #: "화자 4" 만 이름을 적는 칸이 있고, 비워 두면 Slack 이 창을 내보내지 않는다. 전사본에 있는 이름은 다시 묻지 않는다.
    assert blocks["name:3"]["optional"] is False and "name:0" not in blocks
    assert blocks["name:3"]["element"]["type"] == "external_select" and blocks["name:3"]["element"]["min_query_length"] == 0
    #: 멤버 ID 는 값에만 있고 읽는 글에는 없다.
    assert "U0LEE" not in json.dumps([b.get("hint") for b in blocks.values()])


#: 나뉜 두 표시 가운데 어느 쪽을 결정권자로 골라도 합친 사람이 결정권자다.
@pytest.mark.parametrize("maker", ["0", "2"])
def test_labels_become_names_and_split_speakers_merge(world, maker):
    world.content = "화자 1: 제가 하겠습니다\n화자 2: 네\n화자 3: 좋습니다\n화자 4: 저도요\n화자 5: 네".encode()
    world.upload()
    run_id = world.last_button("open_accept")
    who = {"who:0": pick("U0LEE"), "who:1": pick("U0KIM1"), "who:2": pick("U0LEE"), "who:3": pick("U0KIM2"), "who:4": pick("외부")}
    named = lambda *names: {f"name:{n}": pick(name) for n, name in enumerate(names)}
    #: Slack 에서 골랐어도 이름은 적어야 한다. 비면 Slack 의 이름을 말없이 쓰지 않는다.
    assert list(accept(world, **who)) == [f"name:{n}" for n in range(5)]
    assert list(accept(world, **who, **named("영민", "김민수", "영민", "김민수", "화자 5"))) == ["name:4"]
    #: 같은 사람을 두 이름으로 적으면 두 사람이 되므로 그 칸에서 멈춘다.
    assert "`영민`" in accept(world, **who, **named("영민", "김민수", "이영민", "김민수", "최하나"))["name:2"]
    assert accept(world, **who, **named("영민", "김민수", "영민", "김민수", "최하나"), makers={"selected_options": [{"value": maker}]}) == {}
    got = material(world, run_id)
    assert [u["speaker"] for u in got["utterances"]] == ["영민", "김민수", "영민", "김민수 (디자인)", "최하나"]
    assert got["meeting"]["attendees"] == [
        {"name": "영민", "role": "마케팅팀, 결정권자"}, {"name": "김민수", "role": "영업"},
        {"name": "김민수 (디자인)", "role": "디자인"}, {"name": "최하나", "role": "참석자"},
    ]
    assert got["contacts"] == {"영민": "U0LEE", "김민수": "U0KIM1", "김민수 (디자인)": "U0KIM2", "최하나": "외부"} and got["links"] == {}
    #: 올린 원본은 바꾸지 않는다.
    assert "화자 1:" in world.store.get_intake(run_id)["content"]


def test_registered_names_are_offered_newest_first(world):
    def meet(title, *rows, end="approve"):
        world.content = "\n".join(f"화자 {n}: {title} {n}" for n in [*range(1, len(rows) + 1)] * 40).encode()
        world.upload()
        picks = {f"{kind}:{n}": pick(v) for n, row in enumerate(rows) for kind, v in zip(("name", "who"), row)}
        assert accept(world, title=title, **picks) == {}
        if end:
            world.click(end, world.last_button(end), checks=range(9))

    def names(typed="", block_id="name:0", **picked):
        body = {"type": "block_suggestion", "user": {"id": BOSS}, "action_id": "v", "block_id": block_id, "value": typed}
        view_ = {"type": "modal", "state": {"values": {k.replace("_", ":"): {"v": pick(v)} for k, v in picked.items()}}}
        return [(o["text"]["text"], o["value"]) for o in json.loads(world.send(body | {"view": view_}).body).get("options", [])]

    #: 처음에는 목록이 비어 있고, 이름을 치면 새 이름으로 고를 수 있다. 찾는 중인 자음과 "화자 2" 는 이름으로 권하지 않는다.
    assert names() == [] and names("@홍 나래") == [("새 이름: 홍 나래", "홍 나래")]
    assert names("ㅎㄴ") == names("홍ㄴ") == names("화자 2") == []

    meet("첫 회의", ("영민", "U0LEE"), ("김민수", "U0KIM1"))
    meet("둘째 회의", ("최하나", "외부"), ("영민", "U0LEE"), ("박지은", view.NO_SLACK))
    #: 등록이 끝나지 않은 회의의 이름은 나오지 않는다.
    meet("셋째 회의", ("정다은", "외부"), end=None)
    every = [("최하나 · 외부", "최하나"), ("영민 · @Andy", "영민"), ("박지은", "박지은"), ("김민수 · @김민수", "김민수")]
    assert names() == every
    #: 자음으로도, 이어진 Slack 사람의 이름으로도 찾는다. 목록에 있는 이름은 새 이름으로 또 권하지 않는다.
    assert names("ㅇㅁ") == names("영민") == every[1:2] and names("andy") == [every[1], ("새 이름: andy", "andy")]
    #: 이 창에서 다른 화자에게 정한 이름이 먼저다. 이 화자의 Slack 사람을 골라 두었으면 그 사람의 이름이 맨 앞이다.
    assert names(name_1="홍나래", who_1="U0LEE") == [("홍나래 · @Andy", "홍나래"), *every]
    assert names(who_0="U0KIM1", name_0="영민") == [every[3], *every[:3]]
    #: 창의 값이 오지 않아도 목록은 나온다.
    assert options(world, "ㅇㅁ", "name:0")[0]["value"] == "영민"
    assert len(view.name_options("name:0", "", {}, {f"이름{n}": None for n in range(150)}, [])) == 99


def test_quiet_and_absent_people_keep_their_registered_names(world):
    #: Slack 의 이름은 이영민 · 김민수다. 앞 회의에서 화자로 등록한 이름이 마지막 것으로 이어진다.
    many = lambda *users: {"selected_options": [{"value": u} for u in users]}
    for title, name in (("첫 회의", "영민 대표"), ("둘째 회의", "영민")):
        world.content = (f"화자 1: {title}\n화자 2: 네\n" * 40).encode()
        world.upload()
        assert accept(world, title=title, **{"who:0": pick("U0LEE"), "name:0": pick(name), "who:1": pick("외부"), "name:1": pick("최하나")}) == {}
        world.click("approve", world.last_button("approve"), checks=range(9))
    #: 고르기 전에 회의록에 적힐 이름이 보인다. 등록한 이름으로도 Slack 의 이름으로도 찾는다. 말한 사람의 칸은 그대로 Slack 의 이름이다.
    assert [o["text"]["text"] for o in options(world, "ㅇㅇㅁ", "silent")] == ["@Andy (영민) · 마케팅팀"] == [o["text"]["text"] for o in options(world, "영민", "absent")]
    assert options(world, "이영민")[0]["text"]["text"] == "@Andy (이영민) · 마케팅팀"
    for block_id, got in (("silent", lambda m: [a["name"] for a in m["meeting"]["attendees"]][1:]), ("absent", lambda m: m["absent_recipients"])):
        world.content = (f"박하나: {block_id}\n" * 80).encode()
        world.upload()
        run_id = world.last_button("open_accept")
        assert accept(world, title=block_id, **{"who:0": pick(view.NO_SLACK), block_id: many("U0LEE", "U0KIM1")}) == {}
        #: 등록한 적이 없는 사람은 Slack 의 이름이다. 알림이 갈 사람은 그대로다.
        made = material(world, run_id)
        assert got(made) == ["영민", "김민수"] and made["contacts"] == {"영민": "U0LEE", "김민수": "U0KIM1"}


def test_names_in_the_transcript_stay_as_they_are(world):
    #: Slack 에는 이영민(Andy)이다. 한 사람이 두 이름으로 나오면 먼저 나온 이름으로 합친다.
    world.content = "영민: 시작하죠\nAndy: 네\n대표님: 좋습니다".encode()
    world.upload()
    run_id = world.last_button("open_accept")
    assert accept(world, **{"who:0": pick("U0LEE"), "who:1": pick("U0LEE"), "who:2": pick("U0KIM1")}) == {}
    got = material(world, run_id)
    assert [u["speaker"] for u in got["utterances"]] == ["영민", "영민", "대표님"]
    assert got["contacts"] == {"영민": "U0LEE", "대표님": "U0KIM1"} and "이영민" not in json.dumps(got["meeting"], ensure_ascii=False)


def test_quiet_and_absent_people_come_from_the_channel(world):
    world.content = ("영민: 시작하죠\n박하나: 네\n" * 40).encode()
    world.upload()
    run_id = world.last_button("open_accept")
    many = lambda *users: {"selected_options": [{"value": u} for u in users]}
    who = {"who:0": pick("U0LEE"), "who:1": pick(view.NO_SLACK)}
    assert "이미 다른 칸에서" in accept(world, **who, absent=many("U0LEE"))["absent"]
    assert "이미 다른 칸에서" in accept(world, **who, silent=many("U0KIM1"), absent=many("U0KIM1"))["absent"]
    assert "찾을 수 없는" in accept(world, **who, silent=many("U0GONE"))["silent"]
    assert accept(world, **who, silent=many("U0KIM1"), absent=many("U0KIM2"), absent_text={"value": "정다은 / 인쇄 / 외부"}) == {}
    got = material(world, run_id)
    assert [a["name"] for a in got["meeting"]["attendees"]] == ["영민", "박하나", "김민수"]
    assert got["absent_recipients"] == ["김민수 (디자인)", "정다은"]
    #: "영민" 에 누구를 골랐는지는 다음 회의를 위해 남긴다. 등록이 끝난 회의의 것만 쓴다.
    assert got["links"] == {"영민": "U0LEE", "박하나": view.NO_SLACK} and "박하나" not in got["contacts"]
    assert world.store.known_contacts() == {}
    world.click("approve", world.last_button("approve"), checks=range(9))
    assert world.status(run_id) == "SUCCEEDED"
    assert world.store.known_contacts()["영민"] == "U0LEE"
    world.content += "영민: 하나 더".encode()
    world.upload()
    blocks = window(world)
    assert [blocks[f"who:{n}"]["element"]["initial_option"]["value"] for n in (0, 1)] == ["U0LEE", view.NO_SLACK]


def test_no_window_when_the_channel_cannot_be_read(world):
    #: 새 권한(users:read)을 받기 전의 앱이다. 목록 없이 열면 모두 알림을 못 받는 사람으로 접수된다.
    world.slack.users_info = lambda **_: (_ for _ in ()).throw(SlackApiError("no", {"error": "missing_scope"}))
    world.upload()
    world.click("open_accept", world.last_button("open_accept"))
    assert world.slack.calls("views.open") == [] and "users:read" in world.slack.calls("chat.postEphemeral")[-1]["text"]


def test_one_unreadable_member_does_not_hide_the_rest(world):
    read = world.slack.users_info

    def info(user):
        if user == MEMBER:
            raise SlackApiError("no", {"error": "user_not_found"})
        return read(user=user)

    world.slack.users_info = info
    found = [p["id"] for p in world.door.roster.refresh()]
    assert "U0LEE" in found and MEMBER not in found and "U0BOT" not in found
    #: 이름은 한 번만 묻는다. 새로 들어온 사람만 더 묻는다.
    before = len(world.slack.calls("users.info"))
    world.slack.users["U0NEW"] = ("새 사람", "", "")
    assert "U0NEW" in [p["id"] for p in world.door.roster.refresh()] and len(world.slack.calls("users.info")) == before + 1


def test_big_channels_are_read_page_by_page(world):
    pages = {None: {"members": ["U0LEE"], "response_metadata": {"next_cursor": "c"}}, "c": {"members": ["U0KIM1"], "response_metadata": {"next_cursor": ""}}}
    world.slack.conversations_members = lambda cursor=None, **_: pages[cursor]
    assert [p["id"] for p in world.door.roster.refresh()] == ["U0KIM1", "U0LEE"]


def test_thirty_speakers_fit_in_one_window(world):
    lines = lambda n: "\n".join(f"화자 {i}: " + "말" * 200 for i in range(n)).encode()
    world.content = lines(30)
    world.upload()
    assert len(window(world)) == 98
    world.content = lines(31)
    world.upload()
    assert "30명을 넘어" in world.slack.said()
