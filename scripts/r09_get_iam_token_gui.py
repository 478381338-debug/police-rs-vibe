"""R09 获取华为云 IAM Token 并写入 .tmp/cloud_token.env。

窗口输入 IAM 用户名/密码/账号名；程序调用 IAM v3 接口换临时 Token，
只把 Token 写入 env 文件，不回显、不记录。
"""
from __future__ import annotations

import json
import ssl
import tkinter as tk
import urllib.request
from pathlib import Path
from tkinter import messagebox

ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".tmp" / "cloud_token.env"
RUNTIME_URL = ("https://defaultgw-mnqtsmzrgr.cn-southwest-2.huaweicloud-agentarts.com"
               "/runtimes/managed-mining-watch-orchestrator/invocations?endpoint=Latest")
REGION = "cn-southwest-2"


def fetch_token(username: str, password: str, domain: str) -> tuple[str | None, str]:
    body = {
        "auth": {
            "identity": {
                "methods": ["password"],
                "password": {"user": {"name": username, "password": password,
                                      "domain": {"name": domain}}},
            },
            "scope": {"project": {"name": REGION}},
        }
    }
    url = f"https://iam.{REGION}.myhuaweicloud.com/v3/auth/tokens"
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json;charset=utf8"}, method="POST")
    context = ssl.create_default_context()
    try:
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            token = response.headers.get("X-Subject-Token")
            payload = json.loads(response.read().decode("utf-8"))
            project_id = (((payload.get("token") or {}).get("project") or {}).get("id"))
            return token, project_id or ""
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        return None, f"HTTP {exc.code}: {detail}"
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


def main() -> None:
    root = tk.Tk()
    root.title("R09 获取华为云 IAM Token")
    root.geometry("620x320")
    root.attributes("-topmost", True)
    tk.Label(root, text="账号密码只用于向 iam.cn-southwest-2 换临时 Token，不保存密码。",
             font=("Microsoft YaHei", 10)).pack(pady=8)
    rows = {}
    for key, label, default in (
            ("domain", "账号名（租户名）", "hid_uvekrdm4915y4l6"),
            ("username", "IAM 用户名", "hid_uvekrdm4915y4l6"),
            ("password", "IAM 密码", "")):
        frame = tk.Frame(root)
        frame.pack(pady=4)
        tk.Label(frame, text=label + "：", width=18, anchor="e").pack(side=tk.LEFT)
        entry = tk.Entry(frame, width=40, show="*" if key == "password" else "")
        entry.insert(0, default)
        entry.pack(side=tk.LEFT)
        rows[key] = entry
    output = tk.Text(root, height=6, width=76)
    output.pack(pady=8)

    def run() -> None:
        username = rows["username"].get().strip()
        password = rows["password"].get().strip()
        domain = rows["domain"].get().strip()
        if not username or not password or not domain:
            messagebox.showwarning("缺少信息", "账号名、用户名、密码都要填")
            return
        output.delete("1.0", tk.END)
        output.insert(tk.END, "正在向 IAM 申请 Token ...\n")
        root.update_idletasks()
        token, extra = fetch_token(username, password, domain)
        if not token:
            output.insert(tk.END, "失败：" + extra + "\n")
            return
        ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "POLICE_AGENT_RUNTIME_MODE=agentarts_primary",
            "POLICE_AGENT_RUNTIME_POLICY=strict_cloud_only",
            "POLICE_AGENT_RUNTIME_AUTH=iam",
            "POLICE_AGENT_RUNTIME_CONTRACT=inputs",
            f"POLICE_AGENT_RUNTIME_URL={RUNTIME_URL}",
            f"POLICE_AGENT_RUNTIME_TOKEN={token}",
            "POLICE_AGENT_RUNTIME_TIMEOUT=40",
        ]
        if extra:
            lines.append(f"POLICE_AGENT_RUNTIME_PROJECT_ID={extra}")
        ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        output.insert(tk.END, "成功：Token 已写入\n" + str(ENV_PATH)
                      + "\nToken 长度 " + str(len(token)) + "，有效期约 24 小时。\n")

    tk.Button(root, text="获取并写入", command=run, width=18).pack(pady=4)
    root.mainloop()


if __name__ == "__main__":
    main()
