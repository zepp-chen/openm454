"""Acquisition engine: run one register-programmed capture and collect the raw stream.

Mirrors DSWave 1.2.1 (UsbDevice_TransferThread 0x33f950, UsbBsp3x Setup/Start/StopAcquire and the UsbTransfer
callbacks; RVAs refer to DSWave.exe 1.2.1):

  1. >= 100 ms after the previous run and after the last register write: setup program
     (W 0x01=0, settle, MSO writes ..., W 0x00 MODE, W 0xF9=0)
  2. submit EP 0x86 reads: one 4096-byte head transfer + N data transfers (no timeout); wait 50 ms
  3. start: W SYNC=sync, W ACTION=0, W CTRL=1; settle.  From the moment W CTRL=1 is sent until the stop handshake is
     done every register access sits inside an EP 0x84 handshake (Transport.running / handshake / handshake_writes)
  4. collect: data transfers are resubmitted from their callback for the WHOLE run, also after the record is
     complete, because the device keeps streaming zero padding until it is stopped.  While the head has not
     arrived the progress register is polled like DSWave (handshake + R 0x02, every ~15 ms from 100 ms on)
  5. normal stop: handshake{W CTRL=0, W ACTION=8}; stop resubmitting; cancel every transfer and wait until all
     are back; W CTRL=0, 1 ms, W ACTION=4
     error stop (failed handshake or control transfer, bad head, transfer error, zero-length transfer,
     resubmit failure): nothing more is sent to the device; cancel, wait, mark the session failed and raise
     DEVICE_ERROR.  As in DSWave's transfer thread, a completed record or an abort is handled before an error that
     arrived with it: such an error gets the normal stop handshake and drain, but not the final writes.

Linux charges every submitted EP 0x86 read against the kernel usbfs buffer (usbfs_memory_mb, 16 MiB by default, 0
= no limit, shared by every USB program): its full length plus the URB bookkeeping and one scatterlist entry per 16 KiB
(devio.c). When the geometry's queue (cap.transfers_wanted) does not fit, the engine queues as many reads as do
(cap.transfers), as long as that is at least 4 reads, or at least 2 reads that hold 4 MiB (4 of a capture's ~1 MiB, 3
of ~2 MB, 2-3 of a live stream's 4-10 MB); below that the capture is refused before the setup program (USB_NO_MEM,
the message names the minimum and the full queue with the usbfs_memory_mb each needs). A libusb NO_MEM at submit
(another program holds part of the buffer) keeps the reads already queued when they reach that floor (nothing is
started yet), otherwise cancels them and raises USB_NO_MEM. A NO_MEM on a resubmit during the run is an error stop like any transfer error
(DEVICE_ERROR: the scope is left running and the next open stops it), with the usbfs hint. DSWave runs on Windows,
where the USB stack has no such limit: there the depth is the geometry's and nothing of this applies.

Ctrl+C (SIGINT) during a run only requests the normal stop; KeyboardInterrupt is raised after the device has
been stopped. Exceptions inside the libusb callback become an error stop instead of being lost. Exceptions from the
caller's on_chunk / stop_flag are not device failures: the run is stopped normally and the exception re-raised.

DSWave's "1 ms" sleeps last ~15 ms on the Windows timer tick (recorded 14-31 ms), so the settle times below use
15 ms to stay inside the recorded envelope.
"""
import collections
import signal
import struct
import threading
import time

import usb1

from . import regs
from .errors import DscopeError
from .transport import HINT_REOPEN, HINT_USBFS, usbfs_memory_mb

HEAD_BYTES = 4096
MIB = 1024 * 1024
MIN_TRANSFERS = 4                 # fewer queued ~1 MiB reads starve the pipe on a slow host (as the readout probe)
MIN_QUEUED_BYTES = 4 * MIB        # ... or fewer, larger reads that hold this much (never fewer than 2)
URB_OVERHEAD = 512                # devio.c charges sizeof(struct async) + sizeof(struct urb) (~300 B) per read
SG_ENTRY = 40                     # ... and one struct scatterlist (32 B on x86-64) per 16 KiB of a longer read
USB_SG = 16384                    # USB_SG_SIZE
CTRL_RESERVE = 2048               # one control transfer or EP 0x84 read in flight (wLength + ~300 B)
LIVE_READ = 2 * MIB               # larger reads only come from a live stream above ~100 MB/s (20 ms each)
HEAD_MAGIC = b'\x55\x55\x55\x55'
EP_DATA = 0x86
GAP_BETWEEN_RUNS = 0.100       # FUN_14033f270: 100 ms before every run
QUIET_AFTER_STOP = 0.100       # ... and no register access for 100 ms after a stop (Transport.hold). This one is
                               # held after a run that had a head (forced or triggered); OPENM454_TIMING `quiet` may
                               # shorten it down to timing.MIN['quiet']
