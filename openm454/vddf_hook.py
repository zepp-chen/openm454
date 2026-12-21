"""Undervoltage qualifier for the watch profile. Loaded by log --hook."""
import math
import os
from decimal import Decimal

import numpy as np


MODES = ('duration', 'direct', 'points')


def required_points(rate, mode, low_us, points):
    """Duration covers sample intervals, whereas direct and points count samples."""
    if mode == 'direct':
        return 1
    if mode == 'points':
        if type(points) is not int or not 1 <= points <= int(rate):
            raise ValueError('连续点数须为 1 至 %d 的整数' % int(rate))
        return points
    if mode != 'duration' or not 0.1 <= low_us <= 1_000_000:
        raise ValueError('持续时间须在 0.1 至 1,000,000 µs 之间')
    return 1 + math.ceil(Decimal(str(rate)) * Decimal(str(low_us)) / 1_000_000)


class Monitor:
    """Latch the first qualified fall. Times are sample indices, never host time."""

    def __init__(self, level_v, low_us, post_s=1.0, *, mode='duration', points=2, rate=10_000_000, channel='A2'):
        self.channel = channel
        if not (0 < level_v < 2.4 and 0 <= post_s <= 10):
            raise ValueError('电压阈值须大于 0 且小于 2400 mV，触发后时长须在 0 至 10 秒之间')
        required_points(rate, mode, low_us, points)
        self.mode, self.points = mode, points
        self.level_v, self.low_us, self.post_s = level_v, low_us if mode == 'duration' else None, post_s
        self.seen = self.short = self.tail = self.longest = 0
        self.armed = False
        self.fall = None
        self.extending = False

    def setup(self, info):
        self.rate = info['rate_hz']
        if self.channel == 'D2':
            # Comparator has already quantized the D2 rail. Do not apply an analog
            # voltage conversion or read A2 (VDDRF) for digital qualification.
            self.low = np.array([True, False])
        else:
            scale = info['scale'][self.channel]
            volts = (np.arange(256) - scale['zero_code']) * scale['volts_per_code'] * scale['probe']
            self.low = volts < self.level_v
            if not self.low.any() or self.low.all():
                raise ValueError(f'VDDF threshold outside the {self.channel} input range')
        self.intervals = required_points(self.rate, self.mode, self.low_us, self.points) - 1
        self.post = math.ceil(Decimal(str(self.rate)) * Decimal(str(self.post_s)))
        self.next_report = self.rate

    def process(self, block):
        start = self.seen
        self.seen += block.n
        if self.fall is not None:
            if self.extending:
                low = self.low[block.codes(self.channel)]
                self.extending = bool(low.all())
                end = self.seen if self.extending else start + int(low.argmin())
                self.longest = max(self.longest, end - self.fall)
            if self.seen > self.stop_at:
                return dict(self.event(), stop=True)
            return None

        low = self.low[block.codes(self.channel)]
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
            self.longest = max(self.longest, int(lengths.max()))
            self.tail = int(lengths[-1]) if low[-1] else 0
            self.short += len(runs) - int(low[-1])
            return None
        first = int(hits[0])
        self.short += first
        self.fall = start + int(runs[first, 0])
        self.longest = int(lengths[first])
        self.extending = runs[first, 1] == block.n
        self.tail = 0
        self.stop_at = self.fall + self.intervals + self.post
        return dict(self.event(), stop=self.seen > self.stop_at)

    def event(self):
        return dict(channel=self.channel, threshold_v=self.level_v, low_us=self.low_us, mode=self.mode,
                    required_points=self.intervals + 1,
                    fall_sample=self.fall, fall_s=self.fall / self.rate,
                    confirmed_sample=self.fall + self.intervals, short_pulses=self.short)

    def stats(self):
        return dict(armed=self.armed, confirmed=self.fall is not None, mode=self.mode,
                    required_points=self.intervals + 1,
                    crossings=self.short + int(self.tail > 0 or self.fall is not None),
                    longest_points=self.longest, longest_us=max(0, self.longest - 1) * 1e6 / self.rate,
                    short_pulses=self.short)

    def finish(self, summary):
        return dict(**self.stats(),
                    event=self.event() if self.fall is not None else None,
                    post_complete=self.fall is not None and self.seen > self.stop_at)


def setup(info):
    global monitor
    monitor = Monitor(float(os.getenv('OPENM454_VDDF_MV', '580')) / 1000,
                      float(os.getenv('OPENM454_VDDF_US', '10')),
                      post_s=float(os.getenv('OPENM454_VDDF_POST', '1')),
                      rate=info['rate_hz'],
                      mode=os.getenv('OPENM454_VDDF_MODE', 'duration'),
                      points=int(os.getenv('OPENM454_VDDF_POINTS', '2')))
    monitor.setup(info)


def process(block):
    event = monitor.process(block)
    if monitor.seen >= monitor.next_report or event is not None:
        block.report_progress(monitor.stats())
        monitor.next_report = (monitor.seen // monitor.rate + 1) * monitor.rate
    return event


def finish(summary):
    return monitor.finish(summary)
