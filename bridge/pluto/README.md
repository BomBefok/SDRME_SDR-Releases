<!--
Changelog (UTC):
- 2026-12-29T17:30:00Z: Created with bridge/pluto_driver.py (PlutoSDR / AD9364 over libiio 1.0).
-->
# PlutoSDR (ADALM-Pluto) library: libiio

SDRME_SDR talks to the PlutoSDR with **libiio 1.0** through `ctypes` (`bridge/pluto_driver.py`). No Python package
is needed; the radio is reached over its USB network adapter at `ip:192.168.2.1` (the default). `--pluto-uri` changes it.

## Windows

The installer copies `bridge/pluto/win64/*.dll` into `pluto\win64\` when that folder is present. The driver loads
`libiio1.dll` from there, or from Windows' own search path (PATH and System32) when running from source.

`libiio1.dll` needs these DLLs next to it:

| File | Library | Note |
|---|---|---|
| `libiio1.dll` | libiio 1.0 | the API the driver uses (`iio_create_context`, stream blocks) |
| `libusb-1.0.dll` | libusb | loaded by libiio's USB backend |
| `libserialport.dll` | libserialport | loaded by libiio's serial backend |
| `libzstd.dll` | zstd | compression used by libiio |
| `libxml2.dll` | libxml2 | XML context description |

Check each library's licence before bundling. The copy used for development is libiio 1.0.0 (`iio_info` reports
it) and its DLLs are the ones found in `C:\Windows\System32` on that PC. They are **not committed** to this repository:
the build does not bundle a DLL of unknown origin. To ship the PlutoSDR option, copy the five files above from a
known libiio 1.0 build (for example, the Analog Devices libiio Windows installer) into this folder, then rebuild the
bridge (`python desktop/build_bridge.py`).

## Linux

Install libiio 1.0 or newer (the driver calls the 1.0 API, `iio_create_context`; older 0.x packages do not work):
either the distribution package when it is 1.0+, or build from source. The driver loads `libiio.so.1`. A copy
placed in `bridge/pluto/linux64/libiio.so.1` is used first.

## Licence

libiio is LGPL-2.1-or-later. The bridge is GPL-3.0-or-later; the libraries are separate, replaceable files.

## Notes

- **The serial console (COM6 on the development PC) cannot be the radio link.** libiio's serial backend rejected
  `serial:COM6,115200` (EINVAL) with the PlutoSDR's console port. Use the USB network adapter (`ip:192.168.2.1`).
- The Pluto is receive-only here: the driver never enables a TX channel.
- Settings the app can send: `pluto_gain_mode` (`manual`, `slow_attack`, `fast_attack`, `hybrid`) and `pluto_gain`
  (dB, -3 to 71, used in manual mode). Default: manual, 40 dB.
- Frequencies: 70 MHz to 6 GHz. Below 70 MHz the radio cannot tune; use an upconverter (SpyVerter) with its offset.
- Sample rates: 2.5 to 10 MSPS (span options). The rate the radio reports back is the one used.

## Check it

```
python bridge/rsp1a_ws_bridge.py --probe            # "pluto" devices in the JSON
python bridge/rsp1a_ws_bridge.py --driver pluto     # stream on ws://127.0.0.1:8765
```
