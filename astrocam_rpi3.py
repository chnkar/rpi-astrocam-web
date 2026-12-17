#!/usr/bin/env python3
"""Astrophotography web camera for Raspberry Pi 3B + Camera Module V2.

Uses Picamera2/libcamera and the hardware MJPEG encoder for the live preview.
Still captures are made using a separate still configuration, not by saving a
frame from the browser stream. DNG saves the RAW sensor buffer; JPEG uses a
full-resolution still stream at quality 100 (JPEG remains a lossy format).

Run on a trusted local network only. The web interface has no login.
"""

from __future__ import annotations

import atexit
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template_string,
    request,
    send_file,
    url_for,
)

try:
    from picamera2 import Picamera2
    from picamera2.encoders import H264Encoder, MJPEGEncoder
    from picamera2.outputs import FileOutput
except Exception:  # Lets the web UI start and show a helpful error on non-camera hosts.
    Picamera2 = None  # type: ignore[assignment,misc]
    H264Encoder = None  # type: ignore[assignment,misc]
    MJPEGEncoder = None  # type: ignore[assignment,misc]
    FileOutput = None  # type: ignore[assignment,misc]

# MP4 output through PyAV is preferred by recent Picamera2 versions. Keep a
# FfmpegOutput fallback for systems where PyAV is unavailable.
try:
    from picamera2.outputs import PyavOutput
except Exception:
    PyavOutput = None  # type: ignore[assignment,misc]

try:
    from picamera2.outputs import FfmpegOutput
except Exception:
    FfmpegOutput = None  # type: ignore[assignment,misc]

APP = Flask(__name__)
APP.secret_key = os.environ.get("ASTROCAM_FLASK_SECRET") or os.urandom(32)
APP.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(threadName)s: %(message)s",
)
LOG = logging.getLogger("astrocam")

# Values use the same strings as the HTML dropdowns.
STREAM_RESOLUTIONS = [
    ("320 × 240 · very light", "320x240"),
    ("640 × 480 · recommended", "640x480"),
    ("800 × 600", "800x600"),
    ("1280 × 720 · HD", "1280x720"),
    ("1640 × 1232 · 4:3", "1640x1232"),
]
CAPTURE_RESOLUTIONS = [
    ("3280 × 2464 · maximum 4:3", "3280x2464"),
    ("3280 × 1848 · wide", "3280x1848"),
    ("1640 × 1232 · half-size 4:3", "1640x1232"),
    ("1640 × 922 · half-size wide", "1640x922"),
    ("1920 × 1080 · Full HD", "1920x1080"),
    ("1280 × 720 · HD", "1280x720"),
    ("640 × 480 · VGA", "640x480"),
]
ISO_OPTIONS = ["100", "200", "400", "800", "1600"]
BURST_OPTIONS = [str(value) for value in range(10, 101, 10)]
VIDEO_RESOLUTIONS = [
    ("1920 × 1080 · Full HD", "1920x1080"),
    ("1280 × 720 · HD", "1280x720"),
]
VIDEO_FPS_OPTIONS = ["20", "30"]
VIDEO_BITRATES = {"1920x1080": 10_000_000, "1280x720": 5_000_000}
# Lower bitrates for "record straight to this device" mode, so the Pi's Wi-Fi
# (2.4 GHz only on a Pi Zero 2 W) can keep up with the live transfer.
VIDEO_CLIENT_BITRATES = {"1920x1080": 6_000_000, "1280x720": 3_000_000}
SD_TEST_BYTES = 32 * 1024 * 1024
# Shutter dropdown values are exposure time in microseconds.
SHUTTER_OPTIONS = [
    ("1/1000 s", "1000"),
    ("1/500 s", "2000"),
    ("1/250 s", "4000"),
    ("1/125 s", "8000"),
    ("1/60 s", "16667"),
    ("1/30 s", "33333"),
    ("1/16 s", "62500"),
    ("1/15 s", "66667"),
    ("1/8 s", "125000"),
    ("1/4 s", "250000"),
    ("1/2 s", "500000"),
    ("1 second", "1000000"),
    ("2 seconds", "2000000"),
    ("4 seconds", "4000000"),
    ("8 seconds", "8000000"),
    ("10 seconds", "10000000"),
]
SHUTTER_LABELS = {int(value): label for label, value in SHUTTER_OPTIONS}
RESOLUTION_MAP = {
    value: tuple(int(part) for part in value.split("x"))
    for _label, value in STREAM_RESOLUTIONS + CAPTURE_RESOLUTIONS
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".dng", ".png", ".tif", ".tiff"}
VIDEO_EXTENSIONS = {".mp4"}

DEFAULT_CAPTURE_DIR = Path.home() / "AstroCaptures"
STATE: dict[str, Any] = {
    "stream_resolution": "640x480",
    "stream_iso": "400",
    "stream_shutter": "33333",
    "capture_dir": str(DEFAULT_CAPTURE_DIR),
    "capture_resolution": "3280x2464",
    "capture_iso": "800",
    "capture_shutter": "1000000",
    "capture_format": "DNG",
    "burst_count": "10",
    "burst_wait_for_sd": False,
    "video_resolution": "1280x720",
    "video_fps": "30",
    "video_recording": False,
    "video_mode": "",
    "video_path": "",
    "video_started_at": "",
    "video_metadata": {},
    "last_video": "No videos recorded yet.",
    "last_capture": "No captures yet.",
    "last_storage_test": "No SD write test run yet.",
    "camera_error": "",
}

CAMERA: Any = None
CAMERA_LOCK = threading.RLock()
VIDEO_ENCODER: Any = None
VIDEO_DESTINATION: Optional[Path] = None
VIDEO_METADATA_PATH: Optional[Path] = None
VIDEO_STARTED_MONOTONIC: Optional[float] = None
# State for the "record straight to this device" mode (no file on the Pi).
CLIENT_VIDEO_PROC: Optional[subprocess.Popen] = None
CLIENT_VIDEO_TOKEN: str = ""
CLIENT_VIDEO_CONSUMED: bool = False
CLIENT_VIDEO_FILENAME: str = ""


class StreamingOutput(io.BufferedIOBase):
    """Latest-frame handoff used by Picamera2's MJPEG encoder and web clients."""

    def __init__(self) -> None:
        super().__init__()
        self.condition = threading.Condition()
        self.frame: Optional[bytes] = None
        self.frame_number = 0

    def write(self, buf: bytes) -> int:
        with self.condition:
            self.frame = bytes(buf)
            self.frame_number += 1
            self.condition.notify_all()
        return len(buf)

    def clear(self) -> None:
        with self.condition:
            self.frame = None
            self.frame_number += 1
            self.condition.notify_all()


STREAM_OUTPUT = StreamingOutput()


def selected_resolution(value: str, choices: list[tuple[str, str]]) -> str:
    allowed = {item[1] for item in choices}
    return value if value in allowed else choices[0][1]


def selected_iso(value: str) -> str:
    return value if value in ISO_OPTIONS else "400"


def selected_shutter(value: str) -> str:
    allowed = {item[1] for item in SHUTTER_OPTIONS}
    return value if value in allowed else "33333"


def selected_burst_count(value: str) -> str:
    return value if value in BURST_OPTIONS else "10"


def selected_video_resolution(value: str) -> str:
    allowed = {item[1] for item in VIDEO_RESOLUTIONS}
    return value if value in allowed else "1280x720"


def selected_video_fps(value: str) -> str:
    return value if value in VIDEO_FPS_OPTIONS else "30"


def parse_resolution(value: str) -> tuple[int, int]:
    if value not in RESOLUTION_MAP:
        raise ValueError("Unsupported resolution selected.")
    return RESOLUTION_MAP[value]


def stop_camera_unlocked() -> None:
    """Stop encoder/camera if active. Caller must hold CAMERA_LOCK."""
    if CAMERA is None:
        return
    try:
        CAMERA.stop_recording()
    except Exception:
        pass
    try:
        if bool(getattr(CAMERA, "started", False)):
            CAMERA.stop()
    except Exception:
        LOG.debug("Camera stop reported an error", exc_info=True)


