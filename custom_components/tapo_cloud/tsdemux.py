"""Demux Tapo SD playback transport streams.

The recorded stream the camera serves for SD playback is not plain
MPEG-TS elementary stream data:

* every PES payload begins with a ``00 00 00 01`` marker inserted by the
  camera at the PES boundary.  When a payload happens to start on a NAL
  boundary the marker doubles as that NAL's start code; otherwise it sits
  *inside* a NAL and has to be removed again before decoding.
* video frames are framed as length prefixed NAL units: ``00 00 <len16>``
  followed by exactly ``len16`` bytes of NAL.  The periodic key frames
  arrive in plain Annex-B form instead (``00 00 00 01`` plus SPS/PPS/IDR).
* G.711 u-law audio at 16 kHz is interleaved between the video records in
  ``AUDIO_CHUNK`` sized pieces.

Records are recovered by looking for length prefixes whose NAL payload is
both syntactically valid and free of the unescaped ``00 00 0x`` sequences
that emulation prevention guarantees never appear inside a real NAL, then
chaining them so no candidate is skipped between two accepted records.

:py:meth:`TapoTsDemuxer.demux` puts the video back together as Annex-B and
returns the audio as raw u-law bytes.
"""

from __future__ import annotations

import bisect

AUDIO_CHUNK = 960
_PREFIX = b"\x00\x00\x00\x01"

# NAL types this firmware emits: slice, IDR, SEI, SPS, PPS, AUD, filler.
_NAL_TYPES = (1, 5, 6, 7, 8, 9, 12)

# Non-VCL NALs (SPS/PPS/SEI/AUD/filler) are small control records; a
# multi-kilobyte "SPS" is a false positive found inside slice bytes.
_MAX_CONTROL_NAL = 4096
_MAX_SEI_NAL = 65535

# Emulation prevention escapes these, so they can never occur inside a
# stored NAL.  Their presence means we are looking at framing, not data.
_FORBIDDEN = (b"\x00\x00\x00", b"\x00\x00\x01", b"\x00\x00\x02")

# Mean adjacent u-law sample delta: ~4-800 for audio, ~9800 for video.
_VIDEO_SMOOTH_MIN = 2000.0
_SMOOTH_SAMPLE = 4000
_SMOOTH_MIN_LEN = 128


def _valid_hdr(b: int) -> bool:
    """H.264 NAL header sanity: no forbidden bit and a known type."""
    nal_type = b & 0x1F
    nal_ref_idc = (b >> 5) & 3
    if (b & 0x80) != 0 or nal_type not in _NAL_TYPES:
        return False
    # SPS/PPS/IDR/AUD must carry a non-zero nal_ref_idc.
    if nal_type in (5, 7, 8, 9) and nal_ref_idc == 0:
        return False
    return True


def _plausible_nal_size(nal_type: int, size: int) -> bool:
    """Reject impossible control-NAL sizes that indicate a false boundary."""
    if nal_type in (7, 8, 9, 12):  # SPS, PPS, AUD, filler
        return size <= _MAX_CONTROL_NAL
    if nal_type == 6:  # SEI
        return size <= _MAX_SEI_NAL
    return True


def _ulaw_smooth(data: bytes) -> float:
    """Mean adjacent-sample delta after u-law decode. Audio ~4, video ~9000."""
    if len(data) < 2:
        return 0.0
    n = min(len(data), _SMOOTH_SAMPLE)
    total = 0
    prev = None
    for i in range(n):
        u = (~data[i]) & 0xFF
        sign = u & 0x80
        exp = (u >> 4) & 7
        man = u & 15
        smp = ((man << 3) + 0x84) << exp
        smp -= 0x84
        if sign:
            smp = -smp
        if prev is not None:
            total += abs(smp - prev)
        prev = smp
    return total / max(n - 1, 1)


