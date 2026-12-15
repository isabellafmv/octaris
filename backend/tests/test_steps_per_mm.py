"""Steps/mm on the printer: every path that sends M92 sends only the selected
profile's values for its own axes, the values are read back (bare M92, or
M503's form) and compared, "Use the printer's own steps/mm" per profile, and
the virtual printer keeping an M92 until it is powered off."""

from __future__ import annotations

import json
import math

import pytest

from backend import virtual_printer
from backend.main import app
from backend.printer import (
    BUILTIN_PROFILES,
    MAX_M92_LENGTH,
    PRINTESS_2_USES_PRINTER_STEPS,
    PrinterProfile,
    custom_profile,
    steps_text,
)
from backend.serial_manager import QUICK_REPLY_DEADLINE_S, reply_deadline_s
from backend.steps_per_mm import Mismatch, describe, mismatches, parse_steps_per_mm
from backend.virtual_printer import VirtualPrinter
from tests.test_safety import FakePrinter, wait_for

PRINTESS_1 = PrinterProfile.model_validate(BUILTIN_PROFILES["printess-1"])
PRINTESS_2 = PrinterProfile.model_validate(BUILTIN_PROFILES["printess-2"])
M92_1 = "M92 X800 Y800 Z800 A800 B800 C800"
M92_2 = "M92 X3200 Y3200 Z3200 A3200 B3200 C3200 U3200 V3200 W3200 D3200"


def make_printer(steps: float = 3200.0) -> VirtualPrinter:
    """A virtual printer with every axis either profile has, `steps`
    compiled in."""
    return VirtualPrinter(
        speed=math.inf, sensors={}, busy_interval_s=None, axes=PRINTESS_2.axes.all, steps_per_mm=steps
    )


@pytest.fixture
def published(client):
    _, queue = app.state.event_bus.subscribe()
    out: list[dict] = []

    def drain() -> list[dict]:
        while not queue.empty():
            event = queue.get_nowait()
            if event["type"] not in ("serial_log", "temperature_status", "temperature"):
                out.append(event)
        return out

    return drain


def warnings(events: list[dict]) -> list[str]:
    return [e["message"] for e in events if e["type"] == "warning"]


def set_commands(printer: VirtualPrinter) -> list[str]:
    """The M92s with values the printer got (not the bare read-backs)."""
    return [c for c in printer.executed if c.startswith("M92 ")]


async def connect(client, monkeypatch, printer) -> None:
    monkeypatch.setattr("backend.serial_manager._open_port", lambda port, baud: printer)
    resp = await client.post("/connect", json={"port": "/dev/fake"})
    assert resp.status_code == 200, resp.text


async def use_printer_steps(client, profile: str, enabled: bool) -> dict:
    resp = await client.put("/printer/use-printer-steps", json={"profile": profile, "enabled": enabled})
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- reading the values back ------------------------------------------------------------------


def test_parses_marlins_m92_reply():
    reply = "echo:; Steps per unit:\necho:  M92 X3200.00 Y3200.00 Z3200.00 U800.00 D3200.00\nok"
    assert parse_steps_per_mm(reply) == {"X": 3200, "Y": 3200, "Z": 3200, "U": 800, "D": 3200}


def test_parses_older_and_bare_forms():
    assert parse_steps_per_mm("echo:Steps per unit:\necho: M92 X80.00 Y80 Z400.5\nok") == {
        "X": 80,
        "Y": 80,
        "Z": 400.5,
    }
    assert parse_steps_per_mm("M92 X3200.00 A3200.00\nok") == {"X": 3200, "A": 3200}


def test_parses_the_m92_line_of_m503():
    reply = "\n".join(
        [
            "echo:; Linear Units:",
            "echo:  G21 ; (mm)",
            "echo:; Steps per unit:",
            "echo:  M92 X3200.00 Y3200.00 Z3200.00 A3200.00 B3200.00 C3200.00",
            "echo:  M92 T1 E95.00",  # per extruder: skipped
            "echo:; Maximum feedrates (units/s):",
            "echo:  M203 X300.00 Y300.00 Z5.00",
            "ok",
        ]
    )
    assert parse_steps_per_mm(reply) == dict.fromkeys("XYZABC", 3200.0)