def configure_manual_exposure_unlocked(camera: Any, iso: str, shutter_us: int) -> dict[str, Any]:
    """Set manual shutter and ISO-equivalent analogue gain after configure().

    Picamera2 exposes analogue gain rather than a calibrated ISO control. The
    ISO dropdown maps approximately as ISO / 100 = sensor analogue gain. The
    requested value is clamped to the active camera mode's supported limits.
    """
    controls_supported = getattr(camera, "camera_controls", {}) or {}
    target_gain = int(iso) / 100.0
    actual_gain = target_gain
    actual_exposure = int(shutter_us)

    if "AnalogueGain" in controls_supported:
        try:
            min_gain, max_gain, _default_gain = controls_supported["AnalogueGain"]
            actual_gain = min(max(target_gain, float(min_gain)), float(max_gain))
        except Exception:
            actual_gain = target_gain

    if "ExposureTime" in controls_supported:
        try:
            min_exp, max_exp, _default_exp = controls_supported["ExposureTime"]
            actual_exposure = int(min(max(actual_exposure, int(min_exp)), int(max_exp)))
        except Exception:
            actual_exposure = int(shutter_us)

    # Long exposures need a long frame duration. A small margin is included
    # because the frame duration must be at least as long as the exposure.
    frame_duration = max(33333, actual_exposure + 3000)
    controls: dict[str, Any] = {}
    if "AeEnable" in controls_supported:
        controls["AeEnable"] = False
    if "ExposureTime" in controls_supported:
        controls["ExposureTime"] = actual_exposure
    if "AnalogueGain" in controls_supported:
        controls["AnalogueGain"] = actual_gain
    if "FrameDurationLimits" in controls_supported:
        controls["FrameDurationLimits"] = (frame_duration, frame_duration)

    # FrameDurationLimits or AE control availability can vary across libcamera
    # versions and sensor modes, so retry with the optional controls omitted.
    attempts = [dict(controls)]
    without_frame_limit = dict(controls)
    without_frame_limit.pop("FrameDurationLimits", None)
    attempts.append(without_frame_limit)
    without_optional = dict(without_frame_limit)
    without_optional.pop("AeEnable", None)
    attempts.append(without_optional)

    last_error: Optional[Exception] = None
    for candidate in attempts:
        try:
            camera.set_controls(candidate)
            break
        except Exception as exc:  # Try a narrower supported-control set.
            last_error = exc
    else:
        raise RuntimeError(f"Could not apply shutter/gain controls: {last_error}")

    return {
        "requested_iso": int(iso),
        "requested_exposure_us": int(shutter_us),
        "analogue_gain": round(float(actual_gain), 3),
        "exposure_us": int(actual_exposure),
        "frame_duration_us": int(frame_duration),
    }


def start_stream_unlocked() -> None:
    """(Re)configure and start the low-latency MJPEG preview."""
    global CAMERA
    if CAMERA is None:
        raise RuntimeError(STATE.get("camera_error") or "Camera is not initialized.")

    stop_camera_unlocked()
    width, height = parse_resolution(STATE["stream_resolution"])
    config = CAMERA.create_video_configuration(
        main={"size": (width, height), "format": "YUV420"},
    )
    CAMERA.configure(config)
    configure_manual_exposure_unlocked(
        CAMERA,
        STATE["stream_iso"],
        int(STATE["stream_shutter"]),
    )
    STREAM_OUTPUT.clear()
    CAMERA.start_recording(MJPEGEncoder(), FileOutput(STREAM_OUTPUT))
    STATE["camera_error"] = ""
    LOG.info(
        "Preview started at %s, ISO-equivalent %s, shutter %s",
        STATE["stream_resolution"],
        STATE["stream_iso"],
        SHUTTER_LABELS.get(int(STATE["stream_shutter"]), STATE["stream_shutter"]),
    )