class TapoTsDemuxer:
    """Turn a Tapo playback transport stream into video NALs and audio."""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self._pusi: list[bool] = []

    def add_ts(self, data: bytes) -> None:
        """Feed raw MPEG-TS bytes (any number of 188 byte packets)."""
        for i in range(0, len(data) - 187, 188):
            pkt = data[i:i + 188]
            if pkt[0] != 0x47:
                continue
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            if pid != 68:
                continue
            afc = (pkt[3] >> 4) & 3
            off = 4
            if afc in (2, 3):
                off += 1 + pkt[4]
            self._chunks.append(pkt[off:])
            self._pusi.append(bool(pkt[1] & 0x40))

    def demux(self) -> tuple[bytes, bytes]:
        """Return ``(annex_b_video, raw_ulaw_audio)``."""
        wire, pes_starts = self._wire()
        lw = len(wire)
        if lw < 16:
            return b"", b""

        # The camera writes a 00 00 00 01 marker at every PES payload
        # start.  Keep a parallel stream with those markers removed: NAL
        # payloads are stored with emulation prevention, so a marker left
        # inside a NAL would look like forbidden framing bytes.
        clean_bytes = bytearray()
        index = [0] * (lw + 1)
        i = 0
        while i < lw:
            if i in pes_starts and wire[i:i + 4] == _PREFIX:
                for k in range(4):
                    index[i + k] = len(clean_bytes)
                i += 4
                continue
            index[i] = len(clean_bytes)
            clean_bytes.append(wire[i])
            i += 1
        index[lw] = len(clean_bytes)
        clean_bytes = bytes(clean_bytes)

        def payload(start: int, end: int) -> bytes:
            return clean_bytes[index[start]:index[end]]

        def framed(start: int, end: int) -> bool:
            """True when [start, end) is one self contained NAL."""
            seg = payload(start, end)
            if any(tok in seg for tok in _FORBIDDEN):
                return False
            if len(seg) < _SMOOTH_MIN_LEN:
                return True
            return _ulaw_smooth(seg) >= _VIDEO_SMOOTH_MIN

        def rec_end(pos: int) -> int:
            """End of a length prefixed record, or -1."""
            if pos + 6 > lw or wire[pos:pos + 2] != b"\x00\x00":
                return -1
            size = int.from_bytes(wire[pos + 2:pos + 4], "big")
            if not 2 <= size <= 60000 or pos + 4 + size > lw:
                return -1
            hdr = wire[pos + 4]
            if not _valid_hdr(hdr):
                return -1
            if not _plausible_nal_size(hdr & 0x1F, size):
                return -1
            if not framed(pos + 4, pos + 4 + size):
                return -1
            return pos + 4 + size

        def is_annexb(pos: int) -> bool:
            return (
                pos in pes_starts
                and wire[pos:pos + 4] == _PREFIX
                and pos + 4 < lw
                and _valid_hdr(wire[pos + 4])
            )

        # Candidate record starts, in wire order.
        starts: list[int] = []
        ends: list[int] = []
        for pos in range(lw - 6):
            end = rec_end(pos)
            if end > 0:
                starts.append(pos)
                ends.append(end)
            elif is_annexb(pos):
                starts.append(pos)
                ends.append(-1)
        if not starts:
            return b"", b""

        # An Annex-B record's length is unknown; it runs up to the next
        # record start.
        known = set(starts)
        for k, end in enumerate(ends):
            if end < 0:
                pos = starts[k] + 4
                while pos < lw and pos not in known:
                    pos += 1
                ends[k] = pos

        # Longest non overlapping chain.  A record is only reachable from
        # the next one when nothing else is claimed in between, which keeps
        # false positives found in the audio from splitting real NALs.
        count = len(starts)
        best = [0] * count
        after = [-1] * count
        for k in range(count - 1, -1, -1):
            span = ends[k] - starts[k]
            best[k] = span
            j = bisect.bisect_left(starts, ends[k])
            while j < count:
                if starts[j] < ends[k] or bisect.bisect_left(starts, ends[k]) < j:
                    j += 1
                    continue
                if best[k] < span + best[j]:
                    best[k] = span + best[j]
                    after[k] = j
                j += 1

        k = max(range(count), key=lambda n: best[n])
        chain: list[int] = []
        while k >= 0:
            chain.append(k)
            k = after[k]

        video = bytearray()
        audio = bytearray()
        cursor = 0
        for k in chain:
            if starts[k] > cursor:
                audio += payload(cursor, starts[k])
            video += _PREFIX + payload(starts[k] + 4, ends[k])
            cursor = ends[k]
        if lw > cursor:
            audio += payload(cursor, lw)
        return bytes(video), bytes(audio)

    def _wire(self) -> tuple[bytes, set[int]]:
        """Concatenated PES payloads plus the offsets they start at."""
        wire = bytearray()
        starts: set[int] = set()
        for chunk, pusi in zip(self._chunks, self._pusi):
            if not pusi:
                wire += chunk
                continue
            if chunk[:3] == b"\x00\x00\x01":
                starts.add(len(wire))
                wire += chunk[9 + chunk[8]:]
            else:
                starts.add(len(wire))
                wire += chunk
        return bytes(wire), starts
