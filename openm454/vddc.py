"""Independent power rail single-shot monitor for the SIMOBUCK bench."""
import json
import os
from pathlib import Path
import queue
import threading

from . import vddf_single as shot
from .paths import ROOT

CONFIG = Path(ROOT) / 'state' / 'vddc_d2.json'
DEFAULT_OUT = Path(ROOT) / 'captures' / 'VDDC'
UNITS = ('未指定', '#70', '#92')


def check_level(mv, profile_type=shot.VddcSingle):
    """One short forced acquisition, with the same comparator threshold as the shot."""
    profile = profile_type()
    profile.validate(mv, 'duration', 100, 2)
    st = profile.settings(mv, False)
    st.duration, st.trig_mode, st.timeout = .01, 'force', 3
    with shot.Scope() as scope:
        cap = scope.capture(st)
    if profile.source == 'A3':
        if not cap.meta['acq']['complete'] or not len(cap.analog.get('A3', ())):
            raise ValueError('没有完整的 A3 波形，请检查仪器连接')
        samples = cap.volts('A3') * 1000
        low, mean, high = samples.min(), samples.mean(), samples.max()
        verdict = ('全程低于门限，请核对 VDDF 测点、供电和探头倍率。' if high < mv else
                   '短测期间有越限，请检查波形与接地。' if low < mv else
                   '短测期间未低于门限，可做正常关机验证。')
        return f'A3 VDDF  最低 {low:.1f} / 均值 {mean:.1f} / 最高 {high:.1f} mV。{verdict}'
    bits = cap.digital.get('D2')
    if not cap.meta['acq']['complete'] or bits is None or not len(bits):
        raise ValueError('没有完整的 D2 数据，请核对数字排线和 USB')
    high = int(bits.sum())
    if not high:
        return 'D2 全低，无法等待新的下降沿。请核对手表供电、D2 接线、GND 和数字门限。'
    if high != len(bits):
        return f'D2 存在跳变，高电平占 {high/len(bits):.4%}。请核对负载、接地和门限。'
    return '短测期间 D2 全高。请再用一次正常关机验证下降沿。'


def review(meta):
    """Report the recorded digital decision, even if the JSON sidecar was moved."""
    key = 'vddf_d2' if 'vddf_d2' in meta else 'vddc'
    cfg = meta[key]
    rail = cfg['signals']['D2']
    stats = meta[key + '_result']
    print('机器', cfg['unit'], '  '.join(f'{ch} {name}' for ch, name in cfg['signals'].items()))
    print(f"模拟 {meta['analog_rate_hz']/1e6:g} MSa/s，D2 {meta['digital_rate_hz']/1e6:g} MSa/s")
    print(f"D2 {rail} 下降沿，数字门限设定 {cfg['threshold_mv']:g} mV，连续低电平要求 "
          f"{cfg['low_us']:g} µs（{cfg['required_points']:,} 点）")
    print('过滤短脉冲', stats['short_pulses'], '次，最长低电平', stats['longest_points'], '点')
    hit = stats.get('event')
    if hit:
        print(f"已确认 D2 持续低电平，起点相对硬件触发 {hit['relative_to_trigger_s']*1e6:+.4f} µs")
    else:
        print('未确认持续低电平', stats.get('review_reason', ''))
    print(f'D2 只记录逻辑电平，无法还原 {rail} 电压。A2 是 VDDRF。')


