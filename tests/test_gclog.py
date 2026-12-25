"""Testes do parser/análise de GC logs (amostras sintéticas inline)."""

import unittest
from pathlib import Path

from jvm_lab.gclog import analyze_gc_log, parse_gc_log, percentile

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"

UNIFIED = """\
[0.512s][info][gc] Using G1
[2.104s][info][gc] GC(0) Pause Young (Normal) (G1 Evacuation Pause) 96M->24M(512M) 18.420ms
[92.733s][info][gc] GC(11) Pause Full (Allocation Failure) 498M->212M(512M) 612.540ms
[118.517s][info][gc] GC(14) Pause Full (System.gc()) 470M->255M(512M) 540.231ms
"""

CLASSIC = """\
2.104: [GC (Allocation Failure)  65536K->12000K(251392K), 0.0123456 secs]
92.733: [Full GC (Ergonomics)  200000K->180000K(251392K), 0.8901234 secs]
[GC (System.gc())  1024K->512K(4096K), 0.0010000 secs]
"""


class ParseUnifiedTest(unittest.TestCase):
    def test_example_file(self):
        events = parse_gc_log((EXAMPLES / "gc.log").read_text(encoding="utf-8"))
        self.assertEqual(len(events), 15)
        analysis = analyze_gc_log(events)
        self.assertEqual(analysis["by_kind"], {"Full": 2, "Mixed": 2, "Young": 11})
        self.assertEqual(analysis["full_gc_count"], 2)
        self.assertEqual(analysis["pause_ms"]["max"], 612.54)
        self.assertIsNotNone(analysis["throughput_estimate"])
        self.assertGreater(analysis["throughput_estimate"], 0.98)
        self.assertLess(analysis["throughput_estimate"], 1.0)
        self.assertEqual(analysis["long_pause_count"], 2)
        self.assertEqual(analysis["heap"]["capacity_mb"], 512.0)

    def test_system_gc_cause_with_parentheses(self):
        events = parse_gc_log(UNIFIED)
        self.assertEqual(len(events), 3)
        self.assertEqual(events[-1].kind, "Full")
        self.assertEqual(events[-1].cause, "System.gc()")
        self.assertEqual(events[0].reclaimed_mb, 72.0)

    def test_datetime_prefix_ignored(self):
        line = (
            "[2026-01-01T10:00:00.000-0300][12.500s][info][gc] "
            "GC(9) Pause Young (Normal) (G1 Evacuation Pause) 45M->12M(256M) 12.345ms"
        )
        (event,) = parse_gc_log(line)
        self.assertEqual(event.timestamp_s, 12.5)
        self.assertEqual(event.pause_ms, 12.345)

    def test_gigabytes_unit(self):
        line = "[1.000s][info][gc] GC(0) Pause Young (Normal) 2G->1G(4G) 10.000ms"
        (event,) = parse_gc_log(line)
        self.assertEqual(event.heap_before_mb, 2048.0)
        self.assertEqual(event.heap_capacity_mb, 4096.0)


class ParseClassicTest(unittest.TestCase):
    def test_parallel_format(self):
        events = parse_gc_log(CLASSIC)
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0].kind, "GC")
        self.assertEqual(events[0].cause, "Allocation Failure")
        self.assertAlmostEqual(events[0].heap_before_mb, 64.0)
        self.assertAlmostEqual(events[0].pause_ms, 12.346, places=2)
        self.assertEqual(events[1].kind, "Full")
        self.assertEqual(events[1].timestamp_s, 92.733)
        self.assertIsNone(events[2].timestamp_s)
        self.assertEqual(events[2].cause, "System.gc()")

    def test_no_events_in_garbage(self):
        self.assertEqual(parse_gc_log("nada aqui\n[info] outra tag\n"), [])


class AnalysisTest(unittest.TestCase):
    def test_throughput_not_estimated_without_timestamps(self):
        events = parse_gc_log("[GC (Allocation Failure)  1024K->512K(4096K), 0.0100000 secs]\n")
        analysis = analyze_gc_log(events)
        self.assertIsNone(analysis["throughput_estimate"])
        self.assertIn("não estimado", analysis["throughput_note"])

    def test_percentile_nearest_rank(self):
        values = [float(i) for i in range(1, 101)]
        self.assertEqual(percentile(values, 50), 50.0)
        self.assertEqual(percentile(values, 95), 95.0)
        self.assertIsNone(percentile([], 95))

    def test_long_pause_threshold_configurable(self):
        events = parse_gc_log(UNIFIED)
        self.assertEqual(analyze_gc_log(events, long_pause_ms=600)["long_pause_count"], 1)
        self.assertEqual(analyze_gc_log(events, long_pause_ms=10)["long_pause_count"], 3)

    def test_heap_after_slope_positive(self):
        events = parse_gc_log((EXAMPLES / "gc.log").read_text(encoding="utf-8"))
        slope = analyze_gc_log(events)["heap"]["after_gc_slope_mb_per_min"]
        self.assertIsNotNone(slope)
        self.assertGreater(slope, 0)


if __name__ == "__main__":
    unittest.main()
