"""Watch power monitor. Run python -m openm454.vddf for the desktop panel."""
import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading

from . import cli, vddf_hook, vddf_single
from .errors import DscopeError
from .units import si
from .paths import ROOT
from .vddf_profile import ANALOG, BUFFERS, DEFAULT_CHANNELS, DIGITAL, Profile, RATES
from .vddf_session import Session

CONFIG = Path(ROOT) / 'state' / 'vddf_r5.json'
LABELS = {'direct': '直接触发', 'points': '连续点触发', 'duration': '持续时间触发'}


def describe(mode, width, points, rate=25_000_000):
    count = vddf_hook.required_points(rate, mode, width, points)
    if count == 1:
        return '1 个低样点即触发，可能捕获瞬时干扰'
    return '需要连续 %s 个低样点，首尾跨度 %g µs' % (format(count, ','), (count - 1) * 1e6 / rate)


def summary(stats):
    n = stats['longest_points']
    span = ('%g µs' % stats['longest_us']) if n > 1 else ('脉宽未知' if n else '—')
    return '越限 {:,} 次     已过滤 {:,} 次     最长 {:,} 点（{}）'.format(
        stats['crossings'], stats['short_pulses'], n, span)


def log_args(folder, cal=False, duration='forever', profile=Profile()):
    return profile.log_args(folder, cal, duration)


def save_settings(settings):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(f'.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf8')
    tmp.replace(CONFIG)


def restore(args):
    if not CONFIG.is_file():
        return ''
    try:
        d = json.loads(CONFIG.read_text(encoding='utf8'))
        profile = Profile(int(d['msa']), int(d['ram_mb']), str(d['channels']), float(d['post_s']))
        mv, width, count = float(d['mv']), float(d['us']), int(d['points'])
        single = d.get('single') is True
        (vddf_single.Single() if single else profile).validate(mv, d['mode'], width, count)
        retry = int(d['retries'])
        if not 0 <= retry <= 10:
            raise ValueError('重试次数无效')
        out = Path(d['out']) if d.get('out') else args.out
        vars(args).update(vars(profile), mv=mv, us=width, points=count, mode=d['mode'], retries=retry, out=out)
        if 'single' in d:
            args.single = single
        return '已加载配置'
    except (ValueError, KeyError, OSError, TypeError, OverflowError):
        return '已保存的配置无效，使用启动参数'


def record(folder, mv, us, cal, emit, plan=False, duration='forever', retries=3, cancel=None,
           mode='duration', points=2, profile=Profile()):
    """Only continuous runs may reopen. Each recording has its own hook and output."""
    if isinstance(profile, vddf_single.Single):
        timeout = None if cli.is_forever(duration) else si(duration, 's', '--duration')
        if timeout is not None and timeout <= 0:
            raise ValueError('等待超时必须大于零')
        return vddf_single.run(folder, mv, us, cal, emit, mode=mode, points=points, plan=plan,
                               cancel=cancel, timeout=timeout)
    profile.validate(mv, mode, us, points)
    if not 0 <= retries <= 10:
        raise ValueError('自动重试次数应为 0 至 10 的整数')
    if plan or not cli.is_forever(duration):
        return _once(folder, mv, us, cal, emit, plan, duration, mode=mode, points=points, profile=profile)
    session = Session(folder, retries, emit, cancel)
    return session.run(lambda s: _once(folder, mv, us, cal, emit, plan, duration, s, mode, points, profile))


