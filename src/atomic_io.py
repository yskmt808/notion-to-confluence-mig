"""
Windows Defender・検索インデクサー・一時的ファイルロック競合 (WinError 5 / 32) に耐性のある
アトミックファイル置換・書き込みヘルパーモジュール。
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import random
import tempfile
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)


def is_retryable_write_error(exc: BaseException) -> bool:
    """Windows Defender / クラウド同期 (WinError 5, 32) や一時的ファイルロック競合か判定する。"""
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, "winerror", None)
    if winerr in (5, 32):
        return True
    err_no = getattr(exc, "errno", None)
    if err_no in (errno.EACCES, errno.EPERM, errno.EBUSY):
        return True
    return False


def _file_matches_sha1(path: str, expected_sha1: bytes) -> bool:
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.digest() == expected_sha1
    except OSError:
        return False


def replace_file_with_retry(
    src_path: str,
    dst_path: str,
    *,
    max_retries: int = 8,
    base_delay: float = 0.1,
    max_delay: float = 2.0,
    verify_dst_fn: Optional[Callable[[str], bool]] = None,
    replace_fn: Optional[Callable[[str, str], None]] = None,
) -> None:
    """os.replace(src_path, dst_path) を WinError 5 / 32 等の一時的ロック競合に対してリトライ付きで実行する。

    replace 途中で WinError 5 が発生しつつ src_path が既に消滅し、dst_path が期待内容で
    置換済みであることを verify_dst_fn で確認できた場合は、置換完了とみなして正常復帰する。
    """
    do_replace = replace_fn or os.replace
    attempts = max(0, int(max_retries)) + 1
    for attempt in range(attempts):
        try:
            do_replace(src_path, dst_path)
            return
        except Exception as e:
            src_exists = os.path.exists(src_path)
            dst_exists = os.path.exists(dst_path)
            if is_retryable_write_error(e) and not src_exists and dst_exists:
                if verify_dst_fn is not None:
                    try:
                        if verify_dst_fn(dst_path):
                            logger.warning(
                                f"os.replace raised {e} on [{dst_path}], "
                                f"but tmp file is gone and destination matches written content; treating as succeeded."
                            )
                            return
                    except Exception:
                        pass
            if is_retryable_write_error(e) and src_exists and attempt < attempts - 1:
                delay = min(max_delay, base_delay * (2 ** min(attempt, 5))) + random.uniform(0.0, base_delay * 0.5)
                logger.warning(
                    f"Transient file lock on replace [{dst_path}] "
                    f"(attempt {attempt + 1}/{attempts}), retrying in {delay:.2f}s: {e}"
                )
                if delay > 0:
                    time.sleep(delay)
                continue
            raise


def atomic_write_text(
    path: str,
    content: str,
    *,
    prefix: str = ".tmp_",
    suffix: str = ".tmp",
    encoding: str = "utf-8",
    chmod_mode: Optional[int] = 0o600,
    max_retries: int = 8,
    base_delay: float = 0.1,
    max_delay: float = 2.0,
    max_write_attempts: int = 2,
) -> None:
    """一時ファイルへ書き込んだ後、リトライ付きでアトミック置換を行う。

    置換時に一時ファイルが消失しつつ置換先が未更新だった場合も、一時ファイル再生成からリトライする。
    """
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    expected_sha1: Optional[bytes] = None

    def _verify_dst(dst: str) -> bool:
        nonlocal expected_sha1
        if expected_sha1 is None:
            expected_sha1 = hashlib.sha1(content.encode(encoding)).digest()
        return _file_matches_sha1(dst, expected_sha1)

    total_write_attempts = max(1, int(max_write_attempts))
    for write_attempt in range(total_write_attempts):
        fd, tmp_path = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=parent or ".")
        try:
            with os.fdopen(fd, "w", encoding=encoding, buffering=1024 * 1024) as f:
                f.write(content)
            replace_file_with_retry(
                tmp_path,
                path,
                max_retries=max_retries,
                base_delay=base_delay,
                max_delay=max_delay,
                verify_dst_fn=_verify_dst,
            )
            if chmod_mode is not None and os.name != "nt":
                try:
                    os.chmod(path, chmod_mode)
                except Exception:
                    pass
            return
        except Exception as e:
            tmp_still_exists = os.path.exists(tmp_path)
            if tmp_still_exists:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            if (
                not tmp_still_exists
                and (isinstance(e, FileNotFoundError) or is_retryable_write_error(e))
                and write_attempt < total_write_attempts - 1
            ):
                logger.warning(
                    f"Temp file vanished during atomic write to [{path}] "
                    f"(write_attempt {write_attempt + 1}/{total_write_attempts}), rewriting: {e}"
                )
                time.sleep(base_delay)
                continue
            raise
