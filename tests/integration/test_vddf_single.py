"""Offline single-shot tests. Do not open the scope."""
import json
import threading
from unittest.mock import Mock

import numpy as np
import pytest

from openm454 import vddf, vddf_single as shot
from openm454.acquire import RawCapture
from openm454.capture import Capture, load_capture
from openm454.errors import DscopeError
from openm454.scope import Scope
from tests.support.fakes import FakeDevice


def frame(samples):
    codes = np.asarray(samples, dtype=np.uint8)
    rate = shot.Single.hz
    return Capture(dict(analog_rate_hz=rate, digital_rate_hz=2*rate, t0_analog_s=-10/rate,
                        t0_digital_s=-10/rate, applied={'channels': ['A2', 'D1']},
                        acq=dict(triggered=True, complete=True, duration_s=len(codes)/rate),
                        channels={'A2': dict(zero_code=100, volts_per_code=.01, probe=1)}),
                   {'A2': codes}, {'D1': np.arange(2*len(codes), dtype=np.uint8) % 2})


def test_single_geometry_offline(tmp_path):
    output = []
    assert vddf.record(tmp_path, 580, 100, False, output.append, plan=True, profile=shot.Single()) == 0
    g = output[0]['plan']
    assert g['analog_depth'] == g['analog_rate'] == 100_000_000
    assert g['digital_depth'] == g['digital_rate'] == 200_000_000
    assert g['sample_index'] == 70_000_000 and not g['loop']
    assert output[0]['vddf']['required_points'] == 10001
    assert not list(tmp_path.iterdir())
    st = shot.Single().settings(580, False)
    assert st.digital == ['D0', 'D1', 'D2'] and st.analog == ['A0', 'A1', 'A2', 'A3']
    assert st.trig_source == 'A2' and st.trig_edge == 'fall' and st.trig_mode == 'normal'
    assert st.trig_level == .58 and st.timeout == float('inf')
    assert st.bw20 == ['A0'] and st.probe['A0'] == 10


@pytest.mark.parametrize('mode,us,points', [('duration', 300000, 2), ('points', 1, 30000001)])
def test_insufficient_window(mode, us, points):
    with pytest.raises(ValueError, match='300 ms'):
        shot.Single().validate(580, mode, us, points)


@pytest.mark.parametrize('samples,mode,reason', [
    ([180]+[150]*10000+[158], 'duration', 'rejected'),
    ([180]+[150]*10001, 'duration', 'confirmed'),
    ([180, 150, 180], 'direct', 'confirmed'),
    ([180, 150, 150], 'duration', 'incomplete'),
    ([150]*15000, 'duration', 'incomplete'),
    ([180, 150, 180], 'points', 'rejected'),
    ([180, 150, 150, 180], 'points', 'confirmed'),
    ([180]*5, 'duration', 'rejected')])
def test_qualification(samples, mode, reason):
    outcome, result = shot.qualify(frame(samples), 580, mode, 100, 2)
    assert outcome == reason and result['confirmed'] == (reason == 'confirmed')


def test_later_fall_and_block_boundary():
    data = np.full(1_020_000, 180, np.uint8)
    data[10:100] = 120
    data[999_999:] = 120
    outcome, result = shot.qualify(frame(data), 580, 'duration', 100, 2)
    assert outcome == 'confirmed' and result['short_pulses'] == 1
    assert result['event']['fall_sample'] == 999_999
    assert result['event']['confirmed_sample'] == 1_009_999
    assert result['longest_points'] == 20_001


def simulate(tmp_path, monkeypatch, seq, cancel=None):
    connect = Mock()
    connect.plan = Scope().plan
    connect.__enter__ = Mock(return_value=connect)
    connect.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(shot, 'Scope', lambda: connect)
    steps = iter(seq)

    def capture(st, stop_wait, on_readout):
        if stop_wait():
            raise DscopeError('STOPPED', 'cancelled')
        item = next(steps)
        if isinstance(item, Exception):
            raise item
        on_readout()
        return item if isinstance(item, Capture) else frame(item)

    connect.capture = capture
    output = []
    code = shot.run(tmp_path, 580, 100, False, output.append, mode='duration', points=2, cancel=cancel)
    connect.__exit__.assert_called_once()
    return code, output


