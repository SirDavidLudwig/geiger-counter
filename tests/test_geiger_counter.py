"""Regression tests for the Geiger counter's non-paralyzable dead time."""

import math
import unittest

import numpy as np

from geiger_counter.core import GeigerAudio, Settings
from geiger_counter.network import AttackReleaseRate


def bare_audio(settings: Settings, sample_rate: int) -> GeigerAudio:
    """Keep the real scheduler/callback but make its DSP essentially free."""
    audio = GeigerAudio(settings, sample_rate)
    audio.pulse = np.zeros(1, dtype=np.float32)
    audio.enclosure_ir = np.ones(1, dtype=np.float32)
    audio.filter_tail = np.zeros(0, dtype=np.float32)
    return audio


def render(audio: GeigerAudio, frames: int) -> None:
    output = np.empty((frames, 1), dtype=np.float32)
    audio.callback(output, frames, None, None)


class DeadTimeTests(unittest.TestCase):
    def test_regular_arrivals_are_rejected_until_recovery_boundary(self) -> None:
        settings = Settings(1, 60, 0, dead_time_us=1000, max_audio_cps=0)
        audio = bare_audio(settings, sample_rate=10_000)  # Exactly 10 samples dead.
        audio.samples_to_next = 1
        audio._next_interval = lambda: 1

        render(audio, 100)

        self.assertEqual(audio.total_counts, 10)
        self.assertEqual(audio.dropped_counts, 90)

    def test_rejected_event_does_not_restart_nonparalyzable_dead_time(self) -> None:
        settings = Settings(1, 60, 0, dead_time_us=1000, max_audio_cps=0)
        audio = bare_audio(settings, sample_rate=10_000)
        intervals = iter((8, 2, 1000))
        audio.samples_to_next = 1
        audio._next_interval = lambda: next(intervals)

        # Accepted at sample 1, rejected at 9, then accepted at boundary 11.
        render(audio, 11)

        self.assertEqual(audio.total_counts, 2)
        self.assertEqual(audio.dropped_counts, 1)

    def test_recovery_state_survives_audio_buffer_boundaries(self) -> None:
        settings = Settings(1, 60, 0, dead_time_us=1000, max_audio_cps=0)
        audio = bare_audio(settings, sample_rate=10_000)
        audio.samples_to_next = 1
        audio._next_interval = lambda: 1

        render(audio, 5)
        self.assertEqual((audio.total_counts, audio.dropped_counts), (1, 4))
        render(audio, 6)
        self.assertEqual((audio.total_counts, audio.dropped_counts), (2, 9))

    def test_zero_dead_time_accepts_every_arrival(self) -> None:
        settings = Settings(1, 60, 0, dead_time_us=0, max_audio_cps=0)
        audio = bare_audio(settings, sample_rate=10_000)
        audio.samples_to_next = 1
        audio._next_interval = lambda: 1

        render(audio, 100)

        self.assertEqual(audio.total_counts, 100)
        self.assertEqual(audio.dropped_counts, 0)

    def test_external_detector_events_use_dead_time_and_hard_audio_cap(self) -> None:
        settings = Settings(0, 175, 0, dead_time_us=1000, max_audio_cps=50)
        audio = bare_audio(settings, sample_rate=10_000)
        audio.inject_detection(10_000)

        render(audio, 10_000)

        # Tube accepts at most one event per 10 samples (1000 cps), then the
        # shared speaker gate emits at most 50 of those during this second.
        self.assertEqual(audio.total_counts, 1000)
        self.assertEqual(audio.dropped_counts, 9000)
        self.assertEqual(audio.audible_counts, 50)
        self.assertEqual(audio.suppressed_audio_counts, 950)

    def test_simulated_events_use_same_hard_audio_cap(self) -> None:
        settings = Settings(1, 60, 0, dead_time_us=0, max_audio_cps=100)
        audio = bare_audio(settings, sample_rate=10_000)
        audio.samples_to_next = 1
        audio._next_interval = lambda: 1

        render(audio, 10_000)

        self.assertEqual(audio.total_counts, 10_000)
        self.assertEqual(audio.audible_counts, 100)
        self.assertEqual(audio.suppressed_audio_counts, 9900)

    def test_zero_detection_probability_misses_without_starting_dead_time(self) -> None:
        settings = Settings(
            0, 175, 0, dead_time_us=1000, max_audio_cps=0,
            detection_probability=0.0,
        )
        audio = bare_audio(settings, sample_rate=10_000)
        audio.inject_detection(100)
        render(audio, 100)

        self.assertEqual(audio.missed_counts, 100)
        self.assertEqual(audio.total_counts, 0)
        self.assertEqual(audio.dropped_counts, 0)
        self.assertEqual(audio.tube_dead_samples, 0)

        settings.detection_probability = 1.0
        audio.inject_detection(1)
        render(audio, 1)
        self.assertEqual(audio.total_counts, 1)

    def test_detection_probability_statistically_thins_raw_events(self) -> None:
        settings = Settings(
            0, 175, 0, dead_time_us=0, max_audio_cps=0,
            detection_probability=0.25,
        )
        audio = bare_audio(settings, sample_rate=10_000)
        audio.rng = np.random.default_rng(42)
        audio.inject_detection(10_000)
        render(audio, 10_000)

        self.assertEqual(audio.total_counts + audio.missed_counts, 10_000)
        self.assertAlmostEqual(audio.total_counts, 2500, delta=100)
        self.assertEqual(audio.dropped_counts, 0)

    def test_random_rates_match_discrete_nonparalyzable_model(self) -> None:
        sample_rate = 48_000
        duration = 30
        dead_time_us = 190.0
        dead_samples = round(dead_time_us * 1e-6 * sample_rate)

        for raw_cps in (100.0, 1000.0, 10_000.0):
            with self.subTest(raw_cps=raw_cps):
                settings = Settings(
                    raw_cps * 60.0 / 175.0,
                    175.0,
                    0,
                    dead_time_us=dead_time_us,
                    max_audio_cps=1,
                )
                audio = bare_audio(settings, sample_rate)
                audio.rng = np.random.default_rng(20260821)
                audio.samples_to_next = audio._next_interval()
                for _ in range(duration):
                    render(audio, sample_rate)

                arrival_probability = -math.expm1(-raw_cps / sample_rate)
                expected_cps = (
                    sample_rate
                    * arrival_probability
                    / (1.0 + arrival_probability * (dead_samples - 1))
                )
                observed_cps = audio.total_counts / duration
                self.assertAlmostEqual(
                    observed_cps,
                    expected_cps,
                    delta=expected_cps * 0.05,
                )


