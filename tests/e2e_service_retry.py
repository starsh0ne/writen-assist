"""真实 HTTP 端到端：真 uvicorn 服务端 + 本地假上游，验证服务模式下的打回重试与补括号兜底。

运行：.venv/Scripts/python.exe tests/e2e_service_retry.py
不花钱、不耗积分：假上游用标准库 http.server，按请求次序返回残缺/完整 JSON。
本文件不是 test_*.py，且全部逻辑在 __main__ 内，不会被 pytest 收集时误跑。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ai_client, service_client  # noqa: E402

SERVICE_PORT = 8766
SERVICE_URL = f"http://127.0.0.1:{SERVICE_PORT}"

BUSINESS = {
    "recognition": {"content": "1+1=?", "question_type": "choice",
                    "recognition_status": "success", "is_complete": True},
    "duplicate": {"is_duplicate": False, "confidence": "high", "reason": "新题"},
    "answer": {"answer": "A. 2", "explanation": "1+1=2"},
}


def _wrapper(content: str) -> str:
    """标准 OpenAI/DeepSeek 响应包装体。"""
    return json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False)


def _good() -> str:
    return json.dumps(BUSINESS, ensure_ascii=False)


def _broken() -> str:
    """合法业务 JSON 去掉最外层结尾的 }，补括号兜底可救回。"""
    return _good()[:-1]


class _UpstreamState:
    """按请求次序返回内容，线程安全地计数（ThreadingHTTPServer 每请求一线程）。"""

    def __init__(self, contents: list[str]):
        self.contents = list(contents)
        self.count = 0
        self.lock = threading.Lock()

    def next_content(self) -> str:
        with self.lock:
            idx = self.count
            self.count += 1
            return self.contents[min(idx, len(self.contents) - 1)]


class _UpstreamHandler(BaseHTTPRequestHandler):
    state: _UpstreamState  # main() 中注入

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            self.rfile.read(length)  # 消费请求体，避免连接复用残留
        payload = _wrapper(self.state.next_content()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass  # 静默假上游访问日志，避免刷屏


def _port_in_use(port: int) -> bool:
    """探测 127.0.0.1:<port> 是否已被监听/占用。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def _log_tail(path: Path, lines: int = 40) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except Exception:
        return "<无日志>"


def _wait_ready(proc: subprocess.Popen, log_path: Path, timeout: float = 30.0) -> None:
    """轮询 /health 直到 uvicorn 就绪；提前退出或超时都给出日志尾部。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"uvicorn 启动失败（退出码 {proc.returncode}），日志尾部：\n{_log_tail(log_path)}"
            )
        try:
            with opener.open(f"{SERVICE_URL}/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"等待 {SERVICE_URL}/health 就绪超时，日志尾部：\n{_log_tail(log_path)}")


def main() -> None:
    if _port_in_use(SERVICE_PORT):
        raise RuntimeError(
            f"端口 {SERVICE_PORT} 已被占用，无法启动 uvicorn；"
            f"请先释放该端口（netstat -ano | findstr :{SERVICE_PORT}）后重试。"
        )

    # 确保 httpx 对 127.0.0.1 不走环境代理
    os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"

    tmp = Path(tempfile.mkdtemp(prefix="e2e-service-retry-"))
    httpd: ThreadingHTTPServer | None = None
    proc: subprocess.Popen | None = None
    log_handle = None

    try:
        state = _UpstreamState([_broken(), _good()])
        _UpstreamHandler.state = state
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        upstream_base = f"http://127.0.0.1:{httpd.server_address[1]}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        print(f"假上游已就绪：{upstream_base}")

        env = os.environ.copy()
        env["DEEPSEEK_API_KEY"] = "dummy"
        env["DEEPSEEK_BASE_URL"] = upstream_base
        env["SERVER_DB_PATH"] = str(tmp / "server.db")
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"

        log_path = tmp / "uvicorn.log"
        log_handle = open(log_path, "w", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "server.app:app",
             "--host", "127.0.0.1", "--port", str(SERVICE_PORT)],
            cwd=str(ROOT), env=env, stdout=log_handle, stderr=subprocess.STDOUT,
        )
        _wait_ready(proc, log_path)
        print(f"服务端已就绪：{SERVICE_URL}")

        issued = subprocess.run(
            [sys.executable, "-m", "server.issue_key",
             "--label", "e2e-retry", "--days", "1", "--quota", "20"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
        )
        key = None
        for line in issued.stdout.splitlines():
            if line.startswith("license_key:"):
                key = line.split(":", 1)[1].strip()
        if not key:
            raise RuntimeError(
                f"签发 key 失败：returncode={issued.returncode} "
                f"stdout={issued.stdout!r} stderr={issued.stderr!r}"
            )
        print(f"已签发测试 key（明文略）：{key[:6]}...")

        transport = service_client.make_service_transport(SERVICE_URL, key)

        def run_case(name: str, contents: list[str], expect_ok: bool) -> None:
            # 每个场景重置假上游的请求序列与计数
            state.contents = list(contents)
            state.count = 0
            result = asyncio.run(ai_client.analyze_once(
                base_url="http://unused", api_key="LICENSE", model="m", system_prompt="sys",
                previous_context=None, image_b64="aGVsbG8=", transport=transport,
            ))
            print(
                f"[{name}] ok={result.ok} error_type={result.error_type!r} "
                f"data_keys={sorted((result.data or {}).keys())} upstream_calls={state.count}"
            )
            assert result.ok is expect_ok, (
                f"{name}: 期望 ok={expect_ok}，实际 ok={result.ok} "
                f"error_type={result.error_type!r} detail={result.error_detail!r}"
            )
            if expect_ok:
                assert set(result.data.keys()) == {"recognition", "duplicate", "answer"}, (
                    f"{name}: data 三键不齐：{sorted(result.data.keys())}"
                )
                assert result.data == BUSINESS, f"{name}: data 内容与假上游不一致"
            assert state.count == 2, f"{name}: 上游应收到 2 次请求，实际 {state.count}"

        # 场景 A：第 1 次残缺 JSON，第 2 次完整 JSON → 打回重试成功
        run_case("A 首次坏→重试成功", [_broken(), _good()], True)
        # 场景 B：两次都残缺 JSON → 补括号兜底救回（本次核心缺口）
        run_case("B 两次坏→补括号救回", [_broken(), _broken()], True)
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if log_handle is not None:
            log_handle.close()
        shutil.rmtree(tmp, ignore_errors=True)
        print("已停止 uvicorn 与假上游，并清理临时目录")

    print("E2E_SERVICE_RETRY_OK")


if __name__ == "__main__":
    main()
