"""Offline plant inputs from delivered Hold frames, not controller requests or learning eligibility."""

from __future__ import annotations

import json
import math
import sqlite3
from bisect import bisect_right
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import numpy as np


@dataclass(frozen=True)
class CookTrace:
    source: str
    t_s: np.ndarray
    temp_c: np.ndarray
    auger_s: np.ndarray
    fan: np.ndarray
    target_c: np.ndarray
    startup_c: float | None = None
    cook_id: str | None = None
    cook_window_ms: tuple[int, int] | None = None
    sample_offsets_ms: np.ndarray | None = None

    @property
    def duration_s(self) -> float:
        return float(self.t_s[-1])


_Row = dict[str, Any]
# History samples arrive about every three seconds. Never interpolate across missing readings.
_MAX_OFFSET_MS = 4000


def _member(archive: ZipFile, name: str, limit_mb: int) -> Any:
    # Read only named JSON inputs in memory. Attachments, graph data and embedded DBs are irrelevant.
    matches = [entry for entry in archive.infolist() if entry.filename == name]
    if not matches:
        return None
    entry = matches[0]
    if (
        len(matches) != 1
        or entry.file_size > limit_mb * 1024**2
        or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
    ):
        raise ValueError(f"Ambiguous, oversized or unsupported cookfile member: {name}")
    return json.loads(archive.read(entry))


