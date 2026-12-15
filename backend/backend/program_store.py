"""The loaded program, kept across restarts.

Like Pronterface, the last program loaded stays loaded when Octaris is
closed and opened again, until another file is loaded (or it is cleared).
It is written to last_program.json in the app's data folder (see
logs.data_dir) whenever a program is loaded or edited, and deleted when the
program is unloaded. The calibration and any resume checkpoint are not
kept: the nozzles have to be zeroed again after a restart.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from backend.gcode_processor import MachineState, ProcessedGcode, simulate_states
from backend.logs import data_dir

logger = logging.getLogger(__name__)

PROGRAM_FILE = "last_program.json"
# Bumped when the file's layout changes; a file of another version is ignored
FORMAT_VERSION = 1


class SavedProgram(BaseModel):
    """A loaded program (session.LoadedPrint) as written to disk. The
    simulated machine states aren't stored: they are worked out again from
    `planned_start` and the lines."""

    version: int = FORMAT_VERSION
    filename: str
    source: Literal["stl", "gcode"] | None = None
    # The upload settings it was made with (slicer.PrintSettings)
    settings: dict[str, Any] = {}
    # The ids of the nozzles it prints with, left to right
    nozzles: list[str]
    # The printer profile it was loaded for (for the log only: the nozzles
    # and axes decide whether it still fits)
    profile: str
    edited: bool = False
    # "Needs changes" off: sent exactly as uploaded
    as_uploaded: bool = False
    lines: list[str]
    time_estimate_s: int | None = None
    feed_log: list[str] = []
    extrusion_axes: list[str] = []
    pressurize_mm: float = 0.0
    height_axes: list[str] = []
    start_position: dict[str, float] | None = None
    warnings: list[str] = []
    # The state the program was planned from (ProcessedGcode.state_before[0])
    planned_pos: dict[str, float | None] = {}
    planned_relative: bool = False
    planned_feed: float | None = None

    @classmethod
    def of(
        cls,
        gcode: ProcessedGcode,
        *,
        filename: str,
        source: Literal["stl", "gcode"] | None,
        settings: dict[str, Any],
        nozzles: tuple[str, ...],
        profile: str,
        edited: bool,
        as_uploaded: bool,
    ) -> SavedProgram:
        planned = gcode.state_before[0] if gcode.state_before else None
        return cls(
            filename=filename,
            source=source,
            settings=dict(settings),
            nozzles=list(nozzles),
            profile=profile,
            edited=edited,
            as_uploaded=as_uploaded,
            lines=gcode.lines,
            time_estimate_s=gcode.time_estimate_s,
            feed_log=gcode.feed_log,
            extrusion_axes=list(gcode.extrusion_axes),
            pressurize_mm=gcode.pressurize_mm,
            height_axes=list(gcode.height_axes),
            start_position=gcode.start_position,
            warnings=gcode.warnings,
            planned_pos=dict(planned.pos) if planned else {},
            planned_relative=planned.relative if planned else False,
            planned_feed=planned.feed if planned else None,
        )

    def gcode(self, axes: tuple[str, ...]) -> ProcessedGcode:
        """The program again, its states simulated for `axes` (the printer
        profile's): an axis the saved start didn't have is unknown."""
        planned = MachineState(
            pos={axis: self.planned_pos.get(axis) for axis in axes},
            relative=self.planned_relative,
            feed=self.planned_feed,
        )
        before, after = simulate_states(self.lines, planned)
        return ProcessedGcode(
            lines=self.lines,
            time_estimate_s=self.time_estimate_s,
            feed_log=self.feed_log,
            state_before=before,
            state_after=after,
            extrusion_axes=tuple(self.extrusion_axes),
            pressurize_mm=self.pressurize_mm,
            height_axes=tuple(self.height_axes),
            start_position=self.start_position,
            warnings=self.warnings,
        )


def default_program_path() -> Path:
    return data_dir() / PROGRAM_FILE


class ProgramStore:
    """Reads and writes the saved program. Failing to write it is logged,
    not raised: the program is still loaded, just not kept."""

    def __init__(self, path: Path | None = None):
        self.path = path or default_program_path()

    def load(self) -> SavedProgram | None:
        """The saved program; None if there is none or it can't be read."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logger.exception("Couldn't read the saved program in %s", self.path)
            return None
        if not isinstance(data, dict) or data.get("version") != FORMAT_VERSION:
            logger.error("%s isn't a saved program this version can read; ignored", self.path)
            return None
        try:
            return SavedProgram.model_validate(data)
        except ValidationError:
            logger.exception("Couldn't read the saved program in %s", self.path)
            return None

    def save(self, program: SavedProgram) -> None:
        """Write it atomically, so a crash can't leave half a file."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(program.model_dump()), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError:
            logger.exception("Couldn't save the loaded program to %s", self.path)

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            logger.exception("Couldn't delete the saved program %s", self.path)