@pytest.mark.parametrize("reply", ["ok", "", 'echo:Unknown command: "M92"\nok', "error:Unknown"])
def test_no_m92_line_is_none(reply):
    assert parse_steps_per_mm(reply) is None


def test_mismatches_and_their_description():
    expected = PRINTESS_2.expected_steps_per_mm
    reported = {**expected, "U": 800.0, "V": 3200.004}
    del reported["D"]
    found = mismatches(expected, reported)
    assert found == [Mismatch("U", 800.0, 3200.0), Mismatch("D", None, 3200.0)]
    assert describe(found) == "U 800 (expected 3200), D not reported (expected 3200)"
    assert mismatches(expected, {**expected, "K": 1.0}) == []  # axes the profile hasn't are ignored


def test_a_bare_m92_is_a_quick_query():
    assert reply_deadline_s("M92") == QUICK_REPLY_DEADLINE_S
    assert reply_deadline_s("M503") == QUICK_REPLY_DEADLINE_S
    assert reply_deadline_s(M92_2) > QUICK_REPLY_DEADLINE_S


# --- the M92 sent ---------------------------------------------------------------------------------


def test_values_are_never_written_in_exponent_form():
    assert [steps_text(v) for v in (3200.0, 3200.5, 0.25, 1234567.0)] == ["3200", "3200.5", "0.25", "1234567"]


def test_a_long_m92_is_split_so_marlin_doesnt_cut_it_off():
    pairs = (("Z", "U"), ("A", "V"), ("B", "W"), ("C", "D"), ("I", "J"))
    nozzles = [
        {"id": f"n{i}", "name": f"N{i}", "height_axis": height, "plunger_axis": plunger}
        for i, (height, plunger) in enumerate(pairs)
    ]
    profile = custom_profile(PRINTESS_1, nozzles, False, steps_per_mm=3200.125)
    commands = profile.steps_per_mm_commands
    assert len(commands) > 1
    assert all(len(c) <= MAX_M92_LENGTH and c.startswith("M92 ") for c in commands)
    words = [w for c in commands for w in c.split()[1:]]
    assert words == [f"{axis}3200.125" for axis in profile.axes.all]


async def test_connect_sends_only_the_selected_profiles_values(client, monkeypatch, published):
    printer = make_printer(steps=50)
    await connect(client, monkeypatch, printer)
    assert printer.executed == ["M115", M92_1, "M92"]
    # Axes the Printess 1.0 doesn't have keep the printer's own values
    assert printer.steps_per_mm["U"] == 50 and printer.steps_per_mm["X"] == 800
    report = app.state.session.steps_report
    assert report.profile == "printess-1" and report.mismatches == []
    assert report.reported["U"] == 50
    assert warnings(published()) == []


async def test_every_m92_path_sends_only_the_active_profiles_values(client, monkeypatch, published):
    """Connect, switch, Custom save, the option turned off, reset: each M92
    sent is exactly the profile selected at that moment."""
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    await use_printer_steps(client, "printess-2", False)
    assert (await client.put("/printer", json={"profile": "printess-2"})).status_code == 200
    nozzles = [n.model_dump() for n in PRINTESS_2.nozzles[:2]]
    body = {"nozzles": nozzles, "base": "printess-2", "steps_per_mm": 1600}
    resp = await client.put("/printer/custom", json=body)
    assert resp.status_code == 200, resp.text
    assert (await client.delete("/printer/custom")).status_code == 200

    assert set_commands(printer) == [
        M92_1,  # connect, Printess 1.0
        M92_2,  # Printess 2.0, its option off
        "M92 X1600 Y1600 Z1600 A1600 U1600 V1600",  # Custom: its own axes only
        M92_1,  # reset to the Printess 1.0
    ]
    # Each M92 is read back straight away
    for i, command in enumerate(printer.executed):
        if command.startswith("M92 "):
            assert printer.executed[i + 1] == "M92"


