"""Prepare the five public node-sync chart series from a stored results document."""

import itertools
import math
from collections import defaultdict
from datetime import UTC
from datetime import datetime

ERAS = ("byron", "shelley", "allegra", "mary", "alonzo", "babbage", "conway")
# Keep CPU smoothing in step with cardano-sync-tests' sync_static_graphs.py.
CPU_BAND_SLOTS = 1_000_000
CPU_BAND_MIN_SAMPLES = 20
BYTES_PER_GIB = 1024**3
MAX_SAFE_INTEGER = 2**53 - 1
# Preview starts Shelley at epoch zero; its epochs are one day of one-second slots.
PREVIEW_EPOCH_SLOTS = 86_400


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _whole(value: object) -> int | None:
    number = _number(value)
    if number is None or number > MAX_SAFE_INTEGER or not number.is_integer():
        return None
    return int(number)


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp
    except ValueError:
        return None


def _era_starts(doc: dict, environment: str) -> dict[str, int]:
    described = []
    for era in ERAS:
        epoch = _whole(doc.get(f"{era}_start_epoch"))
        slots = _whole(doc.get(f"{era}_slots_in_era"))
        if epoch is not None and slots is not None:
            described.append((era, epoch, slots))

    if environment == "preview":
        return {era: epoch * PREVIEW_EPOCH_SLOTS for era, epoch, _ in described[1:]}

    # Other resumed post-Byron runs do not give us the length of earlier epochs.
    if described and described[0][0] != "byron" and described[0][1] != 0:
        return {}

    starts: dict[str, int] = {}
    running = 0.0
    for (_, prev_epoch, prev_slots), (era, epoch, _) in itertools.pairwise(described):
        epochs = epoch - prev_epoch
        if epochs <= 0:
            return {}
        if not starts:
            # Infer the slots before the first observed epoch from its era's epoch length.
            running = prev_epoch * prev_slots / epochs
        running += prev_slots
        starts[era] = int(running)
    return starts


def _binned_cpu(bands: dict[int, list[float]]) -> list[tuple[int, float]]:
    points = []
    for band, samples in sorted(bands.items()):
        if len(samples) >= CPU_BAND_MIN_SAMPLES:
            mean = sum(samples) / len(samples)
            if math.isfinite(mean):
                points.append((band * CPU_BAND_SLOTS, mean))
    return points


def _log_series(doc: dict) -> dict:
    log = doc.get("log_values")
    tips = []
    heap = []
    cpu_bands: dict[int, list[float]] = defaultdict(list)
    for timestamp, row in sorted(log.items()) if isinstance(log, dict) else ():
        if not isinstance(row, dict) or (slot := _whole(row.get("tip"))) is None:
            continue
        if (stamp := _timestamp(timestamp)) is not None:
            tips.append((stamp, slot))
        # A zero heap entry marks a tip-only row; a zero CPU reading means idle.
        if heap_bytes := _number(row.get("heap_ram")):
            heap.append((slot, heap_bytes / BYTES_PER_GIB))
        if (cpu := _number(row.get("cpu"))) is not None:
            cpu_bands[slot // CPU_BAND_SLOTS].append(cpu)

    progress = []
    if tips:
        tips.sort(key=lambda point: point[0])
        started = _timestamp(doc.get("start_sync_time1")) or tips[0][0]
        progress = [((stamp - started).total_seconds(), slot) for stamp, slot in tips]
    return {
        "progress": progress,
        "heap_by_slot": heap,
        "cpu_by_slot": _binned_cpu(cpu_bands),
    }


def from_results(doc: dict, environment: str) -> dict:
    """Return chart series, omitting measurements the run did not record."""
    epochs = doc.get("sync_duration_per_epoch")
    epoch_seconds = []
    for key, value in epochs.items() if isinstance(epochs, dict) else ():
        epoch = _whole(key)
        seconds = _number(value)
        if epoch is not None and seconds is not None:
            epoch_seconds.append((epoch, seconds))

    return {
        **_log_series(doc),
        "epoch_seconds": sorted(epoch_seconds),
        "era_seconds": {
            era: seconds
            for era in ERAS
            if (seconds := _number(doc.get(f"{era}_sync_duration_secs"))) is not None
        },
        "era_start_slots": _era_starts(doc, environment),
    }
