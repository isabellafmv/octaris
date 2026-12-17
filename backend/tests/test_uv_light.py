"""The Printess 2.0's UV light (M355): percent to PWM, the "Has UV light"
setting, the commands, the refusals, tracking every M355 sent, the read-back
on connect, and turning it off on Stop, disconnect and shutdown (not at the
end of a print)."""

from __future__ import annotations

import asyncio
import json
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend import uv_light
from backend.gcode_processor import process_gcode
from backend.main import app
from backend.printer import BUILTIN_PROFILES, PrinterProfile, custom_profile
from backend.queue_worker import PrintStatus
from backend.uv_light import (
    UNAVAILABLE,
    UNSUPPORTED,
    UV_AUTO_OFF,
    parse_report,
    percent_to_pwm,
    pwm_to_percent,
)
from backend.virtual_printer import VirtualPrinter
from tests.test_app_settings import restart
from tests.test_bed_copies import upload_gcode
from tests.test_custom_profile import zero
from tests.test_print_gate import connect_fake_serial, set_status
from tests.test_relative_printing import RAW_SAMPLE, wait_for

PRINTESS_1 = PrinterProfile.model_validate(BUILTIN_PROFILES["printess-1"])
PRINTESS_2 = PrinterProfile.model_validate(BUILTIN_PROFILES["printess-2"])
# The sample print, with an M355 halfway through its first layer
UV_SAMPLE = RAW_SAMPLE.replace("G1 F200 X20 Y20 E1.0", "G1 F200 X20 Y20 E1.0\nM355 S1 P200 ; cure", 1)


# --- helpers -------------------------------------------------------------------------------


async def select(client, profile: str) -> None:
    resp = await client.put("/printer", json={"profile": profile})
    assert resp.status_code == 200, resp.text


async def has_uv_light(client, enabled: bool = True, profile: str = "printess-2"):
    return await client.put("/settings", json={"uv_light": {profile: enabled}})


async def enable_uv(client) -> None:
    await select(client, "printess-2")
    resp = await has_uv_light(client)
    assert resp.status_code == 200, resp.text


def make_printer(**options) -> VirtualPrinter:
    return VirtualPrinter(
        speed=math.inf, sensors={}, busy_interval_s=None, axes=PRINTESS_2.axes.all, **options
    )


async def connect(client, monkeypatch, printer: VirtualPrinter) -> None:
    monkeypatch.setattr("backend.serial_manager._open_port", lambda port, baud: printer)
    resp = await client.post("/connect", json={"port": "/dev/fake"})
    assert resp.status_code == 200, resp.text


@pytest.fixture
async def printer(client, monkeypatch) -> VirtualPrinter:
    """The Printess 2.0 with "Has UV light" ticked, connected to a virtual printer."""
    await enable_uv(client)
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    return printer


@pytest.fixture
def events(client):
    _, queue = app.state.event_bus.subscribe()
    out: list[dict] = []

    def drain() -> list[dict]:
        while not queue.empty():
            event = queue.get_nowait()
            if event["type"] == "uv":
                out.append(event)
        return out

    return drain


def m355s(printer: VirtualPrinter) -> list[str]:
    return [c for c in printer.executed if c.startswith("M355")]


async def uv(client, on: bool, brightness: float | None = None):
    body: dict = {"on": on}
    if brightness is not None:
        body["brightness"] = brightness
    return await client.put("/uv", json=body)


async def state(client) -> dict:
    return (await client.get("/uv")).json()


# --- percent to PWM ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "percent, pwm",
    [(0, 0), (1, 3), (50, 128), (100, 255), (30, 77), (10, 26), (-5, 0), (150, 255), (1e9, 255)],
)
def test_percent_to_pwm(percent, pwm):
    assert percent_to_pwm(percent) == pwm


def test_out_of_range_and_not_a_number():
    assert percent_to_pwm(-math.inf) == 0
    assert percent_to_pwm(math.inf) == 255
    assert percent_to_pwm(math.nan) == 0


def test_every_percent_comes_back_from_its_pwm():
    assert all(pwm_to_percent(percent_to_pwm(p)) == p for p in range(101))
    assert pwm_to_percent(128) == 50
    assert pwm_to_percent(255) == 100


@pytest.mark.parametrize(
    "reply, report",
    [
        ("echo:Case light: on\nok", (True, None)),
        ("echo:Case light: ON\nok", (True, None)),
        ("echo:Case light: 128\nok", (True, 128)),
        ("echo:Case light: off\nok", (False, None)),
        ("echo:Case light: OFF\nok", (False, None)),
        ("echo:Case Light 64\nok", (True, 64)),
        ("ok", None),
        ('echo:Unknown command: "M355"\nok', None),
    ],
)
def test_parses_marlins_report(reply, report):
    assert parse_report(reply) == report


