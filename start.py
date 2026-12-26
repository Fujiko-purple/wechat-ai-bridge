"""Run this checkout without inheriting another bot's directories or ports."""
from pathlib import Path
import os
import sys

ROOT = Path(__file__).resolve().parent


def main():
    os.chdir(ROOT)
    for name in list(os.environ):
        if name.startswith(("BOT_", "WXBOT_", "ALPHA_", "WEFLOW_")):
            del os.environ[name]
    os.environ.update(WXBOT_SELF_CONTAINED="1", WXBOT_DATA_ROOT=str(ROOT / "data"),
                      BOT_DATA_DIR=str(ROOT / "data"), BOT_PORT="18789",
                      BOT_INTERNAL_PORT="18799", WXBOT_LEGACY_ROOT=str(ROOT / ".unused"))
    config = ROOT / "config.yaml"
    if not config.exists():
        with config.open("xb") as dest:
            dest.write((ROOT / "config.example.yaml").read_bytes())
    args = ["--check"] if "--check" in sys.argv else ["--supervise", "--no-browser"]
    os.execv(sys.executable, [sys.executable, "-m", "app.launcher", *args])


if __name__ == "__main__":
    main()
