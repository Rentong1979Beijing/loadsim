"""HTTPS / TLS 支持：自签名证书的生成、解析与运行参数计算。

内网部署时浏览器访问 ``http://<IP>:8088/`` 会在地址栏提示“您与此网站之间建立
的连接不安全”，并在口令输入框给出风险告警（部分安全加固的浏览器会直接拦截
口令提交）。把 Web UI 与 REST 接口切到 HTTPS 即可彻底消除该提示：

* 模块负责生成**自签名服务器证书**（SAN 覆盖本机回环、主机名与全部局域网 IP）；
  证书带有 ``CA:TRUE`` + ``keyCertSign``，导入到“受信任的根证书颁发机构”后，
  Chrome / Edge / Firefox 均不再告警，且可用于任意数量的内网终端。
* ``settings()`` 把 ``api.tls*`` 配置收敛成监听参数（证书、私钥、TLS 端口、
  HTTP→HTTPS 跳转策略）。
* ``describe()`` 解析证书的 SAN 与有效期，供 ``loadsim tls info``、启动自检与
  Web 界面展示。

默认落盘位置：``<data_dir>/tls/server.crt`` 与 ``server.key``（私钥 0600）。
证书生成优先调用系统 ``openssl`` 命令行（RHEL/CentOS/麒麟/统信均自带）。
"""

import ipaddress
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import time

from .errors import ErrorCode, LoadsimError

DEFAULT_TLS_PORT = 8443
CERT_NAME = "server.crt"
KEY_NAME = "server.key"
CERT_DAYS = 3650
# 通用名（CN）只用于展示，现代浏览器一律校验 SAN
COMMON_NAME = "loadsim"


# --------------------------------------------------------------------- 配置
def _api_cfg(base):
    return (base or {}).get("api") or {}