def fsync_directory(directory: Path) -> None:
    """Ask Linux to commit a directory entry to its backing filesystem."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(str(directory), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_capture_file(path: Path) -> None:
    """Flush image contents and its parent directory before the next capture.

    This is the strongest normal POSIX/Linux durability request available to the
    application. It cannot protect against storage firmware that lies about
    cache flushes or against hardware failure.
    """
    fd = os.open(str(path), os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    fsync_directory(path.parent)


def create_next_burst_folder(parent: Path) -> Path:
    """Create BURST1, BURST2, ... in the capture root without reusing a name."""
    parent.mkdir(parents=True, exist_ok=True)
    highest = 0
    for child in parent.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        match = re.fullmatch(r"BURST(\d+)", child.name, flags=re.IGNORECASE)
        if match:
            highest = max(highest, int(match.group(1)))

    # mkdir is the final guard against any folder created between scanning and
    # creation. The camera lock serialises app requests, while this also handles
    # a folder created externally.
    number = highest + 1
    while True:
        candidate = parent / f"BURST{number}"
        try:
            candidate.mkdir()
            fsync_directory(parent)
            return candidate
        except FileExistsError:
            number += 1


def capture_fresh_request(camera: Any) -> Any:
    """Wait for a new request, rather than reusing a previously queued frame."""
    try:
        return camera.capture_request(flush=True)
    except TypeError:
        # Compatibility with older Picamera2 versions that lack the flush arg.
        # The still configuration is also forced to queue=False.
        return camera.capture_request()


def normalise_capture_directory(raw_path: str) -> Path:
    raw_path = (raw_path or "").strip()
    if not raw_path:
        raise ValueError("Enter a folder path first.")
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = Path.home() / path
    path = path.resolve()
    path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError("The capture location is not a directory.")
    # Check the directory is writable before accepting it.
    if not os.access(path, os.W_OK):
        raise PermissionError(f"Folder is not writable: {path}")
    return path


HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#120708">
<title>ASTRA · Astro Camera</title>
<style>
:root{color-scheme:dark;--bg:#0c0a0e;--panel:#171216;--panel2:#20151a;--line:#542027;--red:#f04455;--red2:#bd172b;--text:#f6e9e9;--muted:#c29da1;--good:#d9f8e5;--bad:#ffd9dd}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at top,#241116 0,#0c0a0e 58%);color:var(--text);font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;font-size:15px}
.wrap{max-width:1300px;margin:0 auto;padding:22px}.top{display:flex;align-items:center;justify-content:space-between;gap:16px;border-bottom:1px solid var(--line);padding:4px 0 18px;margin-bottom:20px}.brand{display:flex;align-items:center;gap:12px}.mark{width:42px;height:42px;border:2px solid var(--red);border-radius:12px;display:grid;place-items:center;color:var(--red);font-size:22px;box-shadow:0 0 22px #f0445520}.eyebrow{color:var(--red);font-size:11px;font-weight:800;letter-spacing:.2em}.title{margin:2px 0 0;font-size:25px;letter-spacing:.07em;font-weight:850}.sub{color:var(--muted);font-size:12px;margin-top:4px}.pill{border:1px solid var(--line);border-radius:100px;padding:7px 11px;color:var(--muted);font-size:11px;letter-spacing:.12em;white-space:nowrap}.pill:before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:#63d28b;margin-right:8px;box-shadow:0 0 8px #63d28b70}
.alert{padding:12px 14px;border:1px solid var(--line);border-left:3px solid var(--red);border-radius:8px;margin:0 0 12px;background:#230c10;color:#f7d9dc;overflow-wrap:anywhere}.alert.success{border-left-color:#68cf91;color:var(--good)}.alert.deleted{border-left-color:#68cf91;color:var(--good);padding-left:11px}.alert.deleted:before{content:"✓";display:inline-block;color:#65e39a;font-size:12px;font-weight:900;margin-right:8px}.alert.error{border-left-color:var(--red);color:var(--bad)}
.layout{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(330px,.85fr);gap:18px;align-items:start}.panel{background:linear-gradient(155deg,#191317,#120f13);border:1px solid var(--line);border-radius:13px;overflow:hidden;box-shadow:0 16px 50px #0003}.panelhead{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:15px 17px;border-bottom:1px solid #3b171c}.section-title{margin:0;font-size:13px;letter-spacing:.14em;text-transform:uppercase}.section-title span{color:var(--red);margin-right:8px}.minor{color:var(--muted);font-size:11px}.previewbox{background:#100d11;min-height:220px;display:grid;place-items:center;position:relative}.previewbox img{display:block;width:100%;max-height:70vh;object-fit:contain}.overlay{position:absolute;left:12px;bottom:12px;background:#090607bd;border:1px solid #5a242b;border-radius:6px;padding:6px 9px;color:#f4d9dc;font-size:11px;letter-spacing:.06em;pointer-events:none}.note{color:var(--muted);font-size:12px;line-height:1.5;padding:12px 16px;border-top:1px solid #3b171c}.formbody{padding:16px;display:grid;grid-template-columns:1fr 1fr;gap:13px}.field{min-width:0}.field.full{grid-column:1/-1}label{display:block;color:#d7b9bc;font-size:11px;font-weight:750;letter-spacing:.09em;text-transform:uppercase;margin-bottom:7px}select,input[type=text]{appearance:auto;width:100%;background:#100d11;color:var(--text);border:1px solid #5a252d;border-radius:7px;padding:11px 10px;font:inherit;font-size:13px;outline:none}select:focus,input:focus{border-color:var(--red);box-shadow:0 0 0 2px #f0445525}.hint{font-size:11px;color:#a9868a;line-height:1.45;margin-top:6px}.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;width:100%;padding:12px 15px;border-radius:8px;background:linear-gradient(120deg,#fa4a5b,#c21830);border:1px solid #ff6573;color:white;font:inherit;font-size:12px;font-weight:850;letter-spacing:.12em;cursor:pointer;text-decoration:none;text-align:center;box-shadow:0 7px 22px #e3283b20}.btn:hover{filter:brightness(1.08)}.btn.secondary{background:#2b1014;border-color:#77303a;color:#ffe4e6;box-shadow:none}.btn.capture{padding:15px;font-size:14px}.capture-actions{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr);gap:9px;align-items:end}.burst-action{display:grid;grid-template-columns:minmax(82px,.7fr) minmax(100px,1fr);gap:8px;align-items:end}.burst-action .field{min-width:0}.burst-action label{font-size:10px;letter-spacing:.06em}.burst-action select{padding:12px 7px}.checkrow{display:flex;align-items:flex-start;gap:9px;background:#130e12;border:1px solid #432027;border-radius:8px;padding:11px}.checkrow input[type=checkbox]{accent-color:var(--red);width:17px;height:17px;flex:0 0 auto;margin:1px 0 0}.checkrow label{margin:0;color:#f0dadd;font-size:11px;line-height:1.5;letter-spacing:.03em;text-transform:none;font-weight:700}.btn.burst{background:linear-gradient(120deg,#a51e32,#651626);border-color:#bc3448;padding:15px 10px;font-size:12px}.btn:disabled{opacity:.45;cursor:not-allowed;filter:saturate(.5)}.btn.zip{background:#340f16;border-color:#a52a3b}.btn.danger{background:#2a1116;border-color:#9d3541;color:#ffdce0;box-shadow:none}.shutdown-area{margin:22px auto 4px;max-width:560px;padding:16px;text-align:center;background:linear-gradient(155deg,#1b1216,#120f13);border:1px solid #69303a;border-radius:12px}.shutdown-area .btn{max-width:360px}.btn.shutdown{background:#2e1015;border-color:#b23a49;color:#ffe2e4}.btn.test{background:#1f1b11;border-color:#806632;color:#ffe8ac;box-shadow:none}.stack{display:grid;gap:18px}.divider{height:1px;background:#3b171c;margin:0 16px}.footer{color:#97777b;font-size:11px;text-align:center;padding:22px 0 8px;line-height:1.6}.pathrow{display:flex;gap:8px}.pathrow input{min-width:0}.pathrow button{width:auto;white-space:nowrap}.last{font-size:12px;color:#ebc8cc;line-height:1.55;overflow-wrap:anywhere;padding:12px 16px;border-top:1px solid #3b171c}.last strong{color:var(--red)}
@media(max-width:900px){.layout{grid-template-columns:1fr}.previewbox img{max-height:55vh}.wrap{padding:14px}.title{font-size:22px}}
@media(max-width:520px){.capture-actions{grid-template-columns:1fr}.burst-action{grid-template-columns:minmax(90px,.75fr) minmax(120px,1fr)}.top{align-items:flex-start}.pill{font-size:9px;padding:6px 8px}.formbody{grid-template-columns:1fr}.field.full{grid-column:auto}.pathrow{display:grid}.pathrow button{width:100%}.title{font-size:20px}}
</style>
</head>
<body><div class="wrap">
<header class="top"><div class="brand"><div class="mark">✦</div><div><div class="eyebrow">DEEP SKY / FIELD CONTROL</div><h1 class="title">ASTRA <span style="color:var(--red)">CAM</span></h1><div class="sub">Raspberry Pi 3B · Camera Module V2 · Local observatory</div></div></div><div class="pill">LOCAL CAMERA CONSOLE</div></header>
{% for category, message in flashes %}<div class="alert {{ category }}">{{ message }}</div>{% endfor %}
{% if state.camera_error %}<div class="alert error"><strong>Camera error:</strong> {{ state.camera_error }}<br>Check the ribbon cable and verify that <code>rpicam-hello --list-cameras</code> detects the camera.</div>{% endif %}
<div class="layout">
  <main class="panel">
    <div class="panelhead"><h2 class="section-title"><span>01</span> Live sensor feed</h2><span class="minor">MJPEG · LAN</span></div>
    <div class="previewbox"><img src="{{ url_for('video_feed') }}" alt="Live camera feed"/><div class="overlay">LIVE PREVIEW · {{ state.stream_resolution }} · ISO {{ state.stream_iso }}</div></div>
    <div class="note">The web preview is compressed for smoother Wi-Fi viewing. Still photos are separately captured at the selected still resolution. Applying new live settings briefly restarts the preview.</div>
    <div class="divider"></div>
    <form method="post" action="{{ url_for('apply_stream') }}" class="formbody">
      <div class="field full"><h2 class="section-title"><span>02</span> Streaming controls</h2><div class="hint">These settings control the live preview, not the capture presets below.</div></div>
      <div class="field"><label for="stream_resolution">Stream resolution</label><select id="stream_resolution" name="stream_resolution">{% for label,value in stream_resolutions %}<option value="{{ value }}" {% if state.stream_resolution == value %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></div>
      <div class="field"><label for="stream_iso">Stream ISO-equivalent</label><select id="stream_iso" name="stream_iso">{% for iso in iso_options %}<option value="{{ iso }}" {% if state.stream_iso == iso %}selected{% endif %}>ISO {{ iso }}</option>{% endfor %}</select></div>
      <div class="field"><label for="stream_shutter">Stream shutter</label><select id="stream_shutter" name="stream_shutter">{% for label,value in shutter_options %}<option value="{{ value }}" {% if state.stream_shutter == value %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></div>
      <div class="field"><label>Stream notes</label><div class="hint">Longer exposures lower the preview frame rate. 1/30 s is a useful starting point.</div></div>
      <div class="field full"><button class="btn secondary" type="submit">⟳ &nbsp; APPLY STREAM SETTINGS</button></div>
    </form>
  </main>
  <aside class="stack">
    <section class="panel">
      <div class="panelhead"><h2 class="section-title"><span>03</span> Still capture</h2><span class="minor">FULL-RES</span></div>
      <form id="captureForm" method="post" action="{{ url_for('capture') }}" class="formbody">
        <div class="field full"><label for="capture_resolution">Capture resolution</label><select id="capture_resolution" name="capture_resolution">{% for label,value in capture_resolutions %}<option value="{{ value }}" {% if state.capture_resolution == value %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></div>
        <div class="field"><label for="capture_iso">Capture ISO-equivalent</label><select id="capture_iso" name="capture_iso">{% for iso in iso_options %}<option value="{{ iso }}" {% if state.capture_iso == iso %}selected{% endif %}>ISO {{ iso }}</option>{% endfor %}</select></div>
        <div class="field"><label for="capture_shutter">Capture shutter</label><select id="capture_shutter" name="capture_shutter">{% for label,value in shutter_options %}<option value="{{ value }}" {% if state.capture_shutter == value %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></div>
        <div class="field full"><label for="capture_format">Image format</label><select id="capture_format" name="capture_format"><option value="DNG" {% if state.capture_format == 'DNG' %}selected{% endif %}>RAW sensor data · DNG</option><option value="JPG" {% if state.capture_format == 'JPG' %}selected{% endif %}>JPEG · quality 100</option></select><div class="hint">DNG is RAW. JPEG is still lossy, but is captured directly at still resolution—not from the preview.</div></div>
        <div class="field full">
          <div class="capture-actions">
            <button id="captureButton" class="btn capture" name="capture_mode" value="single" type="submit">◎ &nbsp; CAPTURE STILL</button>
            <div class="burst-action">
              <div class="field"><label for="burst_count">Burst photos</label><select id="burst_count" name="burst_count">{% for count in burst_options %}<option value="{{ count }}" {% if state.burst_count == count %}selected{% endif %}>{{ count }} photos</option>{% endfor %}</select></div>
              <button id="burstButton" class="btn burst" name="capture_mode" value="burst" type="submit">✦ BURST</button>
            </div>
          </div>
          <div class="checkrow">
            <input id="burst_wait_for_sd" name="burst_wait_for_sd" type="checkbox" value="1" {% if state.burst_wait_for_sd %}checked{% endif %}>
            <label for="burst_wait_for_sd">Wait for each burst photo to finish writing to SD before the next photo</label>
          </div>
          <div class="hint">When checked, each completed file and its folder entry are synchronised with fsync before the next capture request. This is safer but slows the burst; no software can override an SD card/controller that falsely reports completed writes. The option also syncs a single photo if you use CAPTURE STILL.</div>
          <div class="hint">Single and burst shots use the selected still settings. The preview pauses during capture and resumes afterward. Long shutter speeds make each burst take longer.</div>
        </div>
      </form>
      <div class="last"><strong>LAST CAPTURE</strong><br>{{ state.last_capture }}</div>
    </section>
    <section class="panel">
      <div class="panelhead"><h2 class="section-title"><span>04</span> Video mode</h2><span class="minor">H.264 · MP4</span></div>
      <form id="videoForm" method="post" action="{{ url_for('start_video') }}" class="formbody">
        <div class="field"><label for="video_resolution">Video resolution</label><select id="video_resolution" name="video_resolution">{% for label,value in video_resolutions %}<option value="{{ value }}" {% if state.video_resolution == value %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></div>
        <div class="field"><label for="video_fps">Frame rate</label><select id="video_fps" name="video_fps">{% for fps in video_fps_options %}<option value="{{ fps }}" {% if state.video_fps == fps %}selected{% endif %}>{{ fps }} fps</option>{% endfor %}</select></div>
        <div class="field full">
          <div class="checkrow">
            <input id="video_to_client" type="checkbox" value="1">
            <label for="video_to_client">Record straight to this device (nothing is saved on the Pi)</label>
          </div>
          <div class="hint">The video is sent to this browser as a single MP4 download that grows while recording, so the Pi's SD card never fills up. Keep this page and the download open until you stop. Uses a lower bitrate (1080p 6 Mb/s, 720p 3 Mb/s) so Wi-Fi can keep up. If the connection drops, the part already downloaded stays playable.</div>
        </div>
        <div class="field full"><div class="hint">Records a compressed H.264 video inside a standard MP4 container. The live preview pauses while recording and resumes when you stop. 1080p targets 10 Mb/s; 720p targets 5 Mb/s. 20 or 30 fps is requested through camera frame-duration controls; actual timing depends on the sensor mode and system load.</div></div>
        {% if not state.video_recording %}
        <div class="field full"><button id="startVideoButton" class="btn" type="submit">● &nbsp; START MP4 RECORDING</button></div>
        {% else %}
        <div class="field full"><div class="alert">RECORDING · {% if state.video_mode == 'client' %}sending to your device{% else %}{{ state.video_path }}{% endif %} · {{ state.video_fps }} fps requested</div><button id="stopVideoButton" class="btn secondary" formaction="{{ url_for('stop_video') }}" formmethod="post" type="submit">■ &nbsp; STOP VIDEO & RESTORE PREVIEW</button></div>
        {% endif %}
      </form>
      <iframe id="videoDownload" title="Video download" style="display:none"></iframe>
      <div class="last"><strong>LAST VIDEO</strong><br>{{ state.last_video }}</div>
    </section>
    <section class="panel">
      <div class="panelhead"><h2 class="section-title"><span>05</span> Storage & export</h2></div>
      <form method="post" action="{{ url_for('set_directory') }}" class="formbody">
        <div class="field full"><label for="capture_dir">Capture folder on the Raspberry Pi</label><input type="text" id="capture_dir" name="capture_dir" value="{{ state.capture_dir }}" required autocomplete="off"><div class="hint">This is a path on the Pi, not on the phone/computer viewing this page. A USB-drive path is fine if it is mounted and writable.</div></div>
        <div class="field full"><button class="btn secondary" type="submit">SET SAVE LOCATION</button></div>
      </form>
      <div class="divider"></div>
      <form method="post" action="{{ url_for('test_storage') }}" class="formbody">
        <div class="field full"><button class="btn test" type="submit">▧ &nbsp; TEST SD WRITE SPEED</button><div class="hint">Writes and syncs a temporary 32 MiB file in the selected folder, measures throughput, then deletes the test file. Recommended safety targets: 2.5 MiB/s for 1080p and 1.25 MiB/s for 720p MP4 at this app's bitrate.</div></div>
      </form>
      <div class="last"><strong>LAST STORAGE TEST</strong><br>{{ state.last_storage_test }}</div>
      <div class="divider"></div>
      <form method="get" action="{{ url_for('download_all') }}" class="formbody"><div class="field full"><button class="btn zip" type="submit">⇩ &nbsp; DOWNLOAD ALL · ZIP</button><div class="hint">Includes images inside burst subfolders, MP4 videos and video metadata. Folder structure is preserved in the ZIP.</div></div></form>
      <div class="divider"></div>
      <form method="post" action="{{ url_for('clear_captures') }}" class="formbody" onsubmit="return confirm('Delete ALL files and subfolders inside the selected capture folder? This cannot be undone. The folder itself will remain.');">
        <div class="field full"><button class="btn danger" type="submit">⌫ &nbsp; DELETE CAPTURE CONTENTS</button><div class="hint">Permanently deletes captures and subfolders inside the selected folder, but keeps the folder itself. A confirmation prompt appears first.</div></div>
      </form>
    </section>
  </aside>
</div>
<div class="footer">ASTRA CAM · Picamera2 / libcamera · Use on a trusted local Wi-Fi network only; this page has no login and should not be exposed to the internet.<br>ISO values are approximate gain equivalents, not a calibrated ISO readout. Video is compressed H.264 in MP4.</div>
<section class="shutdown-area">
  <form id="shutdownForm" method="post" action="{{ url_for('shutdown_pi') }}" onsubmit="return confirm('Shut down the Raspberry Pi now? This will stop the camera and disconnect this page.');">
    <button class="btn shutdown" type="submit">⏻ &nbsp; SHUT DOWN RASPBERRY PI</button>
  </form>
  <div class="hint">At the bottom of the page by design. Requires a narrow passwordless sudo permission for the shutdown command.</div>
</section>
</div>
<script>
const captureForm=document.getElementById('captureForm');
if(captureForm){captureForm.addEventListener('submit',(event)=>{const b=event.submitter;const isBurst=b&&b.value==='burst';captureForm.querySelectorAll('button[type=submit]').forEach((button)=>{button.disabled=true;});if(b){b.textContent=isBurst?'CAPTURING BURST… PLEASE WAIT':'CAPTURING… PLEASE WAIT';}});}
const videoForm=document.getElementById('videoForm');
async function stopClientVideo(button){
  button.disabled=true;button.textContent='FINISHING DOWNLOAD…';
  try{await fetch('/video-client/stop',{method:'POST'});}catch(e){}
  setTimeout(()=>{window.location.href='/';},2500);
}
if(videoForm){videoForm.addEventListener('submit',async(event)=>{
  const b=event.submitter;
  const toClient=document.getElementById('video_to_client');
  if(b&&b.id==='startVideoButton'&&toClient&&toClient.checked){
    event.preventDefault();
    b.disabled=true;b.textContent='STARTING…';
    try{
      const r=await fetch('/video-client/start',{method:'POST',body:new FormData(videoForm)});
      const data=await r.json();
      if(!r.ok||!data.ok){throw new Error(data.error||('HTTP '+r.status));}
      // Starting the download in a hidden iframe keeps this page (and the stop button) open.
      document.getElementById('videoDownload').src=data.download_url;
      b.disabled=false;b.id='stopClientVideoButton';b.className='btn secondary';
      b.textContent='■  STOP & FINISH DOWNLOAD';
      b.onclick=(e)=>{e.preventDefault();stopClientVideo(b);};
      toClient.disabled=true;
    }catch(err){
      alert('Could not start recording to this device: '+err.message);
      b.disabled=false;b.textContent='●  START MP4 RECORDING';
    }
    return;
  }
  if(b){b.disabled=true;b.textContent='PLEASE WAIT…';}
});}
</script>
</body></html>"""


