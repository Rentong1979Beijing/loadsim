"""内存型负载模拟（FR-03）：对固定大小的连续内存块做完整顺序读写遍历。

业务单元 = 固定业务量：**对 100 MiB 连续内存块执行 8 次完整顺序遍历**（每遍先整块写
一遍、再整块读一遍，读写合计约 1.6 GiB 访存量），见 ``loadsim.units``。
负载量的调节方式是"每秒发起多少个遍历任务"（开环固定速率）。

防 OOM：每个执行线程只申请一次缓冲区并循环复用，绝不为每个业务单元新建内存；
在途上限 ``max_in_flight`` 与线程数共同约束了峰值内存（线程数 × 100 MiB）。
"""

import threading
import time

from ..units import MEMORY_UNIT_BLOCK_BYTES, MEMORY_UNIT_PASSES
from .loop import TIMEOUT, DeadlineExceeded, OpenLoop

#: 每个执行线程的本地工作区（首次使用时申请，之后复用）
_LOCAL = threading.local()

#: 遍历过程中每处理多少块检查一次截止时间
_CHECK_EVERY = 64


def _buffer(block, total_bytes):
    buf = getattr(_LOCAL, "buf", None)
    if buf is None or len(buf) != total_bytes:
        buf = bytearray(total_bytes)
        _LOCAL.buf = buf
    view = getattr(_LOCAL, "view", None)
    if view is None or view.obj is not buf:
        view = memoryview(buf)
        _LOCAL.view = view
        _LOCAL.scratch = bytearray(block)
        _LOCAL.fill = bytes(block)
    return buf, view, _LOCAL.scratch, _LOCAL.fill


def run(params, ctl, emit, index):
    block = max(4096, int(params.get("block_kib") or 64) * 1024)
    passes = max(1, int(params.get("passes") or MEMORY_UNIT_PASSES))
    traffic_bytes = int(params.get("unit_bytes") or 0) or MEMORY_UNIT_BLOCK_BYTES * passes * 2
    # 业务单元的"连续内存块"大小：由访存总量 / 遍历遍数折算，默认 100 MiB，按块大小对齐
    total_bytes = max(block, (traffic_bytes // 2 // passes // block) * block)
    nblocks = max(1, total_bytes // block)

    def execute(seq, deadline):
        try:
            _buf, view, scratch, fill = _buffer(block, total_bytes)
        except MemoryError:
            return False, 0, 0, "RESOURCE_LIMIT_EXCEEDED"
        try:
            for _r in range(passes):
                # 1) 整块写一遍（真实写内存）
                for i in range(nblocks):
                    off = i * block
                    view[off:off + block] = fill
                    if not (i & (_CHECK_EVERY - 1)) and time.monotonic() > deadline:
                        raise DeadlineExceeded()
                # 2) 整块读一遍（真实读内存，拷到 scratch 保证不被优化掉）
                for i in range(nblocks):
                    off = i * block
                    scratch[:] = view[off:off + block]
                    if not (i & (_CHECK_EVERY - 1)) and time.monotonic() > deadline:
                        raise DeadlineExceeded()
        except DeadlineExceeded:
            return False, 0, nblocks, TIMEOUT
        except Exception as exc:  # noqa: BLE001
            return False, 0, nblocks, getattr(exc, "code", None) or "EXEC_ERROR"
        return True, total_bytes * 2 * passes, nblocks * passes, None

    loop = OpenLoop(ctl, emit, index, execute,
                    threads=int(params.get("threads") or 2),
                    max_in_flight=int(params.get("max_in_flight") or 16),
                    timeout_sec=float(params.get("timeout_ms") or 30000) / 1000.0,
                    name="%s/memory#%d" % (params.get("task_id"), index))
    loop.run()


def probe_allocatable():
    """自检用：尝试申请并触达 32 MiB，验证内存访问能力。"""
    try:
        buf = bytearray(32 * 1024 * 1024)
        buf[0] = 1
        buf[-1] = 1
        del buf
        return True
    except MemoryError:
        return False


def rss_mib(pid):
    from ..collector import process_rss_mib

    return process_rss_mib(pid)
