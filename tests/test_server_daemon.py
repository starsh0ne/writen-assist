"""Contracts for the console-free, detached WTA server daemon startup chain."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def daemon():
    return _load("wta_server_daemon_under_test", DEPLOY / "server_daemon.py")


def test_daemon_source_is_pure_ascii():
    raw = (DEPLOY / "server_daemon.py").read_bytes()
    raw.decode("ascii")
    assert b"\x00" not in raw


def test_load_server_env_ignores_comments_blanks_and_bad_lines(daemon, tmp_path, capsys):
    env_file = tmp_path / "server.env"
    env_file.write_text(
        "# comment=hidden\n\n   \nBROKEN LINE NO EQUALS\n=NOKEY\n"
        "A=1\n  # indented comment=secret\nB=two=parts\n",
        encoding="utf-8",
    )
    environ = {"EXISTING": "keep"}
    daemon.load_server_env(env_file, environ)
    assert environ["A"] == "1"
    assert environ["B"] == "two=parts"
    assert environ["EXISTING"] == "keep"
    assert "NOKEY" not in environ
    assert environ["NO_PROXY"] == "127.0.0.1,localhost"
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_load_server_env_does_not_override_existing(daemon, tmp_path):
    env_file = tmp_path / "server.env"
    env_file.write_text("A=new\nNO_PROXY=from_file\n", encoding="utf-8")
    environ = {"A": "old", "NO_PROXY": "keep_proxy"}
    daemon.load_server_env(env_file, environ)
    assert environ == {"A": "old", "NO_PROXY": "keep_proxy"}


def test_load_server_env_only_nonempty_and_never_prints_values(daemon, tmp_path, capsys):
    secret = "WTA_SECRET_VALUE_987654"
    env_file = tmp_path / "server.env"
    env_file.write_text(
        f"DEEPSEEK_API_KEY={secret}\nEMPTY=\nSPACES=   \n", encoding="utf-8"
    )
    environ = {}
    daemon.load_server_env(env_file, environ)
    assert environ["DEEPSEEK_API_KEY"] == secret
    assert "EMPTY" not in environ and "SPACES" not in environ
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    assert captured.out == "" and captured.err == ""


def test_spawn_daemon_uses_detached_uvicorn_and_append_log(daemon, tmp_path, monkeypatch):
    log_path = tmp_path / "logs" / "server.log"
    log_path.parent.mkdir()
    log_path.write_bytes(b"existing-line\n")
    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    monkeypatch.setattr(daemon, "load_server_env", lambda *a, **kw: None)
    recorded = {}

    class FakeProc:
        pid = 4321

    def fake_popen(argv, **kwargs):
        recorded["argv"] = argv
        recorded["kwargs"] = kwargs
        recorded["mode"] = kwargs["stdout"].mode
        kwargs["stdout"].write(b"new-line\n")
        return FakeProc()

    monkeypatch.setattr(daemon.subprocess, "Popen", fake_popen)
    pid = daemon.spawn_daemon(
        python_exe=fake_py, env_path=tmp_path / "server.env",
        log_path=log_path, cwd=tmp_path,
    )
    assert pid == 4321
    argv = recorded["argv"]
    assert argv[0] == str(fake_py)
    assert argv[1:] == [
        "-m", "uvicorn", "server.app:app",
        "--host", "127.0.0.1", "--port", "29371",
    ]
    lowered = " ".join(argv).lower()
    for forbidden in ("cmd", ".bat", ".cmd"):
        assert forbidden not in lowered
    kwargs = recorded["kwargs"]
    assert kwargs["creationflags"] == (
        daemon.DETACHED_PROCESS | daemon.CREATE_NEW_PROCESS_GROUP
        | daemon.CREATE_NO_WINDOW
    )
    assert kwargs["creationflags"] & 0x8 and kwargs["creationflags"] & 0x200
    assert kwargs["creationflags"] & 0x08000000
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] is kwargs["stderr"]
    assert recorded["mode"] == "ab"
    assert kwargs["stdout"].closed
    assert log_path.read_bytes() == b"existing-line\nnew-line\n"


def test_check_mode_does_not_spawn_process(daemon, tmp_path, monkeypatch, capsys):
    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    calls = []

    def deny_popen(*args, **kwargs):
        raise AssertionError("--check must not spawn a server process")

    def fake_run(argv, **kwargs):
        calls.append(argv)

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(daemon, "PY", fake_py)
    monkeypatch.setattr(daemon.subprocess, "Popen", deny_popen)
    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    assert daemon.main(["--check"]) == 0
    assert "[OK] check passed" in capsys.readouterr().out
    assert len(calls) == 1
    assert calls[0][0] == str(fake_py)
    assert all(mod in calls[0][-1] for mod in ("uvicorn", "fastapi", "httpx"))


def test_check_cli_passes_without_starting_server():
    result = subprocess.run(
        [sys.executable, str(DEPLOY / "server_daemon.py"), "--check"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stderr
    assert "[OK] check passed" in result.stdout


def test_main_prints_spawned_pid(daemon, tmp_path, monkeypatch, capsys):
    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    monkeypatch.setattr(daemon, "PY", fake_py)
    monkeypatch.setattr(daemon, "spawn_daemon", lambda: 4242)
    assert daemon.main([]) == 0
    assert "[OK] daemon spawned pid=4242" in capsys.readouterr().out


def test_daemon_defaults_to_pythonw_no_console(daemon):
    """守护进程改用 GUI 子系统解释器，避免 detached uvicorn 分配 conhost 黑框。"""
    assert daemon.PY.name.lower() == "pythonw.exe"
    assert daemon.PY.is_file()


def test_startup_cmd_uses_pythonw_without_console_or_bat():
    startup = (
        Path(os.environ["APPDATA"])
        / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        / "WTA-Server.cmd"
    )
    assert startup.is_file()
    raw = startup.read_bytes()
    text = raw.decode("ascii")
    assert b"\r\n" in raw and raw.count(b"\r\n") == raw.count(b"\n")
    low = text.lower()
    assert "pythonw.exe" in low
    assert "server_daemon.py" in low
    assert 'start "" "%pyw%"' in low
    for forbidden in (
        "cmd /c", "start /min", 'start "wta server"',
        "\u542f\u52a8\u670d\u52a1\u7aef.bat", "start_server.py",
    ):
        assert forbidden not in low
    assert (ROOT / ".venv" / "Scripts" / "pythonw.exe").is_file()


def test_server_ctl_launcher_points_to_daemon(monkeypatch):
    ctl = _load("wta_server_ctl_under_test", DEPLOY / "server_ctl.py")
    assert ctl.LAUNCHER == DEPLOY / "server_daemon.py"
    assert "logs/server.log" in (DEPLOY / "server_ctl.py").read_text(encoding="utf-8")
    responses = iter([(0, "down"), (200, "ok")])
    monkeypatch.setattr(ctl, "probe_health", lambda *a, **kw: next(responses))
    monkeypatch.setattr(ctl.time, "sleep", lambda *_: None)
    recorded = {}

    def fake_popen(argv, **kwargs):
        recorded["argv"] = argv

        class Proc:
            pid = 1

        return Proc()

    monkeypatch.setattr(ctl.subprocess, "Popen", fake_popen)
    assert ctl.cmd_start() == 0
    assert recorded["argv"] == [str(ctl.PY), str(ctl.LAUNCHER)]
    assert "cmd" not in " ".join(recorded["argv"]).lower()


def test_start_server_is_ascii_forwarder_without_bat():
    text = (DEPLOY / "start_server.py").read_bytes().decode("ascii")
    assert "server_daemon.py" in text
    assert "cmd" not in text.lower()
    assert ".bat" not in text.lower()


def test_start_server_forwards_check_to_daemon():
    result = subprocess.run(
        [sys.executable, str(DEPLOY / "start_server.py"), "--check"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stderr
    assert "[OK] check passed" in result.stdout