def main(profile_type=shot.VddcSingle):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    rail = profile_type.rail
    ch = profile_type.source
    analog = ch == 'A3'
    kind = '模拟' if analog else '数字'
    check_label = '检查 A3 电压' if analog else '检查 D2 电平'
    a3 = profile_type().signals['A3']
    config = Path(ROOT) / 'state' / profile_type.config_name
    default_out = Path(ROOT) / 'captures' / profile_type.output_dir
    root = tk.Tk()
    root.title(f'OpenM454  ·  R6.2    /    {ch} {rail} {kind}触发')
    box = ttk.Frame(root, padding=18)
    box.pack(fill='both', expand=True)
    box.columnconfigure(1, weight=1)
    init = {}
    notice = f'先关闭 DSWave 和其他采集程序。手表开机后先点“{check_label}”。'
    if config.exists():
        try:
            saved = json.loads(config.read_text(encoding='utf8'))
            if not isinstance(saved, dict) or saved.get('unit') not in UNITS:
                raise ValueError
            profile_type().validate(float(saved['mv']), 'duration', float(saved['us']), 2)
            init = saved
        except (OSError, ValueError, KeyError, TypeError):
            notice = '配置读取失败，已恢复默认参数。请核对接线和数字门限。'
    unit = tk.StringVar(value=init.get('unit', UNITS[0]))
    mv = tk.StringVar(value=init.get('mv', profile_type.default_mv))
    us = tk.StringVar(value=init.get('us', 100))
    folder = tk.StringVar(value=init.get('out') or str(default_out))
    rule, status, last = tk.StringVar(), tk.StringVar(value=notice), tk.StringVar()
    events, cancel = queue.Queue(), threading.Event()
    busy = False

    def line(row, text, **kw):
        opts = {'text': text} if isinstance(text, str) else {'textvariable': text}
        ttk.Label(box, **opts, **kw).grid(row=row, column=0, columnspan=3, sticky='w', pady=4)

    line(0, f'{ch}   {rail}     /     硬件单次下降沿', font=('Microsoft YaHei UI', 15, 'bold'))
    line(1, f'A0  SIMOBUCK_SW ×10 · 20 MHz      A1  VDDC_LV      A2  VDDRF      A3  {a3}')
    inputs_note = '数字通道已关闭' if analog else '仅 D2 数字 400 MSa/s'
    line(2, f'A1–A3 ×1 全带宽    ·    模拟各 100 MSa/s    ·    {inputs_note}')
    line(3, f'触发前 700 ms / 后 300 ms    ·    约 {400 if analog else 450} MB    ·    重新布防期间有采集空窗',
         foreground='#855020')
    inputs = []
    for i, (label, var) in enumerate([('手表编号', unit), (f'{ch} {kind}门限 (mV)', mv),
                                       ('低于门限 (µs)' if analog else '持续低电平 (µs)', us), ('波形根目录', folder)], 4):
        ttk.Label(box, text=label).grid(row=i, column=0, sticky='w', padx=(0, 12), pady=5)
        w = (ttk.Combobox(box, values=UNITS, textvariable=unit, state='readonly') if i == 4
             else ttk.Entry(box, textvariable=var, width=48))
        w.grid(row=i, column=1, sticky='ew')
        inputs.append(w)

    def browse():
        path = filedialog.askdirectory()
        if path:
            folder.set(path)

    pick = ttk.Button(box, text='浏览', command=browse)
    pick.grid(row=7, column=2, padx=(10, 0))
    line(8, rule, foreground='#006962')
    line(9, 'A3 接 VDDF，使用 ×1 探头和直流耦合。请核对开机电压。' if analog else
         f'D2 只接 {rail}，默认门限 {profile_type.default_mv} mV。若全低，请先核对飞线电压和数字地。')
    ttk.Separator(box).grid(row=10, columnspan=3, sticky='ew', pady=10)
    line(11, last, foreground='#006962', wraplength=590)
    line(12, status, wraplength=590)
    controls = ttk.Frame(box)
    controls.grid(row=13, columnspan=3, sticky='w', pady=(10, 0))

    def params():
        threshold, width = float(mv.get()), float(us.get())
        n = profile_type().validate(threshold, 'duration', width, 2)
        if not folder.get().strip():
            raise ValueError('请指定波形根目录')
        return threshold, width, unit.get(), Path(folder.get().strip()).resolve(), n

    def update(*_):
        try:
            *_, n = params()
            rule.set(f'{ch} 先达到门限，再连续 {n:,} 点低于门限。短脉冲恢复后自动重新布防。')
        except (OSError, ValueError) as exc:
            rule.set(str(exc))

    def worker(check, threshold, width, watch, path):
        try:
            if check:
                events.put({'text': check_level(threshold, profile_type)})
            else:
                shot.run(path / watch, threshold, width, False, events.put, mode='duration',
                         points=2, cancel=cancel, profile=profile_type(watch))
        except Exception as exc:
            events.put({'text': '操作失败，已停止。' + str(exc)})
        finally:
            events.put({'done': True})

    def disable(value):
        nonlocal busy
        busy = value
        for w in inputs + [pick, start, test, save]:
            w.configure(state='disabled' if busy else 'normal')
        if not busy:
            inputs[0].configure(state='readonly')
            stop.configure(state='disabled')

    def submit(action):
        try:
            threshold, width, watch, path, _ = params()
            if action == 'save':
                d = dict(unit=watch, mv=threshold, us=width)
                if path != default_out.resolve():
                    d['out'] = str(path)
                config.parent.mkdir(parents=True, exist_ok=True)
                tmp = config.with_suffix(f'.{os.getpid()}.tmp')
                tmp.write_text(json.dumps(d, ensure_ascii=False), encoding='utf8')
                tmp.replace(config)
                status.set(f'已保存独立的 {rail} 设置。')
                return
        except (OSError, ValueError) as exc:
            messagebox.showerror('参数无效', str(exc))
            return
        check = action == 'test'
        disable(True)
        cancel.clear()
        last.set('')
        status.set(f'正在短测 {ch}…' if check else '正在连接 M454…')
        if not check:
            stop.configure(state='normal')
        threading.Thread(target=worker, args=(check, threshold, width, watch, path), daemon=True).start()

    def request_stop():
        cancel.set()
        stop.configure(state='disabled')
        status.set('正在停止。已开始读回的帧会保存。')

    def button(label, fn):
        w = ttk.Button(controls, text=label, command=fn)
        w.pack(side='left', padx=(0, 10))
        return w

    test = button(check_label, lambda: submit('test'))
    start = button('开始单次', lambda: submit('start'))
    stop = button('停止等待', request_stop)
    save = button('保存配置', lambda: submit('save'))
    disable(False)
    for v in (us, mv, folder):
        v.trace_add('write', update)
    update()

    poll_id = None

    def poll():
        nonlocal poll_id
        while not events.empty():
            msg = events.get_nowait()
            if 'done' in msg:
                disable(False)
            elif 'text' in msg:
                status.set(msg['text'])
            elif 'files' in msg:
                info = msg['single']
                name = {'confirmed': f'已确认 {ch} {rail} 持续低于门限', 'incomplete': '证据不足，已保留待复核帧',
                        'cancelled_frame': '已停止，保留最后一帧'}[info['disposition']]
                last.set(f"{name}    ·    已过滤 {info['filtered_frames']} 帧")
                status.set(msg['files']['npz'])
            elif 'shot' in msg:
                row = msg['shot']
                state = row['state']
                if state == 'rearm':
                    last.set(f"已过滤 {row['filtered_frames']} 帧    ·    上帧最长低电平 {row['longest_points']:,} 点")
                if state == 'cancelled':
                    status.set('已停止等待。')
                elif not cancel.is_set():
                    notice = {'waiting': f'预填充约 0.7 秒后等待 {ch} 下降沿。等待期间没有实时读数。',
                              'reading': f'正在读回并复核 {ch}…', 'rearm': '正在重新布防…',
                              'saving': '正在保存波形…'}.get(state)
                    if notice:
                        status.set(notice)
        poll_id = root.after(120, poll)

    def close():
        if busy:
            messagebox.showinfo('采集中', '请先停止等待或等本次读回完成。')
        else:
            root.after_cancel(poll_id)
            root.destroy()

    root.protocol('WM_DELETE_WINDOW', close)
    poll()
    root.mainloop()


if __name__ == '__main__':
    main()
