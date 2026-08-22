# Geiger Counter Simulator

A cross-platform Python library for real-time Geiger counter audio simulation,
plus command-line interfaces for turning external events into Geiger sound.

## Install

Install the library and network interface from this directory:

```bash
python -m pip install ".[network]"
```

The library supports Windows, macOS, and Linux. Linux systems may also need the
PortAudio and libpcap packages supplied by their distribution.

## Command line

The executable uses argparse subcommands. The current interface is `network`:

```bash
geiger-counter network --help
geiger-counter network --simulate-radiation
geiger-counter network --filter "tcp"
```

The equivalent module form is also available:

```bash
python -m geiger_counter network --help
```

Packet capture may require Npcap on Windows or elevated capture permissions on
macOS/Linux. The program never stores packet contents.

## Library

```python
from geiger_counter import GeigerCounter

with GeigerCounter(radiation=0.1) as counter:
    counter.detect()  # Goes through probability, tube dead time, and audio cap.
    counter.click()   # Speaker event: bypasses the tube, obeys the audio cap.
```

## Build Python packages

```bash
python -m pip install ".[build]"
python -m build
```

This creates a source distribution and a cross-platform wheel in `dist/`.

## Build a native executable

Native applications must be built on their target operating system:

```bash
python -m pip install ".[dev]"
python -m PyInstaller --clean --noconfirm packaging/GeigerCounter.spec
```

The output is `dist/GeigerCounter` on macOS/Linux and
`dist\GeigerCounter.exe` on Windows. Run it with the network command:

```bash
GeigerCounter network --simulate-radiation
```

The included GitHub Actions workflow builds Python packages and native
executables on Windows, macOS, and Linux.