def _check_corpus(corpus: Path, paths: list[Path]) -> None:
    """Check archive membership against one grill's stable, read-only trajectory snapshot."""
    partitions: set[str] = set()
    with closing(sqlite3.connect(corpus.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        for path in paths:
            with ZipFile(path) as archive:
                data = _member(archive, "learning_diagnostics.json", 64)
            if not isinstance(data, dict) or not data.get("cook_id") or not data.get("trajectory_segments"):
                raise ValueError(f"{path.name}: no local corpus lineage")
            sessions: set[str] = set()
            for segment in data["trajectory_segments"]:
                if not isinstance(segment, dict) or segment.get("cook_id") != data["cook_id"]:
                    raise ValueError(f"{path.name}: mixed corpus identity")
                partition = segment.get("fit_partition_digest")
                keys = (segment.get("segment_id"), segment.get("content_digest"), partition)
                if not isinstance(partition, str) or not all(isinstance(k, str) and k for k in keys):
                    raise ValueError(f"{path.name}: invalid corpus segment")
                row = db.execute(
                    "SELECT header_json FROM learning_trajectory_segment WHERE segment_id=? AND content_digest=? "
                    "AND fit_partition_digest=? AND json_extract(header_json, '$.cook_id')=?",
                    (*keys, data["cook_id"]),
                ).fetchone()
                if not row:
                    raise ValueError(f"{path.name}: segment not present in selected grill corpus")
                sessions.update(json.loads(row[0])["trace_session_ids"])
                partitions.add(partition)
            trace = data.get("control_trace")
            records = _rows(trace.get("records")) if isinstance(trace, dict) else []
            if not records or any(
                record.get("cook_id") != data["cook_id"] or record.get("session_id") not in sessions
                for record in records
            ):
                raise ValueError(f"{path.name}: trace session outside selected grill corpus")
    if len(partitions) != 1:
        raise ValueError("incompatible grill corpus partitions")


def _number(value: Any) -> float:
    if type(value) in (float, int) and abs(value) <= 2**53:
        return float(value)
    return math.nan


def _celsius(value: Any, unit: str) -> float:
    temp = _number(value)
    if unit == "F":
        temp = (temp - 32) / 1.8
    return temp if -80 <= temp <= 650 else math.nan


def _fraction(value: Any, scale: float) -> float:
    duty = _number(value) / scale
    # Some duration-weighted percentages round up to 100.00000000000001.
    return min(duty, 1.0) if 0 <= duty <= 1.0 + 1e-12 else math.nan


def _rows(data: Any) -> list[_Row]:
    return data if isinstance(data, list) and all(isinstance(row, dict) for row in data) else []


@dataclass(frozen=True, slots=True)
class _Reading:
    time: int
    temp: float
    target: float


def _samples(rows: list[_Row], unit: str, live: bool) -> list[_Reading]:
    samples: list[_Reading] = []
    for row in rows:
        time = row.get("T" if live else "timestamp_ms")
        if type(time) is not int or not 0 <= time < 2**53 or (samples and time <= samples[-1].time):
            return []  # No unambiguous wall-clock join.
        if live:
            probes = row.get("P")
            temp = next(iter(probes.values())) if isinstance(probes, dict) and len(probes) == 1 else None
            target = _celsius(row.get("PSP"), unit)
        else:
            temp = row.get(f"chamber_temperature_{unit.lower()}")
            target = math.nan
        samples.append(_Reading(time, _celsius(temp, unit), target))
    return samples


def _near(samples: list[_Reading], time: int, *, causal: bool = False) -> _Reading | None:
    index = bisect_right(samples, time, key=lambda s: s.time)
    before = samples[index - 1] if index else None
    if not causal and index < len(samples) and (before is None or samples[index].time - time < time - before.time):
        return samples[index]
    return before


@dataclass(frozen=True, slots=True)
class _Interval:
    session: str
    start: int
    end: int
    wall_start: int
    wall_end: int
    delivered: float
    fan: float
    target: float
    contiguous: bool


def _complete(row: _Row) -> bool:
    start, end = row.get("frame_start_ms"), row.get("frame_end_ms")
    return (
        type(start) is int
        and type(end) is int
        and 0 <= start < end < 2**53
        and _number(row.get("frame_seconds")) == (end - start) / 1000
        and 0 <= _number(row.get("delivered_on_seconds")) <= row["frame_seconds"]
        and row.get("skipped", False) is False
        and row.get("reset", False) is False
        and row.get("reset_reason") is None
        and row.get("inhibit_reason") in (None, "none")
        and row.get("stale_command", False) is False
        and row.get("stale", False) is False
        and row.get("lid_open") is not True
        and row.get("manual_override") is not True
        and row.get("safety_inhibited") is not True
    )


def _sanitized(rows: list[_Row], cook_id: str) -> Iterator[_Interval | None]:
    for row in rows:
        session = row.get("session_id")
        boundary = row.get("boundary_reason")
        if (
            (boundary is not None and (not isinstance(boundary, dict) or boundary.get("kind") != "recorder-gap"))
            or row.get("cook_id") != cook_id
            or not isinstance(session, str)
            or not session
            or row.get("sample_complete") is not True
            or row.get("output_source") != "controller"
            or not _complete(row)
        ):
            yield None
            continue
        # The sanitizer retains fractions from observations but percentages from physical frames
        # when a terminal learning observation was missing. A learning gap isn't a delivery gap.
        outcome = row.get("source_outcome")
        kind = outcome.get("kind") if isinstance(outcome, dict) else None
        scale = 100.0 if kind in ("gap", "unmatched") else 1.0
        start, end = row["frame_start_ms"], row["frame_end_ms"]
        yield _Interval(
            session,
            start,
            end,
            start,
            end,
            row["delivered_on_seconds"],
            _fraction(row.get("actual_fan_duty"), scale),
            _celsius(row.get("setpoint_c"), "C"),
            row.get("interval_contiguous", True) is True and row.get("continuous") is not False,
        )


def _feedback(parts: dict[tuple[str, int], _Row | None], session: str, frame: _Row) -> float | None:
    """None rejects incomplete delivery; NaN retains known delivery with no measured fan."""
    start, end = frame["frame_start_ms"], frame["frame_end_ms"]
    cursor = start
    delivered_ms = fan_ms = 0.0
    while cursor < end:
        part = parts.get((session, cursor))
        if not part or part.get("sample_complete") is not True or part.get("output_source") != "controller":
            return None
        stop = part.get("interval_end_ms")
        auger = _number(part.get("realized_auger_duty"))
        if type(stop) is not int or not cursor < stop <= end or not 0 <= auger <= 1:
            return None
        delivered_ms += (stop - cursor) * auger
        # Older frame.applied_fan_duty can be the latched command. Raw FD may be a PWM
        # setting gated on a binary output, not actual duty. Neither replaces feedback.
        fan_ms += (stop - cursor) * _fraction(part.get("actual_fan_duty"), 100.0)
        cursor = stop
    if abs(delivered_ms - frame["delivered_on_seconds"] * 1000) > 1.0:
        return None  # Only allow the sub-ms rounding of historical frame timestamps.
    return fan_ms / (end - start)


def _live(rows: list[_Row], cook_id: str, holds: list[_Row]) -> Iterator[_Interval | None]:
    parts: dict[tuple[str, int], _Row | None] = {}
    for row in rows:
        if row.get("event_kind") != "applied_output" or row.get("cook_id") != cook_id:
            continue
        session, part = row.get("session_id"), row.get("payload")
        if isinstance(session, str) and isinstance(part, dict) and type(part.get("interval_start_ms")) is int:
            key = (session, part["interval_start_ms"])
            parts[key] = None if key in parts else part

    # Reject both sides of any overlap, including a slice hidden entirely
    # inside a longer interval that the cursor would otherwise skip over.
    latest = {}
    for key in sorted(parts):
        session, start = key
        part = parts[key]
        end = part.get("interval_end_ms") if part else None
        active = latest.get(session)
        if active and start < active[0]:
            parts[active[1]] = parts[key] = None
        if type(end) is int and (not active or end > active[0]):
            latest[session] = end, key
    for row in rows:
        if row.get("event_kind") != "actuation_frame":
            continue
        session, frame = row.get("session_id"), row.get("payload")
        if (
            row.get("cook_id") != cook_id
            or not isinstance(session, str)
            or not session
            or not isinstance(frame, dict)
            or not _complete(frame)
        ):
            yield None
            continue
        start, end = frame["frame_start_ms"], frame["frame_end_ms"]
        left, right = frame.get("wall_start_ms"), frame.get("wall_end_ms")
        if (
            type(left) is not int
            or type(right) is not int
            or right <= left
            or abs((right - left) - (end - start)) > 1000
            or not any(_number(h.get("starttime")) <= left and right <= _number(h.get("endtime")) for h in holds)
        ):
            yield None
            continue
        fan = _feedback(parts, session, frame)
        if fan is None:
            yield None
            continue
        yield _Interval(session, start, end, left, right, frame["delivered_on_seconds"], fan, math.nan, True)


def _startup(samples: list[_Reading], events: list[_Row], before: int) -> float | None:
    for event in reversed(events):
        if event.get("mode") == "Startup" and _number(event.get("endtime")) <= before:
            return next(
                (
                    s.temp
                    for s in samples
                    if _number(event.get("starttime")) <= s.time < event["endtime"] and math.isfinite(s.temp)
                ),
                None,
            )
    return None


def _stretches(
    source: str,
    cook_id: str,
    intervals: Iterator[_Interval | None],
    samples: list[_Reading],
    events: list[_Row],
    window: tuple[int, int] | None,
    causal: bool,
) -> Iterator[CookTrace]:
    times: list[int] = []
    offsets: list[int] = []
    temps: list[float] = []
    auger: list[float] = []
    fan: list[float] = []
    targets: list[float] = []
    startup = None
    previous = None
    last_sample = None
    for index, frame in enumerate(chain(intervals, (None,))):
        end = _near(samples, frame.wall_end, causal=causal) if frame else None
        if frame and end and (abs(end.time - frame.wall_end) > _MAX_OFFSET_MS or not math.isfinite(end.temp)):
            end = None
        if previous and (
            not frame
            or not end
            or not frame.contiguous
            or frame.session != previous.session
            or frame.start != previous.end
            or abs(frame.wall_start - previous.wall_end) > 1
            or (last_sample and end.time <= last_sample.time)
        ):
            yield CookTrace(
                source,
                np.asarray(times) / 1000,
                np.array(temps),
                np.array(auger, dtype=float),
                np.array(fan),
                np.array(targets),
                startup,
                cook_id,
                window,
                np.array(offsets),
            )
            previous = None
        if not frame or not end:
            continue
        # A new initial condition can only use data already sampled by the start of the frame.
        start = _near(samples, frame.wall_start, causal=True) if events or not previous else None
        if start and frame.wall_start - start.time > _MAX_OFFSET_MS:
            start = None
        if previous is None:
            if not start or not math.isfinite(start.temp) or start.time >= end.time:
                continue
            times, temps = [0], [start.temp]
            offsets = [start.time - frame.wall_start]
            auger, fan, targets = [], [], []
            startup = _startup(samples, events, frame.wall_start) if index == 0 else None
        times.append(times[-1] + frame.end - frame.start)
        offsets.append(end.time - frame.wall_end)
        temps.append(end.temp)
        auger.append(frame.delivered)
        fan.append(frame.fan)
        target = start.target if events and start else frame.target
        targets.append(target if target > 0 else math.nan)
        previous = frame
        last_sample = end


def load_cook(path: Path, *, causal: bool = False) -> tuple[CookTrace, ...]:
    """Align physical endpoints to nearest readings, or prior readings only for forecast origins."""
    with ZipFile(path) as archive:
        metadata = _member(archive, "metadata.json", 1)
        if not isinstance(metadata, dict) or metadata.get("units") not in ("F", "C"):
            return ()
        live = any(entry.filename == "learning_diagnostics.json" for entry in archive.infolist())
        info = _member(archive, "learning_diagnostics.json", 64) if live else metadata
        cook_id = info.get("cook_id") if isinstance(info, dict) else None
        if not isinstance(cook_id, str) or not cook_id:
            return ()
        if live:
            trace = info.get("control_trace")
            if not isinstance(trace, dict):
                return ()
            events = _rows(_member(archive, "events.json", 2))
            intervals = _live(_rows(trace.get("records")), cook_id, [e for e in events if e.get("mode") == "Hold"])
            rows = _rows(_member(archive, "raw_data.json", 16))
        else:
            if metadata.get("replay_kind") != "exact-evidence":
                return ()
            events = []
            intervals = _sanitized(_rows(_member(archive, "frames.json", 16)), cook_id)
            rows = _rows(_member(archive, "chamber_samples.json", 16))
    samples = _samples(rows, metadata["units"], live)
    start = metadata.get("starttime" if live else "cook_start_ms")
    stop = metadata.get("endtime" if live else "cook_end_ms")
    window = (start, stop) if type(start) is int and type(stop) is int and start < stop else None
    return tuple(_stretches(path.name, cook_id, intervals, samples, events, window, causal)) if samples else ()
