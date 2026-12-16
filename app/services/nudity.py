"""Nudity check for pictures sent with "Nudity or sexual content" reports.

Runs NudeNet (open source, ~12 MB ONNX model, CPU) inside the API process: no picture leaves the server.
The model loads on first use. Scores are NudeNet's confidence (0..1) for exposed intimate body parts.
"""
import asyncio
import io
import logging
import threading

from PIL import Image

log = logging.getLogger("friends.nudity")

# Classes that count as nudity. Covered body parts, faces, feet, belly etc. are ignored.
EXPLICIT = {"FEMALE_BREAST_EXPOSED", "FEMALE_GENITALIA_EXPOSED", "MALE_GENITALIA_EXPOSED", "ANUS_EXPOSED"}
MAX_SIDE = 640           # pictures are shrunk to this before storing and checking
MAX_SOURCE_PIXELS = 16_000_000
UNSURE_FROM = 0.35       # below this: clean; between this and the ban level: an admin should look

_detector = None
_lock = threading.Lock()


class BadImage(ValueError):
    pass


def _get_detector():
    global _detector
    with _lock:
        if _detector is None:
            from nudenet import NudeDetector  # heavy import (onnxruntime, opencv): only when first needed

            _detector = NudeDetector()
            log.info("nudity model loaded")
        return _detector


def prepare(raw: bytes) -> bytes:
    """Validate an uploaded picture and re-encode it as a small JPEG without metadata."""
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            if probe.format not in ("JPEG", "PNG", "WEBP"):
                raise BadImage("unsupported format")
            w, h = probe.size
            if w * h > MAX_SOURCE_PIXELS or min(w, h) < 32:
                raise BadImage("bad size")
            probe.verify()
        with Image.open(io.BytesIO(raw)) as img:
            img = img.convert("RGB")
            img.thumbnail((MAX_SIDE, MAX_SIDE))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=82)
            return out.getvalue()
    except BadImage:
        raise
    except Exception as e:  # truncated/corrupt files, decompression bombs, ...
        raise BadImage(str(e)) from e


def _detect(jpeg: bytes) -> tuple[float, list[dict]]:
    found = _get_detector().detect(jpeg)
    labels = sorted(({"class": f["class"], "score": round(float(f["score"]), 3)} for f in found),
                    key=lambda x: -x["score"])
    score = max((x["score"] for x in labels if x["class"] in EXPLICIT), default=0.0)
    return score, labels[:12]


async def check(jpeg: bytes, ban_level: float) -> tuple[str, float, list[dict]]:
    """-> (verdict, score, labels). verdict: nudity | unsure | clean | error."""
    try:
        score, labels = await asyncio.wait_for(asyncio.to_thread(_detect, jpeg), timeout=20)
    except Exception:
        log.exception("nudity check failed")
        return "error", 0.0, []
    verdict = "nudity" if score >= ban_level else "unsure" if score >= UNSURE_FROM else "clean"
    return verdict, score, labels
