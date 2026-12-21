"""Replay child status lines without opening the instrument."""
import json
from pathlib import Path
import threading
from unittest.mock import MagicMock

import numpy as np
import pytest

from openm454 import cli, vddf, vddf_session as session


@pytest.fixture
def replay(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, 'STOP_REQUEST', str(tmp_path / 'stop.request'))
    monkeypatch.setattr(session, 'DELAYS', (0, 0, 0))
    launch = MagicMock()
    monkeypatch.setattr(vddf.subprocess, 'Popen', launch)
    reports = []

    def run(*segments, cancel=None, callback=None, **kwargs):
        def emit(doc):
            reports.append(doc)
            if callback:
                callback(doc)

        children = []
        for messages in segments:
            process = MagicMock()
            proc = process.__enter__.return_value
            proc.stdout = list(map(json.dumps, messages))
            proc.wait.return_value = 6 if 'error' in messages[-1] else 0
            children.append(process)
        launch.side_effect = children
        return vddf.record(tmp_path, 580, 10, False, emit, cancel=cancel, **kwargs)

    return run, launch, reports


def segment(tmp_path, number, error=True):
    path = tmp_path / ('record%d.npz' % number)
    np.savez(path, meta=np.array([0]), analog_A2=np.full(32, 140, dtype=np.uint8))
    final = dict(ok=not error, files=dict(npz=str(path), t0_s=0, kept_s=1),
                 hook=dict(events=0, result=dict(event=None, post_complete=False)))
    if error:
        final['error'] = dict(code='DEVICE_ERROR', message=session.STALL)
    else:
        final['acq'] = dict(stop_reason='hook')
        final['hook'] = dict(events=1, result=dict(event=dict(fall_s=0), post_complete=True))
    return [dict(started=True, plan={}), dict(A2={}, t_signal_s=1), final]


def journal(folder):
    return [json.loads(line) for line in next(folder.glob('*.jsonl')).read_text(encoding='utf-8').splitlines()]


def test_resume_then_confirm(tmp_path, replay, monkeypatch):
    run, launch, reports = replay
    clock = iter((100.0, 105.25))
    monkeypatch.setattr(session, 'time', MagicMock(monotonic=lambda: next(clock)))
    monkeypatch.setattr(session, '_wait', lambda *a: True)
    first = segment(tmp_path, 1)
    second = segment(tmp_path, 2, False)
    assert run(first, second, profile=vddf.Profile(20, 500, 'A1,A2,D1', 1.5)) == 0
    for call in launch.call_args_list:
        assert '20M' in call.args[0] and '500MB' in call.args[0] and 'A1,A2,D1' in call.args[0]
        assert call.kwargs['env']['OPENM454_VDDF_POST'] == '1.5'
    assert launch.call_count == 2
    assert 'OPENM454_VDDF_RETRY' not in launch.call_args_list[0].kwargs['env']
    assert launch.call_args.kwargs['env']['OPENM454_VDDF_RETRY'] == '1'
    assert 'retry1_vddf' in launch.call_args.args[0]
    rows = journal(tmp_path)
    assert [r['state'] for r in rows] == ['opening', 'stall', 'waiting', 'opening', 'resumed', 'finished']
    assert rows[-1]['triggered'] and rows[-1]['resumed'] == 1
    assert rows[-1]['total_gap_estimate_s'] == 4.25
    assert len(list(tmp_path.glob('*.json'))) == 2
    assert json.loads((tmp_path / 'record1.json').read_text())['error']['message'] == session.STALL
    assert json.loads((tmp_path / 'record2.json').read_text())['vddf_session']['retry'] == 1


@pytest.mark.parametrize('case', ['triggered', 'live_event', 'stop', 'error', 'bad_zip', 'metadata_error',
                                  'unknown', 'missing', 'disabled', 'finite', 'plan'])
def test_no_restart(tmp_path, replay, case):
    run, launch, reports = replay
    data = segment(tmp_path, 1)
    final = data[-1]
    options = {}
    if case == 'triggered':
        final['hook']['result']['event'] = {'fall_s': 0.9}
    elif case == 'live_event':
        data.insert(1, {'event': {'fall_s': 0.8}})
    elif case == 'stop':
        final['acq'] = {'stop_reason': 'stop_request'}
    elif case == 'error':
        final['error']['message'] = 'device failed'
    elif case == 'bad_zip':
        (tmp_path / 'record1.npz').write_bytes(b'incomplete')
    elif case == 'metadata_error':
        (tmp_path / 'record1.json').mkdir()
    elif case == 'unknown':
        del final['hook']['result']
    elif case == 'missing':
        final.pop('files')
    elif case == 'disabled':
        options['retries'] = 0
    elif case == 'finite':
        options['duration'] = '2s'
    elif case == 'plan':
        options['plan'] = True
    assert run(data, **options) == 6
    assert launch.call_count == 1
    assert not any(r.get('session', {}).get('state') == 'waiting' for r in reports)


def test_limit(tmp_path, replay):
    run, launch, reports = replay
    assert run(*(segment(tmp_path, i) for i in range(4))) == 6
    assert launch.call_count == 4
    assert journal(tmp_path)[-1]['state'] == 'limit'
    assert journal(tmp_path)[-1]['resumed'] == 3


@pytest.mark.parametrize('external', [False, True])
def test_cancel_during_wait(tmp_path, replay, external):
    run, launch, reports = replay
    cancel = threading.Event()

    def stop(doc):
        if doc.get('session', {}).get('state') == 'waiting':
            if external:
                Path(cli.STOP_REQUEST).touch()
            else:
                cancel.set()

    assert run(segment(tmp_path, 1), cancel=cancel, callback=stop) == 0
    assert launch.call_count == 1
    assert journal(tmp_path)[-1]['state'] == 'cancelled'
