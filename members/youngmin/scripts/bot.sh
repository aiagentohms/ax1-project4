#!/usr/bin/env bash
# 실제 봇(slack_door)을 항상 켜 둔다. 저장소 루트에서 부른다 (macOS).
#   bash members/youngmin/scripts/bot.sh on         맡기고 켠다. 로그인할 때마다, 꺼질 때마다 다시 켜진다
#   bash members/youngmin/scripts/bot.sh restart    코드나 .env 를 바꾼 뒤 새로 켠다
#   bash members/youngmin/scripts/bot.sh off        끄고 맡긴 것을 거둔다
#   bash members/youngmin/scripts/bot.sh status     켜져 있는지 본다
#   bash members/youngmin/scripts/bot.sh log        기록을 이어서 본다 (그만 보기: Ctrl+C. 봇은 꺼지지 않는다)

#: launchd 는 맥에 처음부터 있는 관리자다. 맡겨 두면 봇이 꺼졌을 때와 로그인할 때 대신 켜 준다.
#: 터미널에서 켠 봇은 그 창을 닫으면 함께 꺼지지만, launchd 가 켠 봇은 창과 상관이 없다.
#: launchd 가 부르는 것은 이 파일의 run 이다. 사람은 부르지 않는다.
#: 확인한 문서: 터미널의 man launchd.plist (KeepAlive · RunAtLoad), man launchctl, man caffeinate
set -u

here="$(cd "$(dirname "$0")/.." && pwd)"
label="com.young.meeting-note-bot"
job="gui/$(id -u)/$label"
plist="$HOME/Library/LaunchAgents/$label.plist"
log="$here/data/bot.log"
tries="$here/data/bot.tries"

run() {
  export PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin" PYTHONUTF8=1 PYTHONUNBUFFERED=1
  cd "$here/../.." || exit 1
  #: 인터넷이 없으면 봇은 켜지지 못하고 끝난다. 그것을 실패로 세지 않게, 될 때까지 여기서 기다린다. 묻기만 하고 아무것도 쓰지 않는다.
  until curl -s -m 10 -o /dev/null https://slack.com/api/api.test; do sleep 30; done

  #: 켜자마자 꺼지는 일이 이어지면 다시 켜는 것을 그만둔다. 켤 때마다 멈춘 회의를 이어 가므로, 끝없이 켜면 LLM 을 끝없이 부를 수 있다 (팀 규칙: 재시도는 횟수를 정한다).
  #: tries 파일에는 "마지막으로 켠 때"와 "10분을 못 버틴 것이 잇달아 몇 번인지" 가 적힌다.
  local last=0 count=0 now
  [ -f "$tries" ] && read -r last count < "$tries"
  now=$(date +%s)
  if [ $((now - last)) -lt 600 ]; then count=$((count + 1)); else count=0; fi
  if [ "$count" -ge 6 ]; then
    echo "$(date '+%F %T') 여섯 번 잇달아 바로 꺼져서 그만 켭니다. 위의 까닭을 고친 뒤 bot.sh restart 를 부르세요."
    osascript -e 'display notification "잇달아 꺼져서 그만 켰습니다. bot.sh log 로 까닭을 보세요." with title "회의록 봇"' >/dev/null 2>&1
    #: 0 으로 끝나면 launchd 가 다시 켜지 않는다 (아래 plist 의 SuccessfulExit).
    exit 0
  fi
  #: 1 · 2 · 4 · 8 · 16분을 기다렸다가 켠다. Notion 이나 구글이 잠깐 안 되는 것은 이 사이에 풀린다.
  [ "$count" -gt 0 ] && sleep $((60 * (1 << (count - 1))))
  echo "$(date +%s) $count" > "$tries"
  echo "$(date '+%F %T') 봇을 켭니다."

  #: 봇이 켜져 있는 동안 맥이 스스로 잠들지 않게 한다. 덮개를 닫아 재우는 것까지 막지는 못한다.
  caffeinate -i -w $$ &
  exec uv run --project "$here" python -m meeting_note_agent.slack_door
}

loaded() { launchctl print "$job" >/dev/null 2>&1; }

wait_ready() {
  #: 앞의 기록은 두고, 이번에 새로 적힌 줄에서만 찾는다.
  local from=$1 i
  for ((i = 0; i < 60; i++)); do
    if tail -c "+$((from + 1))" "$log" 2>/dev/null | grep -q "Bolt app is running"; then
      echo "✅ 켜졌습니다. 이 창을 닫아도 꺼지지 않습니다."
      return 0
    fi
    sleep 1
  done
  echo "⚠️  1분 안에 켜졌다는 줄이 없습니다. 멈춘 회의를 이어 가는 중이거나 켜지 못한 것입니다. 마지막 기록:"
  tail -c "+$((from + 1))" "$log" 2>/dev/null | tail -5
  return 1
}

size() { wc -c < "$log"; }

on() {
  if loaded; then echo "이미 맡겨져 있습니다. 새로 켜려면 bot.sh restart"; return 1; fi
  #: 봇이 둘이면 Slack 이 이벤트를 나눠 보낸다. 사람이 켠 것을 말없이 끄지 않고 알려 준다.
  if pgrep -f "[Pp]ython.* -m meeting_note_agent\.(slack_door|scenario_run)" >/dev/null; then
    echo "❌ 터미널에서 켠 봇이 있습니다. 그 창에서 Ctrl+C 로 끈 뒤 다시 부르세요."
    return 1
  fi
  mkdir -p "$here/data" "$(dirname "$plist")"
  rm -f "$tries"
  touch "$log"
  cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$here/scripts/bot.sh</string><string>run</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>StandardOutPath</key><string>$log</string>
  <key>StandardErrorPath</key><string>$log</string>
</dict>
</plist>
PLIST
  local from; from=$(size)
  launchctl bootstrap "gui/$(id -u)" "$plist" || return 1
  wait_ready "$from"
}

restart() {
  if ! loaded; then echo "맡겨져 있지 않습니다. 먼저 bot.sh on"; return 1; fi
  rm -f "$tries"
  local from; from=$(size)
  launchctl kickstart -k "$job" >/dev/null || return 1
  wait_ready "$from"
}

off() {
  loaded && launchctl bootout "$job"
  rm -f "$plist"
  echo "껐습니다. 다시 켤 때까지 봇은 켜지지 않습니다."
}

status() {
  if ! loaded; then echo "맡겨져 있지 않습니다 (bot.sh on)"; return 1; fi
  if launchctl print "$job" | grep -q "state = running"; then echo "✅ 켜져 있습니다"; else echo "❌ 맡겨져 있지만 지금은 꺼져 있습니다"; fi
  tail -3 "$log" 2>/dev/null
}

case "${1:-}" in
  on | off | restart | status | run) "$1" ;;
  log) tail -n 40 -f "$log" ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
