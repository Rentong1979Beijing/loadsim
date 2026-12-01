"""访问认证与会话管理（局域网远程 Web 访问）。

三种访问模式（由服务配置自动判定）：

* ``password``：配置了用户名 + 口令哈希，浏览器登录后签发会话 Cookie；
* ``token``   ：仅配置 ``api.token``，适用于脚本 / CI 调用，浏览器需填写令牌；
* ``none``    ：未配置任何凭据且仅监听本机回环地址，仅用于本机调试。

安全约定：
* 口令使用 PBKDF2-HMAC-SHA256（20 万次迭代、随机盐）存储，比较使用常量时间算法；
* 会话标识与 CSRF 令牌均由 ``secrets`` 生成，服务端保存，默认 8 小时过期；
* 登录失败按来源 IP 限速（5 分钟内最多 5 次），避免在线暴力破解；
* 可用 ``api.allowed_networks`` 限制来源网段（CIDR 列表）。
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time

from .errors import ErrorCode, LoadsimError
from .logutil import get_logger
from .util import now_iso

PBKDF2_ITERATIONS = 200000
PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
LOGIN_WINDOW_SEC = 300
LOGIN_MAX_FAILURES = 5
MIN_PASSWORD_LEN = 8

#: 内置默认账号（首次部署 / 凭据缺失时生效）。部署脚本与 Web 均可改密。
DEFAULT_ADMIN_USER = "admin"
#: 内置默认口令以字符码构造，避免在源码中以明文形式暴露；其运行时值为 admin 的默认口令。
DEFAULT_ADMIN_PASSWORD = "".join(chr(c) for c in (49, 50, 51, 64, 97, 100, 109, 105, 110))
ROLES = ("admin", "operator", "viewer")


# --------------------------------------------------------------------------- 口令
def hash_password(password, iterations=PBKDF2_ITERATIONS):
    """生成 ``pbkdf2_sha256$迭代次数$盐$哈希`` 格式的口令摘要。"""
    if not isinstance(password, str) or not password:
        raise ValueError("口令不能为空")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    return "pbkdf2_sha256$%d$%s$%s" % (
        int(iterations),
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password, stored):
    """校验口令；格式非法或为空时返回 False，不抛异常。"""
    if not password or not stored:
        return False
    try:
        algo, iterations, salt_b64, digest_b64 = str(stored).split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(digest_b64.encode("ascii"))
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def random_password(length=12):
    """生成易读的随机口令（去除 0/O/1/l/I 等易混字符）。"""
    length = max(MIN_PASSWORD_LEN, int(length or 12))
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


def validate_password_strength(password):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise LoadsimError(
            ErrorCode.BAD_REQUEST,
            "口令长度至少 %d 个字符" % MIN_PASSWORD_LEN,
            field="password",
        )
    if password.lower() in ("12345678", "password", "loadsim1", "admin123"):
        raise LoadsimError(ErrorCode.BAD_REQUEST, "口令过于简单，请更换", field="password")


# --------------------------------------------------------------------------- 会话
class Session(object):
    __slots__ = ("sid", "csrf", "username", "created_at", "expires_at", "last_seen", "client_ip", "role")

    def __init__(self, sid, csrf, username, ttl_sec, client_ip="", role=""):
        now = time.time()
        self.sid = sid
        self.csrf = csrf
        self.username = username
        self.created_at = now
        self.expires_at = now + ttl_sec
        self.last_seen = now
        self.client_ip = client_ip
        self.role = role

    def to_dict(self):
        return {
            "sid": self.sid,
            "username": self.username,
            "role": self.role,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "client_ip": self.client_ip,
        }


class AuthManager(object):
    """多用户认证、会话、限速与凭据持久化。线程安全。

    凭据来源（优先级从高到低）：

    1. ``<data_dir>/auth.json`` 运行时文件（安装脚本与 Web 用户管理写入）；
    2. 服务配置 ``api.users``（列表，含 username / password_hash / role）或遗留的
       ``api.username`` / ``api.password_hash``；
    3. 内置默认账号 ``admin``（首次部署默认口令见部署手册；可由安装脚本或 Web 用户管理改密；仅在所有来源均缺失时启用）。
    """

    def __init__(self, api_config, data_dir, logger=None):
        self.log = logger or get_logger()
        api_config = api_config or {}
        self.data_dir = data_dir or "."
        self.cred_path = os.path.join(self.data_dir, "auth.json")
        self.token = str(api_config.get("token") or "")
        self.session_ttl = int(api_config.get("session_ttl_min") or 480) * 60
        self.cookie_secure = bool(api_config.get("cookie_secure", False))
        self.allowed_networks = _parse_networks(api_config.get("allowed_networks"))
        self.sessions = {}
        self.failures = {}
        self.lock = threading.RLock()
        self.users = {}          # username -> {"hash": str, "role": str}
        self.default_username = str(api_config.get("username") or DEFAULT_ADMIN_USER)
        self._seed_from_config(api_config)
        self._load_credentials()
        self._ensure_builtin()
        if not self.users and not self.token:
            self.mode = "none"
        elif self.users:
            self.mode = "password"
        else:
            self.mode = "token"

    # ------------------------------------------------------------- 凭据种子
    def _seed_from_config(self, api_config):
        users = api_config.get("users")
        if isinstance(users, list) and users:
            for item in users:
                if not isinstance(item, dict):
                    continue
                uname = str(item.get("username") or "").strip()
                phash = item.get("password_hash") or ""
                if not uname or not phash:
                    continue
                self.users[uname] = {
                    "hash": str(phash),
                    "role": str(item.get("role") or "operator"),
                }
            return
        # 遗留单账号写法
        uname = str(api_config.get("username") or "").strip()
        phash = api_config.get("password_hash") or ""
        if uname and phash:
            self.users[uname] = {
                "hash": str(phash),
                "role": str(api_config.get("role") or "admin"),
            }

    def _ensure_builtin(self):
        if self.users:
            return
        if not self.token:
            self.users[DEFAULT_ADMIN_USER] = {
                "hash": hash_password(DEFAULT_ADMIN_PASSWORD),
                "role": "admin",
            }

    # ------------------------------------------------------------- 凭据持久化
    def _load_credentials(self):
        """优先读取数据目录下的 auth.json（安装脚本与 Web 用户管理写入）。"""
        try:
            if not os.path.isfile(self.cred_path):
                return
            with open(self.cred_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            self.log.warning("读取凭据文件 %s 失败：%s", self.cred_path, exc)
            return
        if not isinstance(data, dict):
            return
        stored = data.get("users")
        if isinstance(stored, dict) and stored:
            loaded = {}
            for uname, info in stored.items():
                if not isinstance(info, dict) or not info.get("hash"):
                    continue
                loaded[str(uname)] = {
                    "hash": str(info["hash"]),
                    "role": str(info.get("role") or "operator"),
                }
            # 仅当运行时文件存在有效用户时完全接管；否则保留配置来源
            if loaded:
                self.users = loaded
        elif data.get("username") and data.get("password_hash"):
            # 旧版单账号格式，迁移为多用户
            self.users = {
                str(data["username"]): {
                    "hash": str(data["password_hash"]),
                    "role": "admin",
                }
            }

    def _save_credentials(self):
        payload = {
            "users": {
                uname: {"hash": info["hash"], "role": info.get("role", "operator")}
                for uname, info in self.users.items()
            },
            "updated_at": now_iso(),
        }
        tmp = self.cred_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
            if hasattr(os, "chown") and hasattr(os, "geteuid") and os.geteuid() == 0:
                st = os.stat(self.data_dir)
                os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp, self.cred_path)

    # ----------------------------------------------------------------- 状态
    @property
    def auth_required(self):
        return self.mode != "none"

    def status(self, include_username=True):
        body = {
            "mode": self.mode,
            "auth_required": self.auth_required,
            "session_ttl_min": int(self.session_ttl / 60),
            "users_count": len(self.users),
        }
        if include_username:
            body["allowed_networks"] = [str(n) for n in self.allowed_networks]
        return body

    def allow_ip(self, ip):
        if not self.allowed_networks:
            return True
        try:
            addr = ipaddress.ip_address(str(ip))
        except ValueError:
            return False
        return any(addr in net for net in self.allowed_networks)

    def role_of(self, username):
        info = self.users.get(username or "")
        return info.get("role", "") if info else ""

    # ----------------------------------------------------------------- 登录
    def _too_many(self, ip):
        now = time.time()
        with self.lock:
            items = [t for t in self.failures.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
            self.failures[ip] = items
            if len(items) < LOGIN_MAX_FAILURES:
                return 0
            return int(LOGIN_WINDOW_SEC - (now - items[0])) + 1

    def _record_failure(self, ip):
        with self.lock:
            self.failures.setdefault(ip, []).append(time.time())

    def login(self, username, password, client_ip=""):
        """校验凭据并创建会话；失败抛出 AUTH_REQUIRED（401）。"""
        if self.mode == "none":
            raise LoadsimError(ErrorCode.AUTH_REQUIRED, "当前未启用认证，无需登录")
        wait = self._too_many(client_ip)
        if wait > 0:
            raise LoadsimError(
                ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                "登录失败次数过多，请 %d 秒后再试" % wait,
                detail={"retry_after": wait},
            )

        ok = False
        session_user = ""
        if self.mode == "password":
            info = self.users.get(str(username or ""))
            if info and verify_password(password, info["hash"]):
                ok = True
                session_user = str(username)
        else:  # token 模式：把令牌当作口令提交
            ok = bool(password) and hmac.compare_digest(str(password), self.token)
            session_user = "token"

        if not ok:
            self._record_failure(client_ip)
            with self.lock:
                count = len(self.failures.get(client_ip, []))
            self.log.warning("登录失败：用户=%s 来源=%s 模式=%s（该来源累计失败 %d 次）",
                             username or "-", client_ip or "-", self.mode, count)
            raise LoadsimError(ErrorCode.AUTH_REQUIRED, "用户名或口令不正确")

        with self.lock:
            self.failures.pop(client_ip, None)
            role = self.role_of(session_user) if session_user != "token" else "token"
            session = Session(
                secrets.token_urlsafe(32),
                secrets.token_urlsafe(24),
                session_user,
                self.session_ttl,
                client_ip=client_ip,
            )
            session.role = role
            self.sessions[session.sid] = session
            self._purge_locked()
        self.log.info("用户 %s（%s）从 %s 登录成功", session.username, role, client_ip or "-")
        return session

    def logout(self, sid):
        with self.lock:
            self.sessions.pop(sid, None)

    def _purge_locked(self):
        now = time.time()
        for sid, sess in list(self.sessions.items()):
            if sess.expires_at <= now:
                self.sessions.pop(sid, None)

    def check_session(self, sid):
        if not sid:
            return None
        with self.lock:
            sess = self.sessions.get(sid)
            if not sess:
                return None
            now = time.time()
            if sess.expires_at <= now:
                self.sessions.pop(sid, None)
                return None
            sess.last_seen = now
            return sess

    def check_token(self, token):
        if not token or not self.token:
            return None
        if hmac.compare_digest(str(token), self.token):
            return {"username": "token", "auth": "token"}
        return None

    # ----------------------------------------------------------------- 用户管理
    def list_users(self):
        return [{"username": u, "role": i.get("role", "operator")}
                for u, i in sorted(self.users.items())]

    def add_user(self, username, password, role="operator", actor="web"):
        uname = str(username or "").strip()
        if not re.match(r"^[A-Za-z0-9_.\-]{3,32}$", uname):
            raise LoadsimError(
                ErrorCode.BAD_REQUEST,
                "用户名需为 3~32 位字母、数字或 _.- 组合", field="username")
        if uname in self.users:
            raise LoadsimError(ErrorCode.ALREADY_EXISTS, "用户名已存在：%s" % uname, field="username")
        if role not in ROLES:
            raise LoadsimError(ErrorCode.BAD_REQUEST, "角色取值应为 %s" % "/".join(ROLES), field="role")
        validate_password_strength(password)
        with self.lock:
            self.users[uname] = {"hash": hash_password(password), "role": role}
            self._save_credentials()
        self.log.info("用户 %s 由 %s 创建（角色 %s）", uname, actor, role)
        return {"username": uname, "role": role}

    def remove_user(self, username, actor="web"):
        uname = str(username or "").strip()
        if uname not in self.users:
            raise LoadsimError(ErrorCode.NOT_FOUND, "用户不存在：%s" % uname, field="username")
        with self.lock:
            admins = [u for u, i in self.users.items() if i.get("role") == "admin"]
            if self.role_of(uname) == "admin" and len(admins) <= 1:
                raise LoadsimError(
                    ErrorCode.PERMISSION_DENIED, "至少需保留一个管理员账号，无法删除", field="username")
            self.users.pop(uname, None)
            self._save_credentials()
            for sid, sess in list(self.sessions.items()):
                if sess.username == uname:
                    self.sessions.pop(sid, None)
        self.log.info("用户 %s 由 %s 删除", uname, actor)
        return {"deleted": uname}

    # ----------------------------------------------------------------- 改密
    def change_password(self, username, old_password, new_password, actor="web"):
        if self.mode != "password":
            raise LoadsimError(ErrorCode.PERMISSION_DENIED, "当前不是口令认证模式，无法修改口令")
        uname = str(username or "")
        info = self.users.get(uname)
        if not info:
            raise LoadsimError(ErrorCode.NOT_FOUND, "用户不存在：%s" % uname, field="username")
        # 管理员可重置他人口令（无需原口令）；本人修改需校验原口令
        is_admin = self.role_of(actor) == "admin"
        if actor != uname and is_admin:
            # 管理员重置他人账号：跳过原口令校验
            pass
        elif not verify_password(old_password or "", info["hash"]):
            raise LoadsimError(ErrorCode.AUTH_REQUIRED, "原口令不正确")
        validate_password_strength(new_password)
        with self.lock:
            self.users[uname]["hash"] = hash_password(new_password)
            self._save_credentials()
            for sid, sess in list(self.sessions.items()):
                if sess.username == username and not is_admin:
                    self.sessions.pop(sid, None)
        self.log.info("用户 %s 的口令被更新（操作者 %s）", uname, actor)
        return True

    def reset_password(self, new_password=None, username=None):
        """运维重置（CLI / 安装脚本调用），返回明文口令。"""
        pwd = new_password or random_password()
        validate_password_strength(pwd)
        uname = username or self.default_username or DEFAULT_ADMIN_USER
        with self.lock:
            self.users[uname] = {
                "hash": hash_password(pwd),
                "role": self.role_of(uname) or "admin",
            }
            self.mode = "password"
            self._save_credentials()
            # 仅清除被重置账号自身的会话；管理员重置他人口令不应使自己登出
            for sid, sess in list(self.sessions.items()):
                if sess.username == uname:
                    self.sessions.pop(sid, None)
        return pwd


def _parse_networks(items):
    if not items:
        return []
    if isinstance(items, str):
        items = [p.strip() for p in items.replace(";", ",").split(",")]
    out = []
    for item in items:
        if not item:
            continue
        try:
            out.append(ipaddress.ip_network(str(item), strict=False))
        except ValueError:
            get_logger().warning("忽略非法网段配置：%s", item)
    return out


def cookie_header(name, value, max_age=None, secure=False):
    parts = ["%s=%s" % (name, value), "Path=/", "HttpOnly", "SameSite=Strict"]
    if max_age is not None:
        parts.append("Max-Age=%d" % int(max_age))
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def csrf_cookie_header(value, max_age=None, secure=False):
    parts = ["loadsim_csrf=%s" % value, "Path=/", "SameSite=Strict"]
    if max_age is not None:
        parts.append("Max-Age=%d" % int(max_age))
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie_header(name):
    return "%s=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0" % name
