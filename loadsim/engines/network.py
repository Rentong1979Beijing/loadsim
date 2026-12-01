"""网络型负载模拟（FR-05）：HTTP GET 请求-响应。

业务单元 = 固定业务量：**完成 1 次完整的 HTTP GET 请求**（默认请求 8 KiB、响应 32 KiB），
见 ``loadsim.units``。负载量的调节方式是"每秒发出的 HTTP 请求数"（以 100 个为单位）。

实现要点：

- **Keep-Alive 强制复用**：每个执行线程只建立一条 TCP 连接并长期复用，请求之间不断开，
  避免"每请求一条连接"把测试机本地端口耗尽（TIME_WAIT 堆积）。连接异常时才重建。
- **超时由底层强制中断**：每次收发都按 ``request_timeout_ms`` 的剩余时间设置 socket
  超时；超时或异常立即关闭并回收该连接，不会留下挂起的僵尸请求。
- **服务端**用 ``selectors``（Linux 下即 epoll）做非阻塞 HTTP 应答：收到完整请求头立即
  回 32 KiB 响应体，支持 Keep-Alive 与流水线，写缓冲超过上限时暂停读取形成背压。
- 客户端与服务端都只做真实网络收发，不做应用层 sleep；速率完全由令牌桶决定。
"""

import errno
import selectors
import socket
import threading
import time

from ..units import NET_REQUEST_BYTES, NET_RESPONSE_BYTES, NET_UNIT_REQS
from .base import wait_if_paused
from .loop import TIMEOUT, OpenLoop

#: 服务端单连接待写缓冲上限（超过后暂停读取，形成背压）
MAX_WRITE_BUFFER = 4 * 1024 * 1024

#: 单次 recv 大小
RECV_CHUNK = 65536

#: HTTP 响应头模板
RESP_HEAD = ("HTTP/1.1 200 OK\r\n"
             "Server: loadsim\r\n"
             "Content-Type: application/octet-stream\r\n"
             "Content-Length: %d\r\n"
             "Connection: keep-alive\r\n"
             "\r\n")

#: 每个执行线程的连接（Keep-Alive 复用）
_LOCAL = threading.local()


def check_reachable(host, port, protocol="tcp", timeout=2.0):
    """目标可达性检查（FR-05）。返回 (ok, error_code, message)。"""
    proto = (protocol or "tcp").lower()
    try:
        if proto == "tcp":
            with socket.create_connection((host, int(port)), timeout=timeout):
                return True, None, "TCP 端口可达"
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        try:
            sock.sendto(b"loadsim-probe", (host, int(port)))
            try:
                sock.recvfrom(64)
            except socket.timeout:
                return True, None, "UDP 目标未返回响应（不阻断，服务端可能未启动应答）"
            return True, None, "UDP 目标可达"
        finally:
            sock.close()
    except socket.timeout:
        return False, "TARGET_UNREACHABLE", "连接超时：%s:%s 无响应" % (host, port)
    except ConnectionRefusedError:
        return False, "TARGET_UNREACHABLE", "连接被拒绝：%s:%s 无监听" % (host, port)
    except OSError as exc:
        code = "PERMISSION_DENIED" if exc.errno in (errno.EACCES, errno.EPERM) else "TARGET_UNREACHABLE"
        return False, code, "目标不可达：%s" % exc


def build_request(host, port, path="/", request_bytes=NET_REQUEST_BYTES):
    """构造固定大小的 HTTP/1.1 GET 请求（用填充头把请求补到指定字节数）。"""
    head = ("GET %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "User-Agent: loadsim\r\n"
            "Accept: */*\r\n"
            "Connection: keep-alive\r\n"
            "X-Loadsim: 1\r\n" % (path, host, port))
    pad_name = "X-Pad: "
    base = (head + "\r\n").encode("latin-1")
    need = int(request_bytes) - len(base)
    if need <= 0:
        return base[:max(1, int(request_bytes))]
    # 填充头：X-Pad: aaaa....\r\n
    pad_len = max(0, need - len(pad_name) - 2)
    return (head + pad_name + ("a" * pad_len) + "\r\n\r\n").encode("latin-1")


