"""Manual start/stop/status/restart control for the WTA local server.

Listens on 127.0.0.1:29371 only. Stops by exact listening PID, never by image
name, so other Python processes are untouched. Pure ASCII source (no GBK risk).
"""
import argparse
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "pythonw.exe"
LAUNCHER = ROOT / "deploy" / "server_daemon.py"
HOST = "127.0.0.1"
PORT = 29371
HEALTH_URL = f"http://{HOST}:{PORT}/health"
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


def listening_pids():
    out = subprocess.check_output(
        ["netstat", "-ano", "-p", "tcp"], text=True, errors="replace"
    )
    needle = f"{HOST}:{PORT}"
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if (
            len(parts) >= 5
            and parts[0].upper() == "TCP"
            and parts[1] == needle
            and parts[3].upper() == "LISTENING"
            and parts[4].isdigit()
        ):
            pids.add(int(parts[4]))
    return sorted(pids)


def probe_health(timeout=2.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(HEALTH_URL, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace").strip()
    except Exception as exc:
        return 0, str(exc)


def cmd_status():
    pids = listening_pids()
    code, body = probe_health()
    print(f"port={HOST}:{PORT} listening_pids={pids} health_http={code} body={body[:120]}")
    return 0 if code == 200 else 1


def cmd_start():
    if probe_health()[0] == 200:
        print("[OK] server already running")
        return 0
    if not PY.is_file() or not LAUNCHER.is_file():
        print("[ERROR] missing python or launcher", file=sys.stderr)
        return 1
    subprocess.Popen(
        [str(PY), str(LAUNCHER)],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(
            DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        ),
        close_fds=True,
    )
    for _ in range(20):
        time.sleep(0.5)
        if probe_health()[0] == 200:
            print("[OK] server started")
            return 0
    print("[ERROR] server not healthy within 10s; check logs/server.log", file=sys.stderr)
    return 1


def cmd_stop():
    pids = listening_pids()
    if not pids:
        print("[OK] server not running")
        return 0
    for pid in pids:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    for _ in range(10):
        time.sleep(0.3)
        if not listening_pids():
            print("[OK] server stopped (pids=" + ",".join(map(str, pids)) + ")")
            return 0
    print("[ERROR] failed to stop pids=" + str(listening_pids()), file=sys.stderr)
    return 1


def main():
    parser = argparse.ArgumentParser(description="WTA local server control")
    parser.add_argument("action", choices=["start", "stop", "restart", "status"])
    args = parser.parse_args()
    if args.action == "status":
        return cmd_status()
    if args.action == "start":
        return cmd_start()
    if args.action == "stop":
        return cmd_stop()
    rc = cmd_stop()
    if rc != 0:
        return rc
    return cmd_start()


if __name__ == "__main__":
    raise SystemExit(main())
