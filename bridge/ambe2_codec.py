#!/usr/bin/env python3
"""
Optional external user-supplied AMBE+2 (3600x2450 / 2450) vocoder loader for the SDR bridge.

SDRME_SDR does NOT ship AMBE+2 decoding code or binaries due to active US patent US 8,359,197 B2
(Digital Voice Systems, Inc., adjusted expiration 2028-05-20). If permitted in your jurisdiction,
you may supply your own compiled mbelib or mbelib-neo shared library (for example built locally
with bridge/ambe2_codec/build_ambe2_codec.py). This module only loads a library provided by the
user at runtime via ctypes and maintains per-channel state for DMR, YSF, NXDN and P25 Phase 2.
"""

from __future__ import annotations

import ctypes
import os
import queue
import struct
import sys
import threading
from typing import Callable, Dict, List, Optional

NUM_CHANNELS = 8
SAMPLES_PER_FRAME = 160
PCM_BYTES = SAMPLES_PER_FRAME * 2  # 20 ms at 8 kHz, int16 LE
MBE_PARMS_BUF_SIZE = 4096  # generously oversized for ABI safety across mbelib 1.3.0 & mbelib-neo

MBE_FLOAT_GAIN = 7.0  # mbelib float output -> int16 level, as in mbe_floattoshort()

PATH_OVERRIDE_FILE = "ambe2_path.txt"


def _candidate_names() -> List[str]:
    if os.name == "nt":
        return ["libmbe.dll", "mbelib.dll", "libmbelib.dll", "libmbe-neo.dll", "mbelib-neo.dll"]
    if sys.platform == "darwin":
        return ["libmbe.dylib", "libmbelib.dylib", "libmbe-neo.dylib"]
    return ["libmbe.so", "libmbe.so.1", "libmbelib.so", "libmbe-neo.so"]


