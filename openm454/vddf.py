"""Watch power monitor. Run python -m openm454.vddf for the desktop panel."""
import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading

from . import cli, vddf_hook
from .paths import ROOT
from .vddf_session import Session

RATE = 10_000_000
LABELS = {'direct': '直接触发', 'points': '连续点触发', 'duration': '持续时间触发'}


def describe(mode, width, points):
    count = vddf_hook.required_points(RATE, mode, width, points)
    if count == 1:
        return '1 个低样点即触发，可能捕获瞬时干扰'
    return '需要连续 %s 个低样点，首尾跨度 %g µs' % (format(count, ','), (count - 1) / 10)


def summary(stats):
    n = stats['longest_points']
    span = ('%.1f µs' % stats['longest_us']) if n > 1 else ('脉宽未知' if n else '—')
    return '越限 {:,} 次     已过滤 {:,} 次     最长 {:,} 点（{}）'.format(
        stats['crossings'], stats['short_pulses'], n, span)


def log_args(folder, cal=False, duration='forever'):
    # 42.5 MB/s. 300 MB covers 5 s before the drop, up to 1 s qualification,
    # 1 s after confirmation and the final USB piece.
    return ['log', '-c', 'A0,A1,A2,A3,D0,D2', '--rate', '10M', '--duration', duration, '--keep-last',
            '--probe', 'A0=10x', '--vdiv', 'A0=1V,A1=1V,A2=500mV,A3=500mV',
            '--offset', 'A0=1V,A1=1V,A2=0.5V,A3=0.5V', '--threshold', '0.6V', '--bw20', 'A0',
            '--ram', '300MB', '--storage', 'ram', '--tag', 'vddf', '--out', str(folder),
            '--hook', vddf_hook.__file__] + (['--cal'] if cal else [])


def record(folder, mv, us, cal, emit, plan=False, duration='forever', retries=3, cancel=None,
           mode='duration', points=2):
    """Only continuous runs may reopen. Each recording has its own hook and output."""
    vddf_hook.Monitor(mv / 1000, us, mode=mode, points=points)
    if not 0 <= retries <= 10:
        raise ValueError('自动重试次数应为 0 至 10 的整数')
    if plan or not cli.is_forever(duration):
        return _once(folder, mv, us, cal, emit, plan, duration, mode=mode, points=points)
    session = Session(folder, retries, emit, cancel)
    return session.run(lambda s: _once(folder, mv, us, cal, emit, plan, duration, s, mode, points))


