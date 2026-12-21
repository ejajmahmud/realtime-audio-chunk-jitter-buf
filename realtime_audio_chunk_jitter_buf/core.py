"""Adaptive PCM audio jitter buffer with RFC-3550 jitter tracking and PLC flagging."""
import heapq
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple


class JitterBufferError(ValueError):
    """Raised when jitter buffer configuration or audio packet metadata is invalid."""


@dataclass(frozen=True)
class JitterConfig:
    """Configuration bounds for adaptive PCM audio jitter buffering."""

    frame_duration_ms: int = 20
    min_depth_frames: int = 1
    initial_depth_frames: int = 2
    max_depth_frames: int = 10
    jitter_safety_multiplier: float = 2.0
    calm_ticks_to_shrink: int = 8

    def __post_init__(self) -> None:
        if self.frame_duration_ms <= 0:
            raise JitterBufferError("frame_duration_ms must be > 0")
        if self.min_depth_frames < 1:
            raise JitterBufferError("min_depth_frames must be >= 1")
        if not (self.min_depth_frames <= self.initial_depth_frames <= self.max_depth_frames):
            raise JitterBufferError("require min_depth_frames <= initial_depth_frames <= max_depth_frames")
        if self.jitter_safety_multiplier <= 0:
            raise JitterBufferError("jitter_safety_multiplier must be > 0")


@dataclass(frozen=True)
class AudioPacket:
    """Incoming PCM audio chunk packet."""

    seq: int
    timestamp_ms: float
    arrival_ms: float
    payload_bytes: int = 640

    def __post_init__(self) -> None:
        if self.seq < 0:
            raise JitterBufferError("seq must be >= 0")
        if self.arrival_ms < 0 or self.timestamp_ms < 0:
            raise JitterBufferError("timestamps must be >= 0")
        if self.payload_bytes <= 0:
            raise JitterBufferError("payload_bytes must be > 0")


@dataclass(frozen=True)
class PlayoutEvent:
    """Per-tick playout decision emitted by the jitter buffer."""

    tick_ms: float
    expected_seq: int
    status: str  # "played" | "plc_concealed" | "underrun_silence"
    target_depth_frames: int
    buffer_occupancy: int


@dataclass(frozen=True)
class JitterBufferTelemetry:
    """Aggregated telemetry from jitter buffer operation."""

    played_count: int
    plc_count: int
    underrun_count: int
    overrun_dropped_count: int
    late_dropped_count: int
    duplicate_dropped_count: int
    packet_loss_rate: float
    rfc3550_jitter_ms: float
    final_target_depth_frames: int
    max_target_depth_frames: int
    playout_events: Tuple[PlayoutEvent, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "played_count": self.played_count,
            "plc_count": self.plc_count,
            "underrun_count": self.underrun_count,
            "overrun_dropped_count": self.overrun_dropped_count,
            "late_dropped_count": self.late_dropped_count,
            "duplicate_dropped_count": self.duplicate_dropped_count,
            "packet_loss_rate": round(self.packet_loss_rate, 4),
            "rfc3550_jitter_ms": round(self.rfc3550_jitter_ms, 3),
            "final_target_depth_frames": self.final_target_depth_frames,
            "max_target_depth_frames": self.max_target_depth_frames,
            "playout_events": [
                {
                    "tick_ms": round(e.tick_ms, 2),
                    "expected_seq": e.expected_seq,
                    "status": e.status,
                    "target_depth_frames": e.target_depth_frames,
                    "buffer_occupancy": e.buffer_occupancy,
                }
                for e in self.playout_events
            ],
        }


def packets_from_dicts(items: Sequence[Dict[str, Any]]) -> List[AudioPacket]:
    """Convert JSON-compatible dicts into AudioPacket instances."""
    out: List[AudioPacket] = []
    for item in items:
        out.append(
            AudioPacket(
                seq=int(item["seq"]),
                timestamp_ms=float(item["timestamp_ms"]),
                arrival_ms=float(item["arrival_ms"]),
                payload_bytes=int(item.get("payload_bytes", 640)),
            )
        )
    return out


