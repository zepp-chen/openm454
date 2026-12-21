"""A3 analog trigger and offline VDDF qualification."""
import numpy as np
import pytest

from openm454 import vddc, vddf_a3, vddf_single as shot
from openm454.capture import Capture, load_capture


def trace(codes):
    scale = dict(zero_code=99, volts_per_code=4/235, probe=1)
    meta = dict(analog_rate_hz=100_000_000, t0_analog_s=-10/100e6, channels={'A3': scale},
                applied=dict(trigger=dict(level_v=.57872)),
                acq=dict(complete=True, triggered=True, duration_s=len(codes)/100e6))
    return Capture(meta, {'A3': np.array(codes, np.uint8), 'A2': np.zeros(len(codes), np.uint8)})


def test_analog_A3_plan(tmp_path):
    rows = []
    p = shot.VddfA3Single('#70')
    st = p.settings(580, False)
    assert st.digital == [] and st.analog == ['A0', 'A1', 'A2', 'A3']
    assert st.trig_source == 'A3' and st.trig_edge == 'fall' and st.trig_level == .58
    assert st.trig_mode == 'normal' and st.trig_pos == 70 and st.bw20 == ['A0']
    assert st.probe == dict(A0=10, A1=1, A2=1, A3=1)
    hal = shot.Scope().plan(st)['hal']
    assert not any(hal['digital']) and hal['trigger']['ch_type'] == 1
    assert hal['trigger']['ch_index'] == 3 and hal['analog'][3]['trig_level_code'] == 133
    shot.run(tmp_path, 580, 100, False, rows.append, mode='duration', points=2, plan=True, profile=p)
    g, cfg = rows[0]['plan'], rows[0]['vddf_a3']
    assert g['digital_rate'] is None and not g['digital_depth']
    assert g['sample_index'] == 70_000_000 and g['analog_depth'] == 100_000_000
    assert cfg['required_points'] == 10001 and cfg['signals'] == dict(
        A0='SIMOBUCK_SW', A1='VDDC_LV', A2='VDDRF', A3='VDDF')


@pytest.mark.parametrize('codes,expected', [
    ([150]*20000, 'rejected'),  # A2 low throughout must not trigger
    ([150]*10+[133]*10000+[134], 'rejected'),
    ([150]*10+[133]*10001, 'confirmed'),
    ([150]*10+[133]*10000, 'incomplete'),
    ([133]*20000, 'incomplete')])
def test_a3_decisions(codes, expected):
    verdict, stats = shot.qualify(trace(codes), 580, 'duration', 100, 2, profile=shot.VddfA3Single())
    assert verdict == expected
    if stats['confirmed']:
        assert stats['event']['channel'] == 'A3' and stats['event']['confirmed_sample'] == 10010


def test_a3_read_and_review(tmp_path, monkeypatch, capsys):
    profile = shot.VddfA3Single('#92')
    monkeypatch.setattr(shot.Scope, 'open', lambda self: self)

    def read(self, st, **kwargs):
        assert st.trig_source == 'A3' and not st.digital
        if st.trig_mode == 'force':
            assert st.duration == .01
            return trace([146]*10)
        return trace([146]*10+[120]*10001)

    monkeypatch.setattr(shot.Scope, 'capture', read)
    msg = vddc.check_level(580, type(profile))
    assert 'A3 VDDF' in msg and '均值 800.0' in msg and 'D2' not in msg
    rows = []
    shot.run(tmp_path, 580, 100, False, rows.append, mode='duration', points=2, profile=profile)
    cap = load_capture(next(tmp_path.glob('*_vddf_a3_single.npz')))
    assert not cap.digital and cap.meta['vddf_a3']['unit'] == '#92'
    vddf_a3.review(cap.meta, cap.analog['A3'])
    out = capsys.readouterr().out
    assert '已确认 A3' in out and '578.72 mV' in out and '最低 357.45' in out