def _once(folder, mv, us, cal, emit, plan, duration, session=None, mode='duration', points=2):
    cmd = [sys.executable, '-m', 'openm454', *log_args(folder, cal, duration)]
    if plan:
        cmd.append('--plan')
    count = vddf_hook.required_points(RATE, mode, us, points)
    config = dict(threshold_mv=mv, low_us=us if mode == 'duration' else None, post_s=1,
                  mode=mode, required_points=count)
    env = dict(os.environ, PYTHONIOENCODING='utf-8', OPENM454_VDDF_MV=str(mv),
               OPENM454_VDDF_US=str(us if mode == 'duration' else 10),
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
    root.title('OpenM454   ·   VDDF 掉电监测   /   R3 多模式触发')
    root.minsize(680, 510)
    box = ttk.Frame(root, padding=22)
    box.pack(expand=True, fill='both')
    box.columnconfigure(1, weight=1)
    ttk.Label(box, text='A2   VDDF     /     10 MSa/s', font=('Microsoft YaHei UI', 15, 'bold')).grid(
        row=0, column=0, columnspan=3, sticky='w')
    ttk.Label(box, text='A0 ×10  ·  A1 / A2 / A3 ×1  ·  D0 / D2 0.6 V    |    开始前请关闭 DSWave').grid(
        row=1, column=0, columnspan=3, sticky='w', pady=(6, 15))
    mv, us, folder = [tk.StringVar(value=str(v)) for v in (args.mv, args.us, args.out)]
    fields = []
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
        width = float(us.get()) if kind == 'duration' else 10
        count = int(points.get()) if kind == 'points' else 2
        return kind, width, count

    def show_rule(*_):
        try:
            hint.set(describe(*parameters()))
        except ValueError:
            hint.set('请输入 1 至 10,000,000 的整数' if mode.get() == 'points' else '请输入 0.1 至 1,000,000 µs')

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
    for var in (points, us):
        var.trace_add('write', show_rule)
    select_mode()

    def choose():
        folder.set(filedialog.askdirectory(parent=root) or folder.get())

    browse = ttk.Button(box, text='浏览', command=choose)
    browse.grid(row=6, column=2, padx=(10, 0))
    fields.append(browse)
    retries = tk.StringVar(value=str(args.retries if cli.is_forever(args.duration) else 0))
    ttk.Label(box, text='STALL 自动重试次数').grid(row=7, column=0, sticky='w')
    retry_box = ttk.Spinbox(box, from_=0, to=10, width=5, textvariable=retries, state='readonly')
    retry_box.grid(row=7, column=1, sticky='w', pady=5)
    if cli.is_forever(args.duration):
        fields.append(retry_box)
    else:
        retry_box.configure(state='disabled')
    ttk.Label(box, text='0 关闭重试，恢复期间有采集空窗').grid(row=7, column=1, columnspan=2, padx=(84, 0), sticky='w')
    status = tk.StringVar(value='就绪   ·   先等电压正常，确认跌落后再采 1 秒')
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
            folder_path, threshold, width, cal, retry_limit, kind, count = params
            completed = False

            def publish(doc):
                nonlocal completed
                if doc.get('session', {}).get('state') == 'opening':
                    completed = False
                completed = completed or bool(doc.get('files', {}).get('npz') or doc.get('error'))
                messages.put(doc)

            code = record(folder_path, threshold, width, cal, publish, duration=args.duration,
                          retries=retry_limit, cancel=cancel, mode=kind, points=count)
            if not completed and not cancel.is_set():
                messages.put({'error': {'message': '采集已结束，未收到波形文件。请检查设备连接和保存目录。'}})
            messages.put({'exit': code})
        except Exception as exc:
            messages.put({'error': {'message': str(exc)}, 'exit': 1})

    def start():
        try:
            kind, width, count = parameters()
            params = (Path(folder.get()).expanduser().resolve(), float(mv.get()), width, args.cal,
                      int(retries.get()), kind, count)
            vddf_hook.Monitor(params[1] / 1000, width, mode=kind, points=count)
            if not folder.get().strip():
                raise ValueError('请输入保存目录')
        except (ValueError, OSError) as exc:
            messagebox.showerror('参数错误', str(exc))
            return
        for widget in fields + [begin]:
            widget.configure(state='disabled')
        cancel.clear()
        history.set('已恢复 0 次')
        counters.set('本段统计   —')
        status.set('正在连接 M454…')
        reading.set('VDDF   —')
        threading.Thread(target=worker, args=(params,), daemon=True).start()

    def stop():
        cancel.set()
        try:
            if active:
                Path(cli.STOP_REQUEST).touch()
        except OSError as exc:
            messagebox.showerror('停止请求失败', str(exc))
            return
        end.configure(state='disabled')
        status.set('正在停止并保存当前缓存…' if active else '正在取消重试…')

    def poll():
        nonlocal active
        while not messages.empty():
            msg = messages.get_nowait()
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
            if path:
                result = msg.get('hook', {}).get('result', {})
                if result.get('post_complete'):
                    state = '低压已确认并保存'
                elif result.get('event'):
                    state = '低压已确认，后续波形不足 1 秒'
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
                if (msg.get('hook') or {}).get('events'):
                    description = '已检测到低压，传输异常，不再重试。' + description
                status.set(description + ('   ' + path if path else '') + '  ' + msg.get('metadata_error', ''))
            if 'exit' in msg:
                active = False
                end.configure(state='disabled')
                for widget in fields + [begin]:
                    widget.configure(state='normal')
                if cli.is_forever(args.duration):
                    retry_box.configure(state='readonly')
        root.after(150, poll)

    def close():
        if begin.instate(['disabled']):
            messagebox.showinfo('正在采集或保存', '请先停止监测，等文件保存完成后再关闭。')
        else:
            root.destroy()

    begin = ttk.Button(actions, text='开始监测', command=start)
    end = ttk.Button(actions, text='停止并保存', state='disabled', command=stop)
    begin.pack(side='left')
    end.pack(side='left', padx=10)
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
    parser.add_argument('--us', type=float, default=10, help='minimum continuous low span in microseconds')
    parser.add_argument('--duration', default='forever', help='optional limit for a trial, e.g. 3s')
    parser.add_argument('--retries', type=int, choices=range(11), default=3,
                        help='max saved USB STALL retries per continuous session (0 disables)')
    parser.add_argument('--out', type=Path, default=Path(ROOT) / 'captures')
    parser.add_argument('--cal', action='store_true', help='use the installed OpenM454 calibration')
    args = parser.parse_args()
    if args.run or args.plan:
        try:
            return record(args.out, args.mv, args.us, args.cal,
                          lambda doc: print(json.dumps(doc), flush=True), plan=args.plan, duration=args.duration,
                          retries=args.retries, mode=args.mode, points=args.points)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    panel(args)


if __name__ == '__main__':
    sys.exit(main())
