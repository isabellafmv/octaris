"""The port list: every port listed, known printer boards first and labelled,
other USB serial ports next, the rest (Bluetooth, built-in) last; the last
port that connected; and the firmware read with M115 on connect."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.database import init_db
from backend.main import app, wire
from backend.serial_manager import describe_ports, firmware_name
from backend.settings import SettingsStore
from backend.virtual_printer import VirtualPrinter
from tests.conftest import make_config


def port(device: str, description: str = "n/a", vid: int | None = None, hwid: str = "n/a"):
    """What pyserial's comports() lists (a ListPortInfo), as far as it's read."""
    return SimpleNamespace(device=device, description=description, vid=vid, hwid=hwid)


def listed(ports, system: str) -> list[tuple[str, str, str, bool]]:
    return [(p["device"], p["group"], p["label"], p["likely_printer"]) for p in describe_ports(ports, system)]


def test_windows_lists_every_port_with_known_boards_first():
    ports = [
        port("COM1", "Communications Port (COM1)", hwid="ACPI\\PNP0501\\1"),
        port("COM5", "Standard Serial over Bluetooth link (COM5)", hwid="BTHENUM\\{0000}"),
        port("COM7", "USB Serial Device (COM7)", vid=0x1234, hwid="USB VID:PID=1234:0001"),
        port("COM3", "USB Serial Device (COM3)", vid=0x0483, hwid="USB VID:PID=0483:5740"),
        port("COM8", "USB Serial Device (COM8)", vid=0x1D50, hwid="USB VID:PID=1D50:60EC"),
        port("COM4", "STMicroelectronics Virtual COM Port (COM4)"),
        port("COM9", "Arduino Mega 2560 (COM9)", vid=0x2341),
    ]
    assert listed(ports, "Windows") == [
        ("COM3", "printer", "STM32 (Octopus)", True),
        ("COM8", "printer", "Duet", True),  # not shown before: the Duet's vendor ID isn't STM32's
        ("COM4", "printer", "STM32 (Octopus)", True),  # no vendor ID: by its description
        ("COM9", "printer", "Arduino", True),
        ("COM7", "usb", "USB Serial Device (COM7)", False),
        ("COM1", "other", "Communications Port (COM1)", False),
        ("COM5", "other", "Standard Serial over Bluetooth link (COM5)", False),
    ]


@pytest.mark.parametrize(
    ("vid", "label"),
    [
        (0x0483, "STM32 (Octopus)"),
        (0x1D50, "Duet"),
        (0x2341, "Arduino"),
        (0x2A03, "Arduino"),
        (0x1A86, "CH340"),
        (0x0403, "FTDI"),
        (0x10C4, "CP210x"),
    ],
)
def test_known_boards_by_vendor_id(vid, label):
    [described] = describe_ports([port("COM3", "USB Serial Device (COM3)", vid=vid)], "Windows")
    assert (described["label"], described["likely_printer"], described["group"]) == (label, True, "printer")


def test_macos_drops_tty_twins_and_greys_bluetooth():
    ports = [
        port("/dev/cu.Bluetooth-Incoming-Port"),
        port("/dev/tty.Bluetooth-Incoming-Port"),
        port("/dev/cu.debug-console"),
        port("/dev/cu.usbmodem2101", "Octopus", vid=0x0483, hwid="USB VID:PID=0483:5740"),
        port("/dev/tty.usbmodem2101", "Octopus", vid=0x0483, hwid="USB VID:PID=0483:5740"),
        port("/dev/cu.usbserial-110", "USB Serial"),  # a USB port listed without its vendor ID
        port("/dev/cu.usbmodem14301", "Duet 3", vid=0x1D50),
    ]
    assert listed(ports, "Darwin") == [
        ("/dev/cu.usbmodem2101", "printer", "STM32 (Octopus)", True),
        ("/dev/cu.usbmodem14301", "printer", "Duet", True),
        ("/dev/cu.usbserial-110", "usb", "USB Serial", False),
        ("/dev/cu.Bluetooth-Incoming-Port", "other", "Serial port", False),
        ("/dev/cu.debug-console", "other", "Serial port", False),
    ]


def test_macos_keeps_a_tty_port_without_a_cu_twin():
    assert [p["device"] for p in describe_ports([port("/dev/tty.lonely")], "Darwin")] == ["/dev/tty.lonely"]


def test_linux_lists_built_in_ports_last():
    ports = [
        port("/dev/ttyS0", "ttyS0"),
        port("/dev/ttyACM0", "Duet 3", vid=0x1D50),
        port("/dev/ttyUSB0", "FT232R USB UART", vid=0x0403),
        port("/dev/ttyUSB1", "USB2.0-Serial"),
        port("/dev/rfcomm0", "rfcomm0 Bluetooth"),
    ]
    assert listed(ports, "Linux") == [
        ("/dev/ttyACM0", "printer", "Duet", True),
        ("/dev/ttyUSB0", "printer", "FTDI", True),
        ("/dev/ttyUSB1", "usb", "USB2.0-Serial", False),
        ("/dev/ttyS0", "other", "ttyS0", False),
        ("/dev/rfcomm0", "other", "rfcomm0 Bluetooth", False),
    ]


def test_a_bluetooth_port_is_never_a_likely_printer():
    # Some Bluetooth stacks report a vendor ID of a serial chip
    [described] = describe_ports([port("COM6", "Bluetooth CH340 bridge", vid=0x1A86)], "Windows")
    assert (described["group"], described["likely_printer"]) == ("other", False)


def test_ports_are_not_opened():
    with (
        patch("backend.serial_manager.serial.tools.list_ports.comports", return_value=[port("COM3")]),
        patch("backend.serial_manager.platform.system", return_value="Windows"),
        patch("backend.serial_manager.serial.Serial") as opened,
    ):
        from backend.serial_manager import SerialManager

        assert [p["device"] for p in SerialManager.list_ports()] == ["COM3"]
    opened.assert_not_called()


# --- firmware -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "name"),
    [
        (
            "FIRMWARE_NAME:Marlin 2.1.2.4 (Github) SOURCE_CODE_URL:github.com/MarlinFirmware/Marlin "
            "PROTOCOL_VERSION:1.0 MACHINE_TYPE:Printess EXTRUDER_COUNT:1\nCap:EEPROM:0\nok",
            "Marlin 2.1.2.4",
        ),
        (
            "FIRMWARE_NAME:Marlin bugfix-2.1.x (Jun  1 2024 12:00:00) SOURCE_CODE_URL:x\nok",
            "Marlin bugfix-2.1.x",
        ),
        (
            "FIRMWARE_NAME: RepRapFirmware for Duet 3 MB6HC FIRMWARE_VERSION: 3.5.1 ELECTRONICS: Duet 3",
            "RepRapFirmware for Duet 3 MB6HC 3.5.1",
        ),
        ("FIRMWARE_NAME:Marlin\nok", "Marlin"),
        ("ok", None),
        ('echo:Unknown command: "M115"\nok', None),
    ],
)
def test_firmware_name(reply, name):
    assert firmware_name(reply) == name


def opens_virtual_printers(monkeypatch) -> list[VirtualPrinter]:
    printers: list[VirtualPrinter] = []

    def open_port(port, baud):
        printers.append(VirtualPrinter(speed=float("inf"), sensors={}, busy_interval_s=None))
        return printers[-1]

    monkeypatch.setattr("backend.serial_manager._open_port", open_port)
    return printers


async def test_firmware_is_read_on_connect_and_forgotten_on_disconnect(client, monkeypatch):
    printers = opens_virtual_printers(monkeypatch)
    published: list[dict] = []
    app.state.event_bus.listen(published.append)

    assert (await client.post("/connect", json={"port": "/dev/cu.usbmodem1"})).status_code == 200

    assert printers[0].executed[0] == "M115"
    assert (await client.get("/status")).json()["firmware"] == "Marlin 2.1.2.5"
    assert {
        "type": "printer",
        "connected": True,
        "port": "/dev/cu.usbmodem1",
        "firmware": "Marlin 2.1.2.5",
    } in (published)

    await client.post("/disconnect")
    assert (await client.get("/status")).json()["firmware"] is None


# --- the last port ------------------------------------------------------------------


async def test_last_port_is_remembered_across_restarts(client, monkeypatch, data_dir):
    opens_virtual_printers(monkeypatch)
    with patch("backend.serial_manager.serial.tools.list_ports.comports", return_value=[]):
        assert (await client.get("/ports")).json()["last_port"] is None

        assert (await client.post("/connect", json={"port": "COM8"})).status_code == 200
        assert (await client.get("/ports")).json()["last_port"] == "COM8"

        # A new backend on the same settings.json
        await app.state.serial_manager.disconnect()
        app.state.history._traffic.stop()
        app.state.db.close()
        wire(app, make_config(), init_db(Path(":memory:")), SettingsStore(data_dir / "settings.json"))
        assert (await client.get("/ports")).json()["last_port"] == "COM8"


async def test_a_failed_connect_doesnt_change_the_last_port(client, monkeypatch):
    opens_virtual_printers(monkeypatch)
    assert (await client.post("/connect", json={"port": "COM8"})).status_code == 200
    await client.post("/disconnect")

    monkeypatch.setattr(
        "backend.serial_manager._open_port", lambda port, baud: (_ for _ in ()).throw(OSError("busy"))
    )
    assert (await client.post("/connect", json={"port": "COM9"})).status_code == 400
    assert (await client.get("/ports")).json()["last_port"] == "COM8"
