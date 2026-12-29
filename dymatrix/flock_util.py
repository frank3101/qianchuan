# -*- coding: utf-8 -*-
"""跨进程文件锁（并发发布用）。

Linux 容器里用 fcntl.flock 独占锁；每个线程/进程各自 open 同一个锁文件，
互斥粒度到「文件」。没有 fcntl 的平台（本地 Windows 测试）退化为进程内锁。
"""
import os
import threading
import time
from contextlib import contextmanager

try:
    import fcntl
except Exception:  # pragma: no cover - Windows 本地测试
    fcntl = None

_TLOCK = threading.Lock()


@contextmanager
def file_lock(path, timeout=600, poll=0.2):
    """独占锁上下文。超时抛 TimeoutError，避免死等。"""
    if fcntl is None:
        # 本地 Windows 测试：没有 fcntl，用进程内锁（生产 Linux 走下面的 flock）
        if not _TLOCK.acquire(timeout=timeout):
            raise TimeoutError(f"等待文件锁超时({timeout}s): {path}")
        try:
            yield
        finally:
            _TLOCK.release()
        return
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, "a+")
    t0 = time.time()
    locked = False
    try:
        while True:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except (IOError, OSError):
                if time.time() - t0 > timeout:
                    raise TimeoutError(f"等待文件锁超时({timeout}s): {path}")
                time.sleep(poll)
        yield
    finally:
        if locked:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        try:
            f.close()
        except Exception:
            pass