def _read_path_override(codec_dir: str) -> str:
    override_file = os.path.join(codec_dir, PATH_OVERRIDE_FILE)
    if os.path.isfile(override_file):
        try:
            with open(override_file, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return ""
    return ""


def _write_path_override(codec_dir: str, lib_path: str) -> None:
    os.makedirs(codec_dir, exist_ok=True)
    override_file = os.path.join(codec_dir, PATH_OVERRIDE_FILE)
    if not lib_path:
        try:
            if os.path.isfile(override_file):
                os.remove(override_file)
        except OSError:
            pass
        return
    with open(override_file, "w", encoding="utf-8") as fh:
        fh.write(lib_path.strip() + "\n")


def find_library(codec_dir: str, explicit_path: Optional[str] = None) -> str:
    """Resolve the user-supplied mbelib shared library path, or empty string if none found."""
    candidates: List[str] = []
    if explicit_path:
        candidates.append(explicit_path)
    env_lib = os.environ.get("SDRME_AMBE2_LIB", "").strip()
    if env_lib:
        candidates.append(env_lib)
    saved = _read_path_override(codec_dir)
    if saved:
        candidates.append(saved)
    for name in _candidate_names():
        candidates.append(os.path.join(codec_dir, name))
    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    return ""


def _floats_to_int16_pcm(aout: List[float]) -> bytes:
    """Convert 160 float samples of a ...Framef / ...Dataf call to little-endian int16 PCM.

    The float output of mbelib and mbelib-neo is 1/7 of the int16 level: their own mbe_floattoshort() multiplies
    by 7. The same fixed gain is used here for every frame. Never guess the scale from a frame's peak: a frame of
    near silence would come out at full scale, and the voice auto gain in the app would then turn the speech down.
    """
    out = [0] * SAMPLES_PER_FRAME
    for i in range(SAMPLES_PER_FRAME):
        v = float(aout[i]) * MBE_FLOAT_GAIN
        if v != v:  # NaN guard
            v = 0.0
        out[i] = int(round(max(-32768.0, min(32767.0, v))))
    return struct.pack(f"<{SAMPLES_PER_FRAME}h", *out)


class _ChannelState:
    def __init__(self) -> None:
        self.cur = ctypes.create_string_buffer(MBE_PARMS_BUF_SIZE)
        self.prev = ctypes.create_string_buffer(MBE_PARMS_BUF_SIZE)
        self.prev_enh = ctypes.create_string_buffer(MBE_PARMS_BUF_SIZE)


def _bind_library(lib_path: str):
    """Load a shared library with ctypes and bind the required mbelib AMBE+2 symbols."""
    lib = ctypes.CDLL(lib_path)

    init_fn = lib.mbe_initMbeParms
    init_fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    init_fn.restype = None

    # void mbe_processAmbe3600x2450Framef(float *aout_buf, int *errs, int *errs2,
    #     char *err_str, char ambe_fr[4][24], char ambe_d[49],
    #     mbe_parms *cur_mp, mbe_parms *prev_mp, mbe_parms *prev_mp_enhanced, int uvquality)
    frame_fn = lib.mbe_processAmbe3600x2450Framef
    frame_fn.argtypes = [
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    frame_fn.restype = None

    # void mbe_processAmbe2450Dataf(float *aout_buf, int *errs, int *errs2,
    #     char *err_str, char ambe_d[49],
    #     mbe_parms *cur_mp, mbe_parms *prev_mp, mbe_parms *prev_mp_enhanced, int uvquality)
    data_fn = lib.mbe_processAmbe2450Dataf
    data_fn.argtypes = [
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    data_fn.restype = None

    return lib, init_fn, frame_fn, data_fn


class Ambe2CodecPipeline:
    """Thread-safe pipeline wrapping a user-supplied mbelib / mbelib-neo shared library."""

    def __init__(self, codec_dir: str, on_pcm: Callable[[bytes], None], loader=_bind_library) -> None:
        self.codec_dir = os.path.abspath(codec_dir)
        self.on_pcm = on_pcm
        self._loader = loader
        self.lib = None
        self._init_fn = None
        self._frame_fn = None
        self._data_fn = None
        self.lib_path = ""
        self.error = ""
        self.available = False
        self.channels: List[_ChannelState] = [_ChannelState() for _ in range(NUM_CHANNELS)]
        self.lock = threading.Lock()
        self.q: "queue.Queue[Optional[Dict]]" = queue.Queue(maxsize=64)
        self.running = False
        self.frames_in = 0
        self.frames_out = 0
        self._load_library()

    def _load_library(self, explicit_path: Optional[str] = None) -> None:
        with self.lock:
            self.lib = None
            self._init_fn = None
            self._frame_fn = None
            self._data_fn = None
            self.available = False
            self.lib_path = ""
            self.error = ""

            found = find_library(self.codec_dir, explicit_path)
            if not found:
                return
            try:
                lib, init_fn, frame_fn, data_fn = self._loader(found)
                self.lib = lib
                self._init_fn = init_fn
                self._frame_fn = frame_fn
                self._data_fn = data_fn
                self.lib_path = found
                self.available = True
                for ch in self.channels:
                    self._init_fn(ch.cur, ch.prev, ch.prev_enh)
            except Exception as exc:
                self.lib_path = found
                self.error = f"Could not load AMBE+2 library ({found}): {exc}"

    def watch_paths(self) -> List[List[str]]:
        """Places where a newly built library can appear (see CodecInstallWatcher in rsp1a_ws_bridge.py)."""
        saved = _read_path_override(self.codec_dir)
        paths = ([saved] if saved else []) + [os.path.join(self.codec_dir, n) for n in _candidate_names()]
        return [[p] for p in paths]

    def reload(self, explicit_path: Optional[str] = None) -> Dict:
        """Reload the external library, optionally persisting a new path override."""
        if explicit_path is not None:
            cleaned = explicit_path.strip()
            if cleaned == "":
                _write_path_override(self.codec_dir, "")
                self._load_library(None)
                return self.status()
            self._load_library(cleaned)
            if self.available:
                _write_path_override(self.codec_dir, self.lib_path)
            return self.status()
        self._load_library(None)
        return self.status()

    def status(self) -> Dict:
        if self.error:
            return {
                "state": "error",
                "message": self.error,
                "path": self.lib_path,
                "dir": self.codec_dir,
            }
        if not self.available:
            return {
                "state": "missing",
                "message": (
                    "External AMBE+2 library not installed (not shipped due to DVSI US patent 8,359,197 B2)"
                ),
                "path": "",
                "dir": self.codec_dir,
            }
        return {
            "state": "ready",
            "message": f"External AMBE+2 library loaded ({os.path.basename(self.lib_path)})",
            "path": self.lib_path,
            "dir": self.codec_dir,
        }

    def start(self) -> None:
        if not self.available or self.running:
            return
        self.running = True
        threading.Thread(target=self._worker, daemon=True).start()

    def stop(self) -> None:
        self.running = False
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass

    def reset_channel(self, channel_id: Optional[int] = None) -> None:
        with self.lock:
            if not self.available or self._init_fn is None:
                return
            if channel_id is None:
                for ch in self.channels:
                    self._init_fn(ch.cur, ch.prev, ch.prev_enh)
            else:
                idx = max(0, min(NUM_CHANNELS - 1, int(channel_id)))
                ch = self.channels[idx]
                self._init_fn(ch.cur, ch.prev, ch.prev_enh)

    def decode_frame_3600x2450(self, bits96: bytes, channel_id: int = 0) -> Optional[bytes]:
        if len(bits96) < 96:
            return None
        with self.lock:
            if not self.available or self._frame_fn is None:
                return None
            idx = max(0, min(NUM_CHANNELS - 1, int(channel_id)))
            ch = self.channels[idx]
            aout = (ctypes.c_float * SAMPLES_PER_FRAME)()
            errs = ctypes.c_int(0)
            errs2 = ctypes.c_int(0)
            err_str = ctypes.create_string_buffer(64)
            ambe_fr = ctypes.create_string_buffer(bytes(b & 1 for b in bits96[:96]), 96)
            ambe_d = ctypes.create_string_buffer(49)
            self._frame_fn(
                aout,
                ctypes.byref(errs),
                ctypes.byref(errs2),
                err_str,
                ambe_fr,
                ambe_d,
                ch.cur,
                ch.prev,
                ch.prev_enh,
                3,
            )
            return _floats_to_int16_pcm(list(aout))

    def decode_data_2450(self, bits49: bytes, errs2_in: int = 0, channel_id: int = 0) -> Optional[bytes]:
        if len(bits49) < 49:
            return None
        with self.lock:
            if not self.available or self._data_fn is None:
                return None
            idx = max(0, min(NUM_CHANNELS - 1, int(channel_id)))
            ch = self.channels[idx]
            aout = (ctypes.c_float * SAMPLES_PER_FRAME)()
            errs = ctypes.c_int(0)
            errs2 = ctypes.c_int(int(errs2_in))
            err_str = ctypes.create_string_buffer(64)
            ambe_d = ctypes.create_string_buffer(bytes(b & 1 for b in bits49[:49]), 49)
            self._data_fn(
                aout,
                ctypes.byref(errs),
                ctypes.byref(errs2),
                err_str,
                ambe_d,
                ch.cur,
                ch.prev,
                ch.prev_enh,
                3,
            )
            return _floats_to_int16_pcm(list(aout))

    def _worker(self) -> None:
        while self.running:
            try:
                cmd = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            if cmd is None:
                continue
            name = cmd.get("cmd")
            if name == "ambe2_reset":
                ch = cmd.get("ch")
                self.reset_channel(None if ch is None else int(ch))
                continue
            if name != "ambe2_frame":
                continue
            kind = cmd.get("kind", "3600x2450")
            ch = int(cmd.get("ch", 0))
            try:
                raw = bytes.fromhex(str(cmd.get("bits", "")))
            except ValueError:
                continue
            pcm: Optional[bytes] = None
            if kind == "3600x2450":
                pcm = self.decode_frame_3600x2450(raw, ch)
            elif kind == "2450":
                pcm = self.decode_data_2450(raw, int(cmd.get("errs2", 0)), ch)
            if pcm:
                self.frames_out += 1
                try:
                    self.on_pcm(pcm)
                except Exception:
                    pass

    def handle(self, cmd: Dict) -> Optional[Dict]:
        """Handle a WebSocket command. Returns a status dict when ambe2_reload is requested."""
        name = cmd.get("cmd")
        if name == "ambe2_reload":
            return self.reload(cmd.get("path"))
        if name == "ambe2_reset":
            if self.running:
                try:
                    self.q.put_nowait(cmd)
                except queue.Full:
                    pass
            else:
                ch = cmd.get("ch")
                self.reset_channel(None if ch is None else int(ch))
            return None
        if name == "ambe2_frame" and self.available:
            self.start()
            try:
                self.q.put_nowait(cmd)
                self.frames_in += 1
            except queue.Full:
                pass
        return None