def _truthy(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("", "0", "false", "no", "off", "none")


def cert_dir(base):
    api = _api_cfg(base)
    if api.get("tls_dir"):
        return str(api["tls_dir"])
    return os.path.join(str((base or {}).get("data_dir") or "."), "tls")


def paths(base):
    """返回 (证书路径, 私钥路径)，未显式配置时落在 <data_dir>/tls 下。"""
    api = _api_cfg(base)
    folder = cert_dir(base)
    cert = str(api.get("tls_cert") or os.path.join(folder, CERT_NAME))
    key = str(api.get("tls_key") or os.path.join(folder, KEY_NAME))
    return cert, key


def files_ready(base):
    cert, key = paths(base)
    return os.path.isfile(cert) and os.path.isfile(key)


def enabled(base):
    """是否启用 HTTPS。

    显式 ``api.tls: true`` 或 ``api.tls: false`` 优先；未配置时只要证书文件存在
    就自动启用（升级安装后无需改配置即可生效）。
    """
    api = _api_cfg(base)
    flag = api.get("tls")
    if flag is None:
        return files_ready(base)
    if not _truthy(flag):
        return False
    return files_ready(base)


def settings(base):
    """返回 TLS 监听参数；未启用或证书缺失时返回 None（自动回退 HTTP）。"""
    api = _api_cfg(base)
    cert, key = paths(base)
    ready = os.path.isfile(cert) and os.path.isfile(key)
    flag = api.get("tls")
    on = _truthy(flag) if flag is not None else ready
    if not on or not ready:
        return None
    redirect = api.get("tls_redirect")
    if redirect is None:
        # 默认不强制跳转：证书尚未导入信任列表时，浏览器会对 HTTPS 显示“证书不受信任”
        # 拦截页，直接跳转反而更难操作。首访留在 HTTP 上按页面提示安装证书即可。
        redirect = "off"
    if isinstance(redirect, bool):
        redirect = "always" if redirect else "off"
    redirect = str(redirect).strip().lower()
    if redirect in ("0", "false", "no", "none", ""):
        redirect = "off"
    if redirect not in ("off", "browser", "always"):
        redirect = "browser"
    port = int(api.get("tls_port") or DEFAULT_TLS_PORT)
    return {
        "enabled": True,
        "cert": cert,
        "key": key,
        "port": port,
        "redirect": redirect,
    }


def local_hosts(base=None):
    """证书 SAN 需要覆盖的名称/IP：回环、主机名、全部局域网 IPv4。"""
    from .util import lan_ipv4_addresses

    # 主机名放最前（决定证书 CN，便于用户辨认），回环与 IP 随后
    names = []
    try:
        host = socket.gethostname()
    except OSError:
        host = ""
    if host:
        names.append(host)
        short = host.split(".")[0]
        if short and short not in names:
            names.append(short)
    for item in ("localhost", "127.0.0.1", "::1"):
        if item not in names:
            names.append(item)
    for ip in lan_ipv4_addresses():
        if ip not in names:
            names.append(ip)
    if base:
        api = _api_cfg(base)
        fixed = str(api.get("tls_hosts") or "")
        for item in fixed.replace(";", ",").split(","):
            item = item.strip()
            if item and item not in names:
                names.append(item)
        listen = str(api.get("host") or "")
        if listen and listen not in ("0.0.0.0", "::", "*") and listen not in names:
            names.append(listen)
    # 去重并保序（按规范化后的写法判重）
    out, seen = [], set()
    for item in names:
        key = _norm_name(item)
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out


# --------------------------------------------------------------------- 解析
def _split_alts(info):
    """把 _test_decode_cert 的 subjectAltName 拆成 (dns 列表, ip 列表)。"""
    dns, ips = [], []
    for kind, value in info.get("subjectAltName") or ():
        if kind == "DNS":
            dns.append(str(value))
        elif kind == "IP Address":
            ips.append(str(value))
    return dns, ips


def _flatten(name_seq):
    """把 _test_decode_cert 的 subject/issuer 结构展平成 {字段: 值}。

    形如 ``((('commonName', 'localhost'),), (('countryName', 'CN'),))``。
    """
    out = {}
    for rdn in name_seq or ():
        pairs = rdn if isinstance(rdn, (tuple, list)) else (rdn,)
        for pair in pairs:
            try:
                key, value = pair
            except (TypeError, ValueError):
                continue
            out[str(key)] = str(value)
    return out


def describe(cert_path):
    """解析证书；无法解析时返回 None。"""
    if not cert_path or not os.path.isfile(cert_path):
        return None
    try:
        info = ssl._ssl._test_decode_cert(cert_path)          # noqa: SLF001
    except Exception:                                         # noqa: BLE001
        return None
    dns, ips = _split_alts(info)
    subject = _flatten(info.get("subject"))
    issuer = _flatten(info.get("issuer"))
    not_after = info.get("notAfter") or ""
    try:
        not_after_ts = int(ssl.cert_time_to_seconds(not_after))
    except (ValueError, TypeError):
        not_after_ts = 0
    try:
        not_before_ts = int(ssl.cert_time_to_seconds(info.get("notBefore") or ""))
    except (ValueError, TypeError):
        not_before_ts = 0
    return {
        "path": cert_path,
        "subject": subject.get("commonName", ""),
        "issuer": issuer.get("commonName", "") or issuer.get("organizationName", ""),
        "dns": dns,
        "ips": ips,
        "alt_names": dns + ips,
        "not_before": not_before_ts,
        "not_after": not_after_ts,
        "self_signed": (subject == issuer),
        "fingerprint": fingerprint(cert_path),
    }


def fingerprint(cert_path):
    """证书 DER 的 SHA-256（冒号分隔的十六进制），用于向用户核对。"""
    import hashlib

    try:
        with open(cert_path, "rb") as fh:
            raw = fh.read()
        der = ssl.PEM_cert_to_DER_cert(raw.decode("ascii", "ignore"))
        digest = hashlib.sha256(der).hexdigest().upper()
    except Exception:                                         # noqa: BLE001
        return ""
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _norm_name(value):
    """统一名称/IP 写法（``::1`` 与 ``0:0:0:0:0:0:0:1`` 视为同一个地址）。"""
    text = str(value or "").strip().lower()
    try:
        return str(ipaddress.ip_address(text.split("%")[0]))
    except ValueError:
        return text


def covers(info, hosts):
    """证书 SAN 是否覆盖全部给定名称/IP。"""
    if not info:
        return False
    have = set(_norm_name(x) for x in (info.get("dns") or []))
    have.update(_norm_name(x) for x in (info.get("ips") or []))
    for item in hosts or []:
        if _norm_name(item) not in have:
            return False
    return True


def expired(info, margin_sec=7 * 86400):
    if not info or not info.get("not_after"):
        return True
    return info["not_after"] - margin_sec <= time.time()


# --------------------------------------------------------------------- 生成
def _openssl():
    return os.environ.get("LOADSIM_OPENSSL") or shutil.which("openssl")


def openssl_version():
    exe = _openssl()
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "version"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=15)
        return (out.stdout or b"").decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _alt_section(hosts):
    lines, dns_no, ip_no = [], 1, 1
    for item in hosts:
        try:
            ip = ipaddress.ip_address(str(item))
        except ValueError:
            lines.append("DNS.%d = %s" % (dns_no, item))
            dns_no += 1
        else:
            lines.append("IP.%d = %s" % (ip_no, ip))
            ip_no += 1
    if not lines:
        lines.append("DNS.1 = localhost")
        lines.append("IP.1 = 127.0.0.1")
    return "\n".join(lines)


def _common_name(hosts):
    """优先用主机名作为 CN（IP 不适合做 CN），全是 IP 时退回固定名称。"""
    for item in hosts or []:
        try:
            ipaddress.ip_address(str(item))
        except ValueError:
            if item and not str(item).startswith("*"):
                return str(item)
    return COMMON_NAME