class _HttpConn(object):
    """一条 Keep-Alive 客户端连接。"""

    __slots__ = ("sock", "buf", "host", "port")

    def __init__(self, sock, host, port):
        self.sock = sock
        self.buf = b""
        self.host = host
        self.port = port

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    # -------------------------------------------------------------- 收响应
    def read_response(self, deadline):
        """读取一个完整响应（头 + Content-Length 指定的正文）。"""
        while True:
            idx = self.buf.find(b"\r\n\r\n")
            if idx >= 0:
                break
            if len(self.buf) > 65536:
                raise ValueError("响应头过大")
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise socket.timeout("等待响应超时")
            self.sock.settimeout(min(remain, 5.0))
            data = self.sock.recv(RECV_CHUNK)
            if not data:
                raise ConnectionResetError(errno.ECONNRESET, "对端关闭连接")
            self.buf += data
        head, rest = self.buf[:idx + 4], self.buf[idx + 4:]
        self.buf = b""
        length = 0
        for line in head.split(b"\r\n")[1:]:
            if not line:
                continue
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                try:
                    length = int(value.strip())
                except ValueError:
                    length = 0
        body = rest
        while len(body) < length:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise socket.timeout("读取响应正文超时")
            self.sock.settimeout(min(remain, 5.0))
            data = self.sock.recv(min(RECV_CHUNK, max(1, length - len(body))))
            if not data:
                raise ConnectionResetError(errno.ECONNRESET, "响应正文未收全")
            body += data
        if len(body) > length:
            self.buf = body[length:]
        return head, body[:length]


def _connect(host, port, source, deadline, request_bytes):
    timeout = max(0.05, min(deadline - time.monotonic(), 5.0))
    sock = socket.create_connection((host, int(port)), timeout=timeout, source_address=source)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    return _HttpConn(sock, host, port)


def _client_http(params, ctl, emit, index):
    host = params["host"]
    port = int(params["port"])
    request_bytes = int(params.get("request_bytes") or NET_REQUEST_BYTES)
    # 一个业务单元内包含的 HTTP 请求次数（量值固定，见 loadsim.units.NET_UNIT_REQS）
    unit_reqs = max(1, int(params.get("unit_reqs") or NET_UNIT_REQS))
    request = build_request(host, port, params.get("path") or "/", request_bytes)
    source = None
    binds = params.get("bind_interfaces") or []
    if binds:
        iface = binds[index % len(binds)]
        if iface and not str(host).startswith("127.") and host not in ("localhost", "::1"):
            source = (iface, 0)

    #: 本任务建立过的连接（任务结束时统一关闭，避免线程复用导致句柄残留）
    opened = []
    opened_lock = threading.Lock()

    def execute(seq, deadline):
        conn = getattr(_LOCAL, "conn", None)
        if conn is None:
            try:
                conn = _connect(host, port, source, deadline, request_bytes)
            except socket.timeout:
                return False, 0, 1, TIMEOUT
            except OSError:
                return False, 0, 1, "TARGET_UNREACHABLE"
            _LOCAL.conn = conn
            with opened_lock:
                opened.append(conn)
        sent = 0
        done = 0
        try:
            for _ in range(unit_reqs):
                # 1) 发送完整请求（Keep-Alive 连接复用，不发 Connection: close）
                remain = deadline - time.monotonic()
                if remain <= 0:
                    raise socket.timeout("发送前已超时")
                conn.sock.settimeout(min(remain, 5.0))
                conn.sock.sendall(request)
                sent += len(request)
                # 2) 读取完整响应
                head, body = conn.read_response(deadline)
                sent += len(head) + len(body)
                done += 1
        except socket.timeout:
            conn.close()
            _LOCAL.conn = None
            return False, sent, done, TIMEOUT
        except (ConnectionResetError, BrokenPipeError, ValueError, OSError):
            conn.close()
            _LOCAL.conn = None
            return False, sent, done, "NET_ERROR"
        return True, sent, done, None

    try:
        loop = OpenLoop(ctl, emit, index, execute,
                        threads=int(params.get("threads") or 4),
                        max_in_flight=int(params.get("max_in_flight") or 128),
                        timeout_sec=float(params.get("timeout_ms") or 10000) / 1000.0,
                        name="%s/http#%d" % (params.get("task_id"), index))
        loop.run()
    finally:
        with opened_lock:
            conns, opened[:] = list(opened), []
        for conn in conns:
            conn.close()
        _LOCAL.conn = None


class _ServerConn(object):
    """服务端一条 Keep-Alive 连接的状态。"""

    __slots__ = ("sock", "inbuf", "outbuf", "pending", "closed", "t_req")

    def __init__(self, sock):
        self.sock = sock
        self.inbuf = b""
        self.outbuf = bytearray()
        self.pending = 0        # 已收全请求、尚未写完响应的条数
        self.closed = False
        self.t_req = 0.0


