#!/usr/bin/env python3
"""
ADALM-Pluto (PlutoSDR, AD9363 / AD9364) receiver for SDRMe Spectrum, through libiio 1.0 with ctypes.

Changelog (UTC):
- 2026-12-29T17:30:00Z: Created. Same interface as airspy_driver.NativeAirspyDriver (open, update_config,
  get_status_fields, close) feeding int16 I/Q into WidebandDspProcessor.
  * The radio is reached over libiio's "ip" backend: the PlutoSDR's USB network adapter at 192.168.2.1 by default
    (--pluto-uri changes it, e.g. ip:pluto.local or usb:1.2.5). Only the RX side is opened; no TX channel is touched.
  * Tuning 70 MHz .. 6 GHz (the RX LO). HF needs an upconverter offset, added by the app before the frequency gets here.
  * Sample rates 2.5 .. 10 MSPS as the spans (the AD9361 rounds the rate; the rate the radio reports is the one used).
  * Gain: manual -3..71 dB (default 40) or the AD9361 AGC modes. The RF input is the one the board routes (A_BALANCED,
    the only port the PlutoSDR accepts). No Bias-T on the Pluto.
  * The AD9361 gives 12-bit samples in 16-bit words; they are scaled up to full int16 for the DSP.
  Library: libiio 1.0 (libiio1.dll / libiio.so.1), LGPL-2.1-or-later. See bridge/pluto/README.md.
"""
import ctypes
import os
import sys
import threading
import time

DEFAULT_URI = "ip:192.168.2.1"  # the PlutoSDR's USB network adapter (Windows: RNDIS, Linux: usb0)
MHZ = 1_000_000
RX_MIN_HZ = 70 * MHZ
RX_MAX_HZ = 6_000 * MHZ
SPAN_RATES = (2_500_000, 3_000_000, 4_000_000, 5_000_000, 6_000_000, 8_000_000, 10_000_000)
DEFAULT_SPAN_HZ = 2_000_000
GAIN_MIN_DB, GAIN_MAX_DB = -3, 71
GAIN_MODES = ("manual", "slow_attack", "fast_attack", "hybrid")
DEFAULT_GAIN_MODE = "manual"  # AGC fills the ADC even with no antenna; manual 40 dB leaves headroom
DEFAULT_GAIN_DB = 40
BLOCK_SAMPLES = 32768  # ~13 ms at 2.5 MSPS
BLOCKS_QUEUED = 4
PLUTO_ADC_SCALE = 16  # 12-bit samples in 16-bit words: shift them to the full int16 range of the DSP
RX_LO_CHANNEL = ("altvoltage0", True)  # ad9361-phy RX_LO (output)
RX_FRONT_CHANNEL = ("voltage0", False)  # ad9361-phy RX front end (input): rate, bandwidth, gain, port
PHY_DEVICE = "ad9361-phy"
STREAM_DEVICE = "cf-ad9361-lpc"  # the RX buffer device; channels voltage0 (I) and voltage1 (Q)
MAX_ERRNO = 4096
REOPEN_TRIES = 8  # after a release the radio may still hold its old buffer: retry this many times
REOPEN_WAIT_S = 4

_vp = ctypes.c_void_p
_cl = ctypes.c_longlong
_cd = ctypes.c_double
_cs = ctypes.c_char_p

