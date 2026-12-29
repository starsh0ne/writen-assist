"""签发密钥 CLI：python -m server.issue_key --label xxx --days 7 --quota 1000 --token-quota 0

明文 key 只在此处打印一次，数据库仅保存 sha256 hash。
"""

from __future__ import annotations

import argparse
from typing import Sequence

from . import auth, store


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="签发本地服务端 license key")
    parser.add_argument("--label", required=True, help="密钥备注，例如 tester-01")
    parser.add_argument("--days", required=True, type=int, help="有效天数")
    parser.add_argument("--quota", required=True, type=int, help="可用调用次数")
    parser.add_argument(
        "--token-quota", type=int, default=0, help="可用 token 数，0 表示不限制"
    )
    args = parser.parse_args(argv)

    plain = auth.issue_key(args.label, args.days, args.quota, args.token_quota)
    row = store.find_by_hash(auth.hash_key(plain))

    print(f"license_key: {plain}")
    print(f"expires_at: {row['expires_at'] if row else 'unknown'}")
    print(f"quota: {args.quota}")
    print(f"token_quota: {args.token_quota}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
