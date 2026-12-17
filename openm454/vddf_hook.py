"""A2 undervoltage qualifier for the watch profile. Loaded by log --hook."""
import math
import os
from decimal import Decimal

import numpy as np


class Monitor:
    """Latch the first qualified fall. Times are sample indices, never host time."""

    def __init__(self, level_v, low_us, post_s=1.0):
        if not (0 < level_v < 2.4 and 0.1 <= low_us <= 1_000_000 and 0 <= post_s <= 10):
            raise ValueError('Require 0 < threshold < 2400 mV, 0.1..1000000 us low and 0..10 s post')
        self.level_v, self.low_us, self.post_s = level_v, low_us, post_s
        self.seen = self.short = self.tail = 0
        self.armed = False
        self.fall = None

    def setup(self, info):
        self.rate = info['rate_hz']
        scale = info['scale']['A2']
        volts = (np.arange(256) - scale['zero_code']) * scale['volts_per_code'] * scale['probe']
        self.low = volts < self.level_v
        if not self.low.any() or self.low.all():
            raise ValueError('VDDF threshold outside the A2 input range')
        # Both endpoints must be low. At 10 MSa/s, 101 samples span 10 us.
        rate = Decimal(str(self.rate))
        self.intervals = math.ceil(rate * Decimal(str(self.low_us)) / 1_000_000)
        self.post = math.ceil(rate * Decimal(str(self.post_s)))

    def process(self, block):
        start = self.seen
        self.seen += block.n
        if self.fall is not None:
            if self.seen > self.stop_at:
                return dict(self.event(), stop=True)
            return None

        low = self.low[block.codes('A2')]
        if not self.armed:
            # Do not report an unplugged or already powered-down watch at startup.
            if low.all():
                return None
            self.armed = True
            low[:low.argmin()] = False

        if not low.any():
            self.short += int(self.tail > 0)
            self.tail = 0
            return None
        # End-exclusive runs, including a possible continuation of the last piece.
        edges = np.flatnonzero(low[1:] != low[:-1]) + 1
        if self.tail and not low[0]:
            self.short += 1
        if low[0]:
            edges = np.r_[-self.tail, edges]
        if low[-1]:
            edges = np.r_[edges, block.n]
        runs = edges.reshape(-1, 2)
        lengths = runs[:, 1] - runs[:, 0]
        hits = np.flatnonzero(lengths > self.intervals)
        if not hits.size:
            self.tail = int(lengths[-1]) if low[-1] else 0
            self.short += len(runs) - int(low[-1])
            return None
        first = int(hits[0])
        self.short += first
        self.fall = start + int(runs[first, 0])
        self.stop_at = self.fall + self.intervals + self.post
        return dict(self.event(), stop=self.seen > self.stop_at)

    def event(self):
        return dict(channel='A2', threshold_v=self.level_v, low_us=self.low_us,
                    fall_sample=self.fall, fall_s=self.fall / self.rate,
                    confirmed_sample=self.fall + self.intervals, short_pulses=self.short)

    def finish(self, summary):
        return dict(armed=self.armed, short_pulses=self.short,
                    event=self.event() if self.fall is not None else None,
                    post_complete=self.fall is not None and self.seen > self.stop_at)


def setup(info):
    global monitor
    monitor = Monitor(float(os.getenv('OPENM454_VDDF_MV', '580')) / 1000,
                      float(os.getenv('OPENM454_VDDF_US', '10')))
    monitor.setup(info)


def process(block):
    return monitor.process(block)


def finish(summary):
    return monitor.finish(summary)
