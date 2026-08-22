#!/usr/bin/env python3
"""Core real-time Geiger counter audio simulation library.

Install dependencies:
    python3 -m pip install numpy sounddevice

Library use:
    from geiger_counter import GeigerCounter

    with GeigerCounter(radiation=0) as counter:
        counter.click()  # Call from a packet sniffer, event hook, sensor, etc.
"""

from __future__ import annotations

import argparse
import math
import queue
import sys
import threading
from dataclasses import dataclass

try:
    import numpy as np
except ImportError:
    raise SystemExit(
        "Missing dependency: numpy\n"
        "Install the audio dependencies with:\n"
        "  python3 -m pip install numpy sounddevice"
    ) from None

try:
    import sounddevice as sd
except ImportError:
    sd = None


@dataclass
class Settings:
    radiation: float
    sensitivity: float
    volume: float
    overlap: str = "mixing"
    dead_time_us: float = 190.0
    max_audio_cps: float = 120.0
    detection_probability: float = 1.0

    @property
    def cpm(self) -> float:
        return self.radiation * self.sensitivity

class GeigerAudio:
    """Generate Poisson-distributed pulses into a sounddevice output callback."""

    def __init__(self, settings: Settings, sample_rate: int = 48_000):
        self.settings = settings
        self.sample_rate = sample_rate
        self.rng = np.random.default_rng()
        self.pulse = self._make_electrical_pulse()
        self.enclosure_ir = self._make_enclosure_ir()
        self.filter_tail = np.zeros(len(self.enclosure_ir) - 1, dtype=np.float32)
        self.active: list[tuple[int, int]] = []  # (buffer position, pulse offset)
        self.samples_to_next = self._next_interval()
        self.scheduled_cpm = settings.cpm
        self.tube_dead_samples = 0
        self.speaker_dead_samples = 0
        self.total_counts = 0
        self.missed_counts = 0
        self.dropped_counts = 0
        self.audible_counts = 0
        self.suppressed_audio_counts = 0
        self.external_counts = 0
        self.external_clicks: queue.SimpleQueue[int] = queue.SimpleQueue()
        self.external_detections: queue.SimpleQueue[int] = queue.SimpleQueue()

    def inject(self, count: int = 1) -> None:
        """Thread-safely queue externally triggered speaker clicks."""
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count must be a positive integer")
        self.external_clicks.put(count)

    def inject_detection(self, count: int = 1) -> None:
        """Queue raw detector arrivals that must pass through tube dead time."""
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count must be a positive integer")
        self.external_detections.put(count)

    def _make_electrical_pulse(self) -> np.ndarray:
        """Create the short electrical output pulse from one GM discharge."""
        duration = 0.0022
        t = np.arange(int(self.sample_rate * duration), dtype=np.float32) / self.sample_rate
        spike = np.exp(-t * 7200.0) - 0.72 * np.exp(-t * 1900.0)
        raw_noise = self.rng.standard_normal(t.size).astype(np.float32)
        high_noise = raw_noise - np.concatenate((np.zeros(1, dtype=np.float32), raw_noise[:-1]))
        grit = high_noise * np.exp(-t * 2600.0)
        rebound_t = np.maximum(t - 0.00085, 0.0)
        rebound = (t >= 0.00085) * (
            np.exp(-rebound_t * 4800.0) - 0.68 * np.exp(-rebound_t * 1550.0)
        )
        pulse = 0.76 * spike + 0.15 * grit + 0.13 * rebound
        pulse -= pulse.mean()
        peak = float(np.max(np.abs(pulse)))
        return (pulse / peak).astype(np.float32) if peak else pulse

    def _make_enclosure_ir(self) -> np.ndarray:
        """Impulse response shared by the transformer, speaker, and enclosure."""
        duration = 0.032
        t = np.arange(int(self.sample_rate * duration), dtype=np.float32) / self.sample_rate
        upper_ring = np.sin(2.0 * np.pi * 2050.0 * t + 0.25) * np.exp(-t * 560.0)
        body_ring = np.sin(2.0 * np.pi * 690.0 * t - 0.4) * np.exp(-t * 280.0)
        enclosure = (
            np.sin(2.0 * np.pi * 335.0 * t + 0.7)
            + 0.46 * np.sin(2.0 * np.pi * 515.0 * t - 0.2)
        ) * np.exp(-t * 230.0)
        delayed_t = np.maximum(t - 0.0031, 0.0)
        cone_return = (
            (t >= 0.0031)
            * np.sin(2.0 * np.pi * 890.0 * delayed_t)
            * np.exp(-delayed_t * 610.0)
        )
        impulse = np.zeros_like(t)
        impulse[0] = 1.0
        response = 0.62 * impulse
        response += 0.18 * upper_ring + 0.15 * body_ring + 0.105 * enclosure
        response += 0.065 * cone_return
        speaker_filter = np.array([0.06, 0.22, 0.44, 0.22, 0.06], dtype=np.float32)
        response = np.convolve(response, speaker_filter, mode="same")
        response -= response.mean()
        peak = float(np.max(np.abs(response)))
        return (response / peak).astype(np.float32) if peak else response

    def _next_interval(self) -> int:
        cps = max(0.0, self.settings.cpm / 60.0)
        if cps == 0.0:
            # Effectively park the scheduler; changing the rate resamples it.
            return sys.maxsize
        # Sampling an exponential duration and truncating it to an integer
        # biases intervals shorter.  The geometric distribution is the exact
        # discrete-time equivalent: each audio sample has the Poisson-process
        # probability below of containing the next arrival.
        probability = -math.expm1(-cps / self.sample_rate)
        return int(self.rng.geometric(probability))

    def callback(self, outdata, frames, _time_info, status) -> None:
        if status:
            print(f"\nAudio warning: {status}", file=sys.stderr)

        mono = np.zeros(frames, dtype=np.float32)
        voices = np.zeros(frames, dtype=np.float32)

        def drain(source: queue.SimpleQueue[int]) -> int:
            total = 0
            while True:
                try:
                    total += source.get_nowait()
                except queue.Empty:
                    return total

        # Events collected since the prior buffer are spread across this one so
        # bursts retain their density and chronological dead-time behavior.
        direct_count = drain(self.external_clicks)
        detection_count = drain(self.external_detections)
        direct_render = min(direct_count, frames)
        detection_render = min(detection_count, frames)
        if direct_count > direct_render:
            self.external_clicks.put(direct_count - direct_render)
        if detection_count > detection_render:
            self.external_detections.put(detection_count - detection_render)

        # Timeline entries are (sample position, passes through GM tube, source).
        events: list[tuple[int, bool, str]] = []
        if direct_render:
            positions = np.arange(direct_render) * frames // direct_render
            events.extend((int(position), False, "external") for position in positions)
        if detection_render:
            positions = np.arange(detection_render) * frames // detection_render
            events.extend((int(position), True, "detector") for position in positions)

        if self.settings.cpm != self.scheduled_cpm:
            self.samples_to_next = self._next_interval()
            self.scheduled_cpm = self.settings.cpm
        cursor = 0
        while cursor < frames:
            step = min(self.samples_to_next, frames - cursor)
            cursor += step
            self.samples_to_next -= step
            if self.samples_to_next > 0:
                break
            events.append((cursor, True, "simulated"))
            self.samples_to_next = self._next_interval()

        previous = 0
        for position, uses_tube, source in sorted(events, key=lambda event: event[0]):
            elapsed = position - previous
            self.tube_dead_samples = max(0, self.tube_dead_samples - elapsed)
            self.speaker_dead_samples = max(0, self.speaker_dead_samples - elapsed)
            previous = position

            if uses_tube:
                if (
                    self.settings.detection_probability < 1.0
                    and self.rng.random() >= self.settings.detection_probability
                ):
                    self.missed_counts += 1
                    continue
                # Non-paralyzable: rejected arrivals do not restart recovery.
                if self.tube_dead_samples:
                    self.dropped_counts += 1
                    continue
                self.total_counts += 1
                self.tube_dead_samples = max(
                    0, round(self.settings.dead_time_us * 1e-6 * self.sample_rate)
                )

            if self.speaker_dead_samples:
                self.suppressed_audio_counts += 1
                continue

            self.active.append((position, 0))
            if source == "external":
                self.external_counts += 1
            else:
                self.audible_counts += 1
            if self.settings.max_audio_cps > 0:
                self.speaker_dead_samples = math.ceil(
                    self.sample_rate / self.settings.max_audio_cps
                )

        remaining = frames - previous
        self.tube_dead_samples = max(0, self.tube_dead_samples - remaining)
        self.speaker_dead_samples = max(0, self.speaker_dead_samples - remaining)

        still_active: list[tuple[int, int]] = []
        for start, offset in self.active:
            destination = max(0, start)
            source = offset + max(0, -start)
            count = min(frames - destination, len(self.pulse) - source)
            if count > 0:
                mono[destination : destination + count] += self.pulse[source : source + count]
                voices[destination : destination + count] += 1.0
            source += max(0, count)
            if source < len(self.pulse):
                still_active.append((destination + count - frames, source))
        self.active = still_active

        if self.settings.overlap == "mixing":
            # Constant-power mixing retains transients while controlling the
            # energy added by simultaneous clicks.
            np.sqrt(np.maximum(voices, 1.0), out=voices)
            mono /= voices
        # In additive mode the raw sum is left untouched for comparison.
        # The entire pulse train now passes through one persistent physical
        # system.  Overlap-add carries the enclosure response between callbacks.
        filtered = np.convolve(mono, self.enclosure_ir)
        tail_length = len(self.filter_tail)
        filtered[:tail_length] += self.filter_tail
        self.filter_tail = filtered[frames : frames + tail_length].astype(np.float32)
        mono = filtered[:frames].astype(np.float32)

        # Mild shared amplifier compression appears only as the combined signal
        # grows.  It is intentionally gentler than the old always-on tanh stage.
        mono /= 1.0 + 0.16 * np.abs(mono)
        mono *= self.settings.volume
        np.clip(mono, -1.0, 1.0, out=mono)
        outdata[:] = mono.reshape(-1, 1)


