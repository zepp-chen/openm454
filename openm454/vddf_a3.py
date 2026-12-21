"""VDDF analog falling edge on A3. No digital inputs are required."""
from . import vddc
from .vddf_single import VddfA3Single


def review(meta, codes):
    """Use the A3 scale and event embedded in the NPZ, without the JSON sidecar."""
    cfg = meta['vddf_a3']
    stats = meta['vddf_a3_result']
    scale = meta['channels']['A3']
    mv_per_code = scale['volts_per_code'] * scale['probe'] * 1000
    low, mean, high = [(float(x) - scale['zero_code']) * mv_per_code
                       for x in (codes.min(), codes.mean(), codes.max())]
    print('机器', cfg['unit'], '  '.join(f'{ch} {name}' for ch, name in cfg['signals'].items()))
    print(f"A3 VDDF 模拟下降沿，{meta['analog_rate_hz']/1e6:g} MSa/s，门限设定 {cfg['threshold_mv']:g} mV，"
          f"低于门限 {cfg['low_us']:g} µs（{cfg['required_points']:,} 点）")
    level = meta.get('applied', {}).get('trigger', {}).get('level_v')
    if level is not None:
        print(f'硬件触发档位 {level*1000:.2f} mV')
    print(f'A3 VDDF  最低 {low:.2f} / 均值 {mean:.2f} / 最高 {high:.2f} mV')
    print('过滤短脉冲', stats['short_pulses'], '次，最长低压', stats['longest_points'], '点')
    hit = stats.get('event')
    if hit:
        print(f"已确认 A3 持续低压，起点相对硬件触发 {hit['relative_to_trigger_s']*1e6:+.4f} µs")
    else:
        print('未确认持续低压', stats.get('review_reason', ''))


def main():
    vddc.main(VddfA3Single)


if __name__ == '__main__':
    main()
