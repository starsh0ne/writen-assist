"""Headless background launcher for the WTA local server (pure ASCII).

Starts uvicorn directly with DETACHED_PROCESS, loading server.env and appending
server output to logs/server.log. Never invokes cmd.exe, .bat or .cmd files.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# pythonw.exe is the GUI-subsystem interpreter: no conhost / console window for uvicorn.
PY = ROOT / ".venv" / "Scripts" / "pythonw.exe"
ENV_FILE = ROOT / "server.env"
LOG_FILE = ROOT / "logs" / "server.log"
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
NO_PROXY_VALUE = "127.0.0.1,localhost"
UVICORN_ARGS = [
    "-m", "uvicorn", "server.app:app",
    "--host", "127.0.0.1", "--port", "29371",
]


def _valid_key(key: str) -> bool:
    return bool(key) and (key[0].isalpha() or key[0] == "_") and all(
        ch.isalnum() or ch == "_" for ch in key
    )


def load_server_env(env_path: Path = None, environ=None) -> None:
    """Apply non-empty KEY=VALUE entries without overriding existing variables."""
    if env_path is None:
        env_path = ENV_FILE
    if environ is None:
        environ = os.environ
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not value or not _valid_key(key) or key in environ:
            continue
        environ[key] = value
    if "NO_PROXY" not in environ:
        environ["NO_PROXY"] = NO_PROXY_VALUE


def spawn_daemon(
    python_exe: Path = None,
    env_path: Path = None,
    log_path: Path = None,
    cwd: Path = None,
) -> int:
    """Launch uvicorn detached with no console window; return its pid."""
    if python_exe is None:
        python_exe = PY
    if env_path is None:
        env_path = ENV_FILE
    if log_path is None:
        log_path = LOG_FILE
    if cwd is None:
        cwd = ROOT
    load_server_env(env_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(
            [str(python_exe)] + list(UVICORN_ARGS),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=(
                DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
            ),
            close_fds=True,
        )
    return proc.pid


def check_deps(python_exe: Path = None) -> int:
    """Verify the target interpreter and required server packages."""
    if python_exe is None:
        python_exe = PY
    if not python_exe.is_file():
        print("[ERROR] python executable not found", file=sys.stderr)
        return 1
    result = subprocess.run(
        [str(python_exe), "-c", "import uvicorn, fastapi, httpx"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )
    if result.returncode != 0:
        print("[ERROR] server dependencies unavailable", file=sys.stderr)
        return 1
    print("[OK] check passed")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="WTA headless server daemon")
    parser.add_argument("--check", action="store_true", help="validate environment only")
    args = parser.parse_args(argv)
    if args.check:
        return check_deps()
    if not PY.is_file():
        print("[ERROR] python executable not found", file=sys.stderr)
        return 1
    pid = spawn_daemon()
    print(f"[OK] daemon spawned pid={pid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
