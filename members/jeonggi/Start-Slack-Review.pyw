"""Windows venv의 pythonw.exe에서 여는 Slack 시험 창."""
from pathlib import Path
import sys

member = Path(__file__).resolve().parent
sys.path[:0] = [str(member / "src"), str(member.parents[1])]

from jeonggi_workflow.windows_slack_launcher import open_window

if __name__ == "__main__":
    open_window(smoke=sys.argv[1:] == ["--smoke"])
