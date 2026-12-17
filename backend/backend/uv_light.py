"""The Printess 2.0's UV light, driven by Marlin's M355 (case light).

    M355 S1 P<0-255>   on, at that PWM brightness
    M355 S0            off
    M355               report: "echo:Case light: on" / "...: 128" / "...: off"

Only a profile with `uv_light_available` (the built-in Printess 2.0) can
have one, and only once "Has UV light" is ticked for it in Edit setup (the
uv_light setting). The app shows brightness in percent; the printer gets
PWM (percent_to_pwm).

The state is tracked from every M355 that goes to the printer, whoever sent
it: the UV panel, a line typed in Take Over, or a print's G-code (sent
unchanged). Marlin answers every M355 with its state, which is used when it
is there; otherwise the command's own S and P are. An "Unknown command"
answer means the firmware was built without CASE_LIGHT_ENABLE.

Octaris turns the light off by itself on the occasions in UV_AUTO_OFF.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Awaitable, Callable
from typing import Literal

from backend.gcode_processor import parse_words
from backend.printer import PrinterProfile
from backend.schemas import UvEvent, UvState
from backend.serial_manager import SerialError

logger = logging.getLogger(__name__)

# When Octaris turns the UV light off by itself (M355 S0):
#   "stop":       the Stop button, right after the M410 quick stop
#   "disconnect": Disconnect, before the port closes
#   "shutdown":   the backend shutting down with a printer connected
#   "print_end":  a print finishing normally. Left out on purpose: a print
#                 may end with the light on for curing. Add it here to turn
#                 the light off at the end of every print.
AutoOff = Literal["stop", "disconnect", "shutdown", "print_end"]
UV_AUTO_OFF: frozenset[AutoOff] = frozenset({"stop", "disconnect", "shutdown"})

UV_OFF = "M355 S0"
READ_COMMAND = "M355"
# How long an M355 may take to be answered (Marlin answers at once)
UV_TIMEOUT_S = 3.0
# The brightness the panel starts at before one was chosen (the uv_brightness setting)
DEFAULT_BRIGHTNESS = 100

UNAVAILABLE = "UV light is only available on the Printess 2.0, enable it in Edit setup"
UNSUPPORTED = "This printer's firmware doesn't support M355 (CASE_LIGHT_ENABLE)"

# Marlin's report: "echo:Case light: on", "echo:Case light: 128", "Case light: OFF"
_REPORT = re.compile(r"case\s*light\s*:?\s*(on|off|\d+)", re.IGNORECASE)


def percent_to_pwm(percent: float) -> int:
    """A brightness in percent as M355's P: round(percent * 255 / 100),
    rounding halves up (as the client's Math.round does), clamped to 0..255."""
    if not math.isfinite(percent):
        return 0 if percent < 0 or math.isnan(percent) else 255
    return max(0, min(255, math.floor(percent * 255 / 100 + 0.5)))


def pwm_to_percent(pwm: int) -> int:
    """M355's P as a brightness in percent, 0..100."""
    return max(0, min(100, math.floor(pwm * 100 / 255 + 0.5)))


def on_command(brightness: float) -> str:
    """The M355 that turns the light on at `brightness` percent (0 % is on at P0)."""
    return f"M355 S1 P{percent_to_pwm(brightness)}"


def is_unknown_command(reply: str) -> bool:
    return "unknown command" in reply.lower()


def parse_report(reply: str) -> tuple[bool, int | None] | None:
    """(on, pwm) from Marlin's answer to M355; pwm None when it only says
    on or off. None if the reply has no report."""
    match = _REPORT.search(reply)
    if match is None:
        return None
    value = match.group(1).lower()
    if value == "off":
        return False, None
    if value == "on":
        return True, None
    return True, min(255, int(value))


class UvLight:
    """The UV light's state, and the commands that change it. The session
    owns it and checks the connection; this sends through `send`."""

    def __init__(
        self,
        send: Callable[[str, float], Awaitable[str]],
        publish: Callable[[UvEvent], None],
        brightness: int = DEFAULT_BRIGHTNESS,
    ):
        self._send = send
        self._publish = publish
        # The profile has a UV light (uv_light_available) and the uv_light
        # setting has it ticked: the controls show and commands are allowed
        self.available = False
        # The profile could have one: Edit setup offers "Has UV light"
        self.capable = False
        # The light is on; None: unknown (not connected, not read back yet)
        self.on: bool | None = None
        # PWM last sent or reported, and the same in percent; brightness
        # starts at the saved uv_brightness setting
        self.brightness = brightness
        self.pwm = percent_to_pwm(brightness)
        # The firmware handles M355; None until an M355 was answered
        self.supported: bool | None = None

    def state(self) -> UvState:
        return UvState(
            available=self.available,
            capable=self.capable,
            on=self.on,
            brightness=self.brightness,
            pwm=self.pwm,
            supported=self.supported,
        )

    def _changed(self) -> None:
        self._publish(UvEvent(**self.state().model_dump()))

    def configure(self, profile: PrinterProfile, enabled: dict[str, bool]) -> bool:
        """Follow the active profile and the uv_light setting; returns
        whether `available` changed. Publishes the state if anything did."""
        capable = profile.uv_light_available
        available = capable and enabled.get(profile.id, False)
        changed = available != self.available
        if capable != self.capable or changed:
            self.capable, self.available = capable, available
            self._changed()
        return changed

    def disconnected(self) -> None:
        """The port closed: the light's state and the firmware are unknown
        until the next read-back."""
        if self.on is not None or self.supported is not None:
            self.on = None
            self.supported = None
            self._changed()

    def refusal(self) -> str | None:
        """Why the UV panel's commands are refused now, if they are (the
        connection aside)."""
        if not self.available:
            return UNAVAILABLE
        if self.supported is False:
            return UNSUPPORTED
        return None

    # --- tracking ---------------------------------------------------------------

    def observe(self, command: str, reply: str) -> None:
        """A line went to the printer and was answered: if it is an M355,
        take the light's state from Marlin's report in the reply or, without
        one, from its S (on/off) and P (PWM)."""
        words = parse_words(command)
        if not words or words[0] != ("M", 355):
            return
        if is_unknown_command(reply):
            if self.supported is not False:
                logger.warning("The firmware doesn't know M355: %r", reply)
                self.supported = False
                self._changed()
            return
        on, pwm = self.on, self.pwm
        params = dict(words[1:])
        report = parse_report(reply)
        if report is not None:
            on, reported_pwm = report
            # A bare "on" doesn't say the brightness: the P sent does, if any
            pwm = reported_pwm if reported_pwm is not None else _pwm_param(params, pwm)
        else:
            pwm = _pwm_param(params, pwm)
            if "S" in params:
                on = params["S"] != 0
        brightness = self.brightness if percent_to_pwm(self.brightness) == pwm else pwm_to_percent(pwm)
        state = (on, pwm, brightness, True)
        if state != (self.on, self.pwm, self.brightness, self.supported):
            self.on, self.pwm, self.brightness, self.supported = state
            self._changed()

    # --- commands -----------------------------------------------------------------

    async def set(self, on: bool, brightness: float | None = None) -> str:
        """Turn the light on at `brightness` percent (None: the last one)
        or off; returns the command sent. The state follows from observe()."""
        if brightness is not None:
            percent = max(0, min(100, math.floor(brightness + 0.5)))
            if on:
                self.brightness = percent  # pwm follows from observe()
            else:
                self.remember(percent)  # for the next On; M355 S0 has no P
        command = on_command(self.brightness) if on else UV_OFF
        await self._send_tracked(command)
        return command

    def remember(self, brightness: int) -> None:
        """The brightness (percent) the next On uses, without sending it:
        the uv_brightness setting changed, or Off was given one."""
        pwm = percent_to_pwm(brightness)
        if (brightness, pwm) != (self.brightness, self.pwm):
            self.brightness, self.pwm = brightness, pwm
            self._changed()

    async def read_back(self) -> None:
        """Send a bare M355 to learn the light's state (and whether the
        firmware has M355). A failure is logged, not raised."""
        try:
            await self._send_tracked(READ_COMMAND)
        except SerialError as exc:
            logger.warning("Couldn't read the UV light's state: %s", exc)

    async def auto_off(self, occasion: AutoOff) -> bool:
        """Turn the light off if `occasion` is in UV_AUTO_OFF and the light
        is available, as far as is known, on a firmware with M355. The
        caller checks the connection. Returns whether M355 S0 went out; a
        failure is logged, not raised."""
        if occasion not in UV_AUTO_OFF or not self.available or self.supported is False:
            return False
        logger.info("Turning the UV light off (%s)", occasion)
        try:
            await self._send_tracked(UV_OFF)
        except SerialError as exc:
            logger.warning("Couldn't turn the UV light off on %s: %s", occasion, exc)
            return False
        return True

    async def _send_tracked(self, command: str) -> None:
        try:
            await self._send(command, UV_TIMEOUT_S)
        except SerialError:
            # Whether the printer acted on it is unknown
            if command != READ_COMMAND and self.on is not None:
                self.on = None
                self._changed()
            raise


def _pwm_param(params: dict[str, float], default: int) -> int:
    if "P" not in params:
        return default
    return max(0, min(255, int(params["P"])))
