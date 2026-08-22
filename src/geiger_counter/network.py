#!/usr/bin/env python3
"""Sonify incoming packets directly or as a simulated radiation level.

Dependencies:
    python3 -m pip install numpy sounddevice scapy

Packet capture may require permission to access the selected interface.
"""

from __future__ import annotations

import argparse
import math
import sys
import threading
import time

from .core import GeigerCounter


class AttackReleaseRate:
    """Thread-safe packet-rate envelope with gradual rise and decay."""

    def __init__(self, attack: float, release: float, started: float | None = None) -> None:
        self.attack = attack
        self.release = release
        self.last_update = time.monotonic() if started is None else started
        self.pending = 0
        self.total = 0
        self.value = 0.0
        self.lock = threading.Lock()

    def record(self, count: int = 1) -> None:
        with self.lock:
            self.pending += count
            self.total += count

    def update(self, timestamp: float | None = None) -> tuple[float, float, int]:
        now = time.monotonic() if timestamp is None else timestamp
        with self.lock:
            elapsed = max(now - self.last_update, 1e-9)
            raw_rate = self.pending / elapsed
            self.pending = 0
            time_constant = self.attack if raw_rate > self.value else self.release
            blend = -math.expm1(-elapsed / time_constant)
            self.value += blend * (raw_rate - self.value)
            self.last_update = now
            return self.value, raw_rate, self.total

    @property
    def total_count(self) -> int:
        with self.lock:
            return self.total


def equivalent_usv_h(packet_count: float, seconds: float, sensitivity: float) -> float:
    """Treat each packet as one count and convert that count rate to µSv/h."""
    return (packet_count / seconds) * 60.0 / sensitivity