class RateEnvelopeTests(unittest.TestCase):
    def test_packet_burst_rises_and_falls_gradually(self) -> None:
        envelope = AttackReleaseRate(attack=2.0, release=5.0, started=0.0)
        envelope.record(100)

        rising, raw, total = envelope.update(1.0)
        self.assertEqual((raw, total), (100.0, 100))
        self.assertAlmostEqual(rising, 100.0 * (1.0 - math.exp(-0.5)))
        self.assertGreater(rising, 0.0)
        self.assertLess(rising, raw)

        falling, raw, total = envelope.update(2.0)
        self.assertEqual((raw, total), (0.0, 100))
        self.assertAlmostEqual(falling, rising * math.exp(-0.2))
        self.assertGreater(falling, 0.0)
        self.assertLess(falling, rising)

    def test_second_burst_uses_attack_without_an_instant_jump(self) -> None:
        envelope = AttackReleaseRate(attack=2.0, release=5.0, started=0.0)
        envelope.record(100)
        first, _, _ = envelope.update(1.0)
        decayed, _, _ = envelope.update(2.0)
        envelope.record(100)
        second, raw, _ = envelope.update(3.0)

        self.assertLess(decayed, first)
        self.assertGreater(second, decayed)
        self.assertLess(second, raw)


if __name__ == "__main__":
    unittest.main()
