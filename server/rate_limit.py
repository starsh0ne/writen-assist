"""FR-03 单进程内存限流器：每租户并发、每租户令牌桶速率、全局并发。

设计约定：
  * 状态仅驻留单进程内存，不引入 Redis，也不要求多 worker 共享；
  * 用 asyncio.Lock 保证「检查 + 占用」原子性，另外用 threading.Lock 兜底
    多事件循环（如测试里多个 TestClient 线程）并发访问同一实例；
  * 429 时不消耗令牌、不占用并发槽；放行时消耗 1 令牌并增加两级并发计数；
  * 阈值默认从 server.config 动态读取，构造时也可显式传入以固定阈值。
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
import weakref
from dataclasses import dataclass

from . import config

REASON_TENANT_CONCURRENCY = "tenant_concurrency"
REASON_TENANT_RATE = "tenant_rate"
REASON_GLOBAL_CONCURRENCY = "global_concurrency"

# C5：_tenants 惰性淘汰阈值（秒）与触发全量 sweep 的容量上限。
IDLE_EVICTION_SECONDS = 3600.0
MAX_TENANT_STATES = 10000


@dataclass(frozen=True)
class RateLimitDecision:
    """一次 acquire 的判定结果；retry_after 仅在 allowed=False 时有意义（秒，>=1）。"""

    allowed: bool
    retry_after: int = 0
    reason: str = ""


@dataclass
class _TenantState:
    """单租户令牌桶与 in-flight 计数。"""

    tokens: float
    updated_at: float
    inflight: int = 0


class RateLimiter:
    """单进程内存限流器。"""

    def __init__(
        self,
        *,
        tenant_max_concurrency: int | None = None,
        tenant_rate_per_sec: float | None = None,
        tenant_burst: int | None = None,
        global_max_concurrency: int | None = None,
    ) -> None:
        # 显式阈值优先；None 表示每次 acquire 动态读取配置（便于测试 monkeypatch）。
        self._tenant_max_concurrency = tenant_max_concurrency
        self._tenant_rate_per_sec = tenant_rate_per_sec
        self._tenant_burst = tenant_burst
        self._global_max_concurrency = global_max_concurrency
        self._state_lock = threading.Lock()
        # 按运行中的事件循环复用 asyncio.Lock，避免多循环测试出现锁绑定冲突。
        self._loop_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Lock
        ] = weakref.WeakKeyDictionary()
        self._tenants: dict[str, _TenantState] = {}
        self._global_inflight = 0

    def _async_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._state_lock:
            lock = self._loop_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._loop_locks[loop] = lock
            return lock

    def _limits(self) -> tuple[int, float, int, int]:
        return (
            self._tenant_max_concurrency
            if self._tenant_max_concurrency is not None
            else config.get_tenant_max_concurrency(),
            self._tenant_rate_per_sec
            if self._tenant_rate_per_sec is not None
            else config.get_tenant_rate_per_sec(),
            self._tenant_burst
            if self._tenant_burst is not None
            else config.get_tenant_burst(),
            self._global_max_concurrency
            if self._global_max_concurrency is not None
            else config.get_global_max_concurrency(),
        )

    def _evict_idle_tenants(self, key_hash: str, now: float) -> None:
        """C5：惰性淘汰 inflight == 0 且空闲超过 IDLE_EVICTION_SECONDS 的租户状态。

        常规路径只检查本次 key_hash（O(1)）；_tenants 超过 MAX_TENANT_STATES 时
        做一次全量 sweep。任何 inflight > 0 的租户都不会被淘汰，避免破坏并发计数。
        调用方须持有 _state_lock。
        """
        if len(self._tenants) > MAX_TENANT_STATES:
            stale = [
                tenant
                for tenant, state in self._tenants.items()
                if state.inflight == 0 and now - state.updated_at > IDLE_EVICTION_SECONDS
            ]
            for tenant in stale:
                del self._tenants[tenant]
            return
        state = self._tenants.get(key_hash)
        if (
            state is not None
            and state.inflight == 0
            and now - state.updated_at > IDLE_EVICTION_SECONDS
        ):
            del self._tenants[key_hash]

    async def acquire(self, key_hash: str) -> RateLimitDecision:
        """原子检查三维度；允许则扣 1 令牌并占用租户与全局并发槽。"""
        async with self._async_lock():
            with self._state_lock:
                tenant_max, rate, burst, global_max = self._limits()
                now = time.monotonic()
                self._evict_idle_tenants(key_hash, now)
                state = self._tenants.get(key_hash)
                if state is None:
                    state = _TenantState(tokens=float(burst), updated_at=now)
                    self._tenants[key_hash] = state
                else:
                    elapsed = max(0.0, now - state.updated_at)
                    state.tokens = min(float(burst), state.tokens + elapsed * rate)
                    state.updated_at = now

                # 并发维度优先检查：429 不消耗令牌，也不占用槽位。
                if state.inflight >= tenant_max:
                    return RateLimitDecision(False, 1, REASON_TENANT_CONCURRENCY)
                if self._global_inflight >= global_max:
                    return RateLimitDecision(False, 1, REASON_GLOBAL_CONCURRENCY)

                # 令牌桶：需要至少 1 个令牌；retry_after 取距离下一个令牌的向上取整秒数。
                if state.tokens + 1e-9 < 1.0:
                    seconds = max(0.0, (1.0 - state.tokens) / rate)
                    retry_after = max(1, math.ceil(seconds - 1e-9))
                    return RateLimitDecision(False, retry_after, REASON_TENANT_RATE)

                state.tokens -= 1.0
                state.inflight += 1
                self._global_inflight += 1
                return RateLimitDecision(True, 0, "")

    def release(self, key_hash: str) -> None:
        """释放一次成功 acquire 占用的并发槽；幂等安全，计数不会低于 0。"""
        with self._state_lock:
            state = self._tenants.get(key_hash)
            if state is not None:
                state.inflight = max(0, state.inflight - 1)
            self._global_inflight = max(0, self._global_inflight - 1)

    def reset(self) -> None:
        """清空全部内存状态，便于测试隔离。"""
        with self._state_lock:
            self._tenants.clear()
            self._global_inflight = 0