def render_home() -> str:
    return render_template_string(
        HTML_PAGE,
        state=STATE,
        flashes=__import__("flask").get_flashed_messages(with_categories=True),
        stream_resolutions=STREAM_RESOLUTIONS,
        capture_resolutions=CAPTURE_RESOLUTIONS,
        iso_options=ISO_OPTIONS,
        shutter_options=SHUTTER_OPTIONS,
        burst_options=BURST_OPTIONS,
        video_resolutions=VIDEO_RESOLUTIONS,
        video_fps_options=VIDEO_FPS_OPTIONS,
    )


@APP.route("/", methods=["GET"])
def index() -> str:
    return render_home()


@APP.route("/stream.mjpg", methods=["GET"])
def video_feed() -> Response:
    if CAMERA is None or STATE.get("camera_error"):
        abort(503, description=STATE.get("camera_error") or "Camera is not available.")

    def generate():
        last_frame_number = -1
        while True:
            with STREAM_OUTPUT.condition:
                while STREAM_OUTPUT.frame_number == last_frame_number:
                    STREAM_OUTPUT.condition.wait(timeout=5.0)
                    # Stop waiting on an idle stream periodically so clients can
                    # disconnect cleanly; do not resend the same stale frame.
                    if STREAM_OUTPUT.frame_number == last_frame_number:
                        continue
                frame_number = STREAM_OUTPUT.frame_number
                frame = STREAM_OUTPUT.frame
            last_frame_number = frame_number
            if not frame:
                continue
            yield (
                b"--FRAME\r\n"
                b"Content-Type: image/jpeg\r\n"
                + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                + frame
                + b"\r\n"
            )

    return Response(
        generate(),
        mimetype="multipart/x-mixed-replace; boundary=FRAME",
        headers={"Cache-Control": "no-cache, private", "Pragma": "no-cache", "X-Accel-Buffering": "no"},
    )