class GeigerCounter:
    """Public real-time counter API for simulations and external event sources."""

    def __init__(
        self,
        radiation: float = 0.10,
        *,
        sensitivity: float = 175.0,
        volume: float = 0.40,
        overlap: str = "mixing",
        dead_time_us: float = 190.0,
        max_audio_cps: float = 120.0,
        detection_probability: float = 1.0,
        sample_rate: int = 48_000,
        device: str | int | None = None,
    ) -> None:
        if any(not math.isfinite(value) or value < 0 for value in (
            radiation, sensitivity, volume, dead_time_us, max_audio_cps,
            detection_probability,
        )):
            raise ValueError("numeric settings must be finite and nonnegative")
        if volume > 1:
            raise ValueError("volume must be between 0 and 1")
        if detection_probability > 1:
            raise ValueError("detection_probability must be between 0 and 1")
        if overlap not in {"additive", "mixing"}:
            raise ValueError("overlap must be 'additive' or 'mixing'")
        if sample_rate <= 0:
            raise ValueError("sample_rate must be greater than zero")

        self.settings = Settings(
            radiation, sensitivity, volume, overlap, dead_time_us, max_audio_cps,
            detection_probability,
        )
        self.sample_rate = sample_rate
        self.device = device
        self.audio = GeigerAudio(self.settings, sample_rate)
        self._stream = None

    def start(self) -> "GeigerCounter":
        """Open and start the speaker stream; safe to call more than once."""
        if self._stream is not None:
            return self
        if sd is None:
            raise RuntimeError(
                "sounddevice is required; install it with: "
                "python3 -m pip install numpy sounddevice"
            )
        stream = sd.OutputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="float32",
            callback=self.audio.callback,
            device=self.device,
            blocksize=0,
        )
        try:
            stream.start()
        except Exception:
            stream.close()
            raise
        self._stream = stream
        return self

    def stop(self) -> None:
        """Stop and close the speaker stream; safe to call more than once."""
        if self._stream is None:
            return
        stream, self._stream = self._stream, None
        stream.stop()
        stream.close()

    def click(self, count: int = 1) -> None:
        """Queue speaker clicks, bypassing the tube but obeying the audio cap."""
        self.audio.inject(count)

    def detect(self, count: int = 1) -> None:
        """Queue raw detector events subject to tube dead time and audio cap."""
        self.audio.inject_detection(count)

    @property
    def stats(self) -> dict[str, int]:
        return {
            "detected": self.audio.total_counts,
            "detection_misses": self.audio.missed_counts,
            "dead_time_losses": self.audio.dropped_counts,
            "simulated_speaker_clicks": self.audio.audible_counts,
            "external_speaker_clicks": self.audio.external_counts,
            "audio_cap_suppressions": self.audio.suppressed_audio_counts,
        }

    def __enter__(self) -> "GeigerCounter":
        return self.start()

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.stop()


