"""
文件读写锁（跨平台：Windows msvcrt / POSIX fcntl）
防止多进程/多线程并发写同一文件导致 YAML 损坏
"""
import os
import sys
from contextlib import contextmanager

# 静态分析器在非 Windows 平台会跳过 Windows 分支，反之亦然，这是预期行为
# pylint: disable=possibly-used-before-assignment


@contextmanager
def file_lock(lock_path: str):
    """
    文件锁上下文管理器（保留锁文件不删除，避免 unlink/重建 inode 竞态）

    用法：
        with file_lock("config/config.yaml.lock"):
            with open("config/config.yaml", "w") as f:
                f.write(data)
    """
    lock_dir = os.path.dirname(lock_path)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)

    if sys.platform == "win32":
        import msvcrt

        lock_file = open(lock_path, "a+")
        try:
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            yield
        finally:
            try:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            lock_file.close()
    else:  # pyright: ignore[unreachable]
        import fcntl

        lock_file = open(lock_path, "a+")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_file.close()
