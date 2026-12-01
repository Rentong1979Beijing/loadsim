"""稳定错误码与异常定义（FR-15）。"""


class ErrorCode:
    OK = "OK"
    CFG_VALIDATION_FAILED = "CFG_VALIDATION_FAILED"
    CFG_NOT_FOUND = "CFG_NOT_FOUND"
    CFG_PARSE_FAILED = "CFG_PARSE_FAILED"
    CFG_SCHEMA_UNSUPPORTED = "CFG_SCHEMA_UNSUPPORTED"
    RUN_NOT_FOUND = "RUN_NOT_FOUND"
    RUN_STATE_INVALID = "RUN_STATE_INVALID"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    TASK_START_FAILED = "TASK_START_FAILED"
    TARGET_UNREACHABLE = "TARGET_UNREACHABLE"
    TARGET_LIMITED = "TARGET_LIMITED"
    RESOURCE_LIMIT_EXCEEDED = "RESOURCE_LIMIT_EXCEEDED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    IO_DIR_INVALID = "IO_DIR_INVALID"
    SCHEDULE_INVALID = "SCHEDULE_INVALID"
    EXPORT_FAILED = "EXPORT_FAILED"
    EXPORT_NOT_FOUND = "EXPORT_NOT_FOUND"
    DB_ERROR = "DB_ERROR"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    BAD_REQUEST = "BAD_REQUEST"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    DEPENDENCY_MISSING = "DEPENDENCY_MISSING"
    SELFCHECK_FAILED = "SELFCHECK_FAILED"
    CONFIRM_REQUIRED = "CONFIRM_REQUIRED"


HTTP_STATUS = {
    ErrorCode.CFG_VALIDATION_FAILED: 400,
    ErrorCode.CFG_PARSE_FAILED: 400,
    ErrorCode.CFG_NOT_FOUND: 404,
    ErrorCode.RUN_NOT_FOUND: 404,
    ErrorCode.RUN_STATE_INVALID: 409,
    ErrorCode.TASK_NOT_FOUND: 404,
    ErrorCode.TASK_START_FAILED: 500,
    ErrorCode.TARGET_UNREACHABLE: 502,
    ErrorCode.TARGET_LIMITED: 200,
    ErrorCode.RESOURCE_LIMIT_EXCEEDED: 429,
    ErrorCode.PERMISSION_DENIED: 403,
    ErrorCode.IO_DIR_INVALID: 400,
    ErrorCode.SCHEDULE_INVALID: 400,
    ErrorCode.EXPORT_FAILED: 500,
    ErrorCode.EXPORT_NOT_FOUND: 404,
    ErrorCode.DB_ERROR: 500,
    ErrorCode.AUTH_REQUIRED: 401,
    ErrorCode.BAD_REQUEST: 400,
    ErrorCode.NOT_IMPLEMENTED: 501,
    ErrorCode.INTERNAL_ERROR: 500,
    ErrorCode.DEPENDENCY_MISSING: 500,
    ErrorCode.SELFCHECK_FAILED: 500,
    ErrorCode.CONFIRM_REQUIRED: 400,
}


class LoadsimError(Exception):
    """带稳定错误码的业务异常。

    ``field`` 用于配置校验时回传字段路径，如 ``tasks[0].target.cpu_util_percent``。
    """

    def __init__(self, code, message, field=None, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.detail = detail or {}

    def to_dict(self):
        body = {"code": self.code, "message": self.message}
        if self.field:
            body["field"] = self.field
        if self.detail:
            body["detail"] = self.detail
        return body

    def __str__(self):
        if self.field:
            return "[%s] %s (%s)" % (self.code, self.message, self.field)
        return "[%s] %s" % (self.code, self.message)


def validation_error(field, message):
    return LoadsimError(ErrorCode.CFG_VALIDATION_FAILED, message, field=field)
