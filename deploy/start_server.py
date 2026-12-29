"""ASCII-safe thin forwarder to the headless server daemon."""
import subprocess
import sys
from pathlib import Path

DAEMON = Path(__file__).with_name("server_daemon.py")


def main() -> int:
    return subprocess.call([sys.executable, str(DAEMON)] + sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
