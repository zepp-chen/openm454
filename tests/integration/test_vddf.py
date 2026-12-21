"""Power monitor tests with synthetic ADC codes and the real loop writer."""
import json
import time
from unittest.mock import MagicMock

import numpy as np
import pytest

from openm454 import cli, host, logger, vddf, vddf_hook
from openm454.capture import load_capture
from openm454.hook import Block, Hook
from tests.support.logging import FakeScope, encode, fake_signal, make_plan, settings


def feed(pieces, post=0):
    scale = {'A2': {'zero_code': 100, 'volts_per_code': 0.01, 'probe': 1}}
    monitor = vddf_hook.Monitor(0.58, 10, post)
    monitor.setup({'rate_hz': 10e6, 'scale': scale})
    events = []
    for piece in pieces:
        block = Block({'A2': np.asarray(piece, np.uint8)}, monitor.seen / monitor.rate,
                      len(piece), monitor.rate, scale, ['A2'], [])
        event = monitor.process(block)
        if event:
            events.append(event)
            if event['stop']:
                break
    return events, monitor.finish({})


def test_ignore_startup_low_and_short_pulses():
    events, result = feed([[120] * 500, [120, 160] + [157] * 100, [158], [157] * 50,
                           [157] * 50 + [160] + [157] * 20, [160]])
    assert not events and result['short_pulses'] == 3
    assert not feed([[120] * 500])[1]['armed']


def test_cross_blocks_with_no_recovery():
    events, result = feed([[160, 157], [157] * 80, [157] * 20, [157] * 99, [157]], post=10e-6)
    assert [e['stop'] for e in events] == [False, True]
    assert events[0]['fall_sample'] == 1 and events[0]['confirmed_sample'] == 101
    assert result['post_complete']


def test_first_full_run_wins_even_if_it_recovers():
    events, result = feed([[180, 90, 180] + [90] * 101 + [180] * 30 + [90] * 110])
    assert events[0]['fall_sample'] == 3 and events[0]['stop']
    assert result['short_pulses'] == 1
    _, partial = feed([[160] + [90] * 101], post=1)
    assert partial['event'] and not partial['post_complete']


@pytest.mark.parametrize('mv,us', [(0, 10), (580, float('nan')), (580, 0), (580, 1e9)])
def test_bad_settings(mv, us):
    with pytest.raises(ValueError):
        vddf_hook.Monitor(mv / 1000, us)


def test_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(host, 'HOST_FILE', str(tmp_path / 'host.json'))
    args = cli.build_parser().parse_args(vddf.log_args(tmp_path))
    st, plan = cli.log_plan(args, defer=True)
    assert plan['ram_ring'] and plan['ram_window_s'] > 7 and plan['duration_s'] is None
    assert plan['rate_hz'] == 25e6 and plan['data_mb_s'] == 109.375
    assert st.analog == ['A0', 'A1', 'A2', 'A3'] and st.digital == ['D0', 'D1', 'D2']
    assert plan['_scale']['A0']['probe'] == 10 and plan['_scale']['A2']['probe'] == 1


def test_trial_summary(tmp_path, monkeypatch):
    path = tmp_path / 'trial.npz'
    final = {'ok': True, 'files': {'npz': str(path)}, 'acq': {'stop_reason': 'duration'}}
    launch = MagicMock()
    proc = launch.return_value.__enter__.return_value
    proc.stdout = [json.dumps({'started': True, 'plan': {}}), json.dumps(final)]
    proc.wait.return_value = 0
    monkeypatch.setattr(vddf.subprocess, 'Popen', launch)
    reports = []
    assert vddf.record(tmp_path, 590, 20, False, reports.append, duration='2s') == 0
    cmd = launch.call_args.args[0]
    assert cmd[cmd.index('--duration') + 1] == '2s'
    assert launch.call_args.kwargs['env']['OPENM454_VDDF_MV'] == '590'
    assert launch.call_args.kwargs['env']['OPENM454_VDDF_US'] == '20'
    assert reports[0]['vddf'] == reports[1]['vddf'] == dict(threshold_mv=590, low_us=20, post_s=1,
                                                            mode='duration', required_points=501, rate_hz=25_000_000,
                                                            ram_mb=1000, channels=vddf.DEFAULT_CHANNELS.split(','))
    assert json.loads(path.with_suffix('.json').read_text()) == reports[1]