@APP.route("/apply-stream", methods=["POST"])
def apply_stream() -> Any:
    if STATE.get("video_recording"):
        flash("Stop video recording before changing live-stream settings.", "error")
        return redirect(url_for("index"))
    old = {
        "stream_resolution": STATE["stream_resolution"],
        "stream_iso": STATE["stream_iso"],
        "stream_shutter": STATE["stream_shutter"],
    }
    STATE["stream_resolution"] = selected_resolution(request.form.get("stream_resolution", "640x480"), STREAM_RESOLUTIONS)
    STATE["stream_iso"] = selected_iso(request.form.get("stream_iso", "400"))
    STATE["stream_shutter"] = selected_shutter(request.form.get("stream_shutter", "33333"))

    try:
        with CAMERA_LOCK:
            if STATE.get("video_recording"):
                STATE.update(old)
                flash("Stop video recording before changing live-stream settings.", "error")
                return redirect(url_for("index"))
            if CAMERA is None:
                raise RuntimeError(STATE.get("camera_error") or "Picamera2 could not be initialized.")
            start_stream_unlocked()
        flash("Live stream settings applied.", "success")
    except Exception as exc:
        LOG.exception("Could not apply preview settings")
        STATE.update(old)
        STATE["camera_error"] = str(exc)
        try:
            with CAMERA_LOCK:
                if CAMERA is not None:
                    start_stream_unlocked()
        except Exception:
            LOG.exception("Could not restore previous preview settings")
        flash(f"Could not apply preview settings: {exc}", "error")
    return redirect(url_for("index"))


@APP.route("/set-directory", methods=["POST"])
def set_directory() -> Any:
    try:
        path = normalise_capture_directory(request.form.get("capture_dir", ""))
        with CAMERA_LOCK:
            if STATE.get("video_recording"):
                flash("Stop video recording before changing the save location.", "error")
                return redirect(url_for("index"))
            STATE["capture_dir"] = str(path)
        flash(f"Save location set to {path}", "success")
    except Exception as exc:
        flash(f"Could not set save location: {exc}", "error")
    return redirect(url_for("index"))


@APP.route("/capture", methods=["POST"])
def capture() -> Any:
    # Persist the submitted values before any operation or redirect. The form is
    # rendered from STATE, so edits remain selected after single shots and bursts.
    capture_resolution = selected_resolution(
        request.form.get("capture_resolution", STATE.get("capture_resolution", "3280x2464")),
        CAPTURE_RESOLUTIONS,
    )
    capture_iso = selected_iso(request.form.get("capture_iso", STATE.get("capture_iso", "800")))
    capture_shutter = selected_shutter(
        request.form.get("capture_shutter", STATE.get("capture_shutter", "1000000"))
    )
    capture_format = request.form.get("capture_format", STATE.get("capture_format", "DNG")).upper()
    if capture_format not in {"DNG", "JPG"}:
        capture_format = "DNG"
    burst_count = selected_burst_count(request.form.get("burst_count", STATE.get("burst_count", "5")))
    burst_wait_for_sd = request.form.get("burst_wait_for_sd") == "1"
    capture_mode = request.form.get("capture_mode", "single")
    is_burst = capture_mode == "burst"
    number_to_capture = int(burst_count) if is_burst else 1

    STATE["capture_resolution"] = capture_resolution
    STATE["capture_iso"] = capture_iso
    STATE["capture_shutter"] = capture_shutter
    STATE["capture_format"] = capture_format
    STATE["burst_count"] = burst_count
    STATE["burst_wait_for_sd"] = burst_wait_for_sd

    if CAMERA is None:
        flash(STATE.get("camera_error") or "Camera is not available.", "error")
        return redirect(url_for("index"))
    if STATE.get("video_recording"):
        flash("Stop video recording before taking still photos.", "error")
        return redirect(url_for("index"))

    destination_dir = Path(STATE["capture_dir"]).expanduser()
    saved_paths: list[Path] = []
    camera_metadata: dict[str, Any] = {}
    capture_error: Optional[Exception] = None
    actual: dict[str, Any] = {}
    width, height = parse_resolution(capture_resolution)
    shutter_us = int(capture_shutter)
    shutter_slug = re.sub(
        r"[^A-Za-z0-9]+",
        "-",
        SHUTTER_LABELS.get(shutter_us, str(shutter_us)),
    ).strip("-")
    extension = ".dng" if capture_format == "DNG" else ".jpg"
    burst_folder: Optional[Path] = None
    destination_for_images = destination_dir

    camera_reconfigured = False
    with CAMERA_LOCK:
        try:
            if STATE.get("video_recording"):
                raise RuntimeError("Stop video recording before taking still photos.")
            destination_dir.mkdir(parents=True, exist_ok=True)
            if not os.access(destination_dir, os.W_OK):
                raise PermissionError(f"Capture folder is not writable: {destination_dir}")

            # A burst gets the next monotonic folder name directly inside the
            # configured AstroCaptures root. Ordinary photos stay in the root.
            if is_burst:
                burst_folder = create_next_burst_folder(destination_dir)
                destination_for_images = burst_folder

            camera_reconfigured = True
            stop_camera_unlocked()
            still_kwargs: dict[str, Any] = {
                "main": {"size": (width, height), "format": "RGB888"},
                # Always disable Picamera2's pre-queued completed frame. In
                # burst mode each capture_request(flush=True) below waits for
                # a fresh frame, and we never return to the MJPEG stream until
                # the entire loop finishes.
                "queue": False,
            }
            if capture_format == "DNG":
                still_kwargs["raw"] = {}
            still_config = CAMERA.create_still_configuration(**still_kwargs)
            CAMERA.configure(still_config)
            actual = configure_manual_exposure_unlocked(CAMERA, capture_iso, shutter_us)
            CAMERA.start()

            # Configure the camera once for the burst. Every image is an
            # independent full-resolution request, never a frame from the web preview.
            for index in range(1, number_to_capture + 1):
                timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                if is_burst:
                    filename = (
                        f"Astro_{timestamp}_B{index:02d}of{number_to_capture:02d}_"
                        f"ISO{capture_iso}_{shutter_slug}_{width}x{height}{extension}"
                    )
                else:
                    filename = (
                        f"Astro_{timestamp}_ISO{capture_iso}_{shutter_slug}_"
                        f"{width}x{height}{extension}"
                    )
                destination = destination_for_images / filename
                capture_request = capture_fresh_request(CAMERA)
                try:
                    if capture_format == "DNG":
                        capture_request.save_dng(str(destination), name="raw")
                    else:
                        capture_request.save("main", str(destination), quality=100)
                    camera_metadata = capture_request.get_metadata() or {}
                    saved_paths.append(destination)
                finally:
                    capture_request.release()

                # This runs before the next loop iteration requests another image.
                # Releasing the request first lets libcamera reuse its image buffer
                # while Linux flushes the completed file to the storage device.
                if burst_wait_for_sd:
                    fsync_capture_file(destination)

            actual_exposure = camera_metadata.get("ExposureTime", actual.get("exposure_us", shutter_us))
            actual_gain = camera_metadata.get("AnalogueGain", actual.get("analogue_gain", "unknown"))
            if is_burst:
                STATE["last_capture"] = (
                    f"Burst: {len(saved_paths)}/{number_to_capture} saved · {capture_format} · "
                    f"{width}×{height} · exposure {actual_exposure} µs · analogue gain {actual_gain} · "
                    f"{'SD-synced each photo · ' if burst_wait_for_sd else ''}{burst_folder or destination_dir}"
                )
            else:
                STATE["last_capture"] = (
                    f"{saved_paths[-1].name} · {width}×{height} · {capture_format} · "
                    f"exposure {actual_exposure} µs · analogue gain {actual_gain} · {saved_paths[-1]}"
                )
            STATE["camera_error"] = ""
            for path in saved_paths:
                LOG.info("Saved still capture to %s", path)
        except Exception as exc:
            capture_error = exc
            LOG.exception("Still capture/burst failed")
        finally:
            # Restore only if this request actually took over the camera. A
            # concurrent request must never interrupt an already-running video.
            if camera_reconfigured:
                try:
                    start_stream_unlocked()
                except Exception as restore_exc:
                    STATE["camera_error"] = str(restore_exc)
                    LOG.exception("Failed to restore live stream after capture")

    if capture_error is not None:
        if saved_paths:
            flash(
                f"Capture stopped after {len(saved_paths)} of {number_to_capture} image(s): {capture_error}",
                "error",
            )
        else:
            flash(f"Capture failed: {capture_error}", "error")
    elif is_burst:
        sync_note = " Each image was fsync-synchronised before the next capture." if burst_wait_for_sd else " Each image was completely captured and its save routine finished before the next frame was requested."
        flash(f"Burst complete: saved {len(saved_paths)}/{number_to_capture} photos in {burst_folder or destination_dir}.{sync_note}", "success")
    else:
        flash(f"Captured {saved_paths[0].name} to {destination_dir}", "success")
    return redirect(url_for("index"))