QUIET_AFTER_UNTRIGGERED_STOP = 0.100   # ... after a run that may have ended with the device still waiting for a
                               # trigger (no head, or any repeat run): always the traced 100 ms,
                               # never part of a profile. Writes sent within ~10 ms of such a stop were dropped on
                               # hardware (docs/PROTOCOL.md section 7, item 7)
SETUP_SETTLE = 0.015           # SetupAcquire: "1 ms" after W CTRL=0 (recorded 14-31 ms)
SUBMIT_TO_START = 0.050        # TransferThread: 50 ms between submitting and the start writes
START_SETTLE = 0.015           # StartAcquire: "1 ms" after W CTRL=1 (first EP 0x84 read >= 14.7 ms later)
FINAL_GAP = 0.001              # ForceAcquire: W CTRL=0, 1 ms, W ACTION=4 (recorded 1.6-29 ms)
POLL_AFTER = 0.100             # progress polling starts 100 ms after the start writes
POLL_EVERY = 0.015
DRAIN_TIMEOUT = 2.0            # cancelled transfers must be back within this time
MAX_EVENTS_PER_PASS = 32       # events handled between two checks of abort / stop_flag / deadlines


_STATUS = {usb1.TRANSFER_COMPLETED: 'COMPLETED', usb1.TRANSFER_ERROR: 'ERROR', usb1.TRANSFER_TIMED_OUT: 'TIMED_OUT',
           usb1.TRANSFER_CANCELLED: 'CANCELLED', usb1.TRANSFER_STALL: 'STALL', usb1.TRANSFER_NO_DEVICE: 'NO_DEVICE',
           usb1.TRANSFER_OVERFLOW: 'OVERFLOW'}