def test_ring_retains_event_and_post_window(tmp_path, monkeypatch):
    monkeypatch.setattr(host, 'HOST_FILE', str(tmp_path / 'host.json'))
    monkeypatch.setenv('OPENM454_VDDF_MV', '580')
    monkeypatch.setenv('OPENM454_VDDF_US', '50')
    rate = 100_000
    channels = (['A2'], [])
    pl = make_plan(*channels, rate, None, tmp_path, ram_budget=160_000)
    layout, an, dg, _ = fake_signal(pl, 3)
    an[2][:] = 130
    an[2][10:13] = 10
    an[2][140_000:] = 10
    stream = encode(layout, an, dg)

    class Paced:
        def tick(self):
            time.sleep(.001)

    scope = FakeScope(stream, pl['packet_bytes'], clock=Paced(), max_transfers=2000)
    h = Hook(vddf_hook.__file__)
    reports = []
    res = logger.run(scope, settings(*channels), pl, str(tmp_path / 'watch'), hook=h, emit=reports.append)
    progress = [r['hook_progress'] for r in reports if 'hook_progress' in r]
    assert progress[0]['crossings'] == progress[0]['short_pulses'] == 1
    assert progress[0]['longest_points'] == 3 and not progress[0]['confirmed']
    assert progress[-1]['confirmed'] and progress[-1]['crossings'] == 2
    assert res['hook']['events'] == len([r for r in reports if 'event' in r]) == 2
    assert res['ok'] and res['acq']['stop_reason'] == 'hook'
    result = res['hook']['result']
    assert result['short_pulses'] == 1 and result['post_complete']
    assert result['event']['fall_sample'] == 140_000
    assert result['event']['confirmed_sample'] == 140_005
    cap = load_capture(res['files']['npz'])
    first = round(rate * res['files']['t0_s'])
    assert 0 < first < 140_000 and first + len(cap.analog['A2']) > 240_005
    np.testing.assert_array_equal(cap.analog['A2'], an[2][first:first + len(cap.analog['A2'])])


def run_mode(pieces, mode, points=2, us=0.1):
    scale = {'A2': {'zero_code': 100, 'volts_per_code': .01, 'probe': 1}}
    m = vddf_hook.Monitor(.58, us, mode=mode, points=points)
    m.setup(dict(rate_hz=10e6, scale=scale))
    snapshots = []
    for samples in pieces:
        m.process(Block({'A2': np.asarray(samples, np.uint8)}, m.seen / m.rate,
                        len(samples), m.rate, scale, ['A2'], []))
        snapshots.append(m.stats())
    return m.finish({}), snapshots


@pytest.mark.parametrize('mode,points,us,start,confirmed,filtered', [
    ('direct', 2, .1, 3, 3, 0), ('points', 1, .1, 3, 3, 0),
    ('duration', 2, .1, 5, 6, 1), ('points', 2, .1, 5, 6, 1),
    ('points', 3, .1, 8, 10, 2), ('duration', 2, .11, 8, 10, 2)])
def test_modes_across_blocks(mode, points, us, start, confirmed, filtered):
    result, snapshots = run_mode([[120, 120], [158, 130], [158, 130], [130],
                                  [158, 130, 130], [130, 130, 158]], mode, points, us)
    assert not snapshots[0]['armed'] and snapshots[0]['crossings'] == 0
    assert result['event']['fall_sample'] == start
    assert result['event']['confirmed_sample'] == confirmed
    assert result['short_pulses'] == filtered
    assert result['crossings'] == filtered + 1
    assert result['longest_points'] == {3: 1, 5: 2, 8: 4}[start]


def test_pending_pulse_not_double_counted_or_filtered_early():
    result, snapshots = run_mode([[160, 120], [120], [120, 120], [160, 120]], 'points', 5)
    assert [s['crossings'] for s in snapshots] == [1, 1, 1, 2]
    assert [s['short_pulses'] for s in snapshots] == [0, 0, 0, 1]
    assert result['longest_us'] == .3 and result['event'] is None
    assert '脉宽未知' in vddf.summary(snapshots[0])
    assert '251' in vddf.describe('duration', 10, 2)


@pytest.mark.parametrize('bad', [0, -1, 1.5, 10000001])
def test_invalid_point_count(bad):
    with pytest.raises(ValueError):
        vddf_hook.Monitor(.58, .1, mode='points', points=bad)


