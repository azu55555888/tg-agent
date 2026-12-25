#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
在 GitHub Actions 上完成 Telegram 登录 —— 全程不需要电脑。
需要 5 个密钥值（都在 GitHub Secrets 里）：BARK_URL / TG_BOT_TOKEN / TG_OWNER_ID
本次运行还要传入：TG_API_ID / TG_API_HASH / TG_PHONE

流程：
  1. 脚本向你的 Telegram 号发送登录验证码
  2. 你在「机器人对话」里把验证码发出去
  3. 如果开了两步验证，再把密码发出去
  4. 登录成功，登录凭证通过 Bark + 机器人私聊发给你（不会出现在公开日志里）
"""
import os
import sys
import time

import requests
from telethon.sync import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

API_ID = int(os.environ["TG_API_ID"].strip())
API_HASH = os.environ["TG_API_HASH"].strip()
PHONE = os.environ["TG_PHONE"].strip()
TOKEN = (os.environ.get("TG_BOT_TOKEN") or "").strip()
OWNER = int((os.environ.get("TG_OWNER_ID") or "0").strip() or 0)
BARK = (os.environ.get("BARK_URL") or "").strip()


def tg(method, **params):
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=params, timeout=30)
    return r.json()


def tell(title, body):
    print(f"[notify] {title} (body {len(body)} chars)")
    if BARK:
        base = BARK.rstrip("/")
        try:
            requests.post(
                base + "/push",
                json={
                    "device_key": base.rsplit("/", 1)[-1],
                    "title": title,
                    "body": body,
                    "group": "Telegram登录",
                    "level": "timeSensitive",
                },
                timeout=20,
            )
        except Exception as exc:  # noqa: BLE001
            print("bark fail:", exc)
    if TOKEN and OWNER:
        tg("sendMessage", chat_id=OWNER, text=f"{title}\n\n{body}", disable_web_page_preview=True)


def latest_update_id() -> int:
    r = requests.get(
        f"https://api.telegram.org/bot{TOKEN}/getUpdates", params={"offset": -1}, timeout=30
    ).json()
    res = r.get("result") or []
    return res[-1]["update_id"] if res else 0


def wait_text(after: int, seconds: int = 900):
    t0 = time.time()
    while time.time() - t0 < seconds:
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                params={"offset": after + 1, "timeout": 0},
                timeout=40,
            ).json()
        except Exception as exc:  # noqa: BLE001
            print("poll err:", exc)
            time.sleep(3)
            continue
        for upd in r.get("result", []):
            after = max(after, upd["update_id"])
            msg = upd.get("message") or {}
            if (msg.get("chat") or {}).get("id") == OWNER and (msg.get("text") or "").strip():
                return msg["text"].strip(), after
        time.sleep(3)
    return None, after


def main() -> None:
    if not TOKEN or not OWNER:
        sys.exit("缺 TG_BOT_TOKEN 或 TG_OWNER_ID")

    last = latest_update_id()
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    client.connect()

    try:
        sent = client.send_code_request(PHONE)
    except Exception as exc:  # noqa: BLE001
        tell("❌ 验证码发送失败", f"{type(exc).__name__}: {exc}\n检查手机号格式（+86...）或稍后重试。")
        sys.exit(1)

    tell(
        "📨 验证码已发送",
        "打开 Telegram，官方「Telegram」对话框里有 5 位验证码。\n"
        "回到这个机器人的对话，直接发这 5 个数字（只发数字，别加字）。\n"
        "15 分钟内有效。",
    )

    code, last = wait_text(last, 900)
    if not code:
        sys.exit("超时：没收到你发的验证码")

    try:
        client.sign_in(PHONE, code=code.strip(), phone_code_hash=sent.phone_code_hash)
    except SessionPasswordNeededError:
        tell("🔐 需要两步验证密码", "你开了两步验证。把密码直接发给这个机器人（发完建议手动撤回）。")
        pw, last = wait_text(last, 600)
        if not pw:
            sys.exit("超时：没收到两步验证密码")
        client.sign_in(password=pw)
    except Exception as exc:  # noqa: BLE001
        tell("❌ 登录失败", f"{type(exc).__name__}: {exc}")
        sys.exit(1)

    me = client.get_me()
    session_str = client.session.save()
    tell(
        "✅ 登录成功",
        f"账号：{me.first_name or ''} (@{me.username or me.id})\n\n"
        f"复制下面这一整行，填进 GitHub 的 TG_SESSION：\n\n{session_str}",
    )
    print(f"[done] session 长度 {len(session_str)}，已通过 Bark 和机器人私聊发出")


if __name__ == "__main__":
    main()