class AdaptiveJitterBuffer:
    """Stateful adaptive PCM jitter buffer supporting push/pop and telemetry."""

    def __init__(self, config: Optional[JitterConfig] = None) -> None:
        self.config = config or JitterConfig()
        self._heap: List[Tuple[int, AudioPacket]] = []
        self._buffered_seqs: Dict[int, AudioPacket] = {}
        self._next_play_seq: Optional[int] = None
        self._prev_transit: Optional[float] = None
        self._jitter_ms: float = 0.0
        self._target_depth: int = self.config.initial_depth_frames
        self._max_target_seen: int = self._target_depth
        self._calm_streak: int = 0

        self.played_count: int = 0
        self.plc_count: int = 0
        self.underrun_count: int = 0
        self.overrun_dropped_count: int = 0
        self.late_dropped_count: int = 0
        self.duplicate_dropped_count: int = 0
        self.events: List[PlayoutEvent] = []

    def push(self, pkt: AudioPacket) -> str:
        """Ingest an incoming PCM packet, updating jitter and enforcing bounds."""
        if self._next_play_seq is not None and pkt.seq < self._next_play_seq:
            self.late_dropped_count += 1
            return "late_dropped"
        if pkt.seq in self._buffered_seqs:
            self.duplicate_dropped_count += 1
            return "duplicate_dropped"

        transit = pkt.arrival_ms - pkt.timestamp_ms
        if self._prev_transit is not None:
            d = abs(transit - self._prev_transit)
            self._jitter_ms += (d - self._jitter_ms) / 16.0
        self._prev_transit = transit

        desired_depth = max(
            self.config.min_depth_frames,
            min(
                self.config.max_depth_frames,
                int(round((self._jitter_ms * self.config.jitter_safety_multiplier) / self.config.frame_duration_ms)) + 1,
            ),
        )
        if desired_depth > self._target_depth:
            self._target_depth = desired_depth
            self._max_target_seen = max(self._max_target_seen, self._target_depth)
            self._calm_streak = 0

        if len(self._buffered_seqs) >= self.config.max_depth_frames:
            # Evict oldest buffered packet to prevent unbounded memory growth
            while self._heap:
                oldest_seq, _ = heapq.heappop(self._heap)
                if oldest_seq in self._buffered_seqs:
                    del self._buffered_seqs[oldest_seq]
                    self.overrun_dropped_count += 1
                    if self._next_play_seq is not None and oldest_seq >= self._next_play_seq:
                        self._next_play_seq = oldest_seq + 1
                    break

        self._buffered_seqs[pkt.seq] = pkt
        heapq.heappush(self._heap, (pkt.seq, pkt))
        if self._next_play_seq is None:
            self._next_play_seq = pkt.seq
        return "buffered"

    def pop_frame(self, tick_ms: float) -> Optional[PlayoutEvent]:
        """Advance playout by one frame tick, emitting played/PLC/underrun status."""
        if self._next_play_seq is None:
            return None

        seq = self._next_play_seq
        if seq in self._buffered_seqs:
            del self._buffered_seqs[seq]
            self._next_play_seq = seq + 1
            self.played_count += 1
            self._calm_streak += 1
            if (
                self._calm_streak >= self.config.calm_ticks_to_shrink
                and self._target_depth > self.config.min_depth_frames
            ):
                self._target_depth -= 1
                self._calm_streak = 0
            ev = PlayoutEvent(
                tick_ms=tick_ms,
                expected_seq=seq,
                status="played",
                target_depth_frames=self._target_depth,
                buffer_occupancy=len(self._buffered_seqs),
            )
            self.events.append(ev)
            return ev

        # Check if future packets exist (meaning seq was lost or delayed past playout)
        has_future = any(s > seq for s in self._buffered_seqs)
        self._calm_streak = 0
        if has_future:
            self._next_play_seq = seq + 1
            self.plc_count += 1
            self._target_depth = min(self.config.max_depth_frames, self._target_depth + 1)
            self._max_target_seen = max(self._max_target_seen, self._target_depth)
            ev = PlayoutEvent(
                tick_ms=tick_ms,
                expected_seq=seq,
                status="plc_concealed",
                target_depth_frames=self._target_depth,
                buffer_occupancy=len(self._buffered_seqs),
            )
            self.events.append(ev)
            return ev

        self.underrun_count += 1
        self._target_depth = min(self.config.max_depth_frames, self._target_depth + 1)
        self._max_target_seen = max(self._max_target_seen, self._target_depth)
        ev = PlayoutEvent(
            tick_ms=tick_ms,
            expected_seq=seq,
            status="underrun_silence",
            target_depth_frames=self._target_depth,
            buffer_occupancy=len(self._buffered_seqs),
        )
        self.events.append(ev)
        return ev

    def telemetry(self) -> JitterBufferTelemetry:
        total_attempts = self.played_count + self.plc_count + self.late_dropped_count
        loss_rate = (
            (self.plc_count + self.late_dropped_count) / float(total_attempts)
            if total_attempts > 0
            else 0.0
        )
        return JitterBufferTelemetry(
            played_count=self.played_count,
            plc_count=self.plc_count,
            underrun_count=self.underrun_count,
            overrun_dropped_count=self.overrun_dropped_count,
            late_dropped_count=self.late_dropped_count,
            duplicate_dropped_count=self.duplicate_dropped_count,
            packet_loss_rate=loss_rate,
            rfc3550_jitter_ms=self._jitter_ms,
            final_target_depth_frames=self._target_depth,
            max_target_depth_frames=self._max_target_seen,
            playout_events=tuple(self.events),
        )


def simulate_jitter_buffer(
    packets: Sequence[AudioPacket],
    config: Optional[JitterConfig] = None,
) -> JitterBufferTelemetry:
    """Simulate real-time arrival and adaptive playout ticks over a packet trace."""
    cfg = config or JitterConfig()
    buf = AdaptiveJitterBuffer(cfg)
    if not packets:
        return buf.telemetry()

    ordered_by_arrival = sorted(packets, key=lambda p: (p.arrival_ms, p.seq))
    first_arrival = ordered_by_arrival[0].arrival_ms
    playout_start = first_arrival + (cfg.initial_depth_frames * cfg.frame_duration_ms)
    max_seq = max(p.seq for p in packets)
    min_seq = min(p.seq for p in packets)
    total_frames = (max_seq - min_seq) + 1
    end_tick = playout_start + (total_frames + 1) * cfg.frame_duration_ms

    pkt_idx = 0
    tick = playout_start
    while tick <= end_tick and (pkt_idx < len(ordered_by_arrival) or buf._buffered_seqs):
        while pkt_idx < len(ordered_by_arrival) and ordered_by_arrival[pkt_idx].arrival_ms <= tick:
            buf.push(ordered_by_arrival[pkt_idx])
            pkt_idx += 1
        if buf._buffered_seqs or pkt_idx < len(ordered_by_arrival):
            buf.pop_frame(tick)
        tick += cfg.frame_duration_ms

    return buf.telemetry()