def _once(folder, mv, us, cal, emit, plan, duration, session=None, mode='duration', points=2, profile=Profile()):
    cmd = [sys.executable, '-m', 'openm454', *log_args(folder, cal, duration, profile)]
    if plan:
        cmd.append('--plan')
    count = profile.validate(mv, mode, us, points)
    config = dict(threshold_mv=mv, low_us=us if mode == 'duration' else None, post_s=profile.post_s,
                  rate_hz=profile.hz, ram_mb=profile.ram_mb, channels=profile.channels.split(','),
                  mode=mode, required_points=count)
    env = dict(os.environ, PYTHONIOENCODING='utf-8', OPENM454_VDDF_MV=str(mv),
               OPENM454_VDDF_US=str(us if mode == 'duration' else 10),
               OPENM454_VDDF_POST=str(profile.post_s),
               OPENM454_VDDF_MODE=mode, OPENM454_VDDF_POINTS=str(count))
    env.pop('OPENM454_VDDF_RETRY', None)
    if session and session.attempt:
        env['OPENM454_VDDF_RETRY'] = '1'
        cmd[cmd.index('--tag') + 1] = 'retry%d_vddf' % session.attempt
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, encoding='utf-8', env=env,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
        for line in proc.stdout:
            doc = json.loads(line)
            if session:
                session.observe(doc)
                if doc.get('started') and session.cancel.is_set():
                    Path(cli.STOP_REQUEST).touch()
            path = doc.get('files', {}).get('npz')
            if 'plan' in doc or path:
                doc['vddf'] = config.copy()
            if path:
                sidecar = Path(path).with_suffix('.json')
                try:
                    sidecar.write_text(json.dumps(doc, indent=2), encoding='utf-8')
                except OSError as exc:
                    doc['metadata_error'] = str(exc)
            emit(doc)
        return proc.wait()