def nonnegative(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a finite number at least zero")
    return number


def volume_value(value: str) -> float:
    number = nonnegative(value)
    if number > 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return number


def probability_value(value: str) -> float:
    number = nonnegative(value)
    if number > 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return number


def show_status(settings: Settings) -> None:
    print(
        f"Radiation: {settings.radiation:.4g} µSv/h  |  "
        f"Expected rate: {settings.cpm:.1f} CPM  |  Volume: {settings.volume:.0%}  |  "
        f"Overlap: {settings.overlap}  |  Dead time: {settings.dead_time_us:g} µs  |  "
        f"Detection: {settings.detection_probability:.0%}  |  "
        f"Audio cap: {settings.max_audio_cps:g} cps"
    )


def command_loop(settings: Settings, stop: threading.Event) -> None:
    print(
        "Commands: <number> = set µSv/h,  v <0..1> = volume,  "
        "m [additive|mixing] = overlap mode,  a <cps> = audio cap,  "
        "p <0..1> = detection probability,  s = status,  q = quit"
    )
    while not stop.is_set():
        try:
            command = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            stop.set()
            return
        if not command:
            continue
        if command in {"q", "quit", "exit"}:
            stop.set()
        elif command in {"s", "status"}:
            show_status(settings)
        elif command.startswith("v "):
            try:
                settings.volume = volume_value(command.split(maxsplit=1)[1])
                show_status(settings)
            except (ValueError, argparse.ArgumentTypeError) as exc:
                print(f"Invalid volume: {exc}")
        elif command == "m":
            settings.overlap = "additive" if settings.overlap == "mixing" else "mixing"
            show_status(settings)
        elif command.startswith("m "):
            mode = command.split(maxsplit=1)[1]
            if mode in {"additive", "mixing"}:
                settings.overlap = mode
                show_status(settings)
            else:
                print("Overlap mode must be 'additive' or 'mixing'.")
        elif command.startswith("a "):
            try:
                settings.max_audio_cps = nonnegative(command.split(maxsplit=1)[1])
                show_status(settings)
            except (ValueError, argparse.ArgumentTypeError) as exc:
                print(f"Invalid audio cap: {exc}")
        elif command.startswith("p "):
            try:
                settings.detection_probability = probability_value(
                    command.split(maxsplit=1)[1]
                )
                show_status(settings)
            except (ValueError, argparse.ArgumentTypeError) as exc:
                print(f"Invalid detection probability: {exc}")
        else:
            try:
                settings.radiation = nonnegative(command)
                show_status(settings)
            except (ValueError, argparse.ArgumentTypeError):
                print(
                    "Enter a µSv/h value, 'v <0..1>', 'm [additive|mixing]', "
                    "'a <cps>', 'p <0..1>', 's', or 'q'."
                )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-r", "--radiation", type=nonnegative, default=0.10,
                        help="initial radiation level in µSv/h (default: 0.10)")
    parser.add_argument("--sensitivity", type=nonnegative, default=175.0,
                        help="detector sensitivity in CPM per µSv/h (default: 175)")
    parser.add_argument("-v", "--volume", type=volume_value, default=0.40,
                        help="output volume from 0 to 1 (default: 0.40)")
    parser.add_argument("--overlap", choices=("additive", "mixing"), default="mixing",
                        help="overlapping-click handling (default: mixing)")
    parser.add_argument("--dead-time-us", type=nonnegative, default=190.0,
                        help="non-paralyzable GM tube dead time in µs (default: 190)")
    parser.add_argument("--max-audio-cps", type=nonnegative, default=120.0,
                        help="maximum audible clicks/second; 0 disables (default: 120)")
    parser.add_argument("--detection-probability", type=probability_value, default=1.0,
                        help="probability of detecting each raw event (default: 1)")
    parser.add_argument("--sample-rate", type=int, default=48_000,
                        help="audio sample rate (default: 48000)")
    parser.add_argument("--device", help="sounddevice output device name or numeric ID")
    parser.add_argument("--list-devices", action="store_true", help="list audio devices and exit")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if sd is None:
        print(
            "Missing dependency: sounddevice\n"
            "Install the audio dependencies with:\n"
            "  python3 -m pip install numpy sounddevice",
            file=sys.stderr,
        )
        return 2
    if args.list_devices:
        print(sd.query_devices())
        return 0
    if args.sample_rate <= 0:
        print("--sample-rate must be greater than zero", file=sys.stderr)
        return 2

    device: str | int | None = args.device
    if isinstance(device, str) and device.isdigit():
        device = int(device)
    counter = GeigerCounter(
        args.radiation,
        sensitivity=args.sensitivity,
        volume=args.volume,
        overlap=args.overlap,
        dead_time_us=args.dead_time_us,
        max_audio_cps=args.max_audio_cps,
        detection_probability=args.detection_probability,
        sample_rate=args.sample_rate,
        device=device,
    )
    stop = threading.Event()

    print("Geiger counter simulator — use headphones or start with a low volume.")
    show_status(counter.settings)
    try:
        counter.start()
        command_loop(counter.settings, stop)
    except sd.PortAudioError as exc:
        print(f"Could not open the audio output: {exc}", file=sys.stderr)
        print("Try --list-devices, then select one with --device DEVICE.", file=sys.stderr)
        return 1
    finally:
        counter.stop()

    print(
        f"Stopped after {counter.audio.total_counts} detected counts"
        f" ({counter.audio.missed_counts} missed by detection probability, "
        f"{counter.audio.dropped_counts} lost during tube dead time); "
        f"{counter.audio.audible_counts + counter.audio.external_counts} "
        f"clicks were sent to the speaker ({counter.audio.suppressed_audio_counts} "
        "suppressed by the audio cap)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