@pytest.mark.parametrize('mode,count', [('direct', 1), ('points', 3), ('duration', 2)])
def test_hook_modes_and_stats_do_not_issue_spurious_events(monkeypatch, mode, count):
    monkeypatch.setenv('OPENM454_VDDF_MODE', mode)
    monkeypatch.setenv('OPENM454_VDDF_MV', '580')
    monkeypatch.setenv('OPENM454_VDDF_POINTS', '3')
    monkeypatch.setenv('OPENM454_VDDF_US', '0.1')
    hook = Hook(vddf_hook.__file__)
    scale = {'A2': {'zero_code': 100, 'volts_per_code': .01, 'probe': 1}}
    hook.setup(dict(rate_hz=10e6, scale=scale))
    def push(samples):
        return hook.call(Block({'A2': samples}, 0, len(samples), 10e6, scale, ['A2'], []))
    assert push(np.full(10000000, 160, dtype=np.uint8)) is None
    assert hook.events == 0 and not hook.stop
    result = push(np.array([120, 120, 120], np.uint8))
    assert result['required_points'] == count and result['mode'] == mode
    assert result['confirmed_sample'] == 10000000 + count - 1


@pytest.mark.parametrize('rate,channels,mb', [
    (1, 'A2', 1), (5, 'A2,D1', 5.625), (10, 'A0,A1,A2,A3,D0,D2', 42.5),
    (20, 'A0,A1,A2,A3,D0,D1,D2', 87.5), (25, 'A0,A1,A2,A3,D0,D1,D2,D3,D4,D5,D6,D7', 125),
    (50, 'A1,A2,D0,D1,D2', 118.75), (100, 'A2,D0,D1,D2', 137.5)])
def test_profiles_match_logger(tmp_path, monkeypatch, rate, channels, mb):
    monkeypatch.setattr(host, 'HOST_FILE', str(tmp_path / 'host.json'))
    profile = vddf.Profile(rate, 1000, channels)
    assert profile.validate(580, 'duration', 100, 2) == rate * 100 + 1
    args = cli.build_parser().parse_args(profile.log_args(tmp_path))
    st, plan = cli.log_plan(args, defer=True)
    assert st.analog + st.digital == channels.split(',')
    assert plan['rate_hz'] == profile.hz
    assert plan['data_mb_s'] == profile.data_mb_s == mb
    assert plan['ram_window_s'] == round(profile.window, 3)
    assert plan['verdict'] == 'sustained'
    assert ('--bw20' in profile.log_args(tmp_path)) == ('A0' in channels)


@pytest.mark.parametrize('args', [(25, 300, 'D0'), (25, 300, 'A2,A2'), (25, 300, 'A2,D9'),
                                   (25, 300, 'A2,D0', -1), (25, 300, 'A2,D0', float('nan')),
                                   (100, 1000, 'A1,A2'), (25, 300, 'A0,A1,A2,A3', 3)])
def test_bad_profiles(args):
    with pytest.raises(ValueError):
        vddf.Profile(*args).validate(580, 'duration', 100, 2)


@pytest.mark.parametrize('rate,width,count', [(25, .1, 4), (25, 100, 2501), (100, .1, 11), (10, 10, 101)])
def test_rate_qualification_and_post(monkeypatch, rate, width, count):
    monkeypatch.setenv('OPENM454_VDDF_US', str(width))
    monkeypatch.setenv('OPENM454_VDDF_POST', '0.000002')
    monkeypatch.setenv('OPENM454_VDDF_MODE', 'duration')
    scale = {'A2': {'zero_code': 100, 'volts_per_code': .01, 'probe': 1}}
    hook = Hook(vddf_hook.__file__)
    hz = int(rate*1e6)
    hook.setup(dict(rate_hz=hz, scale=scale))

    def push(samples):
        return hook.call(Block({'A2': np.array(samples, np.uint8)}, 0, len(samples), hz, scale, ['A2'], []))

    assert push([180] + [120]*(count-1)) is None
    event = push([120])
    assert event['required_points'] == count and not event['stop']
    assert push([180]*(2*rate-1)) is None
    assert push([180])['stop']


def test_settings_round_trip(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(vddf, 'CONFIG', tmp_path / 'state' / 'vddf_r4.json')
    values = dict(vars(vddf.Profile(50, 500, 'A1,A2,D1', 2)), retries=0, mode='points',
                  points=23, mv=600, us=100)
    args = SimpleNamespace(out=tmp_path)
    vddf.save_settings(values)
    assert '已加载' in vddf.restore(args)
    assert vars(args) == dict(values, out=tmp_path)
    vddf.CONFIG.write_text('bad')
    assert '无效' in vddf.restore(args)
    assert vars(args) == dict(values, out=tmp_path)
