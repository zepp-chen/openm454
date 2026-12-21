"""VDDC D2 profile, fully offline."""
import json

import numpy as np
import pytest

from openm454 import vddc, vddf_single as shot
from openm454.capture import Capture, load_capture
from openm454.scope import Scope


def trace(bits):
    return Capture(dict(analog_rate_hz=100_000_000, digital_rate_hz=400_000_000,
                        t0_digital_s=-10 / 400e6, t0_analog_s=-10 / 400e6,
                        applied={}, acq=dict(complete=True, triggered=True, duration_s=len(bits)/400e6)),
                   {'A2': np.zeros(len(bits)//4, np.uint8)}, {'D2': np.array(bits, np.uint8)})


def qualify(bits, trim=0):
    g = dict(sample_index=10, digital_depth=len(bits)+trim)
    return shot.qualify(trace(bits), 400, 'duration', 100, 2, profile=shot.VddcSingle(), geometry=g)


def test_digital_profile():
    profile = shot.VddcSingle('#70')
    st = profile.settings(375, False)
    plan = Scope().plan(st)
    g, hal = plan['geometry'], plan['hal']
    assert st.trig_source == 'D2' and st.trig_edge == 'fall' and st.trig_mode == 'normal'
    assert st.digital == ['D2'] and st.trig_retries == 0
    assert hal['digital'] == [0, 0, 1, 0, 0, 0, 0, 0] and hal['threshold_uv'] == 375000
    assert hal['trigger']['ch_type'] == 0 and hal['trigger']['ch_index'] == 2
    assert g['trig_domain'] == 'digital' and g['sample_index'] == 280_000_000
    assert g['analog_depth'] == 100_000_000 and g['digital_depth'] == 400_000_000
    assert st.bw20 == ['A0'] and st.probe == dict(A0=10, A1=1, A2=1, A3=1)
    assert profile.signals == dict(A0='SIMOBUCK_SW', A1='VDDC_LV', A2='VDDRF', A3='VDDS', D2='VDDC')
    assert profile.validate(400, 'duration', 100, 2) == 40001
    assert vddc.CONFIG.name != 'vddf_r5.json'


@pytest.mark.parametrize('bits,trim,expected', [
    ([1]*50000, 0, 'rejected'),
    ([0]*50000, 0, 'incomplete'),
    ([1]*10+[0]*40000+[1], 256, 'rejected'),
    ([1]*10+[0]*40000+[1], 257, 'incomplete'),
    ([1]*10+[0]*40000, 0, 'incomplete'),
    ([1]*10+[0]*40001, 0, 'confirmed'),
    ([1]*10+[0]*40001+[1], 0, 'confirmed'),
])
def test_d2_only(bits, trim, expected):
    reason, result = qualify(bits, trim)
    assert reason == expected
    if expected == 'confirmed':
        assert result['event']['channel'] == 'D2'
        assert result['event']['relative_to_trigger_s'] == 0
        assert result['event']['confirmed_sample'] == 40010


def test_cross_block():
    bits = np.ones(1_080_000, np.uint8)
    bits[10] = 0
    bits[999_999:] = 0
    verdict, stats = qualify(bits)
    assert verdict == 'confirmed' and stats['short_pulses'] == 1
    assert stats['event']['confirmed_sample'] == 1_039_999


@pytest.mark.parametrize('profile_type', [shot.VddcSingle, shot.VddfD2Single])
def test_d2_rearm_and_metadata(tmp_path, monkeypatch, capsys, profile_type):
    profile = profile_type('#92')
    seq = iter([trace([1]*10+[0]+[1]*50000), trace([1]*10+[0]*40001)])
    monkeypatch.setattr(Scope, 'open', lambda self: self)
    monkeypatch.setattr(Scope, 'capture', lambda self, st, **kw: next(seq))
    original = shot.qualify

    def shortened(cap, *args, **kw):
        kw['geometry'] = dict(sample_index=10, digital_depth=50034)
        return original(cap, *args, **kw)

    monkeypatch.setattr(shot, 'qualify', shortened)
    rows = []
    shot.run(tmp_path, profile.default_mv, 100, False, rows.append, mode='duration', points=2,
             profile=profile)
    assert rows[-1]['shot']['filtered_frames'] == 1
    path, = tmp_path.glob(f'*_{profile.key}_single.npz')
    meta = load_capture(path).meta
    doc = json.loads(path.with_suffix('.json').read_text())
    assert 'vddf' not in meta and 'vddf' not in doc
    assert doc[profile.key] == meta[profile.key] and meta[profile.key]['unit'] == '#92'
    assert doc[profile.key]['signals']['D2'] == profile.rail
    assert doc[profile.key]['threshold_mv'] == profile.default_mv
    assert doc['hook']['result']['event']['channel'] == 'D2'
    vddc.review(meta)
    output = capsys.readouterr().out
    assert '已确认 D2' in output and f'D2 {profile.rail} 下降沿' in output


@pytest.mark.parametrize('bits,text', [([0]*8, '全低'), ([1]*8, '全高'), ([1,0]*4, '跳变')])
def test_level_probe(monkeypatch, bits, text):
    monkeypatch.setattr(Scope, 'open', lambda self: self)

    def read(self, st):
        assert st.trig_mode == 'force' and st.threshold == .4
        assert self.plan(st)['geometry']['digital_depth'] == 4_000_000
        return trace(bits)

    monkeypatch.setattr(Scope, 'capture', read)
    assert text in vddc.check_level(400)


def test_vddf_d2_settings():
    p = shot.VddfD2Single('#70')
    assert p.default_mv == 580 and p.validate(p.default_mv, 'duration', 100, 2) == 40001
    assert p.config_name != vddc.CONFIG.name and p.output_dir != vddc.DEFAULT_OUT.name
    assert p.signals == dict(shot.VddcSingle().signals, D2='VDDF')
    st = p.settings(p.default_mv, False)
    hal = Scope().plan(st)['hal']
    assert st.trig_source == 'D2' and st.trig_edge == 'fall' and st.digital == ['D2']
    assert hal['threshold_uv'] == 580000 and hal['trigger']['ch_index'] == 2
    assert hal['trigger']['ch_type'] == 0
    assert st.probe == dict(A0=10, A1=1, A2=1, A3=1)
