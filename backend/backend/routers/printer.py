from fastapi import APIRouter, Depends, HTTPException

from backend.printer import CUSTOM_PROFILE_ID, PrinterProfile
from backend.routers import get_session
from backend.schemas import (
    CustomProfileRequest,
    PrinterProfilesResponse,
    SelectProfileRequest,
    StepsPerMmReport,
    UsePrinterStepsRequest,
)
from backend.session import PrinterSession

router = APIRouter(prefix="/printer")


@router.get("", response_model=PrinterProfile)
async def get_printer(session: PrinterSession = Depends(get_session)):
    """The selected printer profile: its nozzles left to right, bed limits
    and build volume."""
    return session.profile


@router.put("", response_model=PrinterProfile)
async def select_printer(body: SelectProfileRequest, session: PrinterSession = Depends(get_session)):
    """Select another printer profile, kept across restarts (settings.json;
    until one is chosen in the app, config.json's printer_profile is used).
    Resets the calibration and any resume checkpoint, unloads the loaded
    print, and sends a connected printer the profile's steps/mm (M92;
    not for a profile that uses the printer's own), then reads them back,
    with a warning event if they differ. Refused during a print."""
    return await session.select_profile(body.profile)


@router.get("/steps-per-mm", response_model=StepsPerMmReport | None)
async def get_steps_per_mm(session: PrinterSession = Depends(get_session)):
    """The printer's steps/mm as last read back, against the selected
    profile's; null while not connected. Sends nothing."""
    return session.steps_report


@router.post("/steps-per-mm/read", response_model=StepsPerMmReport)
async def read_steps_per_mm(session: PrinterSession = Depends(get_session)):
    """Read the printer's steps/mm back now (a bare M92) and compare them
    with the selected profile's; a mismatch also sends a warning event.
    400 when not connected, 409 while printing."""
    return await session.read_steps_per_mm()


@router.put("/use-printer-steps", response_model=PrinterProfile)
async def set_use_printer_steps(body: UsePrinterStepsRequest, session: PrinterSession = Depends(get_session)):
    """Turn "Use the printer's own steps/mm" on or off for a profile (built
    in, or Custom): on, Octaris never sends it M92 and only reads the
    values back. Kept in settings.json. For the selected profile a
    connected printer is sent its M92 (off) or only read back (on).
    Refused during a print."""
    try:
        return await session.set_use_printer_steps(body.profile, body.enabled)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Couldn't save the printer profile: {exc}") from exc


@router.get("/profiles", response_model=PrinterProfilesResponse)
async def list_profiles(session: PrinterSession = Depends(get_session)):
    """Every printer profile: built in, added in config.json, and the
    Custom one once saved."""
    return {"selected": session.profile.id, "profiles": list(session.profiles.values())}


@router.get("/custom", response_model=PrinterProfile | None)
async def get_custom_profile(session: PrinterSession = Depends(get_session)):
    """The Custom profile edited in the app; null until one is saved."""
    return session.profiles.get(CUSTOM_PROFILE_ID)


@router.put("/custom", response_model=PrinterProfile)
async def save_custom_profile(body: CustomProfileRequest, session: PrinterSession = Depends(get_session)):
    """Save the Custom profile and select it, as PUT /printer does (refused
    during a print), and sends a connected printer its steps/mm (M92).
    400 lists every problem: each axis must be one of Z, A, B, C, I, J, K,
    U, V, W, D, used once in the profile, and a syringe's height and plunger
    axis must differ; 1 to 6 syringes; each bed limit's min below its max;
    steps/mm above 0."""
    try:
        return await session.save_custom_profile(
            body.nozzles,
            body.nozzle_offset_measured,
            body.base,
            body.bed,
            body.steps_per_mm,
            body.use_printer_steps,
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Couldn't save the printer profile: {exc}") from exc


@router.delete("/custom", response_model=PrinterProfile)
async def reset_custom_profile(session: PrinterSession = Depends(get_session)):
    """Delete the Custom profile and select the Printess 1.0 (refused
    during a print). Returns the Printess 1.0 profile."""
    try:
        return await session.reset_custom_profile()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Couldn't save the printer profile: {exc}") from exc