# libiio 1.0 API (include/iio/iio.h of libiio 1.0). Pointer-encoded errors are checked with _is_err().
_SIGS = {
    "iio_create_context": ([ctypes.c_void_p, _cs], _vp),
    "iio_context_destroy": ([_vp], None),
    "iio_context_set_timeout": ([_vp, ctypes.c_int], ctypes.c_int),
    "iio_context_find_device": ([_vp, _cs], _vp),
    "iio_context_find_attr": ([_vp, _cs], _vp),
    "iio_device_find_channel": ([_vp, _cs, ctypes.c_bool], _vp),
    "iio_device_find_attr": ([_vp, _cs], _vp),
    "iio_device_get_channels_count": ([_vp], ctypes.c_uint),
    "iio_device_get_buffer": ([_vp, ctypes.c_uint], _vp),
    "iio_channel_find_attr": ([_vp, _cs], _vp),
    "iio_channel_enable": ([_vp, _vp], None),
    "iio_attr_read_raw": ([_vp, _vp, ctypes.c_size_t], ctypes.c_ssize_t),
    "iio_attr_read_longlong": ([_vp, ctypes.POINTER(_cl)], ctypes.c_int),
    "iio_attr_read_double": ([_vp, ctypes.POINTER(_cd)], ctypes.c_int),
    "iio_attr_write_longlong": ([_vp, _cl], ctypes.c_int),
    "iio_attr_write_double": ([_vp, _cd], ctypes.c_int),
    "iio_attr_write_string": ([_vp, _cs], ctypes.c_ssize_t),
    "iio_create_channels_mask": ([ctypes.c_uint], _vp),
    "iio_channels_mask_destroy": ([_vp], None),
    "iio_buffer_open": ([_vp, _vp], _vp),
    "iio_buffer_close": ([_vp], None),
    "iio_buffer_stream_create_block": ([_vp, ctypes.c_size_t], _vp),
    "iio_buffer_stream_start": ([_vp], ctypes.c_int),
    "iio_buffer_stream_stop": ([_vp], ctypes.c_int),
    "iio_buffer_stream_cancel": ([_vp], None),
    "iio_block_enqueue": ([_vp, ctypes.c_size_t, ctypes.c_bool], ctypes.c_int),
    "iio_block_dequeue": ([_vp, ctypes.c_bool], ctypes.c_int),
    "iio_block_destroy": ([_vp], None),
    "iio_channel_read": ([_vp, _vp, _vp, ctypes.c_size_t, ctypes.c_bool], ctypes.c_size_t),
}

_PTR_BITS = 8 * ctypes.sizeof(ctypes.c_void_p)
_PTR_LIMIT = 2 ** _PTR_BITS - MAX_ERRNO
_libs = {}
_DLL_DIR_HANDLES = []  # os.add_dll_directory handles, kept alive for the life of the process


def _is_err(ptr):
    """libiio 1.0 returns -errno as a pointer on failure (iio_err)."""
    return not ptr or ptr >= _PTR_LIMIT


def _errno(ptr):
    return -(2 ** _PTR_BITS - (ptr or 0)) if ptr else 0


def _candidates():
    here = os.path.dirname(os.path.abspath(__file__))
    if sys.platform == "win32":
        plat, name = "win64", "libiio1.dll"
    elif sys.platform == "darwin":
        plat, name = "macos", "libiio.dylib"
    else:
        plat, name = "linux64", "libiio.so.1"
    env = os.environ.get("SDRME_LIBIIO_LIB")
    if env:
        yield env
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        yield os.path.join(bundle, "pluto", plat, name)
        yield os.path.join(bundle, "pluto", name)
    yield os.path.join(here, "pluto", plat, name)
    yield name  # the copy installed on the system (Windows: PATH / System32, Linux: the loader cache)


def _bind(lib):
    for name, (args, res) in _SIGS.items():
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, res
    return lib


def find_library():
    """Returns (lib, path, error); lib and path are None when libiio cannot be loaded."""
    if "lib" not in _libs:
        tried = []
        for path in _candidates():
            if os.path.isabs(path) and not os.path.isfile(path):
                tried.append(f"{path} not found")
                continue
            try:
                if sys.platform == "win32" and os.path.isabs(path):
                    # libiio1.dll's own dependencies (libusb, libxml2, ...) sit next to it
                    _DLL_DIR_HANDLES.append(os.add_dll_directory(os.path.dirname(path)))
                _libs["lib"] = (_bind(ctypes.CDLL(path)), path, None)
                break
            except (OSError, AttributeError) as exc:
                tried.append(f"{path}: {exc}")
        else:
            return None, None, "; ".join(tried)
    return _libs["lib"]


def _read_str(lib, attr):
    if not attr:
        return ""
    buf = ctypes.create_string_buffer(256)
    n = lib.iio_attr_read_raw(attr, buf, 256)
    return buf.value.decode("utf-8", errors="ignore").strip() if n > 0 else ""


def _read_ll(lib, attr):
    v = _cl(0)
    return int(v.value) if lib.iio_attr_read_longlong(attr, ctypes.byref(v)) >= 0 else None


def _read_d(lib, attr):
    v = _cd(0.0)
    return float(v.value) if lib.iio_attr_read_double(attr, ctypes.byref(v)) >= 0 else None


