from fastapi import APIRouter, Depends

from backend.routers import get_session
from backend.schemas import UvRequest, UvResponse, UvState
from backend.session import PrinterSession

router = APIRouter(prefix="/uv")


@router.get("", response_model=UvState)
async def get_uv(session: PrinterSession = Depends(get_session)):
    """The UV light (Printess 2.0, M355) as far as Octaris knows it: whether
    it is available (the profile has one and "Has UV light" is ticked), on
    or off (null: unknown), its brightness in percent and PWM, and whether
    the firmware supports M355. Sends nothing."""
    return session.uv.state()


@router.put("", response_model=UvResponse)
async def put_uv(body: UvRequest, session: PrinterSession = Depends(get_session)):
    """Turn the UV light on, at `brightness` percent (or the last one), with
    M355 S1 P<round(percent * 255 / 100)>, or off with M355 S0. A brightness
    given is remembered (settings.json). Allowed while printing: it goes
    out between two print lines. 400 if the profile has no UV light or
    "Has UV light" isn't ticked, the firmware doesn't support M355, or the
    printer isn't connected."""
    return await session.set_uv(body.on, body.brightness)
