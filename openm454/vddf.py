"""Watch power monitor. Run python -m openm454.vddf for the desktop panel."""
import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading

from . import vddf_hook
from .paths import ROOT


def log_args(folder, cal=False, duration='forever'):
    # 42.5 MB/s. 300 MB covers 5 s before the drop, up to 1 s qualification,
    # 1 s after confirmation and the final USB piece.
    return ['log', '-c', 'A0,A1,A2,A3,D0,D2', '--rate', '10M', '--duration', duration, '--keep-last',
            '--probe', 'A0=10x', '--vdiv', 'A0=1V,A1=1V,A2=500mV,A3=500mV',
            '--offset', 'A0=1V,A1=1V,A2=0.5V,A3=0.5V', '--threshold', '0.6V', '--bw20', 'A0',
            '--ram', '300MB', '--storage', 'ram', '--tag', 'vddf', '--out', str(folder),
            '--hook', vddf_hook.__file__] + (['--cal'] if cal else [])


def record(folder, mv, us, cal, emit, plan=False, duration='forever'):
    """Run the normal CLI in isolation, with the settings scoped to this recording."""
    vddf_hook.Monitor(mv / 1000, us)
    cmd = [sys.executable, '-m', 'openm454', *log_args(folder, cal, duration)]
    if plan:
        cmd.append('--plan')
    env = dict(os.environ, PYTHONIOENCODING='utf-8', OPENM454_VDDF_MV=str(mv), OPENM454_VDDF_US=str(us))
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, encoding='utf-8', env=env,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
        for line in proc.stdout:
            doc = json.loads(line)
            path = doc.get('files', {}).get('npz')
            if 'plan' in doc or path:
                doc['vddf'] = dict(threshold_mv=mv, low_us=us, post_s=1)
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
    root.title('OpenM454   ·   VDDF 掉电监测')
    root.minsize(620, 380)
    box = ttk.Frame(root, padding=22)
    box.pack(expand=True, fill='both')
    box.columnconfigure(1, weight=1)
    ttk.Label(box, text='A2   VDDF     /     10 MSa/s', font=('Microsoft YaHei UI', 15, 'bold')).grid(
        row=0, column=0, columnspan=3, sticky='w')
    ttk.Label(box, text='A0 ×10  ·  A1 / A2 / A3 ×1  ·  D0 / D2 0.6 V    |    开始前请关闭 DSWave').grid(
        row=1, column=0, columnspan=3, sticky='w', pady=(6, 15))
    mv, us, folder = [tk.StringVar(value=str(v)) for v in (args.mv, args.us, args.out)]
    fields = []
    for row, (label, var) in enumerate([('电压阈值 (mV)', mv), ('持续时间 (µs)', us), ('波形目录', folder)], 2):
        ttk.Label(box, text=label).grid(row=row, column=0, sticky='w', padx=(0, 15))
        entry = ttk.Entry(box, textvariable=var)
        entry.grid(row=row, column=1, sticky='ew', pady=5)
        fields.append(entry)

    def choose():
        folder.set(filedialog.askdirectory(parent=root) or folder.get())

    browse = ttk.Button(box, text='浏览', command=choose)
    browse.grid(row=4, column=2, padx=(10, 0))
    fields.append(browse)
    status = tk.StringVar(value='就绪   ·   先等电压正常，确认跌落后再采 1 秒')
    reading = tk.StringVar(value='VDDF   —')
    ttk.Label(box, textvariable=reading, font=('Microsoft YaHei UI', 12)).grid(
        row=5, column=0, columnspan=3, sticky='w', pady=(16, 4))
    ttk.Label(box, textvariable=status, wraplength=560).grid(row=6, column=0, columnspan=3, sticky='w')
    actions = ttk.Frame(box)
    actions.grid(row=7, column=0, columnspan=3, sticky='w', pady=16)
    messages = queue.Queue()

    def worker(params):
        try:
            completed = False

            def publish(doc):
                nonlocal completed
                completed = completed or bool(doc.get('files', {}).get('npz') or doc.get('error'))
                messages.put(doc)

            code = record(*params, publish, duration=args.duration)
            if not completed:
                messages.put({'error': {'message': '采集已结束，未收到波形文件。请检查设备连接和保存目录。'}})
            messages.put({'exit': code})
        except Exception as exc:
            messages.put({'error': {'message': str(exc)}, 'exit': 1})

    def start():
        try:
            params = (Path(folder.get()).expanduser().resolve(), float(mv.get()), float(us.get()), args.cal)
            vddf_hook.Monitor(params[1] / 1000, params[2])
            if not folder.get().strip():
                raise ValueError('请输入保存目录')
        except (ValueError, OSError) as exc:
            messagebox.showerror('参数错误', str(exc))
            return
        for widget in fields + [begin]:
            widget.configure(state='disabled')
        status.set('正在连接 M454…')
        reading.set('VDDF   —')
        threading.Thread(target=worker, args=(params,), daemon=True).start()

    def stop():
        from .cli import STOP_REQUEST
        try:
            Path(STOP_REQUEST).parent.mkdir(parents=True, exist_ok=True)
            Path(STOP_REQUEST).touch()
        except OSError as exc:
            messagebox.showerror('停止请求失败', str(exc))
            return
        end.configure(state='disabled')
        status.set('正在停止并保存当前缓存…')

    def poll():
        while not messages.empty():
            msg = messages.get_nowait()
            if msg.get('started'):
                status.set('采集中   ·   等待 A2 正常后持续低于门限')
                end.configure(state='normal')
            if 'A2' in msg:
                a = msg['A2']
                reading.set('%.1f s     均值 %.3f V     最低 %.3f V     最高 %.3f V' %
                            (msg['t_signal_s'], a['vmean_v'], a['vmin_v'], a['vmax_v']))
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
                err = msg['error']
                description = err['message']
                if err.get('code') == 'UNSUPPORTED' and 'USB' in description:
                    description = '当前连接未达到 USB 3 SuperSpeed。请用 USB 3 数据线直连主数据口。'
                status.set(description + ('   ' + path if path else ''))
            if 'exit' in msg:
                end.configure(state='disabled')
                for widget in fields + [begin]:
                    widget.configure(state='normal')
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
    parser.add_argument('--us', type=float, default=10, help='minimum continuous low span in microseconds')
    parser.add_argument('--duration', default='forever', help='optional limit for a trial, e.g. 3s')
    parser.add_argument('--out', type=Path, default=Path(ROOT) / 'captures')
    parser.add_argument('--cal', action='store_true', help='use the installed OpenM454 calibration')
    args = parser.parse_args()
    if args.run or args.plan:
        try:
            return record(args.out, args.mv, args.us, args.cal,
                          lambda doc: print(json.dumps(doc), flush=True), plan=args.plan, duration=args.duration)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    panel(args)


if __name__ == '__main__':
    sys.exit(main())