def panel(args):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title('OpenM454   ·   VDDF 掉电监测   /   R5.1 双模式')
    root.minsize(710, 515)
    box = ttk.Frame(root, padding=(18, 12))
    box.pack(expand=True, fill='both')
    box.columnconfigure(1, weight=1)
    switch = ttk.Frame(box)
    switch.grid(row=0, column=0, columnspan=3, sticky='w')
    ttk.Label(switch, text='A2   VDDF', font=('Microsoft YaHei UI', 13, 'bold')).pack(side='left', padx=(0, 14))
    single = tk.BooleanVar(value=args.single)
    switches = []
    for flag, label in [(False, '持续监测'), (True, '硬件单次 100M')]:
        btn = ttk.Radiobutton(switch, text=label, variable=single, value=flag)
        btn.pack(side='left', padx=(0, 12))
        switches.append(btn)
    ttk.Label(box, text='开始前请关闭 DSWave', foreground='#566675').grid(row=0, column=1, columnspan=2, sticky='e')
    options = ttk.Frame(box)
    options.grid(row=1, column=0, columnspan=3, sticky='ew', pady=(6, 9))
    mv, us, folder = [tk.StringVar(value=str(v)) for v in (args.mv, args.us, args.out)]
    msa, ram, post = [tk.StringVar(value=str(v)) for v in (args.msa, args.ram_mb, args.post_s)]
    fields = list(switches)
    read_only = []
    continuous = ttk.Frame(options)
    continuous.pack(fill='x')
    fixed = ttk.Frame(options)
    ttk.Label(fixed, text='模拟 100 MSa/s    A0 MOBUCK_SW ×10    A1 VDDP / A2 VDDF / A3 VDDC ×1').pack(anchor='w')
    ttk.Label(fixed, text='数字 200 MSa/s    D0 SLEEP_IO    D1 NORMAL_IO    D2 VDDF    ·    0.6 V').pack(anchor='w')
    ttk.Label(fixed, text='A2 常规下降沿    ·    触发前 700 ms / 后 300 ms    ·    读回整帧后过滤，重布防有空窗',
              foreground='#945121').pack(anchor='w', pady=(5, 0))
    rates = ttk.Frame(continuous)
    rates.pack(fill='x')
    for label, var, values in [('采样率 (MSa/s)', msa, RATES), ('缓存 (MB)', ram, BUFFERS),
                               ('确认后保留 (s)', post, None)]:
        ttk.Label(rates, text=label).pack(side='left', padx=(0, 7))
        if values:
            ctrl = ttk.Combobox(rates, textvariable=var, values=values, state='readonly', width=7)
            read_only.append(ctrl)
        else:
            ctrl = ttk.Entry(rates, textvariable=var, width=7)
        ctrl.pack(side='left', padx=(0, 17))
        fields.append(ctrl)
    channels = {}
    for group, labels in [('模拟', ANALOG), ('数字', DIGITAL)]:
        row = ttk.Frame(continuous)
        row.pack(fill='x', pady=(6, 0))
        ttk.Label(row, text=group, width=6).grid(row=0, column=0, sticky='w')
        for i, (key, text) in enumerate(labels.items()):
            channels[key] = tk.BooleanVar(value=key in args.channels.split(','))
            cb = ttk.Checkbutton(row, text=(key+'  '+text).rstrip(), variable=channels[key], width=16)
            cb.grid(row=i//4, column=1+i%4, sticky='w', padx=(0, 5))
            if key == 'A2':
                cb.configure(state='disabled')
            else:
                fields.append(cb)
    ttk.Label(continuous, text='A0 ×10 / 20 MHz    ·    A1–A3 ×1    ·    数字门限 0.6 V    ·    A2 固定为触发源',
              foreground='#566675').pack(anchor='w', pady=(4, 0))
    estimate = ttk.Label(options)
    estimate.pack(anchor='w', pady=(4, 0))

    def acquisition():
        if single.get():
            return vddf_single.Single()
        return stream_profile()

    def stream_profile():
        return Profile(int(msa.get()), int(ram.get()),
                       ','.join(k for k, v in channels.items() if v.get()), float(post.get()))

    mode = tk.StringVar(value=args.mode)
    points = tk.StringVar(value=str(args.points))
    hint = tk.StringVar()
    ttk.Label(box, text='触发方式').grid(row=2, column=0, sticky='w')
    modes = ttk.Frame(box)
    modes.grid(row=2, column=1, columnspan=2, sticky='w', pady=(0, 6))
    for key, title in LABELS.items():
        radio = ttk.Radiobutton(modes, text=title, variable=mode, value=key)
        radio.pack(side='left', padx=(0, 18))
        fields.append(radio)
    for row, label, var in [(3, '电压阈值 (mV)', mv), (6, '波形目录', folder)]:
        ttk.Label(box, text=label).grid(row=row, column=0, sticky='w', padx=(0, 15))
        entry = ttk.Entry(box, textvariable=var)
        entry.grid(row=row, column=1, sticky='ew', pady=5)
        fields.append(entry)

    qualifier = ttk.Label(box)
    qualifier.grid(row=4, column=0, sticky='w', padx=(0, 15))
    value = ttk.Entry(box)
    value.grid(row=4, column=1, sticky='ew', pady=5)
    fields.append(value)
    ttk.Label(box, textvariable=hint, foreground='#006962').grid(
        row=5, column=1, columnspan=2, sticky='w', pady=(0, 6))

    def parameters():
        kind = mode.get()
        width = float(us.get()) if kind == 'duration' else 100
        count = int(points.get()) if kind == 'points' else 2
        return kind, width, count

    def show_rule(*_):
        try:
            profile = acquisition()
            kind, width, count = parameters()
            hint.set(describe(kind, width, count, profile.hz))
            n = profile.validate(float(mv.get()), kind, width, count)
            if single.get():
                estimate.configure(foreground='#006962', text='1 秒 / 帧    ·    约 475 MB    ·    仅保存确认或待复核帧')
                return
            estimate.configure(foreground='#006962', text=(
                '预计可持续    %.3f MB/s    ·    缓存 %.2f s    ·    跌落前约 %.2f s    ·    间隔 %g ns' %
                (profile.data_mb_s, profile.window, profile.pre_s(n), 1000 / profile.msa)))
        except ValueError as exc:
            msg = str(exc) if not str(exc).isascii() else '请检查输入的数值'
            estimate.configure(text=msg, foreground='#b34622')
            hint.set('')

    def select_mode(*_):
        kind = mode.get()
        if kind == 'direct':
            qualifier.grid_remove()
            value.grid_remove()
        else:
            qualifier.configure(text='连续点数' if kind == 'points' else '持续时间 (µs)')
            value.configure(textvariable=points if kind == 'points' else us)
            qualifier.grid()
            value.grid()
        show_rule()

    mode.trace_add('write', select_mode)
    for var in (points, us, mv, msa, ram, post, *channels.values()):
        var.trace_add('write', show_rule)
    select_mode()

    def choose():
        folder.set(filedialog.askdirectory(parent=root) or folder.get())

    browse = ttk.Button(box, text='浏览', command=choose)
    browse.grid(row=6, column=2, padx=(10, 0))
    fields.append(browse)
    retries = tk.StringVar(value=str(args.retries if cli.is_forever(args.duration) else 0))
    retry_label = ttk.Label(box, text='STALL 自动重试次数')
    retry_label.grid(row=7, column=0, sticky='w')
    retry_box = ttk.Spinbox(box, from_=0, to=10, width=5, textvariable=retries, state='readonly')
    retry_box.grid(row=7, column=1, sticky='w', pady=5)
    if cli.is_forever(args.duration):
        fields.append(retry_box)
    else:
        retry_box.configure(state='disabled')
    retry_note = ttk.Label(box, text='0 关闭重试，恢复期间有采集空窗')
    retry_note.grid(row=7, column=1, columnspan=2, padx=(84, 0), sticky='w')
    status = tk.StringVar(value=args.notice or '就绪   ·   先等 A2 正常，再判断下跌。带宽为估算值，请先试采。')
    reading = tk.StringVar(value='VDDF   —')
    history = tk.StringVar(value='已恢复 0 次')
    counters = tk.StringVar(value='本段统计   —')
    ttk.Separator(box).grid(row=8, column=0, columnspan=3, sticky='ew', pady=(12, 4))
    ttk.Label(box, textvariable=reading, font=('Microsoft YaHei UI', 12)).grid(
        row=9, column=0, columnspan=3, sticky='w', pady=(6, 4))
    ttk.Label(box, textvariable=counters, foreground='#006962', wraplength=620,
              font=('Microsoft YaHei UI', 11, 'bold')).grid(row=10, column=0, columnspan=3, sticky='w', pady=4)
    ttk.Label(box, textvariable=history, wraplength=620).grid(row=11, column=0, columnspan=3, sticky='w')
    ttk.Label(box, textvariable=status, wraplength=620).grid(row=12, column=0, columnspan=3, sticky='w', pady=5)
    actions = ttk.Frame(box)
    actions.grid(row=13, column=0, columnspan=3, sticky='w', pady=12)
    messages = queue.Queue()
    cancel = threading.Event()
    active = False

    def worker(params):
        try:
            folder_path, threshold, width, cal, retry_limit, kind, count, profile = params
            if isinstance(profile, vddf_single.Single):
                code = record(folder_path, threshold, width, cal, messages.put, duration=args.duration,
                              cancel=cancel, mode=kind, points=count, profile=profile)
                messages.put({'exit': code})
                return
            completed = False

            def publish(doc):
                nonlocal completed
                if doc.get('session', {}).get('state') == 'opening':
                    completed = False
                completed = completed or bool(doc.get('files', {}).get('npz') or doc.get('error'))
                messages.put(doc)

            code = record(folder_path, threshold, width, cal, publish, duration=args.duration,
                          retries=retry_limit, cancel=cancel, mode=kind, points=count, profile=profile)
            if not completed and not cancel.is_set():
                messages.put({'error': {'message': '采集已结束，未收到波形文件。请检查设备连接和保存目录。'}})
            messages.put({'exit': code})
        except DscopeError as exc:
            messages.put({'error': exc.to_dict(), 'exit': exc.exit_code})
        except Exception as exc:
            messages.put({'error': {'message': str(exc)}, 'exit': 1})

    def validated():
        kind, width, count = parameters()
        profile = acquisition()
        threshold = float(mv.get())
        profile.validate(threshold, kind, width, count)
        if not folder.get().strip():
            raise ValueError('请输入保存目录')
        return (Path(folder.get()).expanduser().resolve(), threshold, width, args.cal,
                int(retries.get()), kind, count, profile)

    def save():
        try:
            path, threshold, width, _, retry, kind, count, profile = validated()
            is_single = isinstance(profile, vddf_single.Single)
            if is_single:
                try:
                    profile = stream_profile()
                except ValueError:
                    profile = Profile()
            settings = dict(vars(profile), single=is_single, mv=threshold, us=width, points=count, retries=retry, mode=kind)
            if path != (Path(ROOT) / 'captures').resolve():
                settings['out'] = str(path)
            save_settings(settings)
            status.set('已保存配置，下次打开监测面板时自动加载。')
        except (ValueError, OSError) as exc:
            messagebox.showerror('无法保存配置', str(exc))

    def start():
        try:
            params = validated()
        except (ValueError, OSError) as exc:
            messagebox.showerror('参数错误', str(exc))
            return
        for widget in fields + [begin]:
            widget.configure(state='disabled')
        cancel.clear()
        history.set('等待硬件采集' if single.get() else '已恢复 0 次')
        if single.get():
            end.configure(state='normal')
        counters.set('本段统计   —')
        status.set('正在连接 M454…')
        reading.set('VDDF   —')
        threading.Thread(target=worker, args=(params,), daemon=True).start()

    def stop():
        cancel.set()
        if single.get():
            end.configure(state='disabled')
            status.set('正在结束等待，已开始读回的帧将完成检查并保存。')
            return
        try:
            if active:
                Path(cli.STOP_REQUEST).touch()
        except OSError as exc:
            messagebox.showerror('停止请求失败', str(exc))
            return
        end.configure(state='disabled')
        status.set('正在停止并保存当前缓存…' if active else '正在取消重试…')

    poll_id = None

    def poll():
        nonlocal active, poll_id
        while not messages.empty():
            msg = messages.get_nowait()
            if 'shot' in msg:
                row = msg['shot']
                state = row['state']
                counters.set('已过滤 %d 帧' % row['filtered_frames'])
                if state == 'rearm':
                    reading.set('上帧未达条件，最长连续低电压 %d 点，帧尾少 %d 点' %
                                (row['longest_points'], row['tail_trim_samples']))
                if state == 'waiting':
                    elapsed = row['readout_to_restart_s']
                    history.set('最近读回至重新启动约 %.3f 秒，另需预填充约 0.7 秒' % elapsed if elapsed
                                else '先填充约 0.7 秒预触发数据，再等待 A2 下降沿')
                if not cancel.is_set():
                    text = {'opening': '正在连接 M454…', 'waiting': '硬件单次等待中，触发前无实时电压读数',
                            'reading': '正在读回整帧并复核 A2…', 'rearm': '该帧未达条件，正在重新布防…',
                            'saving': '正在保存波形…', 'timeout': '等待超时，未保存波形。'}
                    if state in text:
                        status.set(text[state])
                if state == 'cancelled':
                    status.set('已停止等待，没有待保存的帧。')
            if 'session' in msg:
                row = msg['session']
                state = row['state']
                history.set('已恢复 %d 次    累计空窗约 %.2f 秒    本轮重试 %d / %d' %
                            (row['resumed'], row['total_gap_estimate_s'], row['retry'], row['limit']))
                if state == 'waiting':
                    active = False
                    reading.set('VDDF   —')
                    status.set('USB STALL，已保存 %s，%d 秒后重试' % (Path(row['file']).name, row['delay_s']))
                elif state == 'opening' and row['retry']:
                    status.set('正在重新连接 M454…')
                elif state == 'resumed':
                    status.set('已恢复采集，最近空窗约 %.2f 秒。等待 A2 先恢复正常再下跌' % row['gap_estimate_s'])
                elif state == 'cancelled':
                    status.set('已取消重试，原波形保留')
                elif state == 'limit':
                    status.set('USB STALL，重试已关闭或达到上限。请检查连接及波形目录。')
                elif state == 'unverified':
                    status.set('无法核实波形或触发状态，已停止重试。请检查记录。')
                if row.get('journal_error'):
                    history.set('日志写入失败，重试已关闭  ' + row['journal_error'])
            if msg.get('started'):
                active = True
                counters.set('本段统计   —')
                if not cancel.is_set():
                    status.set('采集中   ·   等待 A2 先达到门限')
                    end.configure(state='normal')
            if 'A2' in msg:
                a = msg['A2']
                reading.set('%.1f s     均值 %.3f V     最低 %.3f V     最高 %.3f V' %
                            (msg['t_signal_s'], a['vmean_v'], a['vmin_v'], a['vmax_v']))
            stats = msg.get('hook_progress') or (msg.get('hook') or {}).get('result') or {}
            if 'crossings' in stats:
                counters.set('本段   ' + summary(stats))
                if 'hook_progress' in msg and not stats.get('confirmed') and not cancel.is_set():
                    status.set('采集中   ·   已就绪，等待 A2 下跌' if stats['armed']
                               else '采集中   ·   A2 仍低于门限，暂未就绪')
            if 'event' in msg:
                status.set('已确认低压，起点 %.7f s，正在保留后续波形…' % msg['event']['fall_s'])
            path = msg.get('files', {}).get('npz')
            if path and 'single' in msg:
                result = msg['hook']['result']
                reason = msg['single']['disposition']
                reading.set({'confirmed': '已确认低压', 'incomplete': '证据不足，已保留待复核帧',
                             'cancelled_frame': '已停止，保留最后读回帧'}[reason])
                history.set('硬件单次    ·    已过滤 %d 帧' % msg['single']['filtered_frames'])
                status.set(reading.get() + '    ' + path)
            elif path:
                result = msg.get('hook', {}).get('result', {})
                if result.get('post_complete'):
                    state = '低压已确认并保存'
                elif result.get('event'):
                    state = '低压已确认，未录满设定的后续时长'
                else:
                    state = '已保存，未确认持续低压'
                state += '，排除短脉冲 %d 次' % result.get('short_pulses', 0)
                status.set(state + '   ' + path + '   ' + msg.get('metadata_error', ''))
            if 'error' in msg:
                active = False
                err = msg['error']
                description = err['message']
                if err.get('code') == 'UNSUPPORTED' and 'USB' in description:
                    description = '当前连接未达到 USB 3 SuperSpeed。请用 USB 3 数据线直连主数据口。'
                if 'zero info tag' in description:
                    description = '仪器校准记录无效。请退出后拔掉所有探头和排线，在 DSWave 自动校准并保存。'
                if (msg.get('hook') or {}).get('events'):
                    description = '已检测到低压，传输异常，不再重试。' + description
                status.set(description + ('   ' + path if path else '') + '  ' + msg.get('metadata_error', ''))
            if 'exit' in msg:
                active = False
                end.configure(state='disabled')
                for widget in fields + [begin]:
                    widget.configure(state='normal')
                for widget in read_only:
                    widget.configure(state='readonly')
                if cli.is_forever(args.duration):
                    retry_box.configure(state='readonly')
        poll_id = root.after(150, poll)

    def close():
        if begin.instate(['disabled']):
            messagebox.showinfo('正在采集或保存', '请先停止监测，等文件保存完成后再关闭。')
        else:
            root.after_cancel(poll_id)
            root.destroy()

    begin = ttk.Button(actions, text='开始监测', command=start)
    end = ttk.Button(actions, text='停止并保存', state='disabled', command=stop)
    begin.pack(side='left')
    end.pack(side='left', padx=10)
    save_btn = ttk.Button(actions, text='保存配置', command=save)
    save_btn.pack(side='left')
    fields.append(save_btn)
    def switch_view(*_):
        continuous.pack_forget()
        fixed.pack_forget()
        shot = single.get()
        (fixed if shot else continuous).pack(fill='x', before=estimate)
        for widget in (retry_box, retry_label, retry_note):
            if shot:
                widget.grid_remove()
            else:
                widget.grid()
        end.configure(text='停止等待' if shot else '停止并保存')
        begin.configure(text='开始单次' if shot else '开始监测')
        reading.set('VDDF   —')
        counters.set('本段统计   —')
        history.set('单次模式不自动重试 USB 错误' if shot else '已恢复 0 次')
        status.set('先关闭 DSWave。短脉冲会自动重新布防。' if shot else '就绪，先等 A2 正常，再判断下跌。')
        show_rule()

    single.trace_add('write', switch_view)
    switch_view()
    if args.notice:
        status.set(args.notice)
    root.protocol('WM_DELETE_WINDOW', close)
    poll()
    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--run', action='store_true', help='record in the terminal instead of opening the panel')
    mode.add_argument('--plan', action='store_true', help='check settings without opening USB')
    parser.add_argument('--mv', type=float, default=580, help='A2 threshold in mV')
    parser.add_argument('--mode', choices=vddf_hook.MODES, default='duration', help='A2 trigger rule')
    parser.add_argument('--points', type=int, default=2, help='consecutive low samples in points mode')
    parser.add_argument('--us', type=float, default=100, help='minimum continuous low span in microseconds')
    parser.add_argument('--duration', default='forever', help='optional limit for a trial, e.g. 3s')
    parser.add_argument('--retries', type=int, choices=range(11), default=3,
                        help='max saved USB STALL retries per continuous session (0 disables)')
    parser.add_argument('--out', type=Path, default=Path(ROOT) / 'captures')
    parser.add_argument('--cal', action='store_true', help='use the installed OpenM454 calibration')
    parser.add_argument('--msa', type=int, choices=RATES, default=25, help='MSa/s per channel')
    parser.add_argument('--ram-mb', type=int, choices=BUFFERS, default=1000)
    parser.add_argument('--channels', default=DEFAULT_CHANNELS, help='comma-separated channels, A2 required')
    parser.add_argument('--post-s', type=float, default=1.0, help='seconds after qualification')
    parser.add_argument('--single', action='store_true', help='100 MSa/s buffered A2 falling-edge shots')
    args = parser.parse_args()
    if args.single and any(item.split('=')[0] in ('--msa', '--ram-mb', '--post-s', '--channels', '--retries')
                           for item in sys.argv[1:]):
        parser.error('--single has fixed rates, channels and window; stream settings do not apply')
    try:
        profile = vddf_single.Single() if args.single else Profile(args.msa, args.ram_mb, args.channels, args.post_s)
        profile.validate(args.mv, args.mode, args.us, args.points)
    except ValueError as exc:
        parser.error(str(exc))
    if args.run or args.plan:
        try:
            return record(args.out, args.mv, args.us, args.cal,
                          lambda doc: print(json.dumps(doc), flush=True), plan=args.plan, duration=args.duration,
                          retries=args.retries, mode=args.mode, points=args.points, profile=profile)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        except DscopeError as exc:
            print(json.dumps({'ok': False, 'error': exc.to_dict()}), flush=True)
            return exc.exit_code
    args.notice = restore(args) if len(sys.argv) == 1 else ''
    panel(args)


if __name__ == '__main__':
    sys.exit(main())