async def test_the_reopened_port_gets_the_profile_selected_meanwhile(client, monkeypatch):
    """The profile is switched while the port is lost: nothing can be sent
    then, so the port reopened by itself (here by a command sent as the
    temperature poll sends it) gets the new profile's M92 before the
    command that reopened it."""
    lost = FakePrinter()
    monkeypatch.setattr("backend.serial_manager._open_port", lambda port, baud: lost)
    assert (await client.post("/connect", json={"port": "/dev/fake"})).status_code == 200
    app.state.serial_manager._handle_disconnect(lost)
    await use_printer_steps(client, "printess-2", False)
    assert (await client.put("/printer", json={"profile": "printess-2"})).status_code == 200

    fresh = FakePrinter()
    monkeypatch.setattr("backend.serial_manager._open_port", lambda port, baud: fresh)
    await app.state.serial_manager.send("M115")
    assert fresh.written[:3] == [M92_2, "M92", "M115"]


async def test_a_refused_m92_is_warned_about(client, monkeypatch, published):
    printer = FakePrinter()
    printer.write_original = printer.write

    def write(data: bytes) -> None:
        printer.write_original(data)
        if data.decode().startswith("M92 X"):
            printer._pending[-1:] = ["error:M92 not allowed"]

    printer.write = write
    await connect(client, monkeypatch, printer)
    assert any("refused the steps/mm" in w for w in warnings(published()))


# --- mismatch warning ---------------------------------------------------------------------------


async def test_a_wrong_m92_left_on_the_printer_is_warned_about(client, monkeypatch, published):
    """The lab's case: a Custom profile at 800 was selected, then the
    Printess 2.0, which uses the printer's own steps/mm, so no M92 puts
    3200 back. Octaris reads the 800 back and says so."""
    assert PRINTESS_2.use_printer_steps is PRINTESS_2_USES_PRINTER_STEPS
    await use_printer_steps(client, "printess-2", True)
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    nozzles = [n.model_dump() for n in PRINTESS_2.nozzles]
    resp = await client.put(
        "/printer/custom",
        json={"nozzles": nozzles, "base": "printess-2", "steps_per_mm": 800, "use_printer_steps": False},
    )
    assert resp.status_code == 200, resp.text
    published()  # drop the events so far
    sent = len(printer.executed)

    assert (await client.put("/printer", json={"profile": "printess-2"})).status_code == 200

    assert printer.executed[sent:] == ["M92"]  # read back only
    report = app.state.session.steps_report
    assert report.profile == "printess-2" and report.use_printer_steps
    assert [(m.axis, m.reported, m.expected) for m in report.mismatches] == [
        (axis, 800.0, 3200.0) for axis in PRINTESS_2.axes.all
    ]
    [message] = warnings(published())
    assert message.startswith(
        "Steps/mm on the printer don't match the profile: X 800 (expected 3200), Y 800 (expected 3200), "
    )
    assert "U 800 (expected 3200)" in message
    assert "power-cycle the printer" in message and "Use the printer's own steps/mm" in message


async def test_mismatch_after_an_m92_that_didnt_take(client, monkeypatch, published):
    class IgnoresM92(VirtualPrinter):
        def _execute(self, command: str) -> list[str]:
            return ["ok"] if command.startswith("M92 ") else super()._execute(command)

    # Acked, but not applied: the printer keeps 3200
    printer = IgnoresM92(speed=math.inf, sensors={}, busy_interval_s=None, steps_per_mm=3200)
    await connect(client, monkeypatch, printer)
    [message] = warnings(published())
    assert message.startswith("Steps/mm on the printer don't match the profile: X 3200 (expected 800)")
    assert "Octaris sent the Printess 1.0's steps/mm (M92)" in message


async def test_a_printer_that_doesnt_report_them_gets_no_warning(client, monkeypatch, published):
    await connect(client, monkeypatch, FakePrinter())
    report = app.state.session.steps_report
    assert report.reported is None and report.mismatches == []
    assert "didn't report" in report.error
    assert warnings(published()) == []


async def test_events_and_snapshot(client, monkeypatch, published):
    await connect(client, monkeypatch, make_printer())
    [event] = [e for e in published() if e["type"] == "steps_per_mm"]
    assert event["report"]["reported"]["X"] == 800
    status = (await client.get("/status")).json()
    assert status["steps_per_mm"] == event["report"]
    assert (await client.get("/printer/steps-per-mm")).json() == event["report"]

    await client.post("/disconnect")
    assert [e["report"] for e in published() if e["type"] == "steps_per_mm"][-1] is None
    assert (await client.get("/printer/steps-per-mm")).json() is None


