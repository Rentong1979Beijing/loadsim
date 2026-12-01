"""IO 型负载模拟（FR-04）：块级随机写（可选读/混合、直接 IO）。

业务单元 = 固定业务量：**1000 次 4 KiB 随机写操作**（共 3.91 MiB），见
``loadsim.units``。负载量的调节方式是"每秒下发多少个 IO 任务单元"（开环固定速率）。

防句柄泄露：测试文件在任务启动时一次性创建并预分配，之后每个执行线程只打开一次
（``O_DIRECT`` 可用时同样只打开一次），结束时在 ``finally`` 中严格关闭；
不会为每个业务单元 open/close 文件。
"""

import errno
import mmap
import os
import random
import threading
import time

from ..hostinfo import align_bytes
from ..units import IO_UNIT_OPS
from .loop import TIMEOUT, DeadlineExceeded, OpenLoop

_O_BINARY = getattr(os, "O_BINARY", 0)

#: 每处理多少次写操作检查一次截止时间
_CHECK_EVERY = 64

#: 每个执行线程的文件句柄（懒创建，结束时统一关闭）
_LOCAL = threading.local()
_HANDLES = []
_HANDLES_LOCK = threading.Lock()


class BlockFile(object):
    """块级读写封装，支持 O_DIRECT（失败自动降级并标记）。"""

    def __init__(self, path, block_bytes, direct=False):
        self.path = path
        self.block = block_bytes
        self.direct = False
        self.degraded = False
        self.err = None
        flags = os.O_RDWR | os.O_CREAT | _O_BINARY
        if direct and hasattr(os, "O_DIRECT"):
            try:
                self.fd = os.open(path, flags | os.O_DIRECT, 0o600)
                self.direct = True
            except OSError as exc:
                self.err = exc
                self.degraded = True
                self.fd = os.open(path, flags, 0o600)
        else:
            self.degraded = bool(direct)
            self.fd = os.open(path, flags, 0o600)
        self._buf = None
        self._fh = None
        if not hasattr(os, "pread"):
            os.close(self.fd)
            self.fd = -1
            self._fh = open(path, "r+b", buffering=0)
        self.size = 0

    # ---------------------------------------------------------------- helpers
    def _aligned_buf(self):
        if self._buf is None:
            align = align_bytes()
            size = ((self.block + align - 1) // align) * align
            self._buf = mmap.mmap(-1, max(size, align))
        return self._buf

    def preallocate(self, total_bytes):
        self.size = int(total_bytes)
        if hasattr(os, "posix_fallocate") and self.fd >= 0:
            try:
                os.posix_fallocate(self.fd, 0, self.size)
                return
            except OSError:
                pass
        chunk = b"\x00" * (1024 * 1024)
        written = 0
        while written < self.size:
            n = min(len(chunk), self.size - written)
            self.write(written, n)
            written += n

    def read(self, offset, size):
        if self._fh is not None:
            self._fh.seek(offset)
            data = self._fh.read(size)
            return len(data)
        if self.direct:
            buf = self._aligned_buf()
            return os.preadv(self.fd, [buf[:size]], offset)
        return len(os.pread(self.fd, size, offset))

    def write(self, offset, size):
        if self._fh is not None:
            self._fh.seek(offset)
            return self._fh.write(b"\x00" * size)
        if self.direct:
            buf = self._aligned_buf()
            buf.seek(0)
            buf.write(b"\x00" * size)
            return os.pwritev(self.fd, [buf[:size]], offset)
        return os.pwrite(self.fd, b"\x00" * size, offset)

    def fsync(self):
        try:
            os.fsync(self._fh.fileno() if self._fh is not None else self.fd)
        except OSError:
            pass

    def close(self):
        try:
            if self._fh is not None:
                self._fh.close()
            elif self.fd >= 0:
                os.close(self.fd)
        except OSError:
            pass
        if self._buf is not None:
            try:
                self._buf.close()
            except Exception:  # noqa: BLE001
                pass


def _thread_handle(path, block, direct):
    fh = getattr(_LOCAL, "fh", None)
    if fh is None:
        fh = BlockFile(path, block, direct)
        _LOCAL.fh = fh
        with _HANDLES_LOCK:
            _HANDLES.append(fh)
    return fh


def close_handles():
    with _HANDLES_LOCK:
        handles, _HANDLES[:] = list(_HANDLES), []
    for fh in handles:
        try:
            fh.close()
        except Exception:  # noqa: BLE001
            pass


def _err_code(exc):
    if getattr(exc, "errno", None) == errno.EIO:
        return "EIO"
    if getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
        return "RESOURCE_LIMIT_EXCEEDED"
    return "IO_ERROR"


def run(params, ctl, emit, index):
    directory = params["directory"]
    block = max(512, int(params.get("block_kib") or 4) * 1024)
    block = (block // 512) * 512
    direct_io = bool(params.get("direct_io"))
    if direct_io:
        align = align_bytes()
        block = max(align, ((block + align - 1) // align) * align)
    file_bytes = int(params.get("file_bytes") or 0)
    pattern = params.get("pattern", "random")
    read_ratio = float(params.get("read_ratio") or 0.0)
    fsync_ratio = float(params.get("fsync_ratio") or 0.0)
    unit_ops = int(params.get("unit_ops") or 0) or IO_UNIT_OPS
    path = params["file_path"]
    rnd = random.Random((index + 1) * 2654435761)
    state = {"seq_block": 0}
    lock = threading.Lock()

    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        emit.add(time.time(), time.time(), 0, False, 0, 0, "IO_DIR_INVALID")
        emit.flush()
        return

    # 启动时一次性建文件并预分配（之后各线程只 open 一次，不再反复创建）
    try:
        boot = BlockFile(path, block, direct_io)
    except OSError as exc:
        emit.add(time.time(), time.time(), 0, False, 0, 0,
                 "IO_DIR_INVALID" if exc.errno in (errno.EACCES, errno.ENOENT, errno.EROFS)
                 else "TASK_START_FAILED")
        emit.flush()
        return
    nblocks = max(1, file_bytes // block)
    try:
        existing = 0
        try:
            existing = os.path.getsize(path)
        except OSError:
            existing = 0
        if existing < nblocks * block:
            boot.preallocate(nblocks * block)
    except OSError as exc:
        emit.add(time.time(), time.time(), 0, False, 0, 0, _err_code(exc))
        emit.flush()
        return
    finally:
        boot.close()

    def pick():
        with lock:
            if pattern == "sequential":
                idx = state["seq_block"] % nblocks
                state["seq_block"] += 1
            elif pattern == "mixed":
                idx = (state["seq_block"] % nblocks) if rnd.random() < 0.5 else rnd.randrange(nblocks)
                state["seq_block"] += 1
            else:
                idx = rnd.randrange(nblocks)
        return idx * block

    def execute(seq, deadline):
        try:
            fh = _thread_handle(path, block, direct_io)
        except OSError as exc:
            return False, 0, 0, _err_code(exc)
        done = 0
        try:
            for i in range(unit_ops):
                offset = pick()
                if read_ratio > 0 and rnd.random() < read_ratio:
                    fh.read(offset, block)
                else:
                    fh.write(offset, block)
                    if fsync_ratio > 0 and rnd.random() < fsync_ratio:
                        fh.fsync()
                done += 1
                if not (i & (_CHECK_EVERY - 1)) and time.monotonic() > deadline:
                    raise DeadlineExceeded()
        except DeadlineExceeded:
            return False, done * block, done, TIMEOUT
        except OSError as exc:
            return False, done * block, done, _err_code(exc)
        return True, done * block, done, None

    try:
        loop = OpenLoop(ctl, emit, index, execute,
                        threads=int(params.get("threads") or 4),
                        max_in_flight=int(params.get("max_in_flight") or 64),
                        timeout_sec=float(params.get("timeout_ms") or 30000) / 1000.0,
                        name="%s/io#%d" % (params.get("task_id"), index))
        loop.run()
    finally:
        close_handles()


def cleanup_files(directory, run_id=None, keep_recent=0):
    """清理测试文件；keep_recent 用于保留最近创建的 N 个文件。"""
    removed = 0
    freed = 0
    if not directory or not os.path.isdir(directory):
        return removed, freed
    candidates = []
    for name in os.listdir(directory):
        if not (name.startswith("loadsim_") and name.endswith(".dat")):
            continue
        if run_id and run_id not in name:
            continue
        full = os.path.join(directory, name)
        try:
            candidates.append((os.path.getmtime(full), full, os.path.getsize(full)))
        except OSError:
            continue
    candidates.sort(reverse=True)
    for _, full, size in candidates[keep_recent:]:
        try:
            os.remove(full)
            removed += 1
            freed += size
        except OSError:
            pass
    return removed, freed
