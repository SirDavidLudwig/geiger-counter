"""Cross-platform PyInstaller recipe for the argparse command application."""

from pathlib import Path
import sys
import sysconfig

from PyInstaller.utils.hooks import collect_all


spec_dir = Path(SPECPATH).resolve()
project_root = spec_dir.parent
entrypoint = spec_dir / "entrypoint.py"
source_root = project_root / "src"

scapy_datas, scapy_binaries, scapy_hidden = collect_all("scapy")

portaudio_datas = []
portaudio_binaries = []
portaudio_hidden = []
if not sys.platform.startswith("linux"):
    # The sounddevice wheel bundles PortAudio on Windows and macOS. Linux uses
    # the system library installed by the build workflow instead.
    portaudio_datas, portaudio_binaries, portaudio_hidden = collect_all(
        "_sounddevice_data"
    )

system_binaries = []
if sys.platform.startswith("linux"):
    # sounddevice and Scapy load these dynamically, so PyInstaller cannot infer
    # them from imports. CI installs their development packages before freezing.
    # Keep this lookup bounded: recursively globbing /usr/lib can take many
    # minutes on a GitHub-hosted runner.
    multiarch = sysconfig.get_config_var("MULTIARCH")
    library_dirs = [Path("/usr/lib"), Path("/lib")]
    if multiarch:
        library_dirs = [
            Path("/usr/lib") / multiarch,
            Path("/lib") / multiarch,
            *library_dirs,
        ]

    for pattern in ("libportaudio.so.2", "libpcap.so.*"):
        for library_dir in library_dirs:
            matches = sorted(library_dir.glob(pattern))
            if matches:
                system_binaries.append((str(matches[0]), "."))
                break

a = Analysis(
    [str(entrypoint)],
    pathex=[str(source_root)],
    binaries=scapy_binaries + portaudio_binaries + system_binaries,
    datas=scapy_datas + portaudio_datas,
    hiddenimports=scapy_hidden + portaudio_hidden,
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
