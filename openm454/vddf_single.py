"""M454 buffered single shots: hardware falling edge, then host-side low-level qualification."""
from datetime import datetime
import json
from pathlib import Path
import shutil
import threading
import time

from . import vddf_hook
from .capture import new_path
from .errors import DscopeError
from .scope import Scope, Settings
from .vddf_profile import DEFAULT_CHANNELS


class Single:
    key = 'vddf'
    source = 'A2'
    analog_hz = hz = 100_000_000
    digital_hz = 200_000_000
    channels = DEFAULT_CHANNELS
    position = 70
    # At 100M analog / 200M digital one MSO block contains 64 analog samples.
    # Only allow this much end cropping after a complete USB transfer.
    max_tail_trim = 64

    def validate(self, mv, mode, us, points):
        if not 0 < mv < 2400:
            raise ValueError('电压阈值须大于 0 且小于 2400 mV')
        n = vddf_hook.required_points(self.hz, mode, us, points)
        if n > self.hz * (100 - self.position) // 100:
            raise ValueError('判定时长超过单次触发后的 300 ms，请缩短或改用持续监测')
        return n

    def settings(self, mv, cal):
        return Settings(analog=['A0', 'A1', 'A2', 'A3'], digital=['D0', 'D1', 'D2'],
                        vdiv=dict(A0=1, A1=1, A2=.5, A3=.5), offset=dict(A0=1, A1=1, A2=.5, A3=.5),
                        bw20=['A0'], probe=dict(A0=10, A1=1, A2=1, A3=1), threshold=.6,
                        duration=1, rate=self.hz, trig_source='A2', trig_edge='fall',
                        trig_level=mv / 1000, trig_mode='normal', trig_pos=self.position,
                        sensitivity=0, timeout=float('inf'), cal=cal)


class VddfA3Single(Single):
    key = 'vddf_a3'
    rail = 'VDDF'
    source = 'A3'
    digital_hz = None
    default_mv = 580
    config_name = 'vddf_a3.json'
    output_dir = 'VDDF_A3'
    signals = dict(A0='SIMOBUCK_SW', A1='VDDC_LV', A2='VDDRF', A3='VDDF')
    channels = ','.join(signals)

    def __init__(self, unit='未指定'):
        self.unit = unit

    def settings(self, mv, cal):
        return Settings(analog=list(self.signals), digital=[],
                        vdiv=dict(A0=1, A1=.5, A2=.5, A3=.5), offset=dict(A0=1, A1=.5, A2=.5, A3=.5),
                        bw20=['A0'], probe=dict(A0=10, A1=1, A2=1, A3=1),
                        duration=1, rate=self.analog_hz, trig_source=self.source, trig_edge='fall',
                        trig_level=mv / 1000, trig_mode='normal', trig_pos=self.position,
                        sensitivity=0, timeout=float('inf'), cal=cal)


class DigitalSingle(Single):
    source = 'D2'
    digital_hz = hz = 400_000_000
    max_tail_trim = 256  # 64 analog samples per block at a 4:1 ratio
    analog_signals = dict(A0='SIMOBUCK_SW', A1='VDDC_LV', A2='VDDRF', A3='VDDS')
    channels = ','.join([*analog_signals, source])

    @property
    def signals(self):
        return dict(self.analog_signals, D2=self.rail)

    def __init__(self, unit='未指定'):
        self.unit = unit

    def settings(self, mv, cal):
        # The shared digital comparator sets the voltage. Disable the driver's
        # inner edge retries so the whole frame is examined before rearming.
        return Settings(analog=['A0', 'A1', 'A2', 'A3'], digital=[self.source],
                        vdiv=dict(A0=1, A1=.5, A2=.5, A3=.5), offset=dict(A0=1, A1=.5, A2=.5, A3=.5),
                        bw20=['A0'], probe=dict(A0=10, A1=1, A2=1, A3=1), threshold=mv / 1000,
                        duration=1, rate=self.analog_hz, trig_source=self.source, trig_edge='fall',
                        trig_mode='normal', trig_pos=self.position, trig_retries=0,
                        sensitivity=0, timeout=float('inf'), cal=cal)


class VddcSingle(DigitalSingle):
    key = 'vddc'
    rail = 'VDDC'
    default_mv = 400
    config_name = 'vddc_d2.json'
    output_dir = 'VDDC'


class VddfD2Single(DigitalSingle):
    key = 'vddf_d2'
    rail = 'VDDF'
    default_mv = 580
    config_name = 'vddf_d2.json'
    output_dir = 'VDDF_D2'


class _Slice:
    def __init__(self, samples):
        self.samples = samples
        self.n = len(samples)

    def codes(self, channel):
        return self.samples


def qualify(cap, mv, mode, us, points, *, geometry=None, profile=Single()):
    """Search the whole frame, including later falls after a short hardware trigger."""
    ch = profile.source
    digital = ch.startswith('D')
    domain = 'digital' if digital else 'analog'
    rate = cap.rate(ch)
    codes = (cap.digital if digital else cap.analog)[ch]
    if rate != profile.hz or not len(codes):
        raise ValueError('触发通道采样率或长度异常，请检查采集配置')
    monitor = vddf_hook.Monitor(mv / 1000, us, 0, mode=mode, points=points, rate=rate, channel=ch)
    monitor.setup({'rate_hz': rate, 'scale': cap.meta.get('channels')})
    for start in range(0, len(codes), 1_000_000):
        monitor.process(_Slice(codes[start:start + 1_000_000]))
        if monitor.fall is not None and not monitor.extending:
            break
    result = monitor.finish({})
    if result['confirmed']:
        event = result['event']
        event['relative_to_trigger_s'] = cap.t0(ch) + event['fall_s']
        return 'confirmed', result
    if monitor.tail or not result['armed']:
        result['review_reason'] = 'low_at_end' if monitor.tail else 'never_high'
        return 'incomplete', result
    if geometry is not None:
        # Trigger alignment can trim the end even when all USB bytes arrived.
        # Never infer a recovery from missing samples or extrapolate the trace.
        trigger = round(-cap.t0(ch) * rate)
        trim = geometry[domain + '_depth'] - len(codes)
        result['tail_trim_samples'] = trim
        if trigger != geometry['sample_index'] or trigger <= 0:
            result['review_reason'] = 'trigger_position'
        elif not 0 <= trim <= profile.max_tail_trim or len(codes) - trigger < result['required_points']:
            result['review_reason'] = 'short_record'
        elif monitor.low[codes[:trigger].max()]:
            result['review_reason'] = 'no_high_before_trigger'
        if 'review_reason' in result:
            return 'incomplete', result
    return 'rejected', result