# --- the profile and the setting -----------------------------------------------------------------


def test_only_the_printess_2_can_have_a_uv_light():
    assert PRINTESS_2.uv_light_available
    assert not PRINTESS_1.uv_light_available
    nozzles = [n.model_dump() for n in PRINTESS_2.nozzles]
    assert not custom_profile(PRINTESS_2, nozzles, True).uv_light_available


async def test_the_setting_is_saved_and_kept_across_restarts(client, data_dir):
    resp = await has_uv_light(client)
    assert resp.status_code == 200, resp.text
    assert resp.json()["uv_light"] == {"printess-2": True}
    assert json.loads((data_dir / "settings.json").read_text())["uv_light"] == {"printess-2": True}

    restart(data_dir)
    assert (await client.get("/settings")).json()["uv_light"] == {"printess-2": True}
    await select(client, "printess-2")
    assert (await state(client))["available"]

    # Unticked: the entry goes
    assert (await has_uv_light(client, False)).json()["uv_light"] == {}
    restart(data_dir)
    assert (await client.get("/settings")).json()["uv_light"] == {}


async def test_the_brightness_is_saved_and_kept_across_restarts(client, printer, data_dir):
    assert (await uv(client, True, 40)).status_code == 200
    assert json.loads((data_dir / "settings.json").read_text())["uv_brightness"] == 40

    restart(data_dir)
    assert (await state(client))["brightness"] == 40


@pytest.mark.parametrize("profile", ["printess-1", "nope"])
async def test_the_setting_is_refused_for_a_profile_without_a_uv_light(client, profile):
    resp = await has_uv_light(client, profile=profile)
    assert resp.status_code == 400
    assert "only the Printess 2.0" in resp.json()["detail"]