def _server_http(params, ctl, emit, index):
    host = params.get("bind_host") or "0.0.0.0"
    port = int(params["port"])
    resp_body = int(params.get("response_bytes") or NET_RESPONSE_BYTES)
    head = (RESP_HEAD % resp_body).encode("latin-1")
    body = b"L" * resp_body
    payload = head + body
    # 服务端与客户端同口径：每完整应答 unit_reqs 次请求记为一个业务单元
    unit_reqs = max(1, int(params.get("unit_reqs") or NET_UNIT_REQS))
    batch = {"n": 0, "t0": 0.0, "last": 0.0, "bytes": 0}

    def flush_unit(now_mono):
        """把当前批次记为一个业务单元（批次不足时按实际条数记录）。"""
        if batch["n"] <= 0:
            return
        dur = max(0.0, now_mono - (batch["t0"] or now_mono))
        emit.add(time.time() - dur, time.time(), dur * 1e6, True,
                 batch["bytes"], batch["n"], None)
        batch["n"] = 0
        batch["t0"] = 0.0
        batch["bytes"] = 0

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((host, port))
        srv.listen(512)
    except OSError as exc:
        emit.add(time.time(), time.time(), 0, False, 0, 0,
                 "PERMISSION_DENIED" if exc.errno in (errno.EACCES, errno.EADDRINUSE)
                 else "TASK_START_FAILED")
        emit.flush()
        srv.close()
        return
    srv.setblocking(False)
    sel = selectors.DefaultSelector()
    sel.register(srv, selectors.EVENT_READ, None)
    conns = {}

    def close(conn):
        if conn.closed:
            return
        conn.closed = True
        try:
            sel.unregister(conn.sock)
        except (KeyError, ValueError, OSError):
            pass
        try:
            conn.sock.close()
        except OSError:
            pass
        conns.pop(conn.sock, None)

    while not ctl.stop.is_set():
        wait_if_paused(ctl)
        try:
            events = sel.select(timeout=0.05)
        except OSError:
            break
        # 低速率下批次可能长时间凑不满：空闲 3 秒就把已应答的部分先记为单元，
        # 使界面仍能看到“平均完成耗时 / 实时吞吐”，不会长时间没有数据
        if batch["n"] > 0 and (time.monotonic() - batch["last"]) >= 3.0:
            flush_unit(time.monotonic())
        for key, mask in events:
            if key.fileobj is srv:
                while True:
                    try:
                        conn_sock, _ = srv.accept()
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    conn_sock.setblocking(False)
                    try:
                        conn_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                    conn = _ServerConn(conn_sock)
                    conns[conn_sock] = conn
                    sel.register(conn_sock, selectors.EVENT_READ, conn)
                continue

            conn = key.data
            if mask & selectors.EVENT_READ:
                try:
                    data = conn.sock.recv(RECV_CHUNK)
                except BlockingIOError:
                    data = b""
                except OSError:
                    close(conn)
                    continue
                if not data:
                    close(conn)
                    continue
                conn.inbuf += data
                # 解析可能一次到达多个请求（Keep-Alive / 流水线）
                while True:
                    idx = conn.inbuf.find(b"\r\n\r\n")
                    if idx < 0:
                        if len(conn.inbuf) > 65536:
                            close(conn)
                        break
                    conn.inbuf = conn.inbuf[idx + 4:]
                    conn.pending += 1
                    conn.outbuf += payload
                    if conn.t_req == 0.0:
                        conn.t_req = time.monotonic()
                    if len(conn.outbuf) >= MAX_WRITE_BUFFER:
                        break
            if not conn.closed and conn.outbuf:
                try:
                    sent = conn.sock.send(conn.outbuf)
                    del conn.outbuf[:sent]
                except BlockingIOError:
                    pass
                except OSError:
                    close(conn)
                    continue
            if conn.closed:
                continue
            # 写完一条响应记一个业务单元（单条响应的完成时间）
            if not conn.outbuf and conn.pending > 0:
                now = time.monotonic()
                dur = max(0.0, now - (conn.t_req or now))
                count = conn.pending
                conn.pending = 0
                conn.t_req = 0.0
                per = dur / float(count)
                for _ in range(count):
                    if batch["n"] <= 0:
                        batch["t0"] = now - per
                    batch["n"] += 1
                    batch["bytes"] += len(payload)
                    batch["last"] = now
                    if batch["n"] >= unit_reqs:
                        flush_unit(now)
            want = 0
            if len(conn.outbuf) < MAX_WRITE_BUFFER:
                want |= selectors.EVENT_READ
            if conn.outbuf:
                want |= selectors.EVENT_WRITE
            if want:
                try:
                    sel.modify(conn.sock, want, conn)
                except (KeyError, ValueError, OSError):
                    close(conn)

    flush_unit(time.monotonic())
    for conn in list(conns.values()):
        conn.closed = True
        try:
            conn.sock.close()
        except OSError:
            pass
    conns.clear()
    try:
        sel.unregister(srv)
    except (KeyError, ValueError, OSError):
        pass
    sel.close()
    srv.close()
    emit.flush()
    # 服务端不设目标速率，仍按同一接口上报统计（用于界面显示在途/丢弃）
    try:
        emit.stat({"issued": 0, "dropped": 0, "timeout": 0, "completed": 0,
                   "failed": 0, "inflight": 0, "peak_inflight": 0, "rate": 0.0,
                   "queue": 0, "max_in_flight": 0})
    except Exception:  # noqa: BLE001
        pass


def run(params, ctl, emit, index):
    role = params.get("role", "client")
    if role == "server":
        _server_http(params, ctl, emit, index)
        return
    _client_http(params, ctl, emit, index)
