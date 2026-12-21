"""Acquisition settings shared by the VDDF desktop and CLI."""
from dataclasses import dataclass

from . import vddf_hook
from .logger import SUSTAINED_BPS

RATES = (1, 5, 10, 20, 25, 50, 100)
BUFFERS = (300, 500, 1000, 2000, 4000)
ANALOG = {'A0': 'MOBUCK_SW', 'A1': 'VDDP', 'A2': 'VDDF', 'A3': 'VDDC'}
DIGITAL = {'D0': 'SLEEP_IO', 'D1': 'NORMAL_IO', 'D2': 'VDDF', 'D3': 'RESET_N',
           'D4': 'PMIC_INT', 'D5': 'WDT_IO', 'D6': '', 'D7': ''}
DEFAULT_CHANNELS = 'A0,A1,A2,A3,D0,D1,D2'


@dataclass(frozen=True)
class Profile:
    msa: int = 25
    ram_mb: int = 1000
    channels: str = DEFAULT_CHANNELS
    post_s: float = 1.0

    def __post_init__(self):
        if self.msa not in RATES or self.ram_mb not in BUFFERS:
            raise ValueError('采样率或缓存档位无效')
        if not 0 <= self.post_s <= 10:
            raise ValueError('触发后保留时间须在 0 至 10 秒之间')
        keys = self.channels.split(',')
        if 'A2' not in keys or len(set(keys)) != len(keys) or set(keys) - (ANALOG.keys() | DIGITAL.keys()):
            raise ValueError('通道必须包含 A2，且只能选 A0–A3 和 D0–D7，不能重复')

    @property
    def hz(self):
        return self.msa * 1_000_000

    @property
    def data_mb_s(self):
        # The loop writer packs the digital streams at one bit per enabled channel.
        keys = self.channels.split(',')
        return self.msa * sum(1 if k in ANALOG else 0.125 for k in keys)

    @property
    def window(self):
        return self.ram_mb / self.data_mb_s

    def pre_s(self, count):
        return self.window - self.post_s - (count - 1) / self.hz

    def validate(self, mv, mode, us, points):
        if not 0 < mv < 2400:
            raise ValueError('电压阈值须大于 0 且小于 2400 mV')
        count = vddf_hook.required_points(self.hz, mode, us, points)
        if self.data_mb_s * 1e6 > SUSTAINED_BPS:
            raise ValueError('超出持续监测建议带宽，请减少通道或降低采样率')
        # Leave room for the last USB block instead of overwriting the triggering sample.
        if self.pre_s(count) < 0.1:
            raise ValueError('缓存不足以保留跌落起点，请增加缓存或缩短触发后时长')
        return count

    def log_args(self, folder, cal=False, duration='forever'):
        analog = [key for key in ANALOG if key in self.channels.split(',')]
        def levels(small):
            return ','.join(k + '=' + ('1V' if k in ('A0', 'A1') else small) for k in analog)

        args = ['log', '-c', self.channels, '--rate', f'{self.msa}M', '--duration', duration,
                '--keep-last', '--vdiv', levels('500mV'), '--offset', levels('0.5V')]
        if 'A0' in analog:
            args += ['--probe', 'A0=10x', '--bw20', 'A0']
        return args + ['--threshold', '0.6V', '--ram', f'{self.ram_mb}MB', '--storage', 'ram',
                       '--tag', 'vddf', '--out', str(folder), '--hook', vddf_hook.__file__] + (['--cal'] if cal else [])
