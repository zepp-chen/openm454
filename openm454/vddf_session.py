"""Supervise independent VDDF log processes. No data or qualifier state crosses a gap."""
from datetime import datetime
import json
from pathlib import Path
import threading
import time
import zipfile

from . import cli

DELAYS = (2, 5, 10)
STALL = 'data transfer ended with status STALL'


def _now():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


def _saved(doc):
    """Require both a closed waveform and a successful sidecar write before retrying."""
    path = doc.get('files', {}).get('npz')
    if not path or doc.get('metadata_error'):
        return False
    try:
        with zipfile.ZipFile(path) as z:
            return (Path(path).with_suffix('.json').is_file() and
                    z.getinfo('analog_A2.npy').file_size > 0 and 'meta.npy' in z.namelist())
    except (OSError, KeyError, zipfile.BadZipFile):
        return False


def _wait(cancel, delay):
    deadline = time.monotonic() + delay
    while not cancel.is_set() and not cli.stop_requested():
        left = deadline - time.monotonic()
        if left <= 0:
            return True
        cancel.wait(min(0.1, left))
    return False


class Session:
    def __init__(self, folder, retries, emit, cancel=None):
        self.emit = emit
        self.cancel = cancel or threading.Event()
        self.limit = retries
        self.attempt = self.resumed = 0
        self.gap_s = self.total_gap_s = 0.0
        self.previous_end = None
        self.failed_log = None
        self.path = Path(folder) / (datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '_vddf.jsonl')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=False)

    def stats(self):
        return dict(journal=self.path.name, retry=self.attempt, limit=self.limit,
                    resumed=self.resumed, gap_estimate_s=round(self.gap_s, 3),
                    total_gap_estimate_s=round(self.total_gap_s, 3))

    def note(self, state, **details):
        row = dict(time=_now(), state=state, **self.stats(), **details)
        # An I/O error must not strand a child blocked on its stdout pipe.
        try:
            with self.path.open('a', encoding='utf-8') as f:
                f.write(json.dumps(row, ensure_ascii=False) + '\n')
        except OSError as exc:
            self.failed_log = str(exc)
            row['journal_error'] = self.failed_log
        self.emit({'session': row})

    def observe(self, doc):
        if doc.get('event') is not None:
            self.triggered = True
        if 'A2' in doc:
            now = time.monotonic()
            signal_s = doc['t_signal_s']
            if self.previous_end is not None:
                # Approximate the first received sample time from the first statistics line.
                self.gap_s = max(0.0, now - signal_s - self.previous_end)
                self.total_gap_s += self.gap_s
                self.previous_end = None
                self.resumed += 1
                self.note('resumed')
            self.progress = (now, signal_s)
        if 'files' in doc or 'error' in doc:
            doc['vddf_session'] = self.stats()
            self.final = doc

    def run(self, once):
        while True:
            if self.cancel.is_set() or (self.attempt and cli.stop_requested()):
                self.note('cancelled')
                return 0
            self.final, self.triggered, self.progress = {}, False, None
            self.note('opening')
            if self.failed_log:
                raise OSError(self.failed_log)
            code = once(self)
            doc = self.final
            error = doc.get('error') or {}
            hook = doc.get('hook') or {}
            result = hook.get('result') or {}
            files = doc.get('files') or {}
            reason = doc.get('acq', {}).get('stop_reason')
            triggered = bool(self.triggered or result.get('event') is not None or hook.get('events')
                             or hook.get('last_event') or hook.get('stopped_run'))
            stalled = error.get('code') == 'DEVICE_ERROR' and error.get('message') == STALL
            self.note('stall' if stalled else 'finished', file=files.get('npz'), triggered=triggered,
                      stop_reason=reason, error=error or None, exit_code=code,
                      metadata_error=doc.get('metadata_error'))
            if not stalled or not code or triggered or reason or self.failed_log:
                return code
            if self.cancel.is_set() or cli.stop_requested():
                self.note('cancelled')
                return 0
            if self.attempt >= self.limit:
                self.note('limit')
                return code
            if ('event' not in result or hook.get('finish_error') or not _saved(doc)
                    or self.progress is None):
                self.note('unverified')
                return code
            last, t_signal = self.progress
            end_s = files.get('t0_s', 0) + files.get('kept_s', 0)
            self.previous_end = last + max(0, end_s - t_signal)
            delay = DELAYS[min(self.attempt, len(DELAYS) - 1)]
            self.note('waiting', delay_s=delay, file=files['npz'])
            if self.failed_log:
                return code
            if not _wait(self.cancel, delay):
                self.note('cancelled')
                return 0
            self.attempt += 1
