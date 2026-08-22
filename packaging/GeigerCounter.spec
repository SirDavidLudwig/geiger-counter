"""Cross-platform PyInstaller recipe for the argparse command application."""

import glob
import sys

from PyInstaller.utils.hooks import collect_all


scapy_datas, scapy_binaries, scapy_hidden = collect_all("scapy")
sound_datas, sound_binaries, sound_hidden = collect_all("sounddevice")
portaudio_datas, portaudio_binaries, portaudio_hidden = collect_all("_sounddevice_data")

system_binaries = []
if sys.platform.startswith("linux"):
    # sounddevice and Scapy load these dynamically, so PyInstaller cannot infer
    # them from imports. CI installs their development packages before freezing.
    for pattern in ("/usr/lib/**/libportaudio.so.2", "/usr/lib/**/libpcap.so.*"):
        matches = glob.glob(pattern, recursive=True)
        if matches:
            system_binaries.append((matches[0], "."))

a = Analysis(
    ["packaging/entrypoint.py"],
    pathex=["src"],
    binaries=scapy_binaries + sound_binaries + portaudio_binaries + system_binaries,
    datas=scapy_datas + sound_datas + portaudio_datas,
    hiddenimports=scapy_hidden + sound_hidden + portaudio_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="GeigerCounter",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
