""" "Print anyway": a print that leaves the bed limits is refused with code
"bed_limits", and loads and prints with ignore_bed_limits, for that print
only, recorded in the history. The other checks (calibration, syringe
travel, unmeasured nozzle offsets) still refuse it, and jogs and Go to
Origin keep their bed check."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from backend.gcode_processor import ProcessedGcode
from backend.main import app
from backend.queue_worker import PrintStatus
from tests.test_relative_printing import RAW_SAMPLE, wait_for
from tests.test_relative_printing import printer as printer  # noqa: F401 - fixture

# Goes to X 45, off the Printess 1.0's bed (X -30 to 30)
OFF_BED = RAW_SAMPLE.replace("G1 F200 X20 Y20 E1.0", "G1 F200 X45 Y20 E1.0")
# A lab file (sent as uploaded) moving 10 mm in X from wherever the head is
LAB_STEP = "G91\nG1 X10 B-0.1 F200\n"


async def upload(client, raw: str = OFF_BED, nozzles=("left",), **params):
    return await client.post(
        "/upload/gcode",
        params={"nozzles": list(nozzles), **params},
        files={"file": ("off-bed.gcode", raw.encode(), "text/plain")},
    )


async def start(client, **body):
    return await client.post("/print/start", json=body)


async def last_history(client) -> dict:
    return (await client.get("/history")).json()["sessions"][0]


async def finish() -> None:
    worker = app.state.queue_worker
    await wait_for(lambda: worker.status == PrintStatus.COMPLETED)


# --- refused, with a code the client offers to override -------------------------------


async def test_upload_leaving_the_bed_is_refused_with_its_code(client):
    resp = await upload(client)

    assert resp.status_code == 422
    assert resp.json()["code"] == "bed_limits"
    assert "leaves the bed" in resp.json()["detail"]
    assert app.state.session.loaded is None


async def test_other_upload_errors_have_no_code(client):
    resp = await upload(client, raw="G1 X1\nT0\nT1\nG1 X2\n")
    assert resp.status_code == 422
    assert "code" not in resp.json()


# --- allowed with the flag ---------------------------------------------------------------


async def test_print_anyway_at_upload_loads_and_prints_without_asking_again(client, printer):
    resp = await upload(client, ignore_bed_limits="true")

    assert resp.status_code == 200, resp.text
    assert resp.json()["bed_limits_ignored"] is True
    # Confirmed for this program: its start doesn't ask again
    assert (await start(client)).status_code == 200
    await finish()
    assert (await last_history(client))["bed_limits_ignored"] is True


async def test_a_print_on_the_bed_is_not_marked(client, printer):
    resp = await upload(client, raw=RAW_SAMPLE, ignore_bed_limits="true")

    assert resp.json()["bed_limits_ignored"] is False
    assert (await start(client)).status_code == 200
    await finish()
    assert (await last_history(client))["bed_limits_ignored"] is False


async def test_print_anyway_at_print_start(client, printer):
    # Fine on upload (a lab file starts wherever the head is), off the bed
    # from where the head is now
    printer.move_externally(X=25)
    assert (await upload(client, raw=LAB_STEP, needs_changes="false")).status_code == 200

    resp = await start(client)
    assert resp.status_code == 400
    assert resp.json()["code"] == "bed_limits"
    assert "X to 35 mm" in resp.json()["detail"]
    assert app.state.queue_worker.status == PrintStatus.IDLE

    assert (await start(client, ignore_bed_limits=True)).status_code == 200
    await finish()
    assert (await last_history(client))["bed_limits_ignored"] is True


async def test_print_anyway_is_for_that_print_only(client, printer):
    printer.move_externally(X=25)
    assert (await upload(client, raw=LAB_STEP, needs_changes="false")).status_code == 200
    assert (await start(client, ignore_bed_limits=True)).status_code == 200
    await finish()

    # The head is now at X 35: printing it again is checked again
    resp = await start(client)
    assert resp.status_code == 400
    assert resp.json()["code"] == "bed_limits"


async def test_print_anyway_on_restart(client, printer):
    assert (await upload(client, raw=LAB_STEP, needs_changes="false")).status_code == 200
    app.state.session.profile.bed.x.max = 5  # the step to X 10 now leaves the bed

    resp = await start(client, from_origin=True)
    assert resp.status_code == 400 and resp.json()["code"] == "bed_limits"
    assert (await start(client, from_origin=True, ignore_bed_limits=True)).status_code == 200
    await finish()


async def test_print_anyway_for_an_stl_skips_the_footprint_check(client, tmp_path):
    sliced = ProcessedGcode(lines=["G90", "G1 X0 Y-40 F300"])
    slice_model = AsyncMock(return_value=sliced)
    with (
        patch("backend.session.slice_model", slice_model),
        patch("backend.session.DATA_DIR", tmp_path),
    ):
        files = {"file": ("cube.stl", b"solid", "application/octet-stream")}
        resp = await client.post("/upload", files=files)
        assert resp.status_code == 422 and resp.json()["code"] == "bed_limits"
        assert slice_model.call_args.kwargs["bed"] is not None

        resp = await client.post("/upload", params={"ignore_bed_limits": "true"}, files=files)
        assert resp.status_code == 200, resp.text
        assert resp.json()["bed_limits_ignored"] is True
        assert slice_model.call_args.kwargs["bed"] is None


# --- the edit ---------------------------------------------------------------------------


async def put(client, body: str, **params):
    return await client.put(
        "/gcode/loaded", params=params, content=body.encode(), headers={"Content-Type": "text/plain"}
    )


async def test_edit_leaving_the_bed_offers_print_anyway(client):
    assert (await upload(client, raw=RAW_SAMPLE)).status_code == 200
    lines = (await client.get("/gcode/loaded")).text.splitlines()
    edited = "\n".join([*lines, "G1 X100 F300"])

    resp = await put(client, edited)
    assert resp.status_code == 422
    assert resp.json()["code"] == "bed_limits"
    assert resp.json()["errors"][0]["line"] == len(lines) + 1

    resp = await put(client, edited, ignore_bed_limits="true")
    assert resp.status_code == 200, resp.text
    assert resp.json()["bed_limits_ignored"] is True
    assert app.state.session.loaded.bed_limits_ignored


async def test_edit_errors_other_than_the_bed_have_no_code(client):
    assert (await upload(client, raw=RAW_SAMPLE)).status_code == 200
    resp = await put(client, "", ignore_bed_limits="true")
    assert resp.status_code == 422
    assert "code" not in resp.json()


# --- still refused with the flag --------------------------------------------------------


async def test_still_refused_without_calibration(client, printer):
    assert (await upload(client, ignore_bed_limits="true")).status_code == 200
    app.state.session.zeroed.clear()

    resp = await start(client, ignore_bed_limits=True)
    assert resp.status_code == 400
    assert "not calibrated" in resp.json()["detail"]
    assert "code" not in resp.json()


async def test_still_refused_when_the_syringe_runs_empty(client, printer):
    assert (await upload(client, ignore_bed_limits="true")).status_code == 200
    app.state.config.syringe_travel_mm = 0.1

    resp = await start(client, ignore_bed_limits=True)
    assert resp.status_code == 400
    assert "plunger" in resp.json()["detail"]
    assert "code" not in resp.json()
    assert app.state.queue_worker.status == PrintStatus.IDLE


async def test_still_refused_with_unmeasured_offsets(client, printer):
    assert not app.state.session.profile.nozzle_offset_measured
    resp = await upload(client, nozzles=("left", "right"), ignore_bed_limits="true")
    assert resp.status_code == 200, resp.text

    resp = await start(client, ignore_bed_limits=True)
    assert resp.status_code == 400
    assert "haven't been measured" in resp.json()["detail"]


async def test_jogs_and_go_to_origin_keep_their_check(client, printer):
    app.state.session.zeroed.update({"X", "Y"})
    resp = await client.post("/jog", json={"axis": "X", "distance": 100, "ignore_bed_limits": True})
    assert resp.status_code == 400
    assert "code" not in resp.json()

    printer.move_externally(X=0)
    app.state.session.profile.bed.x.min = 5  # the origin is off the bed now
    resp = await client.post("/jog/origin", json={"ignore_bed_limits": True})
    assert resp.status_code == 400
    assert "code" not in resp.json()
