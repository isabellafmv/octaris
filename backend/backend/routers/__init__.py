from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from backend.session import PrinterSession


def get_session(request: Request) -> PrinterSession:
    return request.app.state.session


def error_response(status_code: int, exc: Exception) -> JSONResponse:
    """An ErrorResponse body: the message, and the error's code if it has one
    (BedLimitError: "bed_limits", which the client offers to override)."""
    content: dict[str, Any] = {"detail": str(exc)}
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        content["code"] = code
    return JSONResponse(status_code=status_code, content=content)
