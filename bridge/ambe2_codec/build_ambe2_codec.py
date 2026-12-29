#!/usr/bin/env python3
"""
Local builder for a user-supplied external AMBE+2 (mbelib / mbelib-neo) shared library.

SDRME_SDR does NOT ship AMBE+2 code or binaries due to active US patent US 8,359,197 B2
(Digital Voice Systems, Inc., adjusted expiration 2028-05-20). If permitted by the patent
laws in your jurisdiction, you may download upstream mbelib source yourself and compile a
local shared library on your own PC with this helper script.

Usage:
    python bridge/ambe2_codec/build_ambe2_codec.py --zip path/to/mbelib-master.zip
    python bridge/ambe2_codec/build_ambe2_codec.py --download
    python bridge/ambe2_codec/build_ambe2_codec.py --out <dir> --work <dir> --pause
"""

from __future__ import annotations

import argparse
import ctypes
import glob
import os
import shlex
import shutil
import subprocess
import sys
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
UPSTREAM_ZIP_URL = "https://github.com/szechyjs/mbelib/archive/refs/heads/master.zip"
ZIP_NAME = "mbelib-master.zip"


def log(msg: str) -> None:
    print(f"[AMBE+2 Builder] {msg}", flush=True)


def find_compiler(explicit: str = "") -> list[str]:
    cands: list[list[str]] = []
    # v0.2.106-alpha: a CC / --cc value that is an existing file path (e.g. C:\mingw64\mingw64\bin\gcc.exe or a
    # path with spaces) is used as-is; shlex.split() would strip Windows backslashes.
    for raw in (explicit, os.environ.get("CC", "")):
        raw = (raw or "").strip().strip('"')
        if not raw:
            continue
        cands.append([raw] if os.path.isfile(raw) else shlex.split(raw, posix=(os.name != "nt")))
    cands += [["gcc"], ["clang"], ["cc"], ["zig", "cc"]]
    if os.name == "nt":
        for p in (
            r"C:\msys64\ucrt64\bin\gcc.exe",
            r"C:\msys64\mingw64\bin\gcc.exe",
            r"C:\mingw64\bin\gcc.exe",
            r"C:\mingw64\mingw64\bin\gcc.exe",  # Windows "Extract All..." into C:\mingw64
            r"C:\winlibs\mingw64\bin\gcc.exe",
            r"C:\winlibs\bin\gcc.exe",
        ):
            cands.append([p])
        local = os.environ.get("LOCALAPPDATA", "")
        pkgs = os.path.join(local, "Microsoft", "WinGet", "Packages")
        if os.path.isdir(pkgs):
            for d in os.listdir(pkgs):
                if d.lower().startswith("brechtsanders.winlibs"):
                    g = os.path.join(pkgs, d, "mingw64", "bin", "gcc.exe")
                    if os.path.isfile(g):
                        cands.append([g])
    for c in cands:
        exe = shutil.which(c[0]) or (c[0] if os.path.isfile(c[0]) else None)
        if exe:
            return [exe] + c[1:]
    raise RuntimeError("No C compiler found. " + {
        "win32": "Install WinLibs:\n    winget install BrechtSanders.WinLibs.POSIX.UCRT\n"
                 "or use the Install Free C Compiler button in External Codecs Setup.",
        "darwin": "Run this in a terminal, then try again:\n    xcode-select --install",
    }.get(sys.platform, "Use Step 1 in External Codecs Setup, or run this in a terminal, then try again:\n"
                        "    sudo apt install build-essential      (Fedora: sudo dnf install gcc make)"))


def _tool_env(cc):
    """Environment for the compiler: its own folder first, and without the app's bundled libraries (Linux)."""
    env = os.environ.copy()
    if getattr(sys, "frozen", False) and sys.platform != "win32":
        # PyInstaller points LD_LIBRARY_PATH at its own libraries, which can be older than the ones gcc needs
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if original:
            env["LD_LIBRARY_PATH"] = original
        else:
            env.pop("LD_LIBRARY_PATH", None)
    if os.path.isabs(cc[0]):
        env["PATH"] = os.path.dirname(cc[0]) + os.pathsep + env.get("PATH", "")
    return env


def _downloads_dirs():
    """The user's Downloads folder, also when Linux names it in another language."""
    dirs = [os.path.join(os.path.expanduser("~"), "Downloads")]
    if sys.platform.startswith("linux") and shutil.which("xdg-user-dir"):
        try:
            found = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            found = ""
        # xdg-user-dir answers with the home folder itself when no Downloads folder is set
        if found and os.path.realpath(found) != os.path.realpath(os.path.expanduser("~")) and found not in dirs:
            dirs.append(found)
    return dirs


