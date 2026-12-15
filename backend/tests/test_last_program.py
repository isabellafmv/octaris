"""The last program loaded stays loaded across restarts (like Pronterface),
until another file is loaded or it is cleared; the calibration and any
resume checkpoint are not kept. A program that doesn't fit the printer
profile any more isn't restored, and the reason is given."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from backend.gcode_processor import ProcessedGcode
from backend.main import app
from backend.program_store import PROGRAM_FILE
from backend.queue_worker import PrintStatus
from tests.serial_fakes import attach
from tests.test_app_settings import restart
from tests.test_relative_printing import LAB_FILE, RAW_SAMPLE, make_printer, wait_for

# Small enough for the left and right syringes' copies to fit on the bed
SMALL = "G90\nM82\nG1 X0 Y0 Z0.3 F300\nG1 X-5 Y5 E0.5 F200\nG1 X-10 Y0 E1 F200\nG1 Z5 F300\n"


async def upload(client, raw: str = RAW_SAMPLE, nozzles=("left",), filename="sample.gcode", **params):
    resp = await client.post(
        "/upload/gcode",
        params={"nozzles": list(nozzles), **params},
        files={"file": (filename, raw.encode(), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def program(client) -> dict:
    return (await client.get("/gcode/program")).json()


async def test_nothing_loaded(client):
    assert await program(client) == {"program": None, "restore_error": None}


async def test_the_loaded_program_is_restored_after_a_restart(client, data_dir):
    uploaded = await upload(client, raw=SMALL, nozzles=("left", "right"))
    lines = (await client.get("/gcode/loaded")).text
    assert (data_dir / PROGRAM_FILE).exists()

    restart(data_dir)

    body = await program(client)
    assert body["restore_error"] is None
    restored = body["program"]
    assert restored["restored"] is True
    assert restored["filename"] == "sample.gcode"
    assert restored["nozzles"] == ["left", "right"]
    assert restored["source"] == "gcode"
    assert restored["needs_changes"] is True
    assert restored["edited"] is False
    assert restored["lines_total"] == uploaded["lines_total"]
    assert restored["preview_lines"] == uploaded["preview_lines"]
    assert restored["time_estimate_s"] == uploaded["time_estimate_s"]
    assert (await client.get("/gcode/loaded")).text == lines
    # The selection follows the program; the calibration is not kept
    status = (await client.get("/status")).json()
    assert status["nozzles"] == ["left", "right"]
    assert status["calibrated"] is False
    assert status["resumable"] is False


async def test_a_restored_program_prints_once_zeroed_again(client, data_dir):
    await upload(client)
    restart(data_dir)
    printer = make_printer()
    attach(app.state.serial_manager, printer)

    resp = await client.post("/print/start")
    assert resp.status_code == 400
    assert "not calibrated" in resp.json()["detail"]

    app.state.session.zeroed = {"X", "Y", "Z", "A"}
    assert (await client.post("/print/start")).status_code == 200
    await wait_for(lambda: app.state.queue_worker.status == PrintStatus.COMPLETED)
    # The same moves as before the restart: see test_relative_printing
    assert printer.position["Z"] == 5.5


async def test_a_file_sent_as_uploaded_and_edited_keeps_both(client, data_dir):
    await upload(client, raw=LAB_FILE, filename="flow.txt", needs_changes="false")
    lines = (await client.get("/gcode/loaded")).text.splitlines()
    edited = "\n".join([*lines[:-1], "G1 Z6 F300 ; clear"])
    resp = await client.put("/gcode/loaded", content=edited.encode(), headers={"Content-Type": "text/plain"})
    assert resp.status_code == 200, resp.text

    restart(data_dir)

    restored = (await program(client))["program"]
    assert (restored["filename"], restored["needs_changes"], restored["edited"]) == ("flow.txt", False, True)
    assert (await client.get("/gcode/loaded")).text == edited
    assert app.state.session.loaded.as_uploaded


async def test_an_stl_keeps_its_settings(client, data_dir, tmp_path):
    sliced = ProcessedGcode(lines=["G91", "G1 X1 F300"], start_position={"X": 0.0, "Y": 0.0, "Z": 0.0})
    with (
        patch("backend.session.slice_model", AsyncMock(return_value=sliced)),
        patch("backend.session.DATA_DIR", tmp_path),
    ):
        resp = await client.post(
            "/upload",
            params={"layer_height": 0.3},
            files={"file": ("cube.stl", b"solid", "application/octet-stream")},
        )
    assert resp.status_code == 200, resp.text

    restart(data_dir)

    loaded = app.state.session.loaded
    assert (loaded.filename, loaded.source, loaded.settings["layer_height"]) == ("cube.stl", "stl", 0.3)
    assert loaded.gcode.start_position == {"X": 0.0, "Y": 0.0, "Z": 0.0}
    assert (await program(client))["program"]["needs_changes"] is None


async def test_print_anyway_is_not_restored(client, data_dir):
    off_bed = RAW_SAMPLE.replace("G1 F200 X20 Y20 E1.0", "G1 F200 X45 Y20 E1.0")
    assert (await upload(client, raw=off_bed, ignore_bed_limits="true"))["bed_limits_ignored"]

    restart(data_dir)

    assert (await program(client))["program"]["bed_limits_ignored"] is False
    assert not app.state.session.loaded.bed_limits_ignored


async def test_another_file_replaces_it(client, data_dir):
    await upload(client, filename="first.gcode")
    await upload(client, filename="second.gcode")
    restart(data_dir)
    assert (await program(client))["program"]["filename"] == "second.gcode"


async def test_clear_unloads_it_for_good(client, data_dir):
    await upload(client)

    resp = await client.delete("/gcode/loaded")

    assert resp.status_code == 200
    assert resp.json() == {"status": "idle"}
    assert app.state.session.loaded is None
    assert not (data_dir / PROGRAM_FILE).exists()
    restart(data_dir)
    assert await program(client) == {"program": None, "restore_error": None}


async def test_clear_is_refused_during_a_print(client):
    await upload(client)
    app.state.queue_worker._state = PrintStatus.PRINTING  # type: ignore[assignment]
    with patch.object(type(app.state.queue_worker), "print_active", True):
        assert (await client.delete("/gcode/loaded")).status_code == 409
    assert app.state.session.loaded is not None


async def test_switching_the_printer_forgets_it(client, data_dir):
    await upload(client)
    assert (await client.put("/printer", json={"profile": "printess-2"})).status_code == 200
    assert not (data_dir / PROGRAM_FILE).exists()
    restart(data_dir)
    assert (await program(client))["program"] is None


async def test_not_restored_when_the_syringes_dont_match(client, data_dir):
    await upload(client, raw=SMALL, nozzles=("left", "right"))
    # The printer is a Printess 2.0 at the next start (chosen outside the app)
    settings = (
        json.loads((data_dir / "settings.json").read_text()) if (data_dir / "settings.json").exists() else {}
    )
    settings["printer"] = {"selected": "printess-2", "custom": None}
    (data_dir / "settings.json").write_text(json.dumps(settings))

    restart(data_dir)

    body = await program(client)
    assert body["program"] is None
    assert body["restore_error"] == (
        "sample.gcode, loaded when Octaris was last closed, wasn't loaded again: it prints with the "
        "syringes left, right, and the Printess 2.0 has syringe-1, syringe-2, syringe-3, syringe-4. "
        "Load the file again."
    )
    assert app.state.session.loaded is None
    assert not (data_dir / PROGRAM_FILE).exists()

    # Gone once a file is loaded
    await upload(client, nozzles=("syringe-1",))
    assert (await program(client))["restore_error"] is None


async def test_not_restored_when_its_axes_are_gone(client, data_dir):
    await upload(client)
    saved = json.loads((data_dir / PROGRAM_FILE).read_text())
    saved["extrusion_axes"] = ["Q"]
    (data_dir / PROGRAM_FILE).write_text(json.dumps(saved))

    restart(data_dir)

    error = (await program(client))["restore_error"]
    assert "it moves the axes Q, which the Printess 1.0 doesn't have" in error


async def test_an_unreadable_file_is_ignored(client, data_dir):
    (data_dir).mkdir(parents=True, exist_ok=True)
    (data_dir / PROGRAM_FILE).write_text("{not json")
    restart(data_dir)
    assert await program(client) == {"program": None, "restore_error": None}