def _context_info(lib, uri):
    """(serial, model, firmware) of the radio at uri, or None when it cannot be reached."""
    ctx = lib.iio_create_context(None, uri.encode())
    if _is_err(ctx):
        return None
    try:
        lib.iio_context_set_timeout(ctx, 3000)
        serial = _read_str(lib, lib.iio_context_find_attr(ctx, b"hw_serial"))
        model = _read_str(lib, lib.iio_context_find_attr(ctx, b"hw_model"))
        firmware = _read_str(lib, lib.iio_context_find_attr(ctx, b"fw_version"))
        return serial, model, firmware
    finally:
        lib.iio_context_destroy(ctx)


def probe_pluto(uri=None):
    """Attached PlutoSDR radios, without starting them. Only the given URI (or the default one) is tried."""
    lib, _path, error = find_library()
    if lib is None:
        return {"libraryFound": False, "devices": [], "error": error}
    devices = []
    target = uri or DEFAULT_URI
    info = _context_info(lib, target)
    if info is not None:
        serial, _model, _firmware = info
        devices.append({
            "id": f"pluto:{target}",
            "driver": "pluto",
            "index": 0,
            "serial": serial or "",
            "hwVer": 0,
            "model": "PlutoSDR",
            "uri": target,
            "available": True,
        })
    return {"libraryFound": True, "devices": devices, "error": None}


def build_span_options(rates):
    """Span list for the app (Hz). Rates are the ones the AD9361 accepts (2.08 .. 61.44 MSPS); the DSP takes up to 10."""
    return [int(r) for r in rates if int(r) >= 2_083_333]


def pick_span(options, requested_hz):
    return min(options, key=lambda s: (abs(s - int(requested_hz)), s))


