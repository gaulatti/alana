"""Timecode recovered from rendered pixels, not a transport-ready timestamp.

The layout mirrors source.html: 64 cells of 8 px (16 sync bits, then 48 bits of
UTC milliseconds) drawn white for 1 and black for 0 across the top of the frame.
The observer reads a 24 px grayscale band and samples each cell centre.

The beacon spans 512 of the 640 source pixels. The rest is headroom for a frame
shifted on its way to the receiver: with no window manager, a kiosk Chromium
opens at +10,+10 on its Xvfb, so Alana's capture of the source page (and the
LiveKit receiver page) arrives shifted right and down. A reader given ``shift``
finds the sync word anywhere in that headroom instead of at a fixed column.
"""
import math

SYNC = 0xA55A
BITS = 64
CELL = 8
BAND = 24
ROW = 16
SPAN = BITS * CELL
STAMP_MASK = (1 << 48) - 1


ROWS = (ROW, 20, 12, 8, 4)
SYNC_BITS = [(SYNC >> (15 - bit)) & 1 for bit in range(16)]


def _sync_at(frame, base, x):
    for bit, expected in enumerate(SYNC_BITS):
        if (frame[base + x + bit * CELL + CELL // 2] >= 128) != expected:
            return False
    return True


def beacon(frame, width, x=0, shift=0):
    """Decode 16 sync bits + 48 UTC-ms bits from a grayscale framebuffer band.

    With ``shift`` > 0 the beacon may start anywhere from ``x`` to ``x + shift``
    and on any of ``ROWS``; the column decoded is the centre of the run of
    columns where the sync word matches, so a blurred cell edge is not sampled.
    """
    if len(frame) != width * BAND or x < 0 or shift < 0 or x + SPAN > width:
        return None
    last = min(x + shift, width - SPAN)
    for row in (ROWS if shift else (ROW,)):
        base = row * width
        matches = [start for start in range(x, last + 1) if _sync_at(frame, base, start)]
        if not matches:
            continue
        start = matches[len(matches) // 2]
        word = 0
        for bit in range(BITS):
            word = (word << 1) | (frame[base + start + bit * CELL + CELL // 2] >= 128)
        return word & STAMP_MASK
    return None


def render(stamp, width, x=0, frame=None):
    """Draw the beacon for ``stamp`` into a grayscale band, as source.html does."""
    if isinstance(stamp, bool) or not isinstance(stamp, int) or not 0 <= stamp <= STAMP_MASK:
        raise ValueError('Beacon stamp must be a 48-bit integer of UTC milliseconds')
    if x < 0 or x + SPAN > width:
        raise ValueError('Beacon must fit inside the band')
    frame = bytearray(width * BAND) if frame is None else frame
    word = (SYNC << 48) | stamp
    for bit in range(BITS):
        cell = bytes([255 if word & (1 << (BITS - 1 - bit)) else 0]) * CELL
        for row in range(BAND):
            start = row * width + x + bit * CELL
            frame[start:start + CELL] = cell
    return frame


class Samples:
    """Per-receiver samples: one per newly displayed source stamp, never per observed frame."""

    LIMIT_MS = 60_000

    def __init__(self, names, seen=None):
        self.names = list(names)
        self.seen = {name: (seen or {}).get(name) for name in self.names}
        self.values = {name: [] for name in self.names}
        self.invalid = {name: 0 for name in self.names}

    def add(self, name, stamp, received, measure=True):
        """Record a newly displayed stamp; a repeated or older frame is not a sample."""
        last = self.seen[name]
        if last is not None and stamp <= last:
            return False
        self.seen[name] = stamp
        if measure:
            latency = received - stamp
            if 0 <= latency < self.LIMIT_MS:
                self.values[name].append(latency)
            else:
                self.invalid[name] += 1
        return True

    def rows(self, outputs, minimum, cpu):
        """Summarize every receiver, failing closed when any is short or saw a bad clock."""
        rows = []
        for name in self.names:
            if len(self.values[name]) < minimum or self.invalid[name]:
                # Counts only: no timestamps, URLs or credentials.
                raise RuntimeError(
                    'Insufficient or invalid rendered timecode samples, ' + ', '.join(
                        f'{n} valid={len(self.values[n])} needed={minimum:g} invalid={self.invalid[n]}'
                        for n in self.names))
            rows.append({'outputs': outputs, 'receiver': name, 'samples': len(self.values[name]),
                         **summarize(self.values[name]), 'sender_cpu_percent': cpu})
        return rows


def summarize(values):
    """Nearest-rank percentiles; no synthesized samples or empty defaults."""
    if not values or any(not math.isfinite(x) or x < 0 for x in values):
        raise ValueError('Latency samples must be finite, nonnegative and nonempty')
    ordered = sorted(values)
    return {f'p{p}_ms': ordered[math.ceil(len(ordered) * p / 100) - 1]
            for p in (50, 95, 99)}