def _charge(nbytes):
    """What devio.c charges one EP 0x86 read against usbfs: the buffer, the URB bookkeeping and, past 16 KiB, one
    scatterlist entry per 16 KiB (libusb submits each read as one URB on scatter-gather hosts: xHCI, EHCI)."""
    sgs = -(-nbytes // USB_SG)
    return nbytes + URB_OVERHEAD + (SG_ENTRY * sgs if sgs > 1 else 0)


def _queued_bytes(pkt_bytes, n_transfers):
    """What a run has charged at once: the head read, every data read and one control transfer in flight."""
    return _charge(HEAD_BYTES) + n_transfers * _charge(pkt_bytes) + CTRL_RESERVE


def _min_transfers(pkt_bytes):
    """The smallest queue a lowered depth may use: MIN_QUEUED_BYTES in at least 2 reads, never more than
    MIN_TRANSFERS reads (4 of a capture's ~1 MiB, 3 of ~2 MB, 2 of a live stream's 4-10 MB = 40 ms of data)."""
    return min(MIN_TRANSFERS, max(2, -(-MIN_QUEUED_BYTES // pkt_bytes)))


def _transfers_for(limit_mb, pkt_bytes, want):
    """How many EP 0x86 reads to queue. Only a usbfs budget that cannot hold `want` changes the answer: then as many
    as fit, never fewer than _min_transfers(). -> None when not even that fits: the caller refuses the run.

    The floor is not cosmetic: it keeps a slow host from starving the pipe with one outstanding read, and
    logger.measure_readout() already raises the queue to 4 for its small-packet probe. Measured 2026-11-13 (DSCope
    M454, 12 ch, 1 MiB reads): a bench-limited queue of 4 reads reaches the same 204 MB/s as 16, and N=2 reaches it
    too, so lowering the depth costs nothing that this host can see."""
    if not limit_mb:                         # no usbfs (Windows, macOS) or 0 = no limit: nothing to adapt
        return want
    n = (limit_mb * MIB - _charge(HEAD_BYTES) - CTRL_RESERVE) // _charge(pkt_bytes)
    if n >= want:
        return want
    return int(n) if n >= _min_transfers(pkt_bytes) else None


def _queue(pkt_bytes, n):
    b = _queued_bytes(pkt_bytes, n)
    return '%d x %d B + a %d B head = %d B charged, usbfs_memory_mb >= %d' % (n, pkt_bytes, HEAD_BYTES, b, -(-b // MIB))


def _usbfs_hint(pkt_bytes):
    if pkt_bytes > LIVE_READ:
        return HINT_USBFS + '. For stream, --record-first reads each record in ~1 MiB pieces and needs far less'
    return HINT_USBFS


HINT_USBFS_RUN = ('run the command once more: the next open first stops the run left behind. The scope is fine: the '
                  'Linux usbfs buffer ran out during the run (another program using USB took part of it). ' + HINT_USBFS)


class RawCapture:
    def __init__(self):
        self.head = None
        self.data = bytearray()
        self.n_data = 0           # data bytes received (also counted when keep_data=False leaves data empty)
        self.frames = []          # repeat mode: one entry per data transfer (frame data + 4 KiB tail)
        self.frame_times = []     # repeat mode: completion-callback time of each transfer, s since p_start
        self.frame_queue = []     # repeat mode: how long each transfer waited for the event loop, s
        self.p_start = None       # perf_counter taken right after the start write: the clock base
        self.t_start = None
        self.t_head = None
        self.t_done = None
        self.timed_out = False
        self.aborted = False      # ended early: abort() / shutdown() / SIGINT / stop_flag
        self.stopped = False      # ... by the caller's stop_flag (a user stop request)
        self.polls_dropped = 0
        self.ep84 = []            # retained EP 0x84 handshake bytes (None = timeout)
        self.handshakes = []      # (ms after start, 'poll'|'stop', [bytes])
        self.progress = []        # raw R 0x02 values from the progress polls
        self.stop = None          # 'normal' | 'error' | None (never started)
        self.error = None
        self.transfers = None     # EP 0x86 reads queued at once (the engine lowers it when the usbfs budget is small)
        self.transfers_wanted = None    # ... the geometry's depth (more than transfers only when it was lowered)

    @property
    def head_words(self):
        return struct.unpack('<8I', self.head[:32]) if self.head else None

    @property
    def triggered(self):
        w = self.head_words
        return None if w is None else not (w[2] & 0x80000000)


class Engine:
    def __init__(self, device):
        self.dev = device
        self.t = device.t
        self.sync = 0
        self.active = False
        self._t_end = time.time()
        self._repeat_frames = 0
        self._abort = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._state = threading.Lock()
        self._shutdown = False
        self._stale = []          # transfers that never came back after a cancel (kept alive, never freed)
        self._sigint = False
        self._limit = None        # usbfs_memory_mb of the current run (None: no usbfs)
        self._no_mem = None

    # ------------------------------------------------------------------ cross-thread control
    def abort(self):
        """Ask a running capture to stop (thread-safe). The run loop performs the normal stop handshake."""
        self._abort.set()

    def shutdown(self):
        """Sticky abort (watchdog): stop the current run and refuse every later one."""
        with self._state:
            self._shutdown = True
        self._abort.set()

    def wait_idle(self, timeout):
        return self._idle.wait(timeout)

    # ------------------------------------------------------------------ transfers
    def _submit(self, n):
        tr = self.t.h.getTransfer()
        tr.setBulk(EP_DATA, n, callback=self._cb, timeout=0)
        self._trs.append(tr)
        tr.submit()
        return tr

    def _cb(self, tr):
        """Runs inside libusb event handling (handleEventsTimeout and every synchronous transfer, e.g. the EP 0x84
        handshake reads). Data transfers are resubmitted here, like UsbTransfer_DataCallback, so the reads stay
        queued during handshakes. An exception must not escape: ctypes would swallow it and the transfer would be
        lost silently, so it becomes an error event."""
        try:
            if self._stopping or self.t.failed:
                return                  # DataCallback: stopping or device in error -> free, no resubmit
            st = tr.getStatus()
            n = tr.getActualLength()
            if tr is self._head_tr:
                if st != usb1.TRANSFER_COMPLETED:
                    self._events.append(('error', 'head transfer ended with status %s' % _STATUS.get(st, st), None))
                    return
                buf = bytes(memoryview(tr.getBuffer())[:n])
                if len(buf) != HEAD_BYTES or buf[:4] != HEAD_MAGIC:
                    self._events.append(('error', 'bad head packet (%d bytes, check id %s)' % (len(buf), buf[:4].hex()), None))
                else:
                    self._events.append(('head', buf, None))
                return
            if st != usb1.TRANSFER_COMPLETED:
                self._events.append(('error', 'data transfer ended with status %s' % _STATUS.get(st, st), None))
                return
            if n == 0:
                self._events.append(('error', 'zero-length data transfer', None))
                return
            if not self._full:
                # stamped here, in the completion callback: this is when the host saw the transfer end, not when the
                # event loop got round to it (the difference is frame_queue, reported as queue_us)
                self._events.append(('data', bytes(memoryview(tr.getBuffer())[:n]), time.perf_counter()))
            try:
                tr.submit()
            except usb1.USBError as e:
                why = 'data transfer resubmit failed: %s' % e
                if getattr(e, 'value', None) == usb1.ERROR_NO_MEM:
                    self._no_mem = why          # the host's usbfs buffer, not the device: see _device_error
                self._events.append(('error', why, None))
        except BaseException as e:      # noqa: BLE001 - see docstring
            self._events.append(('error', 'exception in the transfer callback: %r' % (e,), None))

    def _cancel_and_wait(self):
        for tr in self._trs:
            try:
                if tr.isSubmitted():
                    tr.cancel()
            except usb1.USBError:
                pass
        end = time.time() + DRAIN_TIMEOUT
        while any(tr.isSubmitted() for tr in self._trs):
            if time.time() > end:
                stale = [tr for tr in self._trs if tr.isSubmitted()]
                self._stale.extend(stale)
                self.t.stale = True
                self.t.stale_transfers.extend(stale)
                return False
            self.t.ctx.handleEventsTimeout(0.02)
        self._events.clear()
        for tr in self._trs:
            try:
                tr.close()
            except Exception:
                pass
        return True

    # ------------------------------------------------------------------ run
    def run(self, setup_writes, pkt_bytes, need_bytes, n_transfers=16, trigger_timeout=5.0,
            collect_timeout=10.0, repeat_frames=0, on_chunk=None, stop_flag=None, poll=True, settle=0.0,
            keep_data=True):
        """Execute one capture. need_bytes = data bytes (after the head) to collect.
        repeat_frames > 0: repeat mode; after the head every data transfer is one frame (data + 4 KiB tail);
        collect that many frames. on_chunk(bytes) is called for the head and for every data chunk as it arrives
        (live streaming). stop_flag(): optional callable; the capture stops when it returns True.
        settle: extra seconds between the setup writes and the start (front end recovering from overdrive).
        collect_timeout=None: no deadline after the head (loop mode streams until stop_flag ends it).
        keep_data=False: data chunks only go to on_chunk (cap.data stays empty, cap.n_data counts them), so an
        endless stream does not grow in memory.
        Returns a RawCapture; cap.head is None when nothing arrived before trigger_timeout. Raises DEVICE_ERROR
        after an error stop (the session is then unusable until the device is reopened)."""
        t = self.t
        with self._state:
            if self._shutdown:
                raise DscopeError('TIMEOUT_WATCHDOG', 'the session is shutting down (watchdog)')
            if self.active:
                raise DscopeError('BUSY', 'a capture is already running on this engine')
            self._abort.clear()
            self._idle.clear()
            self.active = True
        self._sigint = False
        restore = None
        try:
            if threading.current_thread() is threading.main_thread():
                def on_sigint(signum, frame):
                    self._sigint = True
                    self._abort.set()
                try:
                    restore = (signal.signal(signal.SIGINT, on_sigint),)
                except (ValueError, OSError):
                    restore = None
            if t.failed:
                raise DscopeError('DEVICE_ERROR', 'device failed earlier in this session (%s)' % t.failed, HINT_REOPEN)
            gap = max(self._t_end, t.t_last_write) + GAP_BETWEEN_RUNS - time.time()
            if gap > 0:
                time.sleep(gap)
            cap = self._run(setup_writes, pkt_bytes, need_bytes, n_transfers, trigger_timeout, collect_timeout,
                            repeat_frames, on_chunk, stop_flag, poll, settle, keep_data)
        finally:
            self._t_end = time.time()
            self.active = False
            self._idle.set()
            if restore is not None:              # last: a SIGINT after this may raise right here
                try:
                    signal.signal(signal.SIGINT, restore[0] if restore[0] is not None else signal.default_int_handler)
                except (ValueError, OSError):
                    pass
        if self._sigint:
            raise KeyboardInterrupt
        return cap

    def _run(self, setup_writes, pkt_bytes, need_bytes, n_transfers, trigger_timeout, collect_timeout,
             repeat_frames, on_chunk, stop_flag, poll, settle=0.0, keep_data=True):
        t = self.t
        limit = usbfs_memory_mb()          # Linux only (0 = no limit): decided before the setup program
        wanted = n_transfers
        n_transfers = _transfers_for(limit, pkt_bytes, wanted)
        if n_transfers is None:            # not even the floor fits: refuse, the device stays untouched
            raise DscopeError('USB_NO_MEM', 'refusing this capture before the setup program: the Linux usbfs buffer is '
                              '%d MiB; the EP 0x86 queue needs at least %s (the full queue: %s)'
                              % (limit, _queue(pkt_bytes, min(_min_transfers(pkt_bytes), wanted)),
                                 _queue(pkt_bytes, wanted)), _usbfs_hint(pkt_bytes))
        cap = RawCapture()
        cap.transfers, cap.transfers_wanted = n_transfers, wanted
        self._limit = limit
        self._events = collections.deque()
        self._stopping = False
        self._full = False
        self._repeat_frames = repeat_frames  # repeat mode: frames asked for (decides the hold after the stop)
        self._late_error = None
        self._no_mem = None                 # message of a resubmit that failed with libusb NO_MEM
        self._user_exc = None               # exception from on_chunk / stop_flag (caller code)
        self._trs = []
        self._head_tr = None

        # the device is idle here: setup writes are direct control transfers
        for i, (addr, val) in enumerate(setup_writes):
            t.write(addr, val)
            if i == 0 and addr == regs.CTRL:
                time.sleep(SETUP_SETTLE)
        if settle > 0:
            self._abort.wait(settle)        # idle device: nothing is queued yet
        if self._abort.is_set():
            cap.aborted = True              # stopped before the start: nothing to stop
            return cap
        try:
            self._head_tr = self._submit(HEAD_BYTES)
            for _ in range(n_transfers):
                self._submit(pkt_bytes)
        except usb1.USBError as e:
            # NO_MEM on a host with a usbfs limit: the buffer (another program holds part of it), not the device
            no_mem = limit and getattr(e, 'value', None) == usb1.ERROR_NO_MEM
            # data reads in flight, by state: getTransfer() itself can raise NO_MEM before _submit appends
            queued = sum(1 for tr in self._trs if tr is not self._head_tr and tr.isSubmitted())
            if no_mem and self._head_tr is not None and queued >= _min_transfers(pkt_bytes):
                for tr in [tr for tr in self._trs if not tr.isSubmitted()]:   # the refused read, if any
                    self._trs.remove(tr)
                    try:
                        tr.close()
                    except Exception:
                        pass
                cap.transfers = queued      # nothing is started yet: run with the reads that fit
            else:
                self._stopping = True       # nothing was started: just take the reads back
                self._cancel_and_wait()
                if no_mem:
                    raise DscopeError('USB_NO_MEM', 'libusb NO_MEM after %d of %d EP 0x86 reads were queued (at least '
                                      '%d are needed): by this count the queue (%s) fits the %d MiB Linux usbfs '
                                      'buffer, so another program using USB holds part of it (or the kernel charges '
                                      'more per read)' % (max(queued, 0), n_transfers,
                                                          min(_min_transfers(pkt_bytes), n_transfers),
                                                          _queue(pkt_bytes, n_transfers), limit),
                                      _usbfs_hint(pkt_bytes))
                raise DscopeError('USB_ERROR', 'cannot queue EP 0x86 reads: %s' % e, HINT_REOPEN)
        time.sleep(SUBMIT_TO_START)

        error = None
        try:
            try:
                with t.guarded('run'):
                    t.write(regs.SYNC, self.sync)
                    t.write(regs.ACTION, 0x0000)
                    t.write(regs.CTRL, 0x0001)      # Transport.running is set as this is sent
                    # The start command is the clock base of host_s: the settle below and the transfer latency are
                    # part of the first frame's arrival time, so a timing profile cannot silently move the zero.
                    cap.p_start = time.perf_counter()
                time.sleep(START_SETTLE)
                cap.t_start = time.time()
                error = self._collect(cap, need_bytes, trigger_timeout, collect_timeout, repeat_frames, on_chunk,
                                      stop_flag, poll, keep_data)
            except DscopeError as e:            # failed start write or progress-poll handshake
                error = 'start write failed: %s' % e.message if not cap.t_start else e.message
            except BaseException as exc:        # a bug in the engine loop: stop like a user stop, then re-raise
                err = self._finish(cap, None)
                if err:
                    raise self._device_error(err) from exc
                raise
            error = self._finish(cap, error)
        finally:
            if not self._stopping:              # something escaped before the reads were taken back
                t.fail(t.failed or 'interrupted while stopping')
                self._stopping = True
                t.running = False
                self._cancel_and_wait()
        cap.t_done = time.time()
        if error:
            raise self._device_error(error) from self._user_exc
        if self._user_exc is not None:          # caller code failed: the device was stopped normally first
            raise self._user_exc
        return cap

    def _device_error(self, error):
        """DEVICE_ERROR after an error stop. A resubmit refused with NO_MEM under a usbfs limit keeps that code (the
        scope is left running, the next open stops it) but gets the usbfs hint instead of the replug one."""
        if error == self._no_mem and self._limit:
            return DscopeError('DEVICE_ERROR', '%s (Linux usbfs buffer, %d MiB)' % (error, self._limit), HINT_USBFS_RUN)
        return DscopeError('DEVICE_ERROR', error, HINT_REOPEN)

    def _finish(self, cap, error):
        """Normal stop when possible, error stop otherwise. Returns the error that remains (None = clean)."""
        if error is None and self.t.running and not self.t.failed:
            return self._stop_normal(cap)
        self._stop_error(cap, error or self.t.failed or 'run ended in an unknown state')
        return cap.error

    def _collect(self, cap, need_bytes, trigger_timeout, collect_timeout, repeat_frames, on_chunk, stop_flag,
                 poll, keep_data=True):
        """Pump events until the record is complete, the caller stops, or a deadline passes. Returns None, or an
        error reason that requires the error stop."""
        t = self.t
        ctx = t.ctx
        deadline_head = cap.t_start + trigger_timeout
        deadline = None
        last_poll = 0.0
        polling = poll and not repeat_frames
        while True:
            ctx.handleEventsTimeout(0.005)
            budget = MAX_EVENTS_PER_PASS        # bounded, so stop requests and deadlines are always checked
            while self._events and budget > 0:
                budget -= 1
                kind, buf, t_cb = self._events.popleft()
                if kind == 'error':
                    if self._full or self._abort.is_set():
                        # TransferThread checks 'frame over' / abort before error: stop normally first
                        self._late_error = self._late_error or buf
                        continue
                    return buf
                if kind == 'head':          # the head's own callback time is not kept: t_head is a deadline base
                    cap.head = buf
                    cap.t_head = time.time()
                    deadline = cap.t_head + collect_timeout if collect_timeout is not None else None
                elif self._full:
                    continue                # zero padding after the record: discarded
                elif repeat_frames:
                    now = time.perf_counter()
                    if cap.p_start is None:         # a caller driving _collect without the start write
                        cap.p_start = t_cb
                    cap.frames.append(buf)
                    cap.frame_times.append(t_cb - cap.p_start)   # when the transfer completed (libusb callback)
                    cap.frame_queue.append(now - t_cb)            # ... and how long the loop took to see it
                else:
                    cap.n_data += len(buf)
                    if keep_data:
                        cap.data += buf
                if on_chunk is not None:
                    try:
                        on_chunk(buf)
                    except BaseException as e:  # caller code: normal stop, re-raised by _run
                        self._user_exc = e
                        return None
                if self._enough(cap, need_bytes, repeat_frames):
                    self._full = True
                ctx.handleEventsTimeout(0)  # keep resubmitting while a backlog is processed
            if self._full:
                return None
            if self._abort.is_set():
                cap.aborted = True
                return None
            if stop_flag is not None:
                try:
                    stop = stop_flag()
                except BaseException as e:      # caller code: normal stop, re-raised by _run
                    self._user_exc = e
                    return None
                if stop:
                    cap.aborted = cap.stopped = True
                    return None
            now = time.time()
            if cap.head is None:
                if now > deadline_head:
                    cap.timed_out = True
                    return None
                if polling and now - cap.t_start >= POLL_AFTER and now - last_poll >= POLL_EVERY:
                    last_poll = now
                    rec = []
                    try:
                        with t.handshake(rec):
                            v = t.read16(regs.ACTION)
                    finally:
                        cap.ep84 += rec
                        cap.handshakes.append((round((now - cap.t_start) * 1000, 1), 'poll', rec))
                    cap.progress.append(v)
                    # Hours waiting for a single edge would otherwise retain millions
                    # of diagnostic tuples. Keep recent polls and the total count.
                    if len(cap.progress) >= 8192:
                        cap.polls_dropped += 4096
                        del cap.progress[:4096]
                        del cap.handshakes[:4096]
                        cap.ep84 = [b for _, _, reply in cap.handshakes for b in reply]
            elif deadline is not None and now > deadline:
                cap.timed_out = True
                return None

    @staticmethod
    def _enough(cap, need_bytes, repeat_frames):
        if repeat_frames:
            return len(cap.frames) >= repeat_frames
        return cap.head is not None and need_bytes is not None and cap.n_data >= need_bytes

    # ------------------------------------------------------------------ stop
    def _untriggered_stop(self, cap):
        """True when the stop may have found the device still waiting for a trigger: no head arrived (a timeout, or a
        stop before the trigger), or any repeat run. The device is never told the frame count: it re-arms after every
        frame, so the stop of a repeat run, complete or not, can find it armed for the next one. Only stops of single
        runs that had a head (forced or triggered) were ever measured with a shortened quiet time."""
        return cap.head is None or bool(self._repeat_frames)

    def _stop_normal(self, cap):
        """DSWave StopAcquire + Drain + ForceAcquire. Returns None, or the reason the run ended in the error state."""
        t = self.t
        rec = []
        t_rel = round((time.time() - cap.t_start) * 1000, 1) if cap.t_start else None
        try:
            t.handshake_writes([(regs.CTRL, 0x0000), (regs.ACTION, 0x0008)], rec)
        except DscopeError as e:
            cap.ep84 += rec
            cap.handshakes.append((t_rel, 'stop', rec))
            self._stop_error(cap, 'stop handshake failed: %s' % e.message)
            return cap.error
        cap.ep84 += rec
        cap.handshakes.append((t_rel, 'stop', rec))
        if self._late_error is None:            # data-path errors that arrived during the handshake
            self._late_error = next((b for k, b, _t in self._events if k == 'error'), None)
        self._stopping = True
        t.running = False
        if not self._cancel_and_wait():
            why = 'EP 0x86 reads did not come back within %.0f s of the cancel' % DRAIN_TIMEOUT
            t.fail(why)
            cap.stop, cap.error = 'error', why
            return why
        if self._late_error:                    # DSWave: error stop after the normal one -> ForceAcquire refused
            t.fail(self._late_error)
            cap.stop, cap.error = 'error', self._late_error
            return cap.error
        try:
            t.write(regs.CTRL, 0x0000)
            time.sleep(FINAL_GAP)
            t.write(regs.ACTION, 0x0004)
            # writes right after the stop of a run without a trigger can be dropped: that hold is never shortened
            t.hold(QUIET_AFTER_UNTRIGGERED_STOP if self._untriggered_stop(cap) else QUIET_AFTER_STOP)
        except DscopeError as e:
            why = 'final stop write failed: %s' % e.message
            t.fail(why)
            cap.stop, cap.error = 'error', why
            return why
        cap.stop = 'normal'
        return None

    def _stop_error(self, cap, why):
        """DSWave error stop: send nothing; take the reads back; the session stays failed."""
        t = self.t
        t.fail(why)
        self._stopping = True
        t.running = False
        self._cancel_and_wait()
        cap.stop, cap.error = 'error', why
