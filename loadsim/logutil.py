"""日志与敏感信息脱敏（FR-15）。"""

import logging
import logging.handlers
import os
import re
import sys

from .util import ensure_dir

_LEVELS = {"DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARN": logging.WARNING, "ERROR": logging.ERROR}

_TOKEN_PATTERNS = [
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)([A-Za-z0-9._\-]{4,})"),
    re.compile(r"(?i)(token\s*[:=]\s*)([A-Za-z0-9._\-]{4,})"),
    re.compile(r"(?i)(password\s*[:=]\s*)(\S+)"),
]


def mask_secrets(text):
    if not text:
        return text
    out = str(text)
    for pat in _TOKEN_PATTERNS:
        out = pat.sub(lambda m: m.group(1) + "***", out)
    return out


class _MaskFilter(logging.Filter):
    def filter(self, record):
        try:
            record.msg = mask_secrets(record.getMessage())
            record.args = ()
        except Exception:
            pass
        return True


def setup_logging(log_dir, level="INFO", console=True, name="loadsim"):
    ensure_dir(log_dir)
    logger = logging.getLogger(name)
    logger.setLevel(_LEVELS.get(str(level).upper(), logging.INFO))
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    fmt = logging.Formatter("%(asctime)s %(levelname)-5s [%(threadName)s] %(name)s: %(message)s",
                            "%Y-%m-%dT%H:%M:%S%z")

    file_handler = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "loadsim.log"), maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler.addFilter(_MaskFilter())
    logger.addHandler(file_handler)

    err_handler = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "loadsim-error.log"), maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    err_handler.setLevel(logging.WARNING)
    err_handler.setFormatter(fmt)
    err_handler.addFilter(_MaskFilter())
    logger.addHandler(err_handler)

    if console and sys.stderr is not None:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(fmt)
        stream.addFilter(_MaskFilter())
        logger.addHandler(stream)
    return logger


def get_logger(name="loadsim"):
    return logging.getLogger(name)


class AuditLog(object):
    """审计日志：写 DB audit 表并同步落日志文件。"""

    def __init__(self, store, logger=None):
        self.store = store
        self.log = logger or get_logger()

    def record(self, action, obj=None, detail=None, actor="system"):
        try:
            self.store.audit(action, obj, detail, actor)
        except Exception as exc:  # 审计失败不应阻断主流程
            self.log.warning("审计写入失败: %s", exc)
        self.log.info("AUDIT %s object=%s actor=%s detail=%s", action, obj, actor, mask_secrets(str(detail or {})))