def _write_video_metadata(stopped: bool = False) -> None:
    """Write a small sidecar describing the MP4 recording."""
    global VIDEO_METADATA_PATH
    if VIDEO_METADATA_PATH is None:
        return
    metadata = dict(STATE.get("video_metadata") or {})
    if VIDEO_STARTED_MONOTONIC is not None:
        metadata["elapsed_wall_clock_seconds"] = round(time.monotonic() - VIDEO_STARTED_MONOTONIC, 3)
    if VIDEO_DESTINATION is not None and VIDEO_DESTINATION.exists():
        try:
            metadata["file_size_bytes"] = VIDEO_DESTINATION.stat().st_size
        except OSError:
            pass
    metadata["recording_stopped"] = bool(stopped)
    try:
        VIDEO_METADATA_PATH.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    except Exception:
        LOG.exception("Could not write video metadata sidecar %s", VIDEO_METADATA_PATH)


@APP.route("/start-video", methods=["POST"])
def start_video() -> Any:
    global VIDEO_ENCODER, VIDEO_DESTINATION, VIDEO_METADATA_PATH, VIDEO_STARTED_MONOTONIC

    STATE["video_resolution"] = selected_video_resolution(
        request.form.get("video_resolution", STATE.get("video_resolution", "1280x720"))
    )
    STATE["video_fps"] = selected_video_fps(
        request.form.get("video_fps", STATE.get("video_fps", "30"))
    )
    if CAMERA is None:
        flash(STATE.get("camera_error") or "Camera is not available.", "error")
        return redirect(url_for("index"))
    if H264Encoder is None:
        flash("H.264 video encoding is unavailable in this Picamera2 installation.", "error")
        return redirect(url_for("index"))
    if STATE.get("video_recording"):
        flash("Video recording is already running.", "error")
        return redirect(url_for("index"))

    width, height = parse_resolution(STATE["video_resolution"])
    fps = int(STATE["video_fps"])
    frame_duration_us = round(1_000_000 / fps)
    bitrate = VIDEO_BITRATES[STATE["video_resolution"]]
    destination: Optional[Path] = None
    metadata_path: Optional[Path] = None
    camera_reconfigured = False
    try:
        with CAMERA_LOCK:
            if STATE.get("video_recording"):
                raise RuntimeError("Video recording is already running.")
            destination_dir = Path(STATE["capture_dir"]).expanduser().resolve()
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            destination = destination_dir / f"AstroVideo_{timestamp}_{width}x{height}_{fps}fps.mp4"
            metadata_path = destination.with_suffix(".json")
            destination_dir.mkdir(parents=True, exist_ok=True)
            if not os.access(destination_dir, os.W_OK):
                raise PermissionError(f"Capture folder is not writable: {destination_dir}")

            if PyavOutput is not None:
                video_output = PyavOutput(str(destination))
                output_name = "PyAV"
            elif FfmpegOutput is not None:
                video_output = FfmpegOutput(str(destination))
                output_name = "FFmpeg"
            else:
                raise RuntimeError(
                    "MP4 muxing is unavailable. Install python3-av (recommended) or ffmpeg and the Picamera2 output support."
                )

            camera_reconfigured = True
            stop_camera_unlocked()
            controls: dict[str, Any] = {}
            supported = getattr(CAMERA, "camera_controls", {}) or {}
            if "FrameDurationLimits" in supported:
                controls["FrameDurationLimits"] = (frame_duration_us, frame_duration_us)
            video_config = CAMERA.create_video_configuration(
                main={"size": (width, height), "format": "YUV420"},
                controls=controls,
                buffer_count=6,
            )
            CAMERA.configure(video_config)
            active_config = CAMERA.camera_configuration() or {}
            active_main = active_config.get("main", {})
            encoder = H264Encoder(bitrate=bitrate)
            VIDEO_ENCODER = encoder
            VIDEO_DESTINATION = destination
            VIDEO_METADATA_PATH = metadata_path
            VIDEO_STARTED_MONOTONIC = time.monotonic()
            STREAM_OUTPUT.clear()

            CAMERA.start_recording(encoder, video_output)
            STATE["video_metadata"] = {
                "file": destination.name,
                "format": "MP4 container with H.264 video",
                "codec": "H.264/AVC",
                "compression": "lossy H.264; encoded by the Raspberry Pi H.264 encoder when available",
                "output_muxer": output_name,
                "width": int(active_main.get("size", (width, height))[0]),
                "height": int(active_main.get("size", (width, height))[1]),
                "requested_fps": fps,
                "frame_duration_target_us": frame_duration_us,
                "target_video_bitrate_bits_per_second": bitrate,
                "nominal_storage_rate_mib_per_second": round(bitrate / 8 / (1024 * 1024), 3),
                "note": (
                    "FPS is requested through the camera frame-duration limit. Actual frame rate depends on the active "
                    "sensor mode, encoder and storage performance; inspect the finished MP4 if exact timing matters."
                ),
            }
            STATE["video_recording"] = True
            STATE["video_mode"] = "pi"
            STATE["video_path"] = str(destination)
            STATE["video_started_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            STATE["last_video"] = f"Recording MP4: {destination} · requested {fps} fps"
            STATE["camera_error"] = ""
            _write_video_metadata(stopped=False)
            LOG.info(
                "Started H.264 MP4 recording to %s at requested %s fps (%s bitrate)",
                destination, fps, bitrate,
            )
        flash(
            f"MP4 recording started: {destination.name} · {fps} fps requested. Stop it from the Video mode panel; preview resumes afterward.",
            "success",
        )
    except Exception as exc:
        LOG.exception("Could not start MP4 video recording")
        STATE["video_recording"] = False
        VIDEO_ENCODER = None
        VIDEO_DESTINATION = None
        VIDEO_METADATA_PATH = None
        VIDEO_STARTED_MONOTONIC = None
        if camera_reconfigured:
            try:
                with CAMERA_LOCK:
                    start_stream_unlocked()
            except Exception as restore_exc:
                STATE["camera_error"] = str(restore_exc)
                LOG.exception("Could not restore preview after video start failure")
        flash(f"Could not start MP4 recording: {exc}", "error")
    return redirect(url_for("index"))


@APP.route("/stop-video", methods=["POST"])
def stop_video() -> Any:
    global VIDEO_ENCODER, VIDEO_DESTINATION, VIDEO_METADATA_PATH, VIDEO_STARTED_MONOTONIC

    if not STATE.get("video_recording"):
        flash("No video recording is currently active.", "error")
        return redirect(url_for("index"))
    if STATE.get("video_mode") == "client":
        stop_client_video_recording()
        flash("Recording to your device stopped. The download finishes on its own; preview restored.", "success")
        return redirect(url_for("index"))

    video_path = VIDEO_DESTINATION
    stop_error: Optional[Exception] = None
    already_stopped = False
    with CAMERA_LOCK:
        if not STATE.get("video_recording"):
            already_stopped = True
        else:
            try:
                if CAMERA is not None:
                    CAMERA.stop_recording()
            except Exception as exc:
                stop_error = exc
                LOG.exception("Error stopping video encoder")
            finally:
                _write_video_metadata(stopped=True)
                if VIDEO_DESTINATION is not None:
                    video_size_mb = (
                        VIDEO_DESTINATION.stat().st_size / (1024 * 1024)
                        if VIDEO_DESTINATION.exists() else 0.0
                    )
                    elapsed = (
                        time.monotonic() - VIDEO_STARTED_MONOTONIC
                        if VIDEO_STARTED_MONOTONIC is not None else 0.0
                    )
                    STATE["last_video"] = (
                        f"{VIDEO_DESTINATION} · MP4/H.264 · "
                        f"{STATE.get('video_fps', '30')} fps requested · "
                        f"{video_size_mb:.1f} MiB · {elapsed:.1f}s · sidecar {VIDEO_METADATA_PATH}"
                    )
                STATE["video_recording"] = False
                STATE["video_mode"] = ""
                STATE["video_path"] = ""
                STATE["video_started_at"] = ""
                try:
                    start_stream_unlocked()
                except Exception as restore_exc:
                    STATE["camera_error"] = str(restore_exc)
                    LOG.exception("Failed to restore preview after video recording")

    if already_stopped:
        flash("No video recording is currently active.", "error")
        return redirect(url_for("index"))
    if stop_error is not None:
        flash(f"Video stopped with an encoder warning: {stop_error}. Preview restoration was attempted.", "error")
    else:
        flash(f"Video saved to {video_path}. Live preview restored.", "success")

    VIDEO_ENCODER = None
    VIDEO_DESTINATION = None
    VIDEO_METADATA_PATH = None
    VIDEO_STARTED_MONOTONIC = None
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# "Record straight to this device" mode
#
# camera -> H264Encoder (hardware) -> ffmpeg stdin (remux only, -c copy)
#        -> fragmented MP4 on ffmpeg stdout -> streamed HTTP download.
# Nothing is written to the Pi's storage. Fragmented MP4 (frag_keyframe) can be
# produced without knowing the final length, and a partial file stays playable.
# If the client reads more slowly than the encoder produces, the pipes fill and
# the encoder drops frames instead of using up the Pi's RAM.
# ---------------------------------------------------------------------------


def stop_client_video_recording(wait_seconds: float = 10.0) -> bool:
    """Stop client-mode recording and restore the preview. Safe to call twice."""
    global CLIENT_VIDEO_PROC, VIDEO_STARTED_MONOTONIC
    with CAMERA_LOCK:
        if not (STATE.get("video_recording") and STATE.get("video_mode") == "client"):
            return False
        proc = CLIENT_VIDEO_PROC
        CLIENT_VIDEO_PROC = None
        try:
            if CAMERA is not None:
                CAMERA.stop_recording()
        except Exception:
            LOG.exception("Error stopping client-mode video encoder")
        if proc is not None:
            try:
                proc.stdin.close()  # ffmpeg writes the last fragment and exits
            except Exception:
                pass
        elapsed = (
            time.monotonic() - VIDEO_STARTED_MONOTONIC
            if VIDEO_STARTED_MONOTONIC is not None else 0.0
        )
        STATE["last_video"] = (
            f"{CLIENT_VIDEO_FILENAME} · sent to the viewing device (not stored on the Pi) · "
            f"{STATE.get('video_fps', '30')} fps requested · {elapsed:.1f}s"
        )
        STATE["video_recording"] = False
        STATE["video_mode"] = ""
        STATE["video_path"] = ""
        STATE["video_started_at"] = ""
        VIDEO_STARTED_MONOTONIC = None
        try:
            start_stream_unlocked()
        except Exception as restore_exc:
            STATE["camera_error"] = str(restore_exc)
            LOG.exception("Failed to restore preview after client-mode recording")

    if proc is not None:
        try:
            proc.wait(timeout=wait_seconds)
        except subprocess.TimeoutExpired:
            LOG.warning("ffmpeg did not exit in time; killing it")
            proc.kill()
    LOG.info("Client-mode recording stopped after %.1fs", elapsed)
    return True


@APP.route("/video-client/start", methods=["POST"])
def start_client_video() -> Any:
    global CLIENT_VIDEO_PROC, CLIENT_VIDEO_TOKEN, CLIENT_VIDEO_CONSUMED
    global CLIENT_VIDEO_FILENAME, VIDEO_STARTED_MONOTONIC

    resolution = selected_video_resolution(
        request.form.get("video_resolution", STATE.get("video_resolution", "1280x720"))
    )
    fps_value = selected_video_fps(request.form.get("video_fps", STATE.get("video_fps", "30")))
    if CAMERA is None:
        return jsonify(ok=False, error=STATE.get("camera_error") or "Camera is not available."), 503
    if H264Encoder is None or FileOutput is None:
        return jsonify(ok=False, error="H.264 encoding is unavailable in this Picamera2 installation."), 503
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is None:
        return jsonify(ok=False, error="ffmpeg is not installed (sudo apt install ffmpeg)."), 503

    width, height = parse_resolution(resolution)
    fps = int(fps_value)
    frame_duration_us = round(1_000_000 / fps)
    bitrate = VIDEO_CLIENT_BITRATES[resolution]
    proc: Optional[subprocess.Popen] = None
    camera_reconfigured = False
    try:
        with CAMERA_LOCK:
            if STATE.get("video_recording"):
                return jsonify(ok=False, error="Video recording is already running."), 409
            STATE["video_resolution"] = resolution
            STATE["video_fps"] = fps_value

            proc = subprocess.Popen(
                [
                    ffmpeg_bin, "-hide_banner", "-loglevel", "error",
                    "-f", "h264", "-framerate", str(fps), "-i", "pipe:0",
                    "-c", "copy",
                    "-f", "mp4",
                    "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                    "pipe:1",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                bufsize=0,
            )

            camera_reconfigured = True
            stop_camera_unlocked()
            controls: dict[str, Any] = {}
            supported = getattr(CAMERA, "camera_controls", {}) or {}
            if "FrameDurationLimits" in supported:
                controls["FrameDurationLimits"] = (frame_duration_us, frame_duration_us)
            video_config = CAMERA.create_video_configuration(
                main={"size": (width, height), "format": "YUV420"},
                controls=controls,
                buffer_count=6,
            )
            CAMERA.configure(video_config)
            # repeat=True resends SPS/PPS headers and iperiod gives a keyframe
            # every second, so fragments stay small and a cut-off file plays.
            encoder = H264Encoder(bitrate=bitrate, repeat=True, iperiod=fps)
            STREAM_OUTPUT.clear()
            CAMERA.start_recording(encoder, FileOutput(proc.stdin))

            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            CLIENT_VIDEO_FILENAME = f"AstroVideo_{timestamp}_{width}x{height}_{fps}fps.mp4"
            CLIENT_VIDEO_PROC = proc
            CLIENT_VIDEO_TOKEN = os.urandom(16).hex()
            CLIENT_VIDEO_CONSUMED = False
            VIDEO_STARTED_MONOTONIC = time.monotonic()
            STATE["video_recording"] = True
            STATE["video_mode"] = "client"
            STATE["video_path"] = ""
            STATE["video_started_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            STATE["last_video"] = f"Recording {CLIENT_VIDEO_FILENAME} straight to the viewing device"
            STATE["camera_error"] = ""
            token = CLIENT_VIDEO_TOKEN
        LOG.info("Started client-mode recording %sx%s %s fps at %s b/s", width, height, fps, bitrate)
        return jsonify(ok=True, download_url=url_for("download_client_video", token=token))
    except Exception as exc:
        LOG.exception("Could not start client-mode recording")
        STATE["video_recording"] = False
        STATE["video_mode"] = ""
        CLIENT_VIDEO_PROC = None
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        if camera_reconfigured:
            try:
                with CAMERA_LOCK:
                    start_stream_unlocked()
            except Exception as restore_exc:
                STATE["camera_error"] = str(restore_exc)
        return jsonify(ok=False, error=str(exc)), 500


@APP.route("/video-client/download/<token>", methods=["GET"])
def download_client_video(token: str) -> Any:
    global CLIENT_VIDEO_CONSUMED
    with CAMERA_LOCK:
        proc = CLIENT_VIDEO_PROC
        if (
            proc is None
            or STATE.get("video_mode") != "client"
            or token != CLIENT_VIDEO_TOKEN
            or CLIENT_VIDEO_CONSUMED
        ):
            abort(404, description="No recording is waiting to be downloaded.")
        CLIENT_VIDEO_CONSUMED = True
        filename = CLIENT_VIDEO_FILENAME
    stdout = proc.stdout

    def generate():
        finished = False
        try:
            while True:
                chunk = stdout.read(64 * 1024)
                if not chunk:
                    finished = True  # ffmpeg exited after the stop button
                    break
                yield chunk
        finally:
            if not finished:
                # The browser closed or cancelled the download: stop recording
                # so the camera and preview are not left in video mode.
                LOG.warning("Video download ended early; stopping recording")
                stop_client_video_recording(wait_seconds=3.0)

    return Response(
        generate(),
        mimetype="video/mp4",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@APP.route("/video-client/stop", methods=["POST"])
def stop_client_video() -> Any:
    if not stop_client_video_recording():
        return jsonify(ok=False, error="No recording to this device is active."), 400
    return jsonify(ok=True)


def run_sd_write_test(directory: Path, test_bytes: int = SD_TEST_BYTES) -> tuple[float, float]:
    """Write, fsync and remove a temporary test file on the selected filesystem.

    Returns (MiB/s, elapsed seconds). This measures sequential writes to the
    selected capture path, not random I/O or the camera encoder itself.
    """
    directory.mkdir(parents=True, exist_ok=True)
    if not os.access(directory, os.W_OK):
        raise PermissionError(f"Folder is not writable: {directory}")
    temp_path: Optional[Path] = None
    chunk = b"\0" * (1024 * 1024)
    elapsed = 0.0
    started = time.perf_counter()
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".astrocam-sd-test-", suffix=".tmp", dir=directory, delete=False
        ) as test_file:
            temp_path = Path(test_file.name)
            remaining = test_bytes
            while remaining > 0:
                block = chunk[:min(len(chunk), remaining)]
                test_file.write(block)
                remaining -= len(block)
            test_file.flush()
            os.fsync(test_file.fileno())
        elapsed = max(time.perf_counter() - started, 0.001)
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                LOG.exception("Could not remove temporary SD test file %s", temp_path)
    speed_mib_s = (test_bytes / (1024 * 1024)) / elapsed
    return speed_mib_s, elapsed


@APP.route("/test-storage", methods=["POST"])
def test_storage() -> Any:
    directory = Path(STATE["capture_dir"]).expanduser().resolve()
    try:
        with CAMERA_LOCK:
            if STATE.get("video_recording"):
                flash("Stop video recording before testing the save drive.", "error")
                return redirect(url_for("index"))
            speed, elapsed = run_sd_write_test(directory)
        speed_text = f"SD write test passed: {speed:.2f} MiB/s ({SD_TEST_BYTES // (1024 * 1024)} MiB written and synced in {elapsed:.2f}s)."
        if speed >= 2.5:
            assessment = "This exceeds the recommended 2.5 MiB/s target for 1080p MP4 recording at the configured bitrate."
            category = "success"
        elif speed >= 1.25:
            assessment = "This is above the 720p target, but below the recommended 1080p safety margin."
            category = "success"
        else:
            assessment = "This is slow for video recording; try a faster SD card or a mounted USB drive."
            category = "error"
        STATE["last_storage_test"] = f"{speed_text} {assessment}"
        flash(f"{speed_text} {assessment}", category)
    except Exception as exc:
        STATE["last_storage_test"] = f"SD write test failed: {exc}"
        flash(f"SD write test failed: {exc}", "error")
    return redirect(url_for("index"))


@APP.route("/clear-captures", methods=["POST"])
def clear_captures() -> Any:
    """Delete contents of the configured capture folder without deleting the folder itself."""
    try:
        with CAMERA_LOCK:
            if STATE.get("video_recording"):
                flash("Stop video recording before clearing captures.", "error")
                return redirect(url_for("index"))
            directory = Path(STATE["capture_dir"]).expanduser().resolve()
            protected = {Path("/").resolve(), Path("/home").resolve(), Path.home().resolve(), Path("/root").resolve()}
            if directory in protected:
                raise ValueError(f"Refusing to empty protected directory: {directory}")
            if not directory.exists() or not directory.is_dir():
                raise FileNotFoundError(f"Capture folder does not exist: {directory}")
            if directory.is_symlink():
                raise ValueError("Refusing to clear a symlink as the capture folder.")

            removed = 0
            for child in directory.iterdir():
                # Remove the symlink itself, never follow it into another location.
                if child.is_symlink() or child.is_file():
                    child.unlink()
                    removed += 1
                elif child.is_dir():
                    shutil.rmtree(child)
                    removed += 1
        flash(f"Cleared {removed} file/folder item(s) from {directory}.", "deleted")
    except Exception as exc:
        LOG.exception("Could not clear capture directory")
        flash(f"Could not clear capture folder: {exc}", "error")
    return redirect(url_for("index"))


@APP.route("/download-all", methods=["GET"])
def download_all() -> Any:
    directory = Path(STATE["capture_dir"]).expanduser()
    try:
        if not directory.is_dir():
            raise FileNotFoundError(f"Capture folder does not exist: {directory}")
        images: list[Path] = []
        for root, dirnames, filenames in os.walk(directory, topdown=True, followlinks=False):
            root_path = Path(root)
            # Never follow symlinked directories out of the selected capture folder.
            dirnames[:] = [name for name in dirnames if not (root_path / name).is_symlink()]
            for filename in filenames:
                candidate = root_path / filename
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                if (
                    candidate.suffix.lower() in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
                    or (candidate.suffix.lower() == ".json" and candidate.name.startswith("AstroVideo_"))
                ):
                    images.append(candidate)
        images.sort(key=lambda p: str(p.relative_to(directory)))
        if not images:
            flash(f"No image or video files were found in {directory}", "error")
            return redirect(url_for("index"))

        # Use a temporary file instead of buffering large DNG/MP4 assets in RAM.
        # ZIP_STORED avoids heavy CPU use on the Pi 3B.
        temp_handle = tempfile.NamedTemporaryFile(prefix="astrocam-", suffix=".zip", delete=False)
        temp_path = Path(temp_handle.name)
        temp_handle.close()
        with zipfile.ZipFile(temp_path, mode="w", compression=zipfile.ZIP_STORED) as archive:
            for image_path in images:
                archive.write(image_path, arcname=image_path.relative_to(directory).as_posix())

        download_name = f"astro-captures-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
        response = send_file(
            str(temp_path),
            mimetype="application/zip",
            as_attachment=True,
            download_name=download_name,
            conditional=True,
        )

        def cleanup_temp_zip() -> None:
            try:
                temp_path.unlink(missing_ok=True)
            except Exception:
                LOG.warning("Could not remove temporary ZIP %s", temp_path, exc_info=True)

        response.call_on_close(cleanup_temp_zip)
        return response
    except Exception as exc:
        LOG.exception("Could not build download ZIP")
        flash(f"Could not create ZIP: {exc}", "error")
        return redirect(url_for("index"))


@APP.route("/shutdown", methods=["POST"])
def shutdown_pi() -> Any:
    """Request immediate system shutdown through a non-interactive sudo call."""
    if STATE.get("video_recording"):
        flash("Stop video recording before shutting down.", "error")
        return redirect(url_for("index"))
    try:
        # sudo -n never waits for a password prompt that cannot be answered via
        # the web UI. A constrained sudoers entry is documented in the README.
        result = subprocess.run(
            ["sudo", "-n", "shutdown", "now"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "sudo rejected the shutdown request").strip()
            raise RuntimeError(detail)
        LOG.warning("Shutdown requested from the ASTRA CAM web interface")
        return Response(
            "<html><body style='background:#171216;color:#f6e9e9;font-family:system-ui;padding:2rem'>"
            "<h2>ASTRA CAM: Raspberry Pi is shutting down.</h2>"
            "<p>You can close this page.</p></body></html>",
            mimetype="text/html",
        )
    except Exception as exc:
        LOG.exception("Shutdown command failed")
        flash(
            "Shutdown was not started. Configure a passwordless sudoers rule for 'shutdown now' "
            f"as described in README_ASTROCAM.md. Details: {exc}",
            "error",
        )
        return redirect(url_for("index"))


def initialise_camera() -> None:
    global CAMERA
    if Picamera2 is None or MJPEGEncoder is None or FileOutput is None:
        STATE["camera_error"] = (
            "Picamera2 could not be imported. Install Raspberry Pi's python3-picamera2 package "
            "and run this on Raspberry Pi OS Bullseye or newer."
        )
        return

    try:
        CAMERA = Picamera2()
        with CAMERA_LOCK:
            start_stream_unlocked()
    except Exception as exc:
        STATE["camera_error"] = str(exc)
        LOG.exception("Camera initialization failed")


def cleanup() -> None:
    global CAMERA
    with CAMERA_LOCK:
        if CAMERA is not None:
            stop_camera_unlocked()
            try:
                CAMERA.close()
            except Exception:
                LOG.debug("Camera close reported an error", exc_info=True)
            CAMERA = None


def main() -> None:
    # Create the initial capture directory without making camera startup depend
    # on it; the user may choose a different folder from the web interface.
    try:
        DEFAULT_CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        LOG.warning("Could not create default capture directory %s", DEFAULT_CAPTURE_DIR, exc_info=True)

    initialise_camera()
    atexit.register(cleanup)
    print("\nASTRA CAM web interface")
    print("Open http://<raspberry-pi-ip>:5000 from a device on the same Wi-Fi/LAN.\n")
    APP.run(host="0.0.0.0", port=5000, threaded=True, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
