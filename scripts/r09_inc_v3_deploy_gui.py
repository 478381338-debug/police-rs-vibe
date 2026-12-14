"""R09 正式增量部署（inc-20261213 v3）：弹窗输入服务器密码，paramiko 上传并执行补丁。

密码只在内存中使用，不写日志、不落盘。窗口完成后面板显示脚本输出。
"""
from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, scrolledtext

import paramiko

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = (ROOT / "outputs" / "比赛方案" / "优化验收"
          / "inc-20261213" / "R09" / "inc_v3_bundle.tar.gz")
LOG = BUNDLE.parent / "deploy_console.log"
HOST = "47.95.141.225"
USER = "root"


def deploy(username: str, password: str, output: scrolledtext.ScrolledText) -> None:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    def log(text: str) -> None:
        output.insert(tk.END, text + "\n")
        output.see(tk.END)
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")

    try:
        log(f"连接 {username}@{HOST} ...")
        client.connect(HOST, username=username, password=password, timeout=15,
                       allow_agent=False, look_for_keys=False)
        log("SSH 已连接，上传 inc_v3_bundle.tar.gz ...")
        sftp = client.open_sftp()
        sftp.put(str(BUNDLE), "/tmp/inc_v3_bundle.tar.gz")
        sftp.close()
        log("上传完成，执行增量补丁（备份+同步+重启+33工具自检）...")
        command = ("rm -rf /tmp/inc_v3_bundle && "
                   "tar -xzf /tmp/inc_v3_bundle.tar.gz -C /tmp && "
                   "bash /tmp/inc_v3_bundle/apply_inc_v3_patch.sh /tmp/inc_v3_bundle")
        stdin, stdout, stderr = client.exec_command(command, timeout=300)
        for line in iter(stdout.readline, ""):
            log(line.rstrip())
        for line in iter(stderr.readline, ""):
            log("[stderr] " + line.rstrip())
        code = stdout.channel.recv_exit_status()
        log(f"脚本退出码：{code}")
        if code == 0:
            log("=== 部署完成。可以关闭窗口，回聊天告诉我“部署好了” ===")
        else:
            log("=== 部署失败，保留上方输出 ===")
        client.close()
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR: {type(exc).__name__}: {exc}")
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    root = tk.Tk()
    root.title("R09 正式增量部署 (v3) - 输入服务器密码")
    root.geometry("760x420")
    root.attributes("-topmost", True)
    tk.Label(root, text=f"目标：{HOST}（同步 app/*.py 与 configs/regions/，并重启 police-web）",
             font=("Microsoft YaHei", 10)).pack(pady=6)
    row_user = tk.Frame(root)
    row_user.pack(pady=2)
    tk.Label(row_user, text="用户名：").pack(side=tk.LEFT)
    username = tk.StringVar(value=USER)
    tk.Entry(row_user, textvariable=username, width=24).pack(side=tk.LEFT)
    row = tk.Frame(root)
    row.pack(pady=2)
    tk.Label(row, text="密码：").pack(side=tk.LEFT)
    password = tk.StringVar()
    entry = tk.Entry(row, textvariable=password, show="*", width=40)
    entry.pack(side=tk.LEFT)
    entry.focus_set()
    output = scrolledtext.ScrolledText(root, height=18, width=95)
    output.pack(padx=8, pady=8, fill=tk.BOTH, expand=True)
    state = {"running": False}

    def start() -> None:
        if state["running"]:
            return
        value = password.get().strip()
        account = username.get().strip() or USER
        if not value or not account:
            messagebox.showwarning("缺少信息", "请输入用户名和密码")
            return
        state["running"] = True
        button.config(state=tk.DISABLED, text="部署中…")
        LOG.write_text("", encoding="utf-8")
        threading.Thread(target=deploy, args=(account, value, output), daemon=True).start()

    button = tk.Button(root, text="开始部署", command=start, width=16)
    button.pack(pady=4)
    root.bind("<Return>", lambda _event: start())
    root.mainloop()


if __name__ == "__main__":
    main()
