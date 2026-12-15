"""What a new start of the backend keeps and what it doesn't: the "Needs
changes" choice for G-code uploads is kept (settings.json), the serial log
starts empty."""

from __future__ import annotations

import json

from backend.main import app
from tests.serial_fakes import attach, mock_port
from tests.test_app_settings import restart

# --- the "Needs changes" choice -----------------------------------------------------


async def test_no_choice_saved_at_first(client):
    # The client then defaults: .txt doesn't need changes, .gcode does
    assert (await client.get("/settings")).json()["gcode_needs_changes"] == {}


async def test_the_choice_is_kept_per_file_type_across_restarts(client, data_dir):
    resp = await client.put("/settings", json={"gcode_needs_changes": {"txt": False, "gcode": True}})
    assert resp.status_code == 200
    resp = await client.put("/settings", json={"gcode_needs_changes": {"txt": True, "gcode": True}})
    assert resp.json()["gcode_needs_changes"] == {"txt": True, "gcode": True}
    stored = json.loads((data_dir / "settings.json").read_text())
    assert stored["gcode_needs_changes"] == {"txt": True, "gcode": True}

    restart(data_dir)
    assert (await client.get("/settings")).json()["gcode_needs_changes"] == {"txt": True, "gcode": True}


async def test_saving_the_choice_keeps_the_other_settings(client):
    await client.put("/settings", json={"temperature_protocol": "printess"})
    await client.put("/settings", json={"gcode_needs_changes": {"txt": False}})
    settings = (await client.get("/settings")).json()
    assert settings["temperature_protocol"] == "printess"
    assert settings["gcode_needs_changes"] == {"txt": False}


async def test_an_unknown_file_type_is_refused(client):
    resp = await client.put("/settings", json={"gcode_needs_changes": {"stl": True}})
    assert resp.status_code == 422


# --- the serial log -------------------------------------------------------------------


async def test_the_serial_log_starts_empty_after_a_restart(client, data_dir):
    attach(app.state.serial_manager, mock_port())
    await client.post("/gcode/send", json={"line": "M114"})
    assert (await client.get("/gcode/log")).json()["entries"]

    await app.state.serial_manager.disconnect()
    restart(data_dir)

    assert (await client.get("/gcode/log")).json()["entries"] == []
    # Nothing of it was written to disk either (only a print's own traffic is)
    assert not data_dir.exists() or list(data_dir.rglob("*")) == []


async def test_reconnecting_keeps_the_log(client):
    attach(app.state.serial_manager, mock_port())
    await client.post("/gcode/send", json={"line": "M114"})
    await app.state.serial_manager.disconnect()
    attach(app.state.serial_manager, mock_port(), "/dev/fake2")

    contents = [e["content"] for e in (await client.get("/gcode/log")).json()["entries"]]
    assert "M114" in contents
