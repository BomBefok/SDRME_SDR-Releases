#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
KiwiSDR client: receives I/Q and the waterfall of one KiwiSDR web receiver (pure Python + NumPy + websockets).

Changelog (UTC):
- 2026-12-28T19:19:00Z: First version. Written for SDRME_SDR from the behaviour of the public KiwiSDR server
  (github.com/jks-prv/Beagle_SDR_GPS) and its documented client (github.com/jks-prv/kiwiclient). No code of either is used.
- 2026-12-28T19:35:00Z: Receivers behind kiwisdr.com's proxy are refused before any connection.
- 2026-12-28T19:45:00Z: Real Kiwis send sample_rate before the login and audio_rate after it; the sound now starts with
  audio_rate (it waited for the other order and never started). Redirects, for example to https, are followed.

How the owner's settings are respected:
- One connection to one Kiwi, opened the way the documented non-browser client does it. SDRME_SDR names itself.
- Every limit the Kiwi reports (receiver full, daily limit, inactivity limit, programs not allowed, password, switched
  off, ...) ends the reception with KiwiEnded. Nothing is tried again and nothing works around a limit.
- Tuning and waterfall commands, which restart the owner's inactivity timer, are sent only when the user changes something.
- The receiver channel is given back as soon as the app is gone.
"""
import inspect
import re
import socket
import ssl
import struct
import threading
import time
from collections import deque
from urllib.parse import quote, unquote, urljoin, urlsplit

import numpy as np

try:
    from websockets.exceptions import ConnectionClosed, InvalidHandshake
    from websockets.sync.client import connect as _ws_connect
    HAS_WS_CLIENT = True
except ImportError:  # the bridge reports the missing package itself
    ConnectionClosed = InvalidHandshake = Exception
    _ws_connect = None
    HAS_WS_CLIENT = False

CLIENT_NAME = "SDRME_SDR"
DEFAULT_PORT = 8073
KEEPALIVE_S = 5.0
WF_BINS = 1024
WF_MAX_ZOOM = 14
WF_SPEED_MEDIUM = 3
WF_DEFAULT_CAL_DB = -13.0
# 0 dBFS in the app = this level at the Kiwi's antenna input. Leaves the quietest bands above the 16-bit steps.
FULL_SCALE_DBM = -15.0
IQ_TARGET_RATE = 240000
SPAN_CHOICES = (200_000, 500_000, 1_000_000, 2_000_000, 5_000_000, 10_000_000, 20_000_000)
FLOOR_DB = -140.0

# kiwisdr.com's proxy blocks the internet address of apps for a day: never contacted
PROXY_HOST = re.compile(r"(^|\.)proxy\d*\.kiwisdr\.com\.?$", re.I)

SND_ADC_OVERFLOW = 0x02
SND_NEW_FREQ = 0x04
SND_IQ = 0x08
SND_COMPRESSED = 0x10
SND_LITTLE_ENDIAN = 0x80


class KiwiEnded(Exception):
    """The Kiwi (or the network) ended the reception. reason is a fixed word the app explains, value an optional detail."""

    def __init__(self, reason, value=""):
        self.reason = reason
        self.value = re.sub(r"[^\x20-\x7e\u00a0-\uffff]", " ", str(value))[:200].strip()
        super().__init__(f"{reason}={self.value}" if self.value else reason)


def parse_messages(body):
    """'MSG' payload: space separated name=value pairs, values URL-encoded."""
    text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else body
    out = []
    for part in text.split():
        name, _, value = part.partition("=")
        out.append((name, unquote(value)))
    return out


def end_reason(name, value, receiving):
    """The KiwiEnded for a message that means 'no reception', or None."""
    num = int(value) if re.fullmatch(r"-?\d{1,9}", value or "") else None
    if name == "too_busy":
        # Before the login: every channel is in use. Afterwards: the owner's limit for programs other than a browser
        return KiwiEnded("programs", num if num is not None else "") if receiving else KiwiEnded("full", value)
    if name == "badp" and num != 0:
        return KiwiEnded({1: "password", 5: "same_ip", 6: "updating"}.get(num, "refused"))
    if name == "down":
        return KiwiEnded("down")
    if name == "ip_limit":
        return KiwiEnded("daily_limit", value.split(",")[0])  # the rest is the user's IP address: never shown or logged
    if name == "inactivity_timeout":
        return KiwiEnded("inactivity", value)
    if name == "exclusive_use":
        return KiwiEnded("exclusive")
    if name == "wb_only":
        return KiwiEnded("wideband_only")
    if name == "redirect":
        return KiwiEnded("full")
    if name == "password_timeout":
        return KiwiEnded("password")
    return None


class Interpolator:
    """Raises the I/Q rate by a whole factor; keeps its history, so blocks join without a seam."""

    TAPS = 48

    def __init__(self, factor):
        self.factor = factor
        n = np.arange(self.TAPS * factor) - (self.TAPS * factor - 1) / 2
        h = np.sinc(n / factor) * np.blackman(self.TAPS * factor)
        # phases[k] holds the taps of output sample k, newest input last
        self.phases = (h * factor / h.sum()).reshape(self.TAPS, factor)[::-1].astype(np.float32)
        self.reset()

    def reset(self):
        self.hist = np.zeros(self.TAPS - 1, dtype=np.complex64)

    def process(self, x):
        buf = np.concatenate([self.hist, x.astype(np.complex64)])
        self.hist = buf[-(self.TAPS - 1):]
        return (np.lib.stride_tricks.sliding_window_view(buf, self.TAPS) @ self.phases).reshape(-1)


class LevelControl:
    """
    The Kiwi sends 16-bit I/Q after a fixed gain that the client chooses (its AGC is off). This picks a gain that uses the
    16 bits well, and turns the samples back into a level that does not move when the gain does.
    """

    HIGH = 26000.0
    LOW = 1000.0
    TARGET = 5000.0
    CLEAR = 30.0

    def __init__(self, gain=50):
        self.gain = gain           # gain of the samples arriving now
        self.wanted = gain         # gain asked for (the same, except while a change is on its way)
        self.asked_at = 0.0
        # Block level - S-meter - gain: a constant of the Kiwi. Starts at its value with the default S-meter calibration
        self.offset_db = 93.6
        self.learned = 0
        self.peaks = deque()

    def retuned(self):
        self.peaks.clear()

    def process(self, iq, rssi_dbm, now):
        """iq (complex, 16-bit units) -> (level-true iq where |1.0| is FULL_SCALE_DBM, new gain to ask for or None)"""
        power = float(np.mean(iq.real ** 2 + iq.imag ** 2))
        block_db = 10 * np.log10(power + 1e-9)
        peak = float(np.max(np.abs(iq))) if len(iq) else 0.0
        clear = power > self.CLEAR ** 2  # neither a muted (masked) frequency nor mostly rounding noise
        if self.wanted != self.gain:
            now_gain = block_db - rssi_dbm - self.offset_db
            arrived = clear and abs(now_gain - self.wanted) < abs(now_gain - self.gain)
            if arrived or now - self.asked_at > 2.0:
                self.gain = self.wanted
                self.peaks.clear()
        elif clear and peak < self.HIGH and self.learned < 60:
            self.learned += 1
            self.offset_db += (block_db - rssi_dbm - self.gain - self.offset_db) / self.learned
        out = iq * np.float32(10 ** (-(self.offset_db + self.gain + FULL_SCALE_DBM) / 20))
        self.peaks.append((now, peak))
        while self.peaks and now - self.peaks[0][0] > 2.0:
            self.peaks.popleft()
        ask = None
        if self.wanted == self.gain:
            if peak > self.HIGH:
                ask = self.gain - (20 if peak > 32000 else 12)
            elif now - self.peaks[0][0] > 1.5:
                top = max(p for _, p in self.peaks)
                if 0 < top < self.LOW and power > 0:
                    ask = self.gain + int(round(20 * np.log10(self.TARGET / max(top, 8.0))))
        if ask is not None:
            ask = max(0, min(120, ask))
            if ask == self.gain:
                ask = None
            else:
                self.wanted, self.asked_at = ask, now
        return out, ask


def parse_snd(body):
    """One 'SND' frame in I/Q mode, without its tag -> (flags, dBm, complex I/Q) or None."""
    if len(body) < 17 or not body[0] & SND_IQ or body[0] & SND_COMPRESSED:
        return None
    flags = body[0]
    dbm = 0.1 * struct.unpack(">H", body[5:7])[0] - 127.0
    n = (len(body) - 17) // 4
    pairs = np.frombuffer(body, dtype="<i2" if flags & SND_LITTLE_ENDIAN else ">i2", count=2 * n, offset=17).astype(np.float32)
    return flags, dbm, pairs[0::2] + 1j * pairs[1::2]


def parse_wf(body, bandwidth, cal_db):
    """One 'W/F' frame, without its tag -> (start Hz, span Hz, dBm per bin), or None."""
    if len(body) < 13 + WF_BINS:
        return None
    x_bin, flags_zoom, _seq = struct.unpack("<III", body[1:13])
    if flags_zoom & 0x10000:
        return None
    zoom = min(WF_MAX_ZOOM, flags_zoom & 0xFFFF)
    dbm = np.frombuffer(body, dtype=np.uint8, count=WF_BINS, offset=13).astype(np.float32) - 255.0 + cal_db
    return x_bin * bandwidth / (WF_BINS * 2 ** WF_MAX_ZOOM), bandwidth / 2 ** zoom, dbm


def view_bins(frame, view_start, view_span, nbins=WF_BINS):
    """The part of a waterfall frame that the app shows, on the app's own grid; outside the frame: the lowest level."""
    start, span, dbm = frame
    n = len(dbm)
    # The nearest bin, not a value between two: a narrow signal keeps its full height
    pos = np.floor((view_start + (np.arange(nbins) + 0.5) * view_span / nbins - start) / span * n).astype(np.int64)
    out = dbm[np.clip(pos, 0, n - 1)].astype(np.float32)
    out[(pos < 0) | (pos >= n)] = FLOOR_DB
    return out


