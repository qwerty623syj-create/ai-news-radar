"""在本机验证机器人并试发一条消息。密钥仅保留在进程内存中。"""
from concurrent.futures import ThreadPoolExecutor
import json
import re
import secrets
import sys
import tkinter as tk
from tkinter import ttk
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from radar import telegram


def query(token, method):
    request = Request(f"https://api.telegram.org/bot{token}/{method}", data=b"")
    try:
        with urlopen(request, timeout=15) as response:
            reply = json.load(response)
    except HTTPError as error:
        if error.code in (401, 404):
            raise ValueError("密钥未通过验证，请重新复制 BotFather 最新回复里的密钥。") from None
        raise ValueError(f"Telegram 暂时无法完成请求（HTTP {error.code}）。") from None
    if not reply.get("ok"):
        raise ValueError("Telegram 尚未确认，请再试一次。")
    return reply["result"]


def verify(token, expected):
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
        raise ValueError("请粘贴完整密钥，包括开头的数字和冒号。")
    bot = query(token, "getMe")
    username = bot.get("username", "")
    if not bot.get("is_bot") or not username or (expected and username.casefold() != expected.casefold()):
        raise ValueError("机器人用户名不匹配，请检查 BotFather 中选中的机器人。")
    return username


def test_phone(token, code):
    for update in query(token, "getUpdates"):
        msg = update.get("message", {})
        chat = msg.get("chat", {})
        if chat.get("type") == "private" and msg.get("text", "").strip() == code:
            telegram("AI 新闻雷达｜手机推送测试成功。", token=token, chat_id=chat["id"])
            return str(chat["id"])
    raise ValueError("还没收到配对码。请在你自己的机器人聊天里发送窗口中的配对码，再试一次。")


def window(expected):
    root = tk.Tk()
    root.title("AI 新闻雷达 · 连接 Telegram")
    root.resizable(False, False)
    panel = ttk.Frame(root, padding=22)
    panel.pack()
    prompt = tk.StringVar(value="在下方粘贴 BotFather 发给你的新密钥。")
    status = tk.StringVar(value="密钥只用于连接 Telegram，关闭窗口后即从本程序释放。")
    ttk.Label(panel, textvariable=prompt, wraplength=440).pack(anchor="w")
    entry = ttk.Entry(panel, show="●", width=50)
    entry.pack(fill="x", pady=12)
    button = ttk.Button(panel, text="验证机器人")
    button.pack(anchor="w")
    ttk.Label(panel, textvariable=status, wraplength=440).pack(anchor="w", pady=(12, 0))
    pool = ThreadPoolExecutor(max_workers=1)

    def run(task, success):
        button.state(["disabled"])
        status.set("正在联系 Telegram…")
        future = pool.submit(task)

        def check():
            if not future.done():
                root.after(150, check)
                return
            button.state(["!disabled"])
            try:
                value = future.result()
            except ValueError as error:
                status.set(str(error) if type(error) is ValueError else "Telegram 的回复暂时无法读取。")
            except Exception:
                status.set("连接未完成。请检查这台电脑能否访问 Telegram，再重试。")
            else:
                success(value)

        root.after(150, check)

    def finish(chat_id):
        prompt.set("Telegram 已接收测试消息，请在手机上查看。")
        entry.configure(state="normal")
        entry.delete(0, "end")
        entry.insert(0, chat_id)
        entry.configure(state="readonly")
        status.set("上方是这次配对的聊天 ID，以后配置推送时会用到。")
        button.configure(text="关闭窗口", command=root.destroy)

    def connect():
        token = entry.get().strip()

        def paired(username):
            code = secrets.token_hex(4).upper()
            prompt.set(f"已验证 @{username}。请在这个机器人的私聊里发送下方配对码。")
            entry.delete(0, "end")
            entry.configure(show="")
            entry.insert(0, code)
            entry.configure(state="readonly")
            status.set("发完配对码后，点按钮向自己的手机发送一条测试消息。")
            button.configure(text="发送测试消息", command=lambda: run(lambda: test_phone(token, code), finish))

        run(lambda: verify(token, expected), paired)

    button.configure(command=connect)
    root.bind("<Return>", lambda _: button.invoke())
    root.lift()
    root.attributes("-topmost", True)
    root.after(900, lambda: root.attributes("-topmost", False))
    entry.focus_force()
    try:
        root.mainloop()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    window(sys.argv[1] if len(sys.argv) > 1 else "")