def _save(cap, folder, cfg, result, reason, rejected, journal, key):
    base = Path(new_path(str(folder), key + '_single'))
    path = base.with_suffix('.npz')
    acq = dict(cap.meta['acq'], stop_reason=reason)
    cap.meta[key] = cfg
    cap.meta[key + '_result'] = result
    tmp = base.with_suffix('.partial.npz')
    cap.save(str(tmp))
    tmp.replace(path)
    doc = dict(ok=True, cmd=key + '_single', acq=acq, **{key: cfg}, hook=dict(result=result),
               applied=cap.meta['applied'], files=dict(npz=str(path), kept_s=acq['duration_s'], t0_s=0),
               single=dict(filtered_frames=rejected, journal=journal.name, disposition=reason))
    try:
        base.with_suffix('.json').write_text(json.dumps(doc, indent=2), encoding='utf8')
    except OSError as exc:
        raise OSError(f'波形已保存到 {path}，摘要写入失败。{exc}') from exc
    return doc


def run(folder, mv, us, cal, emit, *, mode, points, plan=False, cancel=None, timeout=None,
        profile=Single()):
    key = profile.key
    count = profile.validate(mv, mode, us, points)
    st = profile.settings(mv, cal)
    cfg = dict(acquisition='single', threshold_mv=mv, low_us=us if mode == 'duration' else None,
               mode=mode, required_points=count, rate_hz=profile.hz, channels=profile.channels.split(','),
               position_pct=profile.position, post_s=.3)
    if isinstance(profile, (DigitalSingle, VddfA3Single)):
        cfg.update(unit=profile.unit, source=profile.source, signals=profile.signals, analog_rate_hz=profile.analog_hz)
    scope = Scope()
    geometry = scope.plan(st)['geometry']
    if (geometry['analog_rate'] != profile.analog_hz or geometry['digital_rate'] != profile.digital_hz
            or geometry['analog_depth'] != profile.analog_hz or geometry['digital_depth'] != (profile.digital_hz or 0)
            or geometry['trig_domain'] != ('digital' if profile.source.startswith('D') else 'analog')
            or geometry['sample_index'] != profile.hz * profile.position // 100
            or geometry['loop'] or geometry['roll']):
        raise ValueError('驱动没有生成预期的 100M 单次采集方案')
    if plan:
        emit(dict(ok=True, cmd=key + '_single', plan=geometry, **{key: cfg}))
        return 0
    cancel = cancel or threading.Event()
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < 600_000_000:
        raise ValueError('单次模式需至少 600 MB 可用磁盘空间')
    journal = Path(new_path(str(folder), key + '_single') + '.jsonl')
    rejected = 0
    deadline = time.monotonic() + timeout if timeout is not None else None
    read_at = None

    def report(state, **extra):
        row = dict(time=datetime.now().astimezone().isoformat(timespec='milliseconds'), state=state,
                   filtered_frames=rejected, **extra)
        with journal.open('a', encoding='utf8') as f:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
        emit({'shot': row})

    waiting = False

    def stop_wait():
        nonlocal waiting
        if not waiting:
            waiting = True
            elapsed = time.monotonic() - read_at if read_at is not None else 0
            report('waiting', readout_to_restart_s=round(elapsed, 3))
        return cancel.is_set()

    def readout():
        nonlocal read_at
        read_at = time.monotonic()
        emit({'shot': dict(state='reading', filtered_frames=rejected)})

    report('opening', config=cfg)
    with scope:
        while not cancel.is_set():
            if deadline is not None:
                st.timeout = deadline - time.monotonic()
                if st.timeout <= 0:
                    report('timeout')
                    return 5
            waiting = False
            try:
                cap = scope.capture(st, stop_wait=stop_wait, on_readout=readout)
            except DscopeError as exc:
                if exc.code == 'STOPPED' and cancel.is_set():
                    break
                if exc.code == 'TIMEOUT_NO_TRIGGER':
                    report('timeout')
                    return 5
                report('error', message=str(exc))
                raise
            acq = cap.meta['acq']
            if not (acq['triggered'] and acq['complete']):
                raise ValueError('单次帧未触发或不完整，已停止，请检查仪器连接')
            reason, result = qualify(cap, mv, mode, us, points, geometry=geometry, profile=profile)
            if reason == 'rejected' and not cancel.is_set():
                rejected += 1
                report('rearm', short_pulses=result['short_pulses'], longest_us=result['longest_us'],
                       longest_points=result['longest_points'], tail_trim_samples=result['tail_trim_samples'])
                del cap
                continue
            if reason == 'rejected':
                reason = 'cancelled_frame'
            report('saving', disposition=reason)
            doc = _save(cap, folder, cfg, result, reason, rejected, journal, key)
            emit(doc)
            report('finished', disposition=reason, path=doc['files']['npz'])
            return 0
    report('cancelled')
    return 0
