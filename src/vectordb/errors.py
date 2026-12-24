class VectorDBError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class ValidationError(VectorDBError):
    status_code = 400
    code = "invalid_request"


class UnauthorizedError(VectorDBError):
    status_code = 401
    code = "unauthorized"


class ForbiddenError(VectorDBError):
    status_code = 403
    code = "forbidden"


class NotFoundError(VectorDBError):
    status_code = 404
    code = "not_found"


class ConflictError(VectorDBError):
    status_code = 409
    code = "conflict"


class TooLargeError(VectorDBError):
    status_code = 413
    code = "request_too_large"


class ServiceUnavailableError(VectorDBError):
    status_code = 503
    code = "service_unavailable"
