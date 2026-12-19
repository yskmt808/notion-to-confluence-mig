"""
ネットワーク層の一時的な DNS 名前解決エラー（getaddrinfo failed 等）に対する
共通の回復待機・リトライヘルパー。
"""

from __future__ import annotations

import logging
import os
import socket
import time
from typing import Any, Callable, List, Optional, Set

logger = logging.getLogger(__name__)

_DNS_ERROR_MARKERS = (
    "getaddrinfo",
    "nameresolutionerror",
    "gaierror",
    "temporary failure in name resolution",
    "failed to resolve",
    "nodename nor servname provided",
    "name or service not known",
)


def is_dns_resolution_error(exc: Optional[BaseException]) -> bool:
    """例外および原因チェーンに DNS 名前解決失敗（getaddrinfo failed 等）が含まれるか判定する。"""
    if exc is None:
        return False
    stack: List[Any] = [exc]
    seen: Set[int] = set()
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, socket.gaierror):
            return True
        name_low = type(cur).__name__.lower()
        msg_low = str(cur).lower()
        if any(m in name_low or m in msg_low for m in _DNS_ERROR_MARKERS):
            return True
        if isinstance(cur, BaseException):
            stack.append(getattr(cur, "__cause__", None))
            stack.append(getattr(cur, "__context__", None))
            for arg in getattr(cur, "args", ()) or ():
                if isinstance(arg, (BaseException, str)):
                    stack.append(arg)
        elif isinstance(cur, str):
            if any(m in cur.lower() for m in _DNS_ERROR_MARKERS):
                return True
    return False


def sleep_cancelable(
    seconds: float,
    cancel_manager: Optional[Any] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> None:
    """中断フラグ（cancel_manager）を1秒刻みで確認しながら待機する。"""
    sleeper = sleep_fn or time.sleep
    rem = max(0.0, float(seconds))
    if cancel_manager is None:
        if rem > 0:
            sleeper(rem)
        return
    while rem > 0:
        cancel_manager.check_cancelled()
        step = min(1.0, rem)
        sleeper(step)
        rem -= step
    cancel_manager.check_cancelled()


def execute_with_dns_recovery(
    req_fn: Callable[[], Any],
    *,
    action_desc: str = "",
    cancel_manager: Optional[Any] = None,
    on_dns_error: Optional[Callable[[], None]] = None,
    max_wait_sec: Optional[float] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    monotonic_fn: Optional[Callable[[], float]] = None,
    logger_obj: Optional[logging.Logger] = None,
) -> Any:
    """
    HTTP/API 呼び出しで DNS 名前解決エラー（getaddrinfo failed 等）が発生した場合、
    通常リトライ回数を消費せず回復まで待機を継続してから再実行する。
    """
    if max_wait_sec is None:
        raw_cap = (os.environ.get("NOTION_MIG_DNS_MAX_WAIT_SEC") or "").strip()
        try:
            eff_max_wait = max(0.0, float(raw_cap)) if raw_cap else 0.0
        except ValueError:
            eff_max_wait = 0.0
    else:
        eff_max_wait = max(0.0, float(max_wait_sec))

    mono = monotonic_fn or time.monotonic
    log = logger_obj or logger
    dns_attempt = 0
    total_waited = 0.0
    started_at = mono()
    desc = action_desc or "API"

    while True:
        if cancel_manager is not None:
            cancel_manager.check_cancelled()
        try:
            res = req_fn()
            if dns_attempt > 0:
                log.info(
                    f"[DNS-RECOVERED] {desc}: DNS名前解決が回復したため処理を再開しました "
                    f"(待機回数={dns_attempt}回, 累計待機={total_waited:.0f}s)"
                )
            return res
        except Exception as exc:
            if not is_dns_resolution_error(exc):
                raise
            if on_dns_error is not None:
                try:
                    on_dns_error()
                except Exception:
                    pass
            wait_s = min(30.0, 5.0 * (2 ** min(dns_attempt, 3)))
            elapsed = max(total_waited, mono() - started_at)
            if eff_max_wait > 0.0 and elapsed >= eff_max_wait:
                log.error(
                    f"[DNS-TIMEOUT] {desc}: DNS名前解決エラーの待機上限 ({eff_max_wait:.0f}s) に達しました: {exc}"
                )
                raise
            log.warning(
                f"[DNS-WAIT] {desc}: DNS名前解決エラーのため状況回復待ちを継続します "
                f"({wait_s:.0f}秒後に再試行, 待機回数={dns_attempt + 1}, 累計={elapsed:.0f}s): {exc}"
            )
            sleep_cancelable(wait_s, cancel_manager=cancel_manager, sleep_fn=sleep_fn)
            total_waited += wait_s
            dns_attempt += 1