def parse_args(
    argv: list[str] | None = None, *, prog: str | None = None
) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument("-i", "--interface", help="interface to capture (default: Scapy's active interface)")
    parser.add_argument(
        "-f", "--filter", dest="capture_filter", metavar="BPF",
        help='optional capture filter, for example "tcp" or "udp port 53"',
    )
    parser.add_argument("-v", "--volume", type=float, default=0.35,
                        help="speaker volume from 0 to 1 (default: 0.35)")
    parser.add_argument("--overlap", choices=("additive", "mixing"), default="mixing",
                        help="overlapping-click handling (default: mixing)")
    parser.add_argument("--device", help="sounddevice output device name or numeric ID")
    parser.add_argument("--sample-rate", type=int, default=48_000,
                        help="audio sample rate (default: 48000)")
    parser.add_argument("--dead-time-us", type=float, default=190.0,
                        help="non-paralyzable GM tube dead time in µs (default: 190)")
    parser.add_argument("--max-audio-cps", type=float, default=120.0,
                        help="hard maximum speaker clicks/second; 0 disables (default: 120)")
    parser.add_argument("--detection-probability", type=float, default=1.0,
                        help="probability of detecting each packet/event (default: 1)")
    parser.add_argument("--sensitivity", type=float, default=175.0,
                        help="CPM per µSv/h used for the equivalent reading (default: 175)")
    parser.add_argument("--report-interval", type=float, default=0.25,
                        help="seconds between envelope updates/reports (default: 0.25)")
    parser.add_argument("--attack-seconds", type=float, default=2.0,
                        help="rise time constant for simulated radiation (default: 2)")
    parser.add_argument("--release-seconds", type=float, default=5.0,
                        help="decay time constant for simulated radiation (default: 5)")
    parser.add_argument(
        "--simulate-radiation", action="store_true",
        help="drive randomized Geiger events from the smoothed rate instead of clicking per packet",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.volume <= 1:
        parser.error("--volume must be between 0 and 1")
    if args.sample_rate <= 0:
        parser.error("--sample-rate must be greater than zero")
    if not math.isfinite(args.dead_time_us) or args.dead_time_us < 0:
        parser.error("--dead-time-us must be a finite nonnegative number")
    if not math.isfinite(args.max_audio_cps) or args.max_audio_cps < 0:
        parser.error("--max-audio-cps must be a finite nonnegative number")
    if not math.isfinite(args.detection_probability) or not 0 <= args.detection_probability <= 1:
        parser.error("--detection-probability must be between 0 and 1")
    if not math.isfinite(args.sensitivity) or args.sensitivity <= 0:
        parser.error("--sensitivity must be a finite number greater than zero")
    if not math.isfinite(args.report_interval) or args.report_interval <= 0:
        parser.error("--report-interval must be a finite number greater than zero")
    if not math.isfinite(args.attack_seconds) or args.attack_seconds <= 0:
        parser.error("--attack-seconds must be a finite number greater than zero")
    if not math.isfinite(args.release_seconds) or args.release_seconds <= 0:
        parser.error("--release-seconds must be a finite number greater than zero")
    return args


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    args = parse_args(argv, prog=prog)
    try:
        from scapy.all import Ether, conf, get_if_hwaddr, sniff
        from scapy.error import Scapy_Exception
    except ImportError:
        print(
            "Missing dependency: scapy\nInstall it with:\n"
            "  python3 -m pip install scapy",
            file=sys.stderr,
        )
        return 2

    interface = args.interface or str(conf.iface)
    try:
        local_mac = get_if_hwaddr(interface).lower()
    except (OSError, Scapy_Exception) as exc:
        print(f"Could not inspect interface {interface!r}: {exc}", file=sys.stderr)
        return 1

    if local_mac == "00:00:00:00:00:00":
        print(
            f"Interface {interface!r} has no usable Ethernet address; "
            "choose an Ethernet or Wi-Fi interface with --interface.",
            file=sys.stderr,
        )
        return 1

    device: str | int | None = args.device
    if isinstance(device, str) and device.isdigit():
        device = int(device)

    outgoing_ignored = 0
    unsupported_ignored = 0
    report_stop = threading.Event()
    packet_rate = AttackReleaseRate(args.attack_seconds, args.release_seconds)
    counter = GeigerCounter(
        radiation=0,
        sensitivity=args.sensitivity,
        volume=args.volume,
        overlap=args.overlap,
        dead_time_us=args.dead_time_us,
        max_audio_cps=args.max_audio_cps,
        detection_probability=args.detection_probability,
        sample_rate=args.sample_rate,
        device=device,
    )

    def handle_packet(packet) -> None:
        nonlocal outgoing_ignored, unsupported_ignored
        if Ether not in packet:
            unsupported_ignored += 1
            return
        if packet[Ether].src.lower() == local_mac:
            outgoing_ignored += 1
            return
        packet_rate.record()
        if not args.simulate_radiation:
            counter.detect()

    def report_rate() -> None:
        while not report_stop.wait(args.report_interval):
            now = time.monotonic()
            packets_per_second, raw_rate, total = packet_rate.update(now)
            radiation_equivalent = packets_per_second * 60.0 / args.sensitivity
            if args.simulate_radiation:
                counter.settings.radiation = radiation_equivalent
            print(
                f"\rRaw: {raw_rate:8.1f} pkt/s  |  Smoothed: {packets_per_second:8.1f}  |  "
                f"Equivalent: {radiation_equivalent:9.3f} µSv/h  |  Total: {total}",
                end="",
                flush=True,
            )

    print(f"Listening for incoming packets on {interface} ({local_mac}).")
    if args.capture_filter:
        print(f"Capture filter: {args.capture_filter}")
    mode = "randomized radiation simulation" if args.simulate_radiation else "one click per packet"
    print(
        f"Sound mode: {mode}; attack/release: {args.attack_seconds:g}/"
        f"{args.release_seconds:g} seconds; "
        f"detection: {args.detection_probability:.0%}; dead time: "
        f"{args.dead_time_us:g} µs; audio cap: {args.max_audio_cps:g} cps."
    )
    print("Press Ctrl-C to stop.")

    sniff_options = {
        "iface": interface,
        "prn": handle_packet,
        "store": False,
        "promisc": False,
    }
    if args.capture_filter:
        sniff_options["filter"] = args.capture_filter

    started = time.monotonic()
    reporter = threading.Thread(target=report_rate, name="rate-reporter", daemon=True)
    reporter.start()
    try:
        try:
            with counter:
                sniff(**sniff_options)
        except KeyboardInterrupt:
            pass
        except PermissionError as exc:
            print(f"\nPacket capture permission denied: {exc}", file=sys.stderr)
            return 1
        except (OSError, Scapy_Exception) as exc:
            print(f"\nPacket capture failed: {exc}", file=sys.stderr)
            return 1
    finally:
        report_stop.set()
        reporter.join()
        print()

    duration = max(time.monotonic() - started, 1e-9)
    packets_seen = packet_rate.total_count
    average_usv_h = equivalent_usv_h(packets_seen, duration, args.sensitivity)
    print(
        f"Stopped after {packets_seen} incoming packets "
        f"({outgoing_ignored} outgoing and {unsupported_ignored} non-Ethernet ignored).\n"
        f"Overall equivalent rate: {average_usv_h:.3f} µSv/h.\n"
        f"Detector: {counter.audio.missed_counts} missed by probability.\n"
        f"Tube: {counter.audio.total_counts} accepted, "
        f"{counter.audio.dropped_counts} rejected during dead time.\n"
        f"Speaker: {counter.audio.audible_counts + counter.audio.external_counts} clicks, "
        f"{counter.audio.suppressed_audio_counts} suppressed by the hard audio cap."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
