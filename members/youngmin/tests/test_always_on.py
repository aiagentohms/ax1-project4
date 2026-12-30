"""항상 켜 두기: 봇은 하나만 켜지고, 꺼지면 다시 켜되 켜자마자 꺼지는 것이 이어지면 그만둔다."""
from __future__ import annotations

import shutil
import subprocess
import sys
import time

import pytest

from meeting_note_agent import config, scenario_run, slack_door


def test_only_one_bot_and_the_place_opens_again():
    first = slack_door.alone()
    with pytest.raises(SystemExit, match="이미 켜져 있습니다"):
        slack_door.alone()
    first.close()
    slack_door.alone().close()


def test_a_killed_bot_leaves_the_place_open():
    code = f"import time, pathlib; from meeting_note_agent import config, slack_door; config.DB_PATH = pathlib.Path({str(config.DB_PATH)!r}); lock = slack_door.alone(); print('켜짐', flush=True); time.sleep(60)"
    other = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert other.stdout.readline() == "켜짐\n"
    with pytest.raises(SystemExit, match="이미 켜져 있습니다"):
        slack_door.alone()
    other.kill()
    other.wait()
    slack_door.alone().close()


@pytest.mark.parametrize("run, argv", [(slack_door.main, ["slack_door"]), (slack_door.main, ["slack_door", "--dry"]), (scenario_run.main, ["scenario_run", "T7"])])
def test_every_way_of_turning_on_looks_first(monkeypatch, run, argv):
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr(slack_door, "require_env", lambda *a: None)
    #: 자리를 보기 전에 실제 도구를 만들면 이 시험이 실패한다.
    monkeypatch.setattr(slack_door, "real_tools", lambda store: pytest.fail("켜진 봇이 있는데 더 나아감"))
    monkeypatch.setattr(slack_door, "dry_tools", lambda: pytest.fail("켜진 봇이 있는데 더 나아감"))
    lock = slack_door.alone()
    with pytest.raises(SystemExit, match="이미 켜져 있습니다"):
        run()
    lock.close()


@pytest.fixture
def shell(tmp_path):
    """bot.sh 를 임시 폴더에 옮기고, 부르는 프로그램을 모두 "불렸다" 고만 적는 가짜로 바꾼다."""
    home = tmp_path / "repo" / "members" / "youngmin"
    (home / "scripts").mkdir(parents=True)
    (home / "data").mkdir()
    shutil.copy(config.MEMBER_DIR / "scripts" / "bot.sh", home / "scripts")
    fakes, called = tmp_path / "bin", tmp_path / "called"
    fakes.mkdir()
    #: 가짜 curl 은 offline 파일이 있으면 한 번만 실패한다.
    ends = {"uv": "exit 1", "sleep": "exit 0", "osascript": "exit 0", "caffeinate": "exit 0", "curl": f"rm {tmp_path}/offline 2>/dev/null && exit 7; exit 0"}
    for name, end in ends.items():
        (fakes / name).write_text(f'#!/bin/bash\necho "{name} $*" >> {called}\n{end}\n')
        (fakes / name).chmod(0o755)

    def start() -> tuple[int, list[str]]:
        called.write_text("")
        done = subprocess.run(["/bin/bash", str(home / "scripts" / "bot.sh"), "run"], env={"PATH": f"{fakes}:/usr/bin:/bin", "HOME": str(tmp_path)}, capture_output=True, text=True)
        return done.returncode, [line for line in called.read_text().splitlines() if not line.startswith(("curl", "caffeinate"))]

    start.tries, start.offline = home / "data" / "bot.tries", tmp_path / "offline"
    return start


def test_a_bot_that_keeps_dying_is_given_up(shell):
    waits = []
    for _ in range(6):
        code, did = shell()
        #: 0 이 아니어야 launchd 가 다시 켠다.
        assert code == 1 and did[-1].startswith("uv run") and did[-1].endswith("-m meeting_note_agent.slack_door")
        waits += did[:-1]
    assert waits == [f"sleep {60 * n}" for n in (1, 2, 4, 8, 16)]
    code, did = shell()
    assert code == 0 and [line.split()[0] for line in did] == ["osascript"]


def test_a_bot_that_lived_long_starts_over_at_once(shell):
    shell.tries.write_text(f"{int(time.time()) - 601} 5\n")
    code, did = shell()
    assert code == 1 and len(did) == 1 and shell.tries.read_text().split()[1] == "0"


def test_waiting_for_the_internet_is_not_a_failure(shell):
    shell.offline.touch()
    code, did = shell()
    assert did[0] == "sleep 30" and did[1].startswith("uv run") and shell.tries.read_text().split()[1] == "0"