async def test_refresh_reads_them_again(client, monkeypatch, published):
    assert (await client.post("/printer/steps-per-mm/read")).status_code == 400  # not connected
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    printer.run_direct("M92 U400")  # behind Octaris' back
    published()

    resp = await client.post("/printer/steps-per-mm/read")

    assert resp.status_code == 200, resp.text
    assert printer.executed[-1] == "M92"
    assert resp.json()["reported"]["U"] == 400
    assert warnings(published()) == []  # U isn't a Printess 1.0 axis


async def test_an_m92_typed_in_the_console_is_checked(client, monkeypatch, published):
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    published()
    resp = await client.post("/gcode/send", json={"line": "M92 B400"})
    assert resp.status_code == 200
    assert printer.executed[-2:] == ["M92 B400", "M92"]
    [message] = warnings(published())
    assert "B 400 (expected 800)" in message

    resp = await client.post("/gcode/send", json={"line": "M92"})
    assert "M92 X800.00" in resp.json()["response"]
    assert app.state.session.steps_report.reported["B"] == 400


# --- "Use the printer's own steps/mm" ----------------------------------------------------------


async def test_defaults(client):
    profiles = {p["id"]: p for p in (await client.get("/printer/profiles")).json()["profiles"]}
    assert profiles["printess-1"]["use_printer_steps"] is False
    assert profiles["printess-2"]["use_printer_steps"] is PRINTESS_2_USES_PRINTER_STEPS


async def test_option_on_sends_no_m92(client, monkeypatch):
    await use_printer_steps(client, "printess-1", True)
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    assert printer.executed == ["M115", "M92"]

    # Turned off for the selected profile: sent at once
    body = await use_printer_steps(client, "printess-1", False)
    assert body["use_printer_steps"] is False
    assert printer.executed[-2:] == [M92_1, "M92"]


async def test_option_is_kept_per_profile(client, data_dir):
    await use_printer_steps(client, "printess-1", True)
    flipped = not PRINTESS_2_USES_PRINTER_STEPS
    await use_printer_steps(client, "printess-2", flipped)
    stored = json.loads((data_dir / "settings.json").read_text())["printer"]
    assert stored["use_printer_steps"] == {"printess-1": True, "printess-2": flipped}

    # Back to a profile's default: no longer stored, so the default applies
    await use_printer_steps(client, "printess-2", PRINTESS_2_USES_PRINTER_STEPS)
    stored = json.loads((data_dir / "settings.json").read_text())["printer"]
    assert stored["use_printer_steps"] == {"printess-1": True}

    # The selected profile is unaffected by another's option
    assert (await client.get("/printer")).json()["use_printer_steps"] is True
    profiles = {p["id"]: p for p in (await client.get("/printer/profiles")).json()["profiles"]}
    assert profiles["printess-2"]["use_printer_steps"] is PRINTESS_2_USES_PRINTER_STEPS


async def test_option_survives_a_restart(client, data_dir):
    from backend.session import PrinterSession
    from backend.settings import SettingsStore

    await use_printer_steps(client, "printess-1", True)
    session = app.state.session
    restarted = PrinterSession(
        session.config,
        session.serial,
        session.worker,
        session.history,
        lambda event: None,
        session.temperature,
        SettingsStore(data_dir / "settings.json"),
    )
    assert restarted.profile.use_printer_steps is True
    assert restarted.profiles["printess-2"].use_printer_steps is PRINTESS_2_USES_PRINTER_STEPS


async def test_custom_profile_keeps_its_own(client, data_dir):
    nozzles = [n.model_dump() for n in PRINTESS_1.nozzles]
    resp = await client.put("/printer/custom", json={"nozzles": nozzles, "base": "printess-2"})
    assert resp.json()["use_printer_steps"] is PRINTESS_2_USES_PRINTER_STEPS  # copied from the base

    body = await use_printer_steps(client, "custom", not PRINTESS_2_USES_PRINTER_STEPS)
    assert body["use_printer_steps"] is not PRINTESS_2_USES_PRINTER_STEPS
    stored = json.loads((data_dir / "settings.json").read_text())["printer"]
    assert stored["custom"]["use_printer_steps"] is not PRINTESS_2_USES_PRINTER_STEPS
    assert stored["use_printer_steps"] == {}

    # Saving again without it keeps the Custom profile's
    resp = await client.put("/printer/custom", json={"nozzles": nozzles})
    assert resp.json()["use_printer_steps"] is not PRINTESS_2_USES_PRINTER_STEPS


