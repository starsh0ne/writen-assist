"""真实 API 冒烟：用环境变量 DEEPSEEK_API_KEY 对 test_pic 下 5 张图跑完整识别链路。

运行：.venv/Scripts/python.exe tests/real_api_smoke.py
不输出 API Key；结果只打印题号/题型/识别状态/答案摘要。
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.ai_client import analyze_once, build_request_body, extract_message_content  # noqa: E402


async def main() -> int:
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not key:
        print("NO_KEY")
        return 1

    pic_dir = pathlib.Path(__file__).resolve().parent / "test_pic"
    config = json.loads((pathlib.Path(__file__).resolve().parents[1] / "config.json").read_text(encoding="utf-8"))
    system_prompt = config["system_prompt"]
    base_url = config["api_base_url"]
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")

    print("MODEL:", model, "| BASE:", base_url, "| PROMPT_LEN:", len(system_prompt))

    for image_path in sorted(pic_dir.glob("*.png")):
        b64 = __import__("base64").b64encode(image_path.read_bytes()).decode("ascii")
        body = build_request_body(model, system_prompt, None, b64)
        try:
            result = await analyze_once(
                base_url=base_url, api_key=key, model=model,
                system_prompt=system_prompt, previous_context=None,
                image_b64=b64, timeout=90,
            )
        except Exception as exc:  # pragma: no cover
            print(f"\n[{image_path.name}] EXC {type(exc).__name__}: {str(exc)[:200]}")
            continue

        print(f"\n[{image_path.name}] ok={result.ok} err={result.error_type} detail={result.error_detail[:150]}")
        if result.ok and result.data:
            d = result.data
            rec = d.get("recognition", {})
            ans = d.get("answer", {})
            dup = d.get("duplicate", {})
            print("  recognition_status:", rec.get("recognition_status"))
            print("  question_type     :", rec.get("question_type"))
            print("  screen_number     :", rec.get("screen_number"))
            print("  content           :", str(rec.get("content", ""))[:160].replace("\n", " "))
            print("  options_count     :", len(rec.get("options") or []))
            print("  duplicate         :", dup.get("is_duplicate"), "confidence:", dup.get("confidence"))
            print("  answer            :", str(ans.get("answer", ""))[:200].replace("\n", " "))
            print("  explanation       :", str(ans.get("explanation", ""))[:150].replace("\n", " "))
        else:
            print("  raw(head):", extract_message_content(result.raw)[:300])

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