class NativePlutoDriver:
    hw_family = "pluto"

    def __init__(self, dsp_cls, target_ws_rate=250000, uri=None, device_index=0, serial=None):
        self.lib, self.lib_path, error = find_library()
        if self.lib is None:
            raise RuntimeError(
                f"PLUTO_LIBRARY_MISSING: {error}. Install libiio (the Windows installer from Analog Devices) "
                "or on Linux run: sudo apt install libiio1 libiio-utils"
            )
        self._dsp_cls = dsp_cls
        self.target_ws_rate = int(target_ws_rate)
        self.uri = (uri or DEFAULT_URI).strip()
        self.requested_serial = (serial or "").strip() or None
        self.requested_index = int(device_index or 0)

        self.ctx = None
        self.phy = None
        self.rx = None
        self._attrs = {}
        self.device_name = "PlutoSDR"
        self.serial = ""
        self.firmware = ""
        self.chip = ""
        self.warning = None

        self.span_options = build_span_options(SPAN_RATES)
        self.span_rate = self.hw_sample_rate = DEFAULT_SPAN_HZ
        self.span_decim = 1
        self.center_freq = self.vfo_freq = 100_000_000
        self.gain_mode = DEFAULT_GAIN_MODE
        self.gain_db = DEFAULT_GAIN_DB
        self.dropped_samples = 0
        self.stream_restarts = 0

        # Fields every native driver has for Rsp1aController's status
        self.if_mode = "zero_if"
        self.if_type = 0
        self.lo_mode = "auto"
        self.hw_overload = False
        self.live_ifgr_db = 0
        self.live_lna_gr_db = 0
        self.lna_state = 0
        self.bias_t = False  # the Pluto has no Bias-T

        self.dsp = None
        self.released = False  # True while no app is connected and libiio is closed
        self._lock = threading.Lock()
        self._streaming = False
        self._stream = None
        self._blocks = []
        self._mask = None
        self._thread = None
        self.ch_i = None
        self.ch_q = None

    # ------------------------------------------------------------------ libiio helpers
    def _find_channel(self, dev, spec):
        name, output = spec
        chn = self.lib.iio_device_find_channel(dev, name.encode(), output)
        if not chn:
            raise RuntimeError(f"PLUTO_NOT_SUPPORTED: channel {name} not found on {self.uri}.")
        return chn

    def _attr(self, chn, name):
        a = self.lib.iio_channel_find_attr(chn, name.encode())
        if not a:
            raise RuntimeError(f"PLUTO_NOT_SUPPORTED: attribute {name} not found on {self.uri}.")
        return a

    def _set_ll(self, what, attr, value):
        """A setting the radio refuses is shown to the user, not fatal."""
        rc = self.lib.iio_attr_write_longlong(attr, int(value))
        return self._check(what, rc)

    def _set_d(self, what, attr, value):
        return self._check(what, self.lib.iio_attr_write_double(attr, float(value)))

    def _set_s(self, what, attr, value):
        rc = self.lib.iio_attr_write_string(attr, str(value).encode())
        return self._check(what, rc)

    def _check(self, what, rc):
        if rc < 0:
            self.warning = f"The PlutoSDR did not accept the {what} setting (code {rc})."
            print(f"[Pluto Bridge] {self.warning}", file=sys.stderr, flush=True)
            return False
        return True

    # ------------------------------------------------------------------ settings (self._lock held)
    def _apply_frequency(self):
        if not self._attrs:  # released: applied at reopen()
            return
        if RX_MIN_HZ <= self.center_freq <= RX_MAX_HZ:
            self._set_ll("frequency", self._attrs["lo_freq"], self.center_freq)
            self.warning = None
        else:
            self.warning = (
                "The PlutoSDR receives from 70 MHz to 6 GHz. For HF use an upconverter (SpyVerter): "
                "switch on its frequency offset in the app."
            )

    def _apply_rate(self):
        """Sets the rate, then the RF bandwidth to match it; the rate the radio really uses is read back."""
        if not self._attrs:
            return
        self._set_ll("sample rate", self._attrs["rate"], self.hw_sample_rate)
        actual = _read_ll(self.lib, self._attrs["rate"])
        if actual:
            self.hw_sample_rate = actual
            self.span_rate = actual  # no decimation: the span is the rate the radio really delivers
        self._set_ll("RF bandwidth", self._attrs["bandwidth"], min(self.hw_sample_rate, 56_000_000))

    def _apply_gain(self):
        if not self._attrs:
            return
        self._set_s("gain mode", self._attrs["gain_mode"], self.gain_mode)
        if self.gain_mode == "manual":
            self._set_d("gain", self._attrs["gain"], max(GAIN_MIN_DB, min(GAIN_MAX_DB, self.gain_db)))

    def _configure_dsp(self):
        # iq_cancel off: the AD9361 balances I/Q itself (quadrature tracking)
        self.dsp.configure(
            center_freq=self.center_freq,
            vfo_freq=self.vfo_freq,
            span_rate=self.span_rate,
            hw_sample_rate=self.hw_sample_rate,
            span_decim=self.span_decim,
            iq_cancel=False,
            if_type=0,
        )

    # ------------------------------------------------------------------ stream
    def _start_stream(self):
        if self.ctx is None:
            return
        lib = self.lib
        self._mask = lib.iio_create_channels_mask(lib.iio_device_get_channels_count(self.rx))
        lib.iio_channel_enable(self.ch_i, self._mask)
        lib.iio_channel_enable(self.ch_q, self._mask)
        buf = lib.iio_device_get_buffer(self.rx, 0)
        stream = lib.iio_buffer_open(buf, self._mask)
        if _is_err(stream):
            raise RuntimeError(f"PLUTO_STREAM_FAILED: the PlutoSDR at {self.uri} did not open its buffer ({_errno(stream)}).")
        blocks = [lib.iio_buffer_stream_create_block(stream, BLOCK_SAMPLES * 4) for _ in range(BLOCKS_QUEUED)]
        if any(_is_err(b) for b in blocks):
            lib.iio_buffer_close(stream)
            raise RuntimeError("PLUTO_STREAM_FAILED: could not allocate the sample blocks.")
        for b in blocks:
            lib.iio_block_enqueue(b, 0, False)
        if lib.iio_buffer_stream_start(stream) < 0:
            for b in blocks:
                lib.iio_block_destroy(b)
            lib.iio_buffer_close(stream)
            raise RuntimeError(f"PLUTO_STREAM_FAILED: the PlutoSDR at {self.uri} did not start streaming.")
        self._stream, self._blocks = stream, blocks
        self._streaming = True
        self._thread = threading.Thread(target=self._stream_loop, args=(stream, blocks), name="pluto-rx", daemon=True)
        self._thread.start()

    def _stop_stream(self):
        self._streaming = False
        if self._stream is None:
            return
        lib = self.lib
        lib.iio_buffer_stream_cancel(self._stream)  # wakes the reader thread
        thread_done = True
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)
            thread_done = not self._thread.is_alive()
        self._thread = None
        if thread_done:
            lib.iio_buffer_stream_stop(self._stream)
            for b in self._blocks:
                lib.iio_block_destroy(b)
            lib.iio_buffer_close(self._stream)
        self._stream, self._blocks = None, []
        if self._mask is not None:
            lib.iio_channels_mask_destroy(self._mask)
            self._mask = None

    def _restart_stream(self):
        self._stop_stream()
        self._apply_rate()
        self._start_stream()
        self.stream_restarts += 1

    def _stream_loop(self, stream, blocks):
        import numpy as np

        lib = self.lib
        i_raw = np.zeros(BLOCK_SAMPLES, dtype=np.int16)
        q_raw = np.zeros(BLOCK_SAMPLES, dtype=np.int16)
        k = 0
        while self._streaming:
            block = blocks[k % len(blocks)]
            k += 1
            if lib.iio_block_dequeue(block, False) < 0:
                break  # cancelled (retune, Disconnect) or the radio went away
            try:
                got_i = lib.iio_channel_read(self.ch_i, block, i_raw.ctypes.data_as(ctypes.c_void_p), BLOCK_SAMPLES * 2, True)
                got_q = lib.iio_channel_read(self.ch_q, block, q_raw.ctypes.data_as(ctypes.c_void_p), BLOCK_SAMPLES * 2, True)
                n = min(int(got_i), int(got_q)) // 2
                if n > 0 and self._streaming and self.dsp is not None:
                    i = np.clip(i_raw[:n].astype(np.int32) * PLUTO_ADC_SCALE, -32768, 32767).astype(np.int16)
                    q = np.clip(q_raw[:n].astype(np.int32) * PLUTO_ADC_SCALE, -32768, 32767).astype(np.int16)
                    self.dsp.push_raw_iq(i, q)
            except Exception as exc:
                print(f"[Pluto Bridge] sample loop: {exc}", file=sys.stderr, flush=True)
            finally:
                lib.iio_block_enqueue(block, 0, False)
        if self._streaming:
            self._streaming = False
            self.warning = "The PlutoSDR stopped sending samples. Check its USB cable."
            print(f"[Pluto Bridge] {self.warning}", file=sys.stderr, flush=True)

    # ------------------------------------------------------------------ driver interface
    def _connect(self):
        """Opens libiio on the radio and finds its devices and channels. Raises RuntimeError."""
        lib = self.lib
        ctx = lib.iio_create_context(None, self.uri.encode())
        if _is_err(ctx):
            raise RuntimeError(
                f"PLUTO_NOT_FOUND: no PlutoSDR at {self.uri} (libiio error {_errno(ctx)}). Connect it by USB; "
                "its network adapter must have the address 192.168.2.1."
            )
        self.ctx = ctx
        try:
            lib.iio_context_set_timeout(ctx, 5000)
            self.phy = lib.iio_context_find_device(ctx, PHY_DEVICE.encode())
            self.rx = lib.iio_context_find_device(ctx, STREAM_DEVICE.encode())
            if not self.phy or not self.rx:
                raise RuntimeError(f"PLUTO_NOT_SUPPORTED: {self.uri} is not a PlutoSDR (no AD9361 found).")
            self.serial = _read_str(lib, lib.iio_context_find_attr(ctx, b"hw_serial"))
            self.firmware = _read_str(lib, lib.iio_context_find_attr(ctx, b"fw_version"))
            self.chip = _read_str(lib, lib.iio_device_find_attr(self.phy, b"model")) or "AD9364"
            self.device_name = f"PlutoSDR ({self.chip.upper()})"

            lo = self._find_channel(self.phy, RX_LO_CHANNEL)
            front = self._find_channel(self.phy, RX_FRONT_CHANNEL)
            self._attrs = {
                "lo_freq": self._attr(lo, "frequency"),
                "rate": self._attr(front, "sampling_frequency"),
                "bandwidth": self._attr(front, "rf_bandwidth"),
                "gain": self._attr(front, "hardwaregain"),
                "gain_mode": self._attr(front, "gain_control_mode"),
            }
            self.ch_i = self._find_channel(self.rx, ("voltage0", False))
            self.ch_q = self._find_channel(self.rx, ("voltage1", False))
        except Exception:
            self._disconnect()
            raise

    def _disconnect(self):
        """Closes libiio. The stream must be stopped first."""
        if self.ctx is not None:
            self.lib.iio_context_destroy(self.ctx)
        self.ctx = None
        self.phy = self.rx = None
        self._attrs = {}
        self.ch_i = self.ch_q = None

    def open(self, on_iq_bytes, on_telemetry=None):
        try:
            self._connect()
            self.hw_sample_rate = self.span_rate = pick_span(self.span_options, DEFAULT_SPAN_HZ)
            self.dsp = self._dsp_cls(on_frame=on_iq_bytes, target_iq_rate=self.target_ws_rate, on_telemetry=on_telemetry)
            self._configure_dsp()
            self.dsp.start()
            with self._lock:
                self._apply_rate()
                self._apply_gain()
                self._apply_frequency()
                self._start_stream()
        except Exception:
            self.close()
            raise
        self.released = False
        print(
            f"[Pluto Bridge] Streaming {self.device_name} (S/N {self.serial or 'n/a'}, fw {self.firmware or 'n/a'}) "
            f"@ {self.span_rate / 1e6:.3f} MHz via {self.uri}",
            flush=True,
        )
        return self.device_name, self.serial

    def release(self):
        """[2026-12-29T19:00:00Z] No app connected: the stream stops and libiio closes, so the radio is free at once.
        The settings are kept; reopen() brings the radio back with them."""
        with self._lock:
            self._stop_stream()
            self._disconnect()
        self.released = True
        print("[Pluto Bridge] PlutoSDR released (no app connected)", flush=True)

    def reopen(self):
        """[2026-12-29T19:00:00Z] The next app connects: open the radio again with the settings it had.
        The radio keeps its last buffer for a short while after a release, so a start that fails is retried."""
        last_error = None
        for attempt in range(1, REOPEN_TRIES + 1):
            try:
                self._connect()
                with self._lock:
                    self._apply_rate()
                    self._apply_gain()
                    self._apply_frequency()
                self._configure_dsp()
                with self._lock:
                    self._start_stream()
                break
            except Exception as exc:
                last_error = exc
                with self._lock:
                    self._stop_stream()
                    self._disconnect()
                print(f"[Pluto Bridge] reopen {attempt}/{REOPEN_TRIES} failed: {exc}", file=sys.stderr, flush=True)
                if attempt == REOPEN_TRIES:
                    raise last_error
                time.sleep(REOPEN_WAIT_S)
        self.released = False
        print(f"[Pluto Bridge] PlutoSDR reopened: {self.device_name} via {self.uri}", flush=True)

    def update_config(self, data):
        with self._lock:
            if "vfo_freq" in data:
                self.vfo_freq = int(data["vfo_freq"])
            if "freq" in data:
                freq = max(0, min(0xFFFFFFFF, int(data["freq"])))
                if freq != self.center_freq:
                    self.center_freq = freq
                    self._apply_frequency()

            restart = False
            if "sample_rate" in data:
                span = pick_span(self.span_options, data["sample_rate"])
                if span != self.span_rate:
                    self.span_rate = span
                    self.hw_sample_rate = span
                    restart = True

            if data.get("pluto_gain_mode") in GAIN_MODES:
                self.gain_mode = data["pluto_gain_mode"]
                self._apply_gain()
            if "pluto_gain" in data:
                self.gain_db = float(data["pluto_gain"])
                if self.gain_mode == "manual":
                    self._apply_gain()

            if self.dsp:
                if "fft_size" in data:
                    self.dsp.configure(fft_size=int(data["fft_size"]))
                if "start_norm" in data or "span_norm" in data:
                    self.dsp.configure(view_start_norm=data.get("start_norm"), view_span_norm=data.get("span_norm"))
                self._configure_dsp()
            if restart:
                self._restart_stream()
                if self.dsp:
                    self._configure_dsp()  # the rate the radio really uses may differ from the request

    def get_status_fields(self):
        fields = {
            "hw_family": self.hw_family,
            "pluto_model": self.chip.upper() if self.chip else "AD9364",
            "pluto_serial": self.serial,
            "pluto_firmware": self.firmware,
            "pluto_uri": self.uri,
            "pluto_warning": self.warning,
            "pluto_gain_mode": self.gain_mode,
            "pluto_gain_db": round(float(self.gain_db), 1),
            "pluto_gain_range_db": [GAIN_MIN_DB, GAIN_MAX_DB],
            "pluto_gain_modes": list(GAIN_MODES),
            "span_options": list(self.span_options),
            "has_bias_tee": False,
            "bias_t": False,
            "adc_bits": 12,
            "adc_rate_hz": int(self.hw_sample_rate),
            "freq_min_hz": RX_MIN_HZ,
            "freq_max_hz": RX_MAX_HZ,
        }
        return fields

    def close(self):
        with self._lock:
            self._stop_stream()
            self._disconnect()
        if self.dsp:
            self.dsp.stop()
            self.dsp = None