async def test_option_change_doesnt_reset_the_calibration(client, monkeypatch):
    await connect(client, monkeypatch, make_printer())
    session = app.state.session
    session.zeroed = {"X", "Y", "Z"}
    await use_printer_steps(client, "printess-2", not PRINTESS_2_USES_PRINTER_STEPS)
    await use_printer_steps(client, "printess-1", True)
    assert session.zeroed == {"X", "Y", "Z"}


async def test_unknown_profile_is_refused(client):
    resp = await client.put("/printer/use-printer-steps", json={"profile": "nope", "enabled": True})
    assert resp.status_code == 400


# --- the virtual printer -------------------------------------------------------------------------


def test_virtual_printer_reports_steps_per_mm_like_marlin():
    printer = VirtualPrinter(speed=math.inf, sensors={}, busy_interval_s=None, steps_per_mm=3200)
    printer.run_direct("M92 X800 B1600.5")
    assert printer.run_direct("M92") == [
        "echo:; Steps per unit:",
        "echo:  M92 X800.00 Y3200.00 Z3200.00 A3200.00 B1600.50 C3200.00",
        "ok",
    ]
    m503 = printer.run_direct("M503")
    assert "echo:  M92 X800.00 Y3200.00 Z3200.00 A3200.00 B1600.50 C3200.00" in m503
    assert parse_steps_per_mm("\n".join(m503))["B"] == 1600.5


def test_virtual_printer_keeps_an_m92_until_powered_off():
    printer = VirtualPrinter(speed=math.inf, sensors={}, busy_interval_s=None, steps_per_mm=3200)
    printer.run_direct("M92 U800")  # a new axis, as a Custom profile could name
    printer.run_direct("M92 X800")
    assert printer.steps_per_mm["U"] == 800 and printer.steps_per_mm["X"] == 800
    printer.power_off()
    assert set(printer.steps_per_mm.values()) == {3200}


@pytest.fixture
def dev_mode(monkeypatch, data_dir):
    monkeypatch.setenv("OCTARIS_VIRTUAL_PRINTER", "1")
    monkeypatch.setenv("OCTARIS_VIRTUAL_PRINTER_SPEED", "1000")
    monkeypatch.setattr(virtual_printer, "_powered_steps", None)
    monkeypatch.setattr(virtual_printer, "DEV_OPTIONS", {"sensors": {}, "busy_interval_s": None})


async def test_dev_mode_printer_is_powered_off_only_by_a_disconnect(client, dev_mode, published):
    """A lost port reopened by itself keeps the M92 (the board stayed on);
    Disconnect powers it off, and the next connect starts from 3200."""
    manager = app.state.serial_manager
    await use_printer_steps(client, "printess-2", True)  # nothing sent that would undo the M92
    assert (await client.put("/printer", json={"profile": "printess-2"})).status_code == 200
    assert (await client.post("/connect", json={"port": "virtual"})).status_code == 200
    resp = await client.post("/gcode/send", json={"line": "M92 U800"})
    assert resp.status_code == 200
    assert any("U 800 (expected 3200)" in w for w in warnings(published()))

    manager._handle_disconnect(manager._serial)  # the USB cable, briefly
    await manager.send("M115")  # reopens it, as the temperature poll would
    assert manager._serial.steps_per_mm["U"] == 800

    await client.post("/disconnect")
    assert (await client.post("/connect", json={"port": "virtual"})).status_code == 200
    await wait_for(lambda: app.state.session.steps_report is not None)
    assert manager._serial.steps_per_mm["U"] == 3200


async def test_dev_mode_printer_has_the_selected_profiles_axes(client, dev_mode):
    assert (await client.put("/printer", json={"profile": "printess-2"})).status_code == 200
    assert (await client.post("/connect", json={"port": "virtual"})).status_code == 200
    report = app.state.session.steps_report
    if PRINTESS_2_USES_PRINTER_STEPS:
        # Nothing sent: the compiled-in 3200 on every axis of the 2.0
        assert report.reported == dict.fromkeys(PRINTESS_2.axes.all, 3200.0)
    assert report.mismatches == []