@pytest.mark.parametrize('trim', [0, 23])
def test_rearm_and_save(tmp_path, monkeypatch, trim):
    samples = [180]*10 + [120]*10001
    short = frame(np.full(shot.Single.hz - trim, 180, np.uint8))
    short.meta['t0_analog_s'] = -.7
    short.analog['A2'][70_000_000] = 120
    code, out = simulate(tmp_path, monkeypatch, [short, samples])
    rearm = next(x['shot'] for x in out if x.get('shot', {}).get('state') == 'rearm')
    assert rearm['tail_trim_samples'] == trim and rearm['longest_points'] == 1
    assert code == 0
    assert [x['shot']['state'] for x in out if 'shot' in x] == [
        'opening', 'waiting', 'reading', 'rearm', 'waiting', 'reading', 'saving', 'finished']
    files = list(tmp_path.glob('*.npz'))
    assert len(files) == 1
    cap = load_capture(files[0])
    np.testing.assert_array_equal(cap.analog['A2'], samples)
    np.testing.assert_array_equal(cap.digital['D1'], frame(samples).digital['D1'])
    info = json.loads(files[0].with_suffix('.json').read_text(encoding='utf8'))
    assert info['single']['filtered_frames'] == 1 and info['single']['disposition'] == 'confirmed'
    assert info['hook']['result']['event']['relative_to_trigger_s'] == 0
    assert info['vddf'] == cap.meta['vddf']
    assert (tmp_path/info['single']['journal']).exists()


@pytest.mark.parametrize('trim,trigger,expected', [
    (64, 10, 'rejected'), (65, 10, 'incomplete'), (23, 9, 'incomplete'),
    (23, 0, 'incomplete'), (23, 10, 'rejected')])
def test_alignment_limits(trim, trigger, expected):
    cap = frame([180]*10 + [120] + [180]*(199-trim))
    cap.meta['t0_analog_s'] = -trigger / shot.Single.hz
    plan = dict(analog_depth=210, sample_index=10)
    reason, _ = shot.qualify(cap, 580, 'points', 0, 2, geometry=plan)
    assert reason == expected


@pytest.mark.parametrize('samples,points,expected', [
    ([120]*11 + [180]*10, 2, 'incomplete'),  # first high was after trigger
    ([180]*10 + [120, 180], 3, 'incomplete'),  # not enough post-trigger samples
    ([180]*10 + [120, 180, 120], 2, 'incomplete'),  # low at tail
    ([180]*10 + [120, 180, 120, 120], 2, 'confirmed')])
def test_trimmed_frame_protects_uncertain_and_real_events(samples, points, expected):
    plan = dict(analog_depth=len(samples) + 23, sample_index=10)
    reason, _ = shot.qualify(frame(samples), 580, 'points', 0, points, geometry=plan)
    assert reason == expected


def test_transport_failure_never_rearms(tmp_path, monkeypatch):
    cap = frame([180]*10 + [120, 180])
    cap.meta['acq']['complete'] = False
    with pytest.raises(ValueError, match='不完整'):
        simulate(tmp_path, monkeypatch, [cap])


def test_tail_is_saved_not_rearmed(tmp_path, monkeypatch):
    _, out = simulate(tmp_path, monkeypatch, [[180, 150]])
    assert out[-1]['shot']['disposition'] == 'incomplete'
    assert len(list(tmp_path.glob('*.npz'))) == 1


def test_timed_out_no_forced_frame(tmp_path, monkeypatch):
    code, out = simulate(tmp_path, monkeypatch, [DscopeError('TIMEOUT_NO_TRIGGER', 'no trigger')])
    assert code == 5 and out[-1]['shot']['state'] == 'timeout'
    assert not list(tmp_path.glob('*.npz'))


def test_stop_wait_protects_readout():
    scope = Scope()
    scope.dev = FakeDevice()
    cancel = threading.Event()
    received = []
    st = shot.Single().settings(580, False)

    def run(*args, **kw):
        cancel.set()
        assert kw['stop_flag']()
        raw = RawCapture()
        raw.aborted = raw.stopped = True
        return raw

    scope._run = run
    with pytest.raises(DscopeError) as exc:
        scope.capture(st, stop_wait=cancel.is_set)
    assert exc.value.code == 'STOPPED'

    def read(*args, **kw):
        kw['on_chunk'](b'head')
        kw['on_chunk'](b'data')
        assert not kw['stop_flag']()
        raise DscopeError('DEVICE_ERROR', 'test')

    scope._run = read
    with pytest.raises(DscopeError, match='test'):
        scope.capture(st, stop_wait=cancel.is_set, on_readout=lambda: received.append(1))
    assert received == [1]


def test_cancel_before_wait_no_file(tmp_path, monkeypatch):
    cancel = threading.Event()
    cancel.set()
    code, out = simulate(tmp_path, monkeypatch, [], cancel=cancel)
    assert code == 0 and out[-1]['shot']['state'] == 'cancelled'
    assert not list(tmp_path.glob('*.npz'))


def test_no_retry_after_usb_failure(tmp_path, monkeypatch):
    with pytest.raises(DscopeError, match='STALL'):
        simulate(tmp_path, monkeypatch, [DscopeError('DEVICE_ERROR', 'STALL')])
    assert not list(tmp_path.glob('*.npz'))
