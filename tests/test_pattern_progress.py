"""Deterministic stage timings, detached from MIDI and real time."""

import asyncio
import io
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import patch

from digitakt import pattern_progress as progress


class TestProgress(TestCase):
    def test_timing_restarts_per_stage_and_finishes_at_last_object(self):
        events = []
        job = progress.Progress()
        with patch.object(progress, "monotonic", return_value=10.0) as clock, progress.listen(events.append):
            job.start("pcm", 3)
            self.assertIsNone(events[-1]["eta_seconds"])
            clock.return_value = 41.5
            job.advance("001 Block")
            self.assertEqual(events[-1]["eta_seconds"], 63)
            self.assertIn("1 мин 03 с", progress.format_event(events[-1]))
            self.assertIn("VIEW RAM, сэмпл 001 Block", progress.format_event(events[-1]))
            clock.return_value = 43.0
            job.advance("002 Test")
            self.assertEqual(events[-1]["eta_seconds"], 17)
            clock.return_value = 48.0
            job.advance("003 Test")
            self.assertEqual(events[-1]["eta_seconds"], 0)
            clock.return_value = 60.0
            job.start("write", 2)
            self.assertIsNone(events[-1]["eta_seconds"])
            clock.return_value = 65.5
            job.advance("A01")
            self.assertEqual(events[-1]["eta_seconds"], 6)
            self.assertIn("банк A, паттерн A01", progress.format_event(events[-1]))
            clock.return_value = 70.0
            self.assertEqual([s["elapsed_seconds"] for s in job.summary()], [38.0, 10.0])
            job.advance("A02")
            clock.return_value = 80.0
            self.assertEqual(job.summary(), [events[3], events[-1]])
            self.assertIn("этап завершён за 10 с", progress.format_event(events[-1]))

    def test_empty_stage_and_nested_listener_scope(self):
        outer, inner = [], []
        job = progress.Progress()
        with progress.listen(outer.append):
            job.start("preview", 1)
            with progress.listen(inner.append):
                job.advance("H16")
            job.start("check", 0)
        job.start("final", 0)
        self.assertEqual([e["stage"] for e in outer], ["preview", "check"])
        self.assertEqual(outer[-1]["eta_seconds"], 0)
        self.assertEqual(outer[-1]["elapsed_seconds"], 0)
        self.assertEqual(len(inner), 1)
        self.assertIn("банк H, паттерн H16", progress.format_event(inner[0]))
        self.assertEqual(job.summary()[-1]["stage"], "final")

    def test_broken_listener_does_not_change_results_or_write_stdout(self):
        def disconnected(event):
            event.clear()
            raise BrokenPipeError

        job = progress.Progress()
        with redirect_stdout(io.StringIO()) as output, progress.listen(disconnected):
            job.start("pcm", 1)
            job.advance("001 Test\n\x1b")
            summary = job.summary()
            self.assertEqual(summary[0]["done"], 1)
            self.assertNotIn("\n", progress.format_event(summary[0]))
            self.assertNotIn("\x1b", progress.format_event(summary[0]))
            summary[0].clear()
            self.assertEqual(job.summary()[0]["total"], 1)
        self.assertFalse(output.getvalue())

    def test_async_workers_have_independent_progress(self):
        def work(address):
            job = progress.Progress()
            job.start("final", 1)
            job.advance(address)

        async def collect(address):
            events = []
            with progress.listen(events.append):
                await asyncio.to_thread(work, address)
            return [e["label"] for e in events]

        async def execute():
            return await asyncio.gather(collect("A01"), collect("B03"))

        self.assertEqual(asyncio.run(execute()), [["", "A01"], ["", "B03"]])

    def test_bounds(self):
        job = progress.Progress()
        for stage, count in (("bad", 1), ("pcm", True), ("check", -1)):
            with self.assertRaises(ValueError):
                job.start(stage, count)
        with self.assertRaises(ValueError):
            job.advance("A01")
        job.start("final", 1)
        job.advance("A01")
        with self.assertRaises(ValueError):
            job.advance("A02")
