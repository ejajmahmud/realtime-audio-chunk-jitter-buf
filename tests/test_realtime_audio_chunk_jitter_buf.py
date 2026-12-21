import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from realtime_audio_chunk_jitter_buf import (
    AdaptiveJitterBuffer,
    AudioPacket,
    JitterBufferError,
    JitterConfig,
    simulate_jitter_buffer,
)
from realtime_audio_chunk_jitter_buf.cli import main as cli_main


class TestRealtimeAudioChunkJitterBuf(unittest.TestCase):
    def test_reorders_out_of_order_packets_and_flags_plc_for_missing(self):
        packets = [
            AudioPacket(0, timestamp_ms=0.0, arrival_ms=5.0),
            AudioPacket(2, timestamp_ms=40.0, arrival_ms=42.0),
            AudioPacket(1, timestamp_ms=20.0, arrival_ms=44.0),
            AudioPacket(4, timestamp_ms=80.0, arrival_ms=85.0),
        ]
        tel = simulate_jitter_buffer(packets, JitterConfig(frame_duration_ms=20, initial_depth_frames=2))
        self.assertEqual(tel.played_count, 4)
        self.assertEqual(tel.plc_count, 1)
        played_seqs = [e.expected_seq for e in tel.playout_events if e.status == "played"]
        self.assertEqual(played_seqs, [0, 1, 2, 4])

    def test_duplicate_late_and_overrun_handling(self):
        cfg = JitterConfig(frame_duration_ms=20, min_depth_frames=1, initial_depth_frames=1, max_depth_frames=2)
        buf = AdaptiveJitterBuffer(cfg)
        self.assertEqual(buf.push(AudioPacket(10, 0.0, 5.0)), "buffered")
        self.assertEqual(buf.push(AudioPacket(10, 0.0, 6.0)), "duplicate_dropped")
        self.assertEqual(buf.push(AudioPacket(11, 20.0, 25.0)), "buffered")
        self.assertEqual(buf.push(AudioPacket(12, 40.0, 45.0)), "buffered")
        self.assertEqual(buf.overrun_dropped_count, 1)
        ev = buf.pop_frame(50.0)
        self.assertEqual(ev.status, "played")
        self.assertEqual(buf.push(AudioPacket(9, 0.0, 55.0)), "late_dropped")

    def test_adaptive_depth_grows_on_jitter_and_shrinks_when_calm(self):
        cfg = JitterConfig(frame_duration_ms=20, min_depth_frames=1, initial_depth_frames=2, max_depth_frames=6, calm_ticks_to_shrink=3)
        buf = AdaptiveJitterBuffer(cfg)
        for i in range(5):
            jitter_offset = 180.0 if i % 2 == 1 else 10.0
            buf.push(AudioPacket(i, i * 20.0, i * 20.0 + jitter_offset))
        self.assertGreater(buf.telemetry().max_target_depth_frames, 2)
        for i in range(5):
            buf.pop_frame(200.0 + i * 20.0)
        for i in range(5, 14):
            buf.push(AudioPacket(i, i * 20.0, i * 20.0 + 10.0))
            buf.pop_frame(300.0 + (i - 5) * 20.0)
        self.assertLess(buf.telemetry().final_target_depth_frames, buf.telemetry().max_target_depth_frames)

    def test_invalid_config_or_packet_raises(self):
        with self.assertRaises(JitterBufferError):
            JitterConfig(min_depth_frames=4, initial_depth_frames=2)
        with self.assertRaises(JitterBufferError):
            AudioPacket(-1, 0.0, 0.0)

    def test_cli_demo_and_input(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--demo"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["played_count"], 5)
        self.assertEqual(out["plc_count"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "pkts.json"
            inp.write_text(
                json.dumps(
                    {
                        "packets": [
                            {"seq": 0, "timestamp_ms": 0, "arrival_ms": 5},
                            {"seq": 1, "timestamp_ms": 20, "arrival_ms": 25},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc2 = cli_main(["--input", str(inp)])
            self.assertEqual(rc2, 0)
            parsed = json.loads(out_buf.getvalue())
            self.assertEqual(parsed["played_count"], 2)


if __name__ == "__main__":
    unittest.main()