def find_zip(explicit: str, work_dir: str, allow_download: bool) -> str:
    if explicit and os.path.isfile(explicit):
        return os.path.abspath(explicit)
    for search_dir in (work_dir, HERE, *_downloads_dirs()):
        if not os.path.isdir(search_dir):
            continue
        for pat in ("mbelib*.zip", "mbe*.zip"):
            hits = sorted(glob.glob(os.path.join(search_dir, pat)))
            if hits:
                return os.path.abspath(hits[-1])
    if allow_download:
        os.makedirs(work_dir, exist_ok=True)
        dest = os.path.join(work_dir, ZIP_NAME)
        log(f"Downloading upstream mbelib source from {UPSTREAM_ZIP_URL} ...")
        # A download that stops halfway must not be picked up as the source zip the next time
        urllib.request.urlretrieve(UPSTREAM_ZIP_URL, dest + ".part")
        os.replace(dest + ".part", dest)
        return os.path.abspath(dest)
    raise RuntimeError(
        "No mbelib source zip found.\n"
        f"Download it yourself from {UPSTREAM_ZIP_URL} (or mbelib-neo) and either:\n"
        "  - save it to your Downloads folder and re-run, or\n"
        "  - pass --zip <path>, or\n"
        "  - pass --download if permitted in your jurisdiction."
    )


def extract_zip(zip_path: str, build_dir: str) -> str:
    if os.path.isdir(build_dir):
        shutil.rmtree(build_dir, ignore_errors=True)
    os.makedirs(build_dir, exist_ok=True)
    log(f"Extracting {zip_path} ...")
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(build_dir)
    # Locate directory holding mbelib.c (or src/core/mbelib.c for mbelib-neo)
    for root, _, files in os.walk(build_dir):
        if "mbelib.c" in files:
            return build_dir
    raise RuntimeError("Extracted zip does not look like mbelib / mbelib-neo (mbelib.c not found).")


def collect_sources(build_dir: str) -> tuple[list[str], list[str]]:
    c_files: list[str] = []
    inc_dirs: set[str] = set()
    for root, dirs, files in os.walk(build_dir):
        # Skip test / example / build folders
        dirs[:] = [d for d in dirs if d.lower() not in ("test", "tests", "examples", "doc", "docs", ".git")]
        for f in files:
            low = f.lower()
            full = os.path.join(root, f)
            if low.endswith(".h"):
                inc_dirs.add(root)
            elif low.endswith(".c") and not low.startswith(("test", "example")):
                c_files.append(full)
    if not c_files:
        raise RuntimeError("No .c source files found in extracted archive.")
    return sorted(c_files), sorted(inc_dirs)


def build_shared_lib(cc: list[str], c_files: list[str], inc_dirs: list[str], out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    if os.name == "nt":
        out_path = os.path.join(out_dir, "libmbe.dll")
        flags = ["-O2", "-shared", "-static-libgcc", "-Wl,--export-all-symbols"]
    elif sys.platform == "darwin":
        out_path = os.path.join(out_dir, "libmbe.dylib")
        flags = ["-O2", "-dynamiclib", "-fPIC"]
    else:
        out_path = os.path.join(out_dir, "libmbe.so")
        flags = ["-O2", "-shared", "-fPIC"]
    cmd = cc + flags + [f"-I{d}" for d in inc_dirs] + c_files + ["-o", out_path]
    if os.name != "nt":
        cmd.append("-lm")
    env = _tool_env(cc)
    log(f"Compiling {len(c_files)} source files -> {out_path} ...")
    subprocess.run(cmd, check=True, env=env)
    override_file = os.path.join(out_dir, "ambe2_path.txt")
    if os.path.isfile(override_file):
        try:
            os.unlink(override_file)
        except OSError:
            pass
    return out_path


def self_test(lib_path: str) -> None:
    lib = ctypes.CDLL(lib_path)
    for sym in ("mbe_initMbeParms", "mbe_processAmbe3600x2450Framef", "mbe_processAmbe2450Dataf"):
        if not hasattr(lib, sym):
            raise RuntimeError(f"Built library is missing required symbol: {sym}")
    log("Self-test OK: required mbelib AMBE+2 symbols verified.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a user-supplied external mbelib shared library locally.")
    parser.add_argument("--zip", default="", help="Path to user-downloaded mbelib / mbelib-neo source zip.")
    parser.add_argument("--download", action="store_true", help="Download upstream szechyjs/mbelib source zip.")
    parser.add_argument("--out", default="", help="Output folder for the built shared library.")
    parser.add_argument("--work", default="", help="Working folder for zip download and build.")
    parser.add_argument("--cc", default="", help="C compiler command (default: auto-detect gcc/cc/clang/zig cc).")
    parser.add_argument("--pause", action="store_true", help="Wait for Enter before exiting.")
    args = parser.parse_args(argv)

    work_dir = os.path.abspath(args.work or HERE)
    out_dir = os.path.abspath(args.out or os.environ.get("SDRME_AMBE2_CODEC_DIR") or os.path.join(HERE, "bin"))
    build_dir = os.path.join(work_dir, "build")

    exit_code = 0
    try:
        log("NOTICE: AMBE+2 may be covered by US patent US 8,359,197 B2 (until 2028-05-20).")
        log("Only build and use this library if permitted by the laws in your jurisdiction.")
        cc = find_compiler(args.cc)
        zip_path = find_zip(args.zip, work_dir, args.download)
        extract_zip(zip_path, build_dir)
        c_files, inc_dirs = collect_sources(build_dir)
        lib_path = build_shared_lib(cc, c_files, inc_dirs, out_dir)
        self_test(lib_path)
        log(f"Done! Built: {lib_path}")
        log("If your radio is connected in SDRME_SDR, AMBE+2 voice turns on by itself in a few seconds.")
    except Exception as exc:
        log(f"ERROR: {exc}")
        exit_code = 1

    if args.pause:
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