class KiwiReceiver:
    """
    One reception. start() returns once I/Q arrives or raises KiwiEnded. Afterwards on_iq(center_hz, rate, int16 array),
    on_spectrum(center_hz, span_hz, start_norm, span_norm, dB) and, once, on_end(KiwiEnded) are called from its threads.
    """

    def __init__(self, host, port, user_name="", on_iq=None, on_spectrum=None, on_end=None):
        self.host, self.port = host, int(port)
        self.tls = self.port == 443
        self.user_name = re.sub(r"[^\w .,@()+/-]", "", user_name or "").strip()[:40]
        self.on_iq, self.on_spectrum, self.on_end = on_iq, on_spectrum, on_end
        self.bandwidth = 30_000_000
        self.freq_offset_hz = 0.0
        self.version = (0, 0)
        self.audio_rate = 0
        self.iq_rate = IQ_TARGET_RATE
        self.wf_cal_db = WF_DEFAULT_CAL_DB
        self.adc_overload_at = 0.0
        self.rssi_dbm = -127.0
        self.has_waterfall = False
        # What the app shows
        self.center_hz = 7_150_000
        self.vfo_hz = 7_150_000
        self.span_hz = 2_000_000
        self.view = (0.0, 1.0)

        self._snd = self._wf = None
        self._end = None
        self._end_lock = threading.Lock()
        self._closing = threading.Event()
        self._receiving = threading.Event()
        self._ended = threading.Event()
        self._wake = threading.Event()
        self._wf_known = threading.Event()
        self._logged_in = False
        self._seen = {"SND": {}, "W/F": {}}  # names of the messages received
        self._snd_ready = self._wf_ready = False
        self._sent_freq = self._sent_view = None
        self._tunes = []            # (time sent, Hz) not yet confirmed by the Kiwi
        self._tune_lock = threading.Lock()
        self._iq_center = 0.0       # frequency of the I/Q arriving now
        self._ask_gain = None
        self._out = deque()
        self._out_len = 0
        self._out_cv = threading.Condition()
        self._fft_buf = np.zeros(0, dtype=np.complex64)

    # --- limits of this Kiwi ---
    @property
    def freq_min(self):
        return int(self.freq_offset_hz)

    @property
    def freq_max(self):
        return int(self.freq_offset_hz + self.bandwidth)

    def span_options(self):
        return [s for s in SPAN_CHOICES if s < self.bandwidth] + [int(self.bandwidth)]

    # --- connection ---
    def _connect(self, stream, stamp):
        for _ in range(4):
            if PROXY_HOST.search(self.host):
                raise KiwiEnded("proxy")
            ws, location = self._connect_once(stream, stamp)
            if ws is not None:
                return ws
            if not self._follow(location):
                break
        raise KiwiEnded("not_kiwi")

    def _follow(self, location):
        """Goes on with the address a Kiwi's web server redirects to; both connections then use it."""
        base = f"{'https' if self.tls else 'http'}://{f'[{self.host}]' if ':' in self.host else self.host}:{self.port}/"
        try:
            to = urlsplit(urljoin(base, location))
            port = to.port
        except ValueError:
            return False
        if to.scheme not in ("http", "https", "ws", "wss") or not to.hostname:
            return False
        self.tls = to.scheme in ("https", "wss")
        self.host, self.port = to.hostname, port or (443 if self.tls else 80)
        return True

    def _connect_once(self, stream, stamp):
        """-> (connection, None) or (None, address of a redirect)"""
        tls = self.tls
        host = f"[{self.host}]" if ":" in self.host else self.host
        opts = {
            "open_timeout": 8, "close_timeout": 1, "max_size": 4 << 20, "compression": None,
            "user_agent_header": CLIENT_NAME,
            # The Kiwi watches its own keepalive command
            "ping_interval": None,
        }
        known = inspect.signature(_ws_connect).parameters
        opts = {k: v for k, v in opts.items() if k in known}
        if tls:
            opts["ssl"] = ssl.create_default_context()
        try:
            # With a socket of our own the library never follows a redirect by itself, possibly to KiwiSDR's proxy
            sock = socket.create_connection((self.host, self.port), timeout=8)
        except OSError as exc:
            raise KiwiEnded("unreachable", type(exc).__name__) from exc
        try:
            return _ws_connect(f"{'wss' if tls else 'ws'}://{host}:{self.port}/{stamp}/{stream}", sock=sock, **opts), None
        except Exception as exc:
            sock.close()
            cause = exc
            while cause is not None:
                response = getattr(cause, "response", None)
                if response is not None and response.status_code in (301, 302, 303, 307, 308):
                    return None, response.headers.get("Location", "")
                cause = cause.__cause__ or cause.__context__
            if isinstance(exc, (InvalidHandshake, ValueError)):
                raise KiwiEnded("not_kiwi") from exc
            if isinstance(exc, (OSError, TimeoutError, EOFError)):
                raise KiwiEnded("unreachable", type(exc).__name__) from exc
            raise

    def _send(self, ws, *commands):
        try:
            for c in commands:
                ws.send(f"SET {c}")
        except (ConnectionClosed, OSError):
            pass  # the reader of this connection reports why

    def start(self, timeout=15.0):
        if not HAS_WS_CLIENT:
            raise KiwiEnded("unreachable", "Python package websockets is missing")
        stamp = int(time.time() * 1000)
        name = CLIENT_NAME + (f" ({self.user_name})" if self.user_name else "")
        login = ("auth t=kiwi p=", f"ident_user={quote(name, safe='')}")
        try:
            # The waterfall first: a connection that starts with sound is given a channel without a waterfall if there is one
            self._wf = self._connect("W/F", stamp)
            self._send(self._wf, *login)
            threading.Thread(target=self._reader, args=("W/F",), daemon=True).start()
            self._wf_known.wait(4.0)
            if self._end:
                raise self._end
            self._snd = self._connect("SND", stamp)
            self._send(self._snd, *login)
            threading.Thread(target=self._reader, args=("SND",), daemon=True).start()
            for work in (self._commands, self._player):
                threading.Thread(target=work, daemon=True).start()
        except KiwiEnded:
            self.close()
            raise
        deadline = time.monotonic() + timeout
        while not self._receiving.wait(0.05):
            if self._ended.is_set() or time.monotonic() > deadline:
                # What did arrive, for the technical log: names only, some values are personal
                got = "; ".join(f"{s} {' '.join(self._seen[s]) or 'nothing'}" for s in ("SND", "W/F"))
                end = self._end or KiwiEnded("no_data", got)
                self.close()
                raise end

    def close(self):
        self._closing.set()
        self._wake.set()
        self._wf_known.set()
        with self._out_cv:
            self._out_cv.notify_all()
        for ws in (self._snd, self._wf):
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass

    def _finish(self, end):
        with self._end_lock:
            if self._end is not None or self._closing.is_set():
                return
            self._end = end
        started = self._receiving.is_set()
        self._ended.set()
        self._wf_known.set()
        self.close()
        if started and self.on_end:
            self.on_end(end)

    # --- receiving ---
    def _reader(self, stream):
        ws = self._snd if stream == "SND" else self._wf
        down_text = None
        end = None
        try:
            for frame in ws:
                data = frame.encode("utf-8") if isinstance(frame, str) else frame
                tag, body = bytes(data[:3]), data[3:]
                if tag == b"MSG":
                    pairs = parse_messages(body[1:])
                    texts = dict(pairs)
                    down_text = texts.get("reason_disabled", down_text)
                    for name, value in pairs:
                        if len(self._seen[stream]) < 40 and re.fullmatch(r"\w{1,30}", name):
                            self._seen[stream].setdefault(name)
                        end = end_reason(name, value, self._receiving.is_set() or self._logged_in)
                        if end:
                            if end.reason == "down":
                                end = KiwiEnded("down", down_text or "")
                            break
                        self._message(stream, name, value)
                    if end:
                        break
                elif tag == b"SND" and stream == "SND":
                    self._sound(body)
                elif tag == b"W/F" and stream == "W/F":
                    wf = parse_wf(body, self.bandwidth, self.wf_cal_db)
                    if wf:
                        self.has_waterfall = True
                        self._spectrum((wf[0] + self.freq_offset_hz, wf[1], wf[2]))
        except (ConnectionClosed, OSError, EOFError):
            pass
        if stream == "W/F" and (end is None or end.reason == "full"):
            # No waterfall channel, or the waterfall alone was ended: the sound connection decides about the reception
            self.has_waterfall = False
            self._wf_ready = False
            self._wf_known.set()
            if not self._closing.is_set():
                try:
                    ws.close()
                except Exception:
                    pass
            return
        self._finish(end or KiwiEnded("closed" if self._receiving.is_set() else "refused"))

    def _message(self, stream, name, value):
        try:
            if name == "bandwidth":
                self.bandwidth = max(1_000_000, int(float(value)))
            elif name == "freq_offset":
                self.freq_offset_hz = float(value) * 1000.0
            elif name in ("version_maj", "version_min"):
                self.version = (int(value), self.version[1]) if name == "version_maj" else (self.version[0], int(value))
            elif name == "wf_cal":
                self.wf_cal_db = max(-60.0, min(60.0, float(value)))
            elif name == "audio_rate" and stream == "SND":
                self.audio_rate = int(value)
                factor = max(1, round(IQ_TARGET_RATE / self.audio_rate))
                self.iq_rate = self.audio_rate * factor
                self._interp = Interpolator(factor)
                self._level = LevelControl()
                # Comes after the login. (sample_rate comes before it, when no command is allowed yet.)
                self._logged_in = True
                self._start_sound()
            elif name == "wf_setup" and stream == "W/F":
                self._wf_ready = True
                self._wf_known.set()
                self._wake.set()
        except (ValueError, ZeroDivisionError, AttributeError):
            pass  # a field this version of the Kiwi writes differently; the defaults stay

    def _agc_off(self, gain):
        return f"agc=0 hang=0 thresh=-130 slope=6 decay=1000 manGain={int(gain)}"

    def _tune_command(self, hz):
        half = min(10000, int(self.audio_rate / 2 - 50))
        return f"mod=iq low_cut={-half} high_cut={half} freq={(hz - self.freq_offset_hz) / 1000:.3f}"

    def _start_sound(self):
        if self._snd_ready:
            return
        self.center_hz, self.vfo_hz = int(self._clamp(self.center_hz)), int(self._clamp(self.vfo_hz))
        hz = self._clamp(self.vfo_hz)
        self._sent_freq = self._iq_center = hz
        self._send(
            self._snd, f"AR OK in={self.audio_rate} out=44100", "squelch=0 max=0", "genattn=0", "gen=0 mix=-1",
            self._tune_command(hz), self._agc_off(self._level.gain), "compression=0", "keepalive",
        )
        self._snd_ready = True

    def _sound(self, body):
        frame = parse_snd(body)
        if frame is None or not self._snd_ready or not len(frame[2]):
            return
        flags, self.rssi_dbm, iq = frame
        now = time.monotonic()
        if flags & SND_ADC_OVERFLOW:
            self.adc_overload_at = now
        # The Kiwi marks the first block of a new frequency; one second later the change has certainly happened
        with self._tune_lock:
            done = sum(1 for t in self._tunes if now - t[0] > 1.0) or (1 if self._tunes and flags & SND_NEW_FREQ else 0)
            if done:
                self._iq_center = self._tunes[done - 1][1]
                del self._tunes[:done]
                self._level.retuned()
        out, ask = self._level.process(iq, self.rssi_dbm, now)
        if ask is not None:
            self._ask_gain = ask
            self._wake.set()
        self._receiving.set()
        if not self.has_waterfall:
            self._iq_spectrum(out)
        self._queue(self._iq_center, self._interp.process(out))

    # --- I/Q to the app: the internet delivers in bursts, the sound needs an even flow ---
    PREFILL_S = 0.25
    MAX_S = 1.5

    def _queue(self, center, iq):
        noise = np.random.random((len(iq), 2)).astype(np.float32) - 0.5
        ints = np.empty((len(iq), 2), dtype=np.float32)
        ints[:, 0], ints[:, 1] = iq.real, iq.imag
        ints = np.clip(np.rint(ints * 32767.0 + noise), -32768, 32767).astype(np.int16)
        with self._out_cv:
            step = self.iq_rate // 50
            for i in range(0, len(ints), step):
                block = ints[i:i + step]
                self._out.append((center, block))
                self._out_len += len(block)
            while self._out_len > self.MAX_S * self.iq_rate:
                self._out_len -= len(self._out.popleft()[1])
            self._out_cv.notify()

    def _player(self):
        playing = False
        due = 0.0
        while not self._closing.is_set():
            with self._out_cv:
                fill = self._out_len / self.iq_rate
                if not playing:
                    if fill < self.PREFILL_S:
                        self._out_cv.wait(0.05)
                        continue
                    playing, due = True, time.monotonic()
                elif not self._out:
                    playing = False
                    continue
                center, block = self._out.popleft()
                self._out_len -= len(block)
            if self.on_iq:
                self.on_iq(center, self.iq_rate, block)
            # Up to 1 % faster or slower, so the queue stays near its normal length whatever the two clocks do
            pace = 1.0 - max(-0.01, min(0.01, 0.04 * (fill - self.PREFILL_S)))
            due = max(due + len(block) / self.iq_rate * pace, time.monotonic() - 0.1)
            time.sleep(max(0.0, due - time.monotonic()))

    # --- spectrum to the app ---
    def _spectrum(self, frame):
        center, span, (v0, vs) = self.center_hz, self.span_hz, self.view
        if not self.on_spectrum:
            return
        bins = view_bins(frame, center - span / 2 + v0 * span, vs * span)
        self.on_spectrum(center, span, v0, vs, np.maximum(bins - FULL_SCALE_DBM, FLOOR_DB))

    def _iq_spectrum(self, iq):
        """No waterfall channel: the few kHz of the I/Q itself."""
        self._fft_buf = np.concatenate([self._fft_buf, iq.astype(np.complex64)])
        if len(self._fft_buf) < WF_BINS:
            return
        x, self._fft_buf = self._fft_buf[-WF_BINS:], np.zeros(0, dtype=np.complex64)
        w = np.hanning(WF_BINS).astype(np.float32)
        p = np.abs(np.fft.fftshift(np.fft.fft(x * w)) / w.sum()) ** 2
        db = 10 * np.log10(p + 1e-14) + FULL_SCALE_DBM
        self._spectrum((self._iq_center - self.audio_rate / 2, float(self.audio_rate), db.astype(np.float32)))

    # --- commands: only what the user changed ---
    def _clamp(self, hz):
        return max(self.freq_min + 1000, min(self.freq_max - 1000, float(hz)))

    def update(self, center_hz=None, vfo_hz=None, span_hz=None, view=None):
        if span_hz is not None:
            self.span_hz = min(self.span_options(), key=lambda s: abs(s - span_hz))
        if center_hz is not None:
            self.center_hz = int(self._clamp(center_hz) if self._snd_ready else center_hz)
        if vfo_hz is not None:
            self.vfo_hz = int(self._clamp(vfo_hz) if self._snd_ready else vfo_hz)
        if view is not None:
            start, span = view
            span = max(1e-4, min(1.0, float(span)))
            self.view = (max(0.0, min(1.0 - span, float(start))), span)
        self._wake.set()

    def wanted_waterfall(self):
        """(zoom, centre Hz): the narrowest waterfall that covers what the app shows."""
        span = max(self.view[1] * self.span_hz, 1.0)
        zoom = 0
        while zoom < WF_MAX_ZOOM and self.bandwidth / 2 ** (zoom + 1) >= span:
            zoom += 1
        wf_span = self.bandwidth / 2 ** zoom
        mid = self.center_hz - self.freq_offset_hz + (self.view[0] + self.view[1] / 2 - 0.5) * self.span_hz
        return zoom, max(wf_span / 2, min(self.bandwidth - wf_span / 2, mid))

    def _waterfall_command(self, zoom, mid):
        if self.version != (0, 0) and self.version < (1, 329):
            start = (mid - self.bandwidth / 2 ** (zoom + 1)) / self.bandwidth * WF_BINS * 2 ** WF_MAX_ZOOM
            return f"zoom={zoom} start={max(0.0, start):.0f}"
        return f"zoom={zoom} cf={mid / 1000:.3f}"

    def _commands(self):
        next_keepalive = time.monotonic() + KEEPALIVE_S
        wf_started = False
        while not self._closing.is_set():
            self._wake.wait(max(0.0, next_keepalive - time.monotonic()))
            self._wake.clear()
            if self._closing.is_set():
                return
            now = time.monotonic()
            if self._snd_ready:
                hz = self._clamp(self.vfo_hz)
                if hz != self._sent_freq:
                    self._sent_freq = hz
                    with self._tune_lock:
                        self._tunes.append((now, hz))
                    self._send(self._snd, self._tune_command(hz))
                if self._ask_gain is not None:
                    gain, self._ask_gain = self._ask_gain, None
                    self._send(self._snd, self._agc_off(gain))
            if self._wf_ready:
                want = self.wanted_waterfall()
                if want != self._sent_view:
                    self._sent_view = want
                    self._send(self._wf, self._waterfall_command(*want))
                if not wf_started:
                    wf_started = True
                    self._send(self._wf, "maxdb=-10 mindb=-110", f"wf_speed={WF_SPEED_MEDIUM}", "interp=13", "wf_comp=0")
            if now >= next_keepalive:
                next_keepalive = now + KEEPALIVE_S
                for ws, ready in ((self._snd, self._snd_ready), (self._wf, self._wf_ready)):
                    if ready:
                        self._send(ws, "keepalive")
            time.sleep(0.1)  # a turned knob becomes at most ten commands a second
