# -*- coding: utf-8 -*-
"""ASCII-named launcher: cmd 的代码页不该参与中文路径解析。"""
import datetime
import os
import runpy
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET = os.path.join(HERE, '\u77e5\u8bc6\u4ed3\u5e93.py')
if not os.path.isfile(TARGET):
    raise SystemExit('\u627e\u4e0d\u5230 \u77e5\u8bc6\u4ed3\u5e93.py\uff1a%s' % TARGET)
sys.argv[0] = TARGET
try:
    runpy.run_path(TARGET, run_name='__main__')
except SystemExit:
    raise
except BaseException:
    detail = traceback.format_exc()
    try:
        with open(os.path.join(HERE, '\u542f\u52a8\u9519\u8bef.log'), 'a', encoding='utf-8') as fh:
            fh.write('\n==== %s ====\n%s' % (
                datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), detail))
    except OSError:
        pass
    try:
        import tkinter as tk
        from tkinter import messagebox
        holder = tk.Tk()
        holder.withdraw()
        messagebox.showerror('\u77e5\u8bc6\u4ed3\u5e93 \u542f\u52a8\u5931\u8d25', detail[-1600:])
        holder.destroy()
    except Exception:
        pass
    raise
