<!--
Changelog (UTC):
- 2026-12-11T06:00:00Z: Created (v0.2.42-alpha)
- 2026-12-27: Updated for external user-supplied model (v0.2.103-alpha); precompiled libnrsc5 binaries are no longer committed or shipped.
- 2026-12-28: --native needs no libao or texinfo (only the library is built); the app's External Codecs Setup does these steps on Linux.
-->
# nrsc5: optional external HD Radio decoder

SDRME_SDR supports optional HD Radio (NRSC-5 / IBOC) decoding on **WFM** and **AM/MW** using **nrsc5**
(https://github.com/theori-io/nrsc5). As of **v0.2.103-alpha**, SDRME_SDR does **not** commit or bundle precompiled
`libnrsc5.dll` / `libnrsc5.so` binaries — you supply your own compiled library.

| File | What it is |
|---|---|
| `nrsc5.py` | nrsc5's own Python `ctypes` wrapper (`support/nrsc5.py`), unchanged. Must match the commit of your `libnrsc5` build. |
| `LICENSE-nrsc5.txt` | nrsc5's licence, GPL-3.0-or-later. |
| `build_nrsc5.sh` | Rebuilds `libnrsc5` from source (Ubuntu / Debian / WSL / macOS). |

**Tested upstream commit:** nrsc5 `33f891201616a7c2d85a51c1beef651d475b5381` (2026-11-30, reports itself as `33f8912`).

## Build it yourself

```bash
# Linux / macOS (writes bridge/nrsc5/linux64/libnrsc5.so or macos/libnrsc5.dylib, git-ignored):
sudo apt install git cmake build-essential autoconf automake libtool patch pkg-config libfftw3-dev librtlsdr-dev libusb-1.0-0-dev
bash bridge/nrsc5/build_nrsc5.sh --native

# Windows x64 cross-compile from Linux / WSL (writes bridge/nrsc5/win64/libnrsc5.dll, git-ignored):
sudo apt install git cmake autoconf automake libtool pkgconf texinfo mingw-w64
bash bridge/nrsc5/build_nrsc5.sh --win64
```

## Load it in SDRME_SDR

- **Desktop app:** open **Help > External HD Radio (nrsc5)...** to open the local `nrsc5` folder (Linux: the guided setup), or turn on HD Radio
  in the `WFM` / `AM` panel and click **Select libnrsc5 library…** (saved to `nrsc5_path.txt` for live reload).
- **Environment variables:** `SDRME_NRSC5_DIR` overrides the search folder; `SDRME_NRSC5_LIB` points directly to a
  specific `libnrsc5.dll` / `libnrsc5.so` file. On Linux / macOS a system install (`make install`) is also detected.

## Licensing and patents, in plain words

- **nrsc5** is **GPL-3.0-or-later** (`LICENSE-nrsc5.txt`). Its `CMakeLists.txt` lists the upstream libraries it links
  (FFTW, libusb, rtl-sdr, faad2 with nrsc5's HDC patch).
- **HD Radio** and the **HDC** audio codec are owned by **Xperi**. nrsc5's HDC decoder was written by reverse
  engineering without a licence from Xperi. SDRME_SDR does not ship precompiled `libnrsc5` binaries; users who choose
  to build and load their own copy are responsible for complying with applicable laws in their jurisdiction.