def _cnf(hosts):
    primary = _common_name(hosts)
    return (
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3\n"
        "prompt = no\n"
        "\n"
        "[dn]\n"
        "CN = %s\n"
        "O = loadsim\n"
        "OU = server-load-simulator\n"
        "C = CN\n"
        "\n"
        "[v3]\n"
        # 自签名证书同时充当根证书：CA:TRUE + keyCertSign 才能被导入“受信任的
        # 根证书颁发机构”后，被浏览器当作可信链的终点。
        "basicConstraints = critical, CA:TRUE\n"
        "keyUsage = critical, digitalSignature, keyEncipherment, keyCertSign\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always, issuer\n"
        "subjectAltName = @alt_names\n"
        "\n"
        "[alt_names]\n"
        "%s\n"
    ) % (primary, _alt_section(hosts))


def _run(cmd, timeout=180):
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LoadsimError(ErrorCode.INTERNAL_ERROR, "执行 openssl 失败：%s" % exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
        raise LoadsimError(ErrorCode.INTERNAL_ERROR,
                           "openssl 生成证书失败（exit=%d）：%s" % (proc.returncode, detail[:400]))
    return proc


def _chmod(path, mode):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _chown_like(path, reference):
    if not hasattr(os, "chown") or not reference or not os.path.exists(reference):
        return
    try:
        st = os.stat(reference)
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


def generate(base=None, hosts=None, force=False, days=CERT_DAYS):
    """生成（或重建）自签名证书，返回 describe() 信息。

    已存在且未过期、SAN 覆盖当前主机名/IP 时默认直接复用（force=True 强制重建）。
    """
    cert, key = paths(base)
    names = list(hosts) if hosts else local_hosts(base)
    folder = os.path.dirname(cert) or "."
    if not os.path.isdir(folder):
        try:
            os.makedirs(folder, 0o700)
        except OSError as exc:
            raise LoadsimError(ErrorCode.INTERNAL_ERROR, "无法创建证书目录 %s：%s" % (folder, exc))

    if not force and os.path.isfile(cert) and os.path.isfile(key):
        info = describe(cert)
        if info and not expired(info) and covers(info, names):
            return info

    exe = _openssl()
    if not exe:
        raise LoadsimError(
            ErrorCode.INTERNAL_ERROR,
            "未找到 openssl 命令，无法生成 HTTPS 证书。请安装 openssl（RHEL/CentOS："
            "yum install -y openssl），或手工放置证书后在 api.tls_cert / api.tls_key 指定路径。",
        )

    handle = tempfile.NamedTemporaryFile("w", suffix=".cnf", delete=False, encoding="utf-8")
    try:
        handle.write(_cnf(names))
        handle.close()
        _run([exe, "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-sha256",
              "-days", str(int(days)), "-keyout", key, "-out", cert,
              "-config", handle.name])
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass

    _chmod(key, 0o600)
    _chmod(cert, 0o644)
    _chmod(folder, 0o700)
    reference = (base or {}).get("data_dir") if base else None
    _chown_like(key, reference)
    _chown_like(cert, reference)

    info = describe(cert)
    if not info:
        raise LoadsimError(ErrorCode.INTERNAL_ERROR, "证书已生成但无法解析，请检查 openssl 输出")
    return info


def ensure(base=None, hosts=None, force=False):
    """确保证书可用（缺失或失效时自动生成），返回 describe() 信息。"""
    from .util import ensure_dir

    cert, _key = paths(base)
    ensure_dir(os.path.dirname(cert) or ".")
    info = describe(cert) if os.path.isfile(cert) else None
    if info and not force and not expired(info) and covers(info, hosts or local_hosts(base)):
        return info
    return generate(base, hosts=hosts, force=True)


# --------------------------------------------------------------------- 提示
def trust_steps(cert_path=None, http_port=None, tls_port=None, use_windows=True):
    """返回给用户看的信任安装步骤（纯文本行）。"""
    path = cert_path or "<证书文件>"
    http_port = int(http_port or 8088)
    tls_port = int(tls_port or DEFAULT_TLS_PORT)
    lines = [
        "1) 在浏览器打开 http://<服务器IP>:%d/loadsim.crt 下载证书（或从 %s 复制）"
        % (http_port, path),
    ]
    if use_windows:
        lines += [
            "2) 双击 loadsim.crt → 安装证书 → 本地计算机 → 将所有的证书都放入下列存储",
            "   → 受信任的根证书颁发机构 → 完成（Windows 可能弹安全警告，选“是”）",
        ]
    else:
        lines += [
            "2) 将 loadsim.crt 复制到 /usr/local/share/ca-certificates/ 后执行 update-ca-certificates",
        ]
    lines.append("3) 重启浏览器，改用 https://<服务器IP>:%d/ 访问，地址栏不再提示不安全" % tls_port)
    return lines