async def test_the_custom_profile_never_has_one(client, data_dir):
    nozzles = [n.model_dump() for n in PRINTESS_2.nozzles]
    resp = await client.put("/printer/custom", json={"nozzles": nozzles, "base": "printess-2"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["uv_light_available"] is False
    assert (await has_uv_light(client, profile="custom")).status_code == 400

    # Not even one written into settings.json by hand
    path = data_dir / "settings.json"
    data = json.loads(path.read_text())
    data["printer"]["custom"]["uv_light_available"] = True
    data["uv_light"] = {"custom": True}
    path.write_text(json.dumps(data))
    restart(data_dir)
    assert app.state.session.profile.id == "custom"
    assert not app.state.session.profile.uv_light_available
    assert not (await state(client))["available"]


# --- refusals ---------------------------------------------------------------------------------


async def test_refused_on_the_printess_1(client, monkeypatch):
    await connect(client, monkeypatch, make_printer())
    resp = await uv(client, True, 50)
    assert resp.status_code == 400
    assert resp.json()["detail"] == UNAVAILABLE
    assert await state(client) == {
        "available": False,
        "capable": False,
        "on": None,
        "brightness": 100,
        "pwm": 255,
        "supported": None,
    }


async def test_refused_on_custom(client, monkeypatch):
    nozzles = [n.model_dump() for n in PRINTESS_2.nozzles]
    await client.put("/printer/custom", json={"nozzles": nozzles, "base": "printess-2"})
    await connect(client, monkeypatch, make_printer())
    resp = await uv(client, True)
    assert resp.status_code == 400
    assert resp.json()["detail"] == UNAVAILABLE


async def test_refused_on_the_printess_2_with_the_box_unticked(client, monkeypatch):
    await select(client, "printess-2")
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    assert (await state(client))["capable"]
    assert not (await state(client))["available"]
    resp = await uv(client, True)
    assert resp.status_code == 400
    assert resp.json()["detail"] == UNAVAILABLE
    assert m355s(printer) == []  # not even read back


async def test_refused_when_not_connected(client):
    await enable_uv(client)
    resp = await uv(client, True)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Printer not connected"


async def test_brightness_out_of_range_is_refused(client, printer):
    assert (await uv(client, True, 101)).status_code == 422
    assert (await uv(client, True, -1)).status_code == 422


# --- the commands ----------------------------------------------------------------------------


async def test_on_off_and_brightness(client, printer, events):
    resp = await uv(client, True, 50)
    assert resp.status_code == 200, resp.text
    assert resp.json()["command"] == "M355 S1 P128"
    assert printer.light_on and printer.light_pwm == 128
    assert await state(client) == {
        "available": True,
        "capable": True,
        "on": True,
        "brightness": 50,
        "pwm": 128,
        "supported": True,
    }

    assert (await uv(client, True, 1)).json()["command"] == "M355 S1 P3"
    assert (await uv(client, True, 0)).json()["command"] == "M355 S1 P0"
    assert (await state(client))["on"] is True  # on, at 0 %
    assert (await uv(client, False)).json()["command"] == "M355 S0"
    assert not printer.light_on
    # On without a brightness: the last one
    assert (await uv(client, True)).json()["command"] == "M355 S1 P0"
    assert (await uv(client, True, 100)).json()["command"] == "M355 S1 P255"

    assert m355s(printer) == [
        "M355",  # the read-back on connect
        "M355 S1 P128",
        "M355 S1 P3",
        "M355 S1 P0",
        "M355 S0",
        "M355 S1 P0",
        "M355 S1 P255",
    ]
    # Every window hears about it
    assert [(e["on"], e["pwm"]) for e in events()][-2:] == [(True, 0), (True, 255)]


async def test_off_with_a_brightness_only_remembers_it(client, printer, data_dir):
    resp = await uv(client, False, 20)
    assert resp.json()["command"] == "M355 S0"
    assert resp.json()["brightness"] == 20
    assert json.loads((data_dir / "settings.json").read_text())["uv_brightness"] == 20
    assert (await uv(client, True)).json()["command"] == "M355 S1 P51"


async def test_the_brightness_setting_is_used_by_the_next_on(client, printer):
    resp = await client.put("/settings", json={"uv_brightness": 10})
    assert resp.status_code == 200
    assert (await state(client))["brightness"] == 10
    assert (await uv(client, True)).json()["command"] == "M355 S1 P26"


@pytest.mark.parametrize("status", [PrintStatus.PRINTING, PrintStatus.PAUSED])
async def test_allowed_during_a_print(client, status):
    await enable_uv(client)
    connect_fake_serial()
    app.state.serial_manager.send = AsyncMock(return_value="echo:Case light: 128\nok")
    set_status(status)

    resp = await uv(client, True, 50)
    assert resp.status_code == 200, resp.text
    app.state.serial_manager.send.assert_awaited_once_with("M355 S1 P128", timeout_s=uv_light.UV_TIMEOUT_S)


async def test_goes_out_between_print_lines(client, monkeypatch):
    await enable_uv(client)
    printer = VirtualPrinter(planner_depth=2, speed=20, busy_interval_s=None, axes=PRINTESS_2.axes.all)
    await connect(client, monkeypatch, printer)
    worker = app.state.queue_worker
    await zero(client, ["syringe-1"])
    assert (await upload_gcode(client, RAW_SAMPLE, ["syringe-1"])).status_code == 200
    assert (await client.post("/print/start")).status_code == 200
    await wait_for(lambda: worker.lines_sent >= 3)

    assert (await uv(client, True, 50)).status_code == 200
    assert worker.status == PrintStatus.PRINTING
    await wait_for(lambda: worker.status == PrintStatus.COMPLETED)
    assert "M355 S1 P128" in printer.executed
    # A print line went out after it: the print carried on
    assert any(line.startswith("N") for line in printer.received[printer.received.index("M355 S1 P128") :])


# --- tracking every M355 -----------------------------------------------------------------------


async def test_tracked_from_take_over(client, printer):
    resp = await client.post("/gcode/send", json={"line": "M355 S1 P64 ; from the console"})
    assert resp.status_code == 200
    assert await state(client) == {
        "available": True,
        "capable": True,
        "on": True,
        "brightness": 25,
        "pwm": 64,
        "supported": True,
    }
    await client.post("/gcode/send", json={"line": "M355 S0"})
    assert (await state(client))["on"] is False


async def test_tracked_without_a_report(client, printer, monkeypatch):
    """A firmware that answers only "ok": the command's own S and P."""
    monkeypatch.setattr(printer, "_case_light", lambda params: ["ok"])
    await client.post("/gcode/send", json={"line": "M355 P200"})
    assert (await state(client))["on"] is False  # as read back; P alone doesn't switch it
    await client.post("/gcode/send", json={"line": "M355 S1"})
    assert (await state(client))["on"] is True
    assert (await state(client))["pwm"] == 200
    await client.post("/gcode/send", json={"line": "M355 S0"})
    assert (await state(client))["on"] is False


@pytest.mark.parametrize("needs_changes", [True, False])
async def test_tracked_from_a_prints_m355_which_is_sent_unchanged(client, printer, needs_changes):
    worker = app.state.queue_worker
    await zero(client, ["syringe-1"])
    resp = await upload_gcode(client, UV_SAMPLE, ["syringe-1"], needs_changes=needs_changes)
    assert resp.status_code == 200, resp.text
    assert (await client.post("/print/start")).status_code == 200
    await wait_for(lambda: worker.status == PrintStatus.COMPLETED)

    assert "M355 S1 P200 ; cure" in app.state.session.loaded.gcode.lines
    assert "M355 S1 P200" in printer.executed
    assert (await state(client))["on"] is True
    assert (await state(client))["pwm"] == 200
    assert (await state(client))["brightness"] == 78


def test_the_processor_keeps_m355():
    gcode = process_gcode(UV_SAMPLE, [PRINTESS_2.nozzles[0]], axes=PRINTESS_2.axes)
    assert "M355 S1 P200 ; cure" in gcode.lines


# --- reading the state back on connect -----------------------------------------------------------


@pytest.mark.parametrize("on, pwm", [(True, 128), (False, 255)])
async def test_read_back_on_connect(client, monkeypatch, on, pwm):
    await enable_uv(client)
    printer = make_printer()
    printer.light_on, printer.light_pwm = on, pwm
    await connect(client, monkeypatch, printer)
    assert m355s(printer) == ["M355"]
    got = await state(client)
    assert (got["on"], got["pwm"], got["supported"]) == (on, pwm, True)


async def test_firmware_without_m355(client, monkeypatch):
    await enable_uv(client)
    printer = make_printer(case_light=False)
    await connect(client, monkeypatch, printer)
    assert (await state(client))["supported"] is False
    resp = await uv(client, True)
    assert resp.status_code == 400
    assert resp.json()["detail"] == UNSUPPORTED
    assert m355s(printer) == ["M355"]

    # Nothing to turn off on Stop or disconnect either
    await client.post("/print/stop")
    assert (await client.post("/disconnect")).status_code == 200
    assert m355s(printer) == ["M355"]
    # Unknown again once disconnected
    assert (await state(client))["supported"] is None


async def test_not_read_back_without_the_setting(client, monkeypatch):
    await select(client, "printess-2")
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    assert m355s(printer) == []


async def test_ticking_the_box_while_connected_reads_it_back(client, monkeypatch):
    await select(client, "printess-2")
    printer = make_printer()
    printer.light_on = True
    await connect(client, monkeypatch, printer)
    assert (await has_uv_light(client)).status_code == 200
    assert m355s(printer) == ["M355"]
    assert (await state(client))["on"] is True


# --- turning it off by itself ------------------------------------------------------------------


def test_the_occasions():
    assert set(UV_AUTO_OFF) == {"stop", "disconnect", "shutdown"}
    assert "print_end" not in UV_AUTO_OFF


async def test_off_on_stop_after_m410(client, printer):
    await uv(client, True, 50)
    resp = await client.post("/print/stop")
    assert resp.status_code == 200
    received = printer.received
    assert received.index("M355 S0") > received.index("M410")
    assert not printer.light_on
    assert (await state(client))["on"] is False


async def test_off_on_stop_during_a_print(client, printer):
    worker = app.state.queue_worker
    await zero(client, ["syringe-1"])
    assert (await upload_gcode(client, UV_SAMPLE, ["syringe-1"])).status_code == 200
    printer.hold_at("G1 F200 Y10 U-0.5", 0.5)
    assert (await client.post("/print/start")).status_code == 200
    await wait_for(printer.held.is_set)
    await uv(client, True, 50)
    resp = await client.post("/print/stop")
    assert resp.json()["status"] == "stopped"
    received = printer.received
    assert received.index("M355 S0") > received.index("M410")
    assert not printer.light_on
    assert worker.status == PrintStatus.STOPPED


async def test_off_on_disconnect_before_the_port_closes(client, printer):
    await uv(client, True, 50)
    assert (await client.post("/disconnect")).status_code == 200
    assert printer.executed[-1] == "M355 S0"
    assert not app.state.serial_manager.is_connected
    assert (await state(client))["on"] is None


async def test_off_on_shutdown(client, printer, monkeypatch):
    monkeypatch.setattr(app.state, "uvicorn_server", SimpleNamespace(should_exit=False), raising=False)
    await uv(client, True, 50)
    assert (await client.post("/shutdown")).status_code == 200
    assert printer.executed[-1] == "M355 S0"
    assert not app.state.serial_manager.is_connected


async def test_off_when_the_lifespan_ends(client, printer):
    await uv(client, True, 50)
    await app.state.session.shutdown()
    assert printer.executed[-1] == "M355 S0"


async def test_shutdown_does_not_wait_forever_for_the_off(client, printer, monkeypatch):
    monkeypatch.setattr("backend.session.SHUTDOWN_UV_TIMEOUT_S", 0.05)

    async def stuck(command: str, timeout_s: float) -> str:
        await asyncio.sleep(10)
        return "ok"

    monkeypatch.setattr(app.state.session.uv, "_send", stuck)
    await app.state.session.shutdown()
    assert not app.state.serial_manager.is_connected


async def test_not_off_at_the_end_of_a_print(client, printer):
    worker = app.state.queue_worker
    await uv(client, True, 50)
    await zero(client, ["syringe-1"])
    assert (await upload_gcode(client, RAW_SAMPLE, ["syringe-1"])).status_code == 200
    assert (await client.post("/print/start")).status_code == 200
    await wait_for(lambda: worker.status == PrintStatus.COMPLETED)
    await asyncio.sleep(0.05)
    assert m355s(printer) == ["M355", "M355 S1 P128"]
    assert printer.light_on


async def test_off_at_the_end_of_a_print_once_listed(client, printer, monkeypatch):
    """The one constant to change: with "print_end" in UV_AUTO_OFF, the
    light goes off when a print completes."""
    monkeypatch.setattr("backend.session.UV_AUTO_OFF", UV_AUTO_OFF | {"print_end"})
    monkeypatch.setattr("backend.uv_light.UV_AUTO_OFF", UV_AUTO_OFF | {"print_end"})
    worker = app.state.queue_worker
    await uv(client, True, 50)
    await zero(client, ["syringe-1"])
    assert (await upload_gcode(client, RAW_SAMPLE, ["syringe-1"])).status_code == 200
    assert (await client.post("/print/start")).status_code == 200
    await wait_for(lambda: worker.status == PrintStatus.COMPLETED)
    await wait_for(lambda: not printer.light_on)
    assert m355s(printer)[-1] == "M355 S0"


async def test_no_off_without_the_setting(client, monkeypatch):
    await select(client, "printess-2")
    printer = make_printer()
    await connect(client, monkeypatch, printer)
    await client.post("/print/stop")
    await client.post("/disconnect")
    assert m355s(printer) == []


async def test_off_when_the_box_is_unticked_while_on(client, printer):
    await uv(client, True, 50)
    assert (await has_uv_light(client, False)).status_code == 200
    assert m355s(printer)[-1] == "M355 S0"
    assert not printer.light_on
    assert not (await state(client))["available"]


async def test_off_when_switching_to_a_profile_without_one(client, printer):
    await uv(client, True, 50)
    await select(client, "printess-1")
    assert m355s(printer)[-1] == "M355 S0"
    assert not (await state(client))["capable"]
    # Back on the Printess 2.0: read back
    await select(client, "printess-2")
    assert m355s(printer)[-1] == "M355"
    assert (await state(client))["on"] is False


# --- the virtual printer --------------------------------------------------------------------------


def test_virtual_printer_m355():
    printer = make_printer()
    assert printer.run_direct("M355") == ["echo:Case light: off", "ok"]
    assert printer.run_direct("M355 S1 P128") == ["echo:Case light: 128", "ok"]
    assert printer.run_direct("M355") == ["echo:Case light: 128", "ok"]
    assert printer.run_direct("M355 P300") == ["echo:Case light: 255", "ok"]
    assert printer.run_direct("M355 S0") == ["echo:Case light: off", "ok"]
    assert printer.run_direct("M355 S1") == ["echo:Case light: 255", "ok"]
    printer.power_off()
    assert printer.run_direct("M355") == ["echo:Case light: off", "ok"]


def test_virtual_printer_without_m355():
    printer = make_printer(case_light=False)
    assert printer.run_direct("M355 S1 P128") == ['echo:Unknown command: "M355"', "ok"]
    assert not printer.light_on


def test_dev_mode_option(monkeypatch):
    from backend import virtual_printer

    monkeypatch.setenv("OCTARIS_VIRTUAL_PRINTER_NO_M355", "1")
    printer = virtual_printer.open_virtual()
    try:
        assert printer.case_light is False
    finally:
        printer.close()
