#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram 消息管家 —— 单次执行脚本

提醒通道（二选一，可同时开）：
  · Bark（iPhone 通知栏，推荐）  环境变量 BARK_URL
  · Telegram 机器人对话          环境变量 TG_BOT_TOKEN + TG_OWNER_ID
发送身份：你的个人号（Telethon），回复在 Telegram 机器人对话里发指令即可。

每次运行：
  1. 读你在 bot 对话里的指令（回复某条提醒 / 回 3 内容 / 暂停 / 继续）
  2. 拉新消息 → 推到你手机（Bark + bot 对话）
  3. 状态写回 state.json（GitHub Actions 自动 commit）
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
import yaml
from telethon import TelegramClient
from telethon.sessions import StringSession

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state.json"
CONFIG_PATH = ROOT / "config.yaml"
TZ = timezone(timedelta(hours=8))

BARK_URL = (os.environ.get("BARK_URL") or "").strip()
BOT_USERNAME = ""  # 运行时从 getMe 拿，用于 Bark 通知点击直达

DEFAULT_CONFIG = {
    "watch": {"private": True, "groups": True, "channels": False, "only_ids": []},
    "skip": {"muted": False},
    "notify": {"max_per_run": 8, "max_chars": 600, "max_age_minutes": 720},
    "auto_reply": [],
}

EMPTY_STATE = {
    "initialized": False,
    "paused": False,
    "bot_update_id": 0,
    "last_ids": {},
    "pending": {},
    "index": {},
    "next_index": 1,
    "auto_reply_last": {},
}


# ---------------------------------------------------------------- 基础工具
def deep_merge(base: dict, extra: dict) -> dict:
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        deep_merge(cfg, yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {})
    return cfg


def load_state() -> dict:
    data = {}
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
    state = json.loads(json.dumps(EMPTY_STATE))
    state.update(data or {})
    return state


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def need(name: str) -> str:
    v = (os.environ.get(name) or "").strip()
    if not v:
        sys.exit(f"[config] 缺少环境变量 {name}")
    return v


def bot_call(token: str, method: str, **params):
    if not token:
        return {"ok": False, "description": "no token"}
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=params, timeout=25)
        return r.json()
    except Exception as exc:  # noqa: BLE001
        print(f"[bot] {method} 失败: {exc}")
        return {"ok": False, "description": str(exc)}


def bark_push(title: str, body: str, group: str | None = None, url: str | None = None) -> bool:
    """Bark 推送（iPhone）。BARK_URL 形如 https://api.day.app/XXXXXXXX/"""
    if not BARK_URL:
        return False
    base = BARK_URL.rstrip("/")
    endpoint = base if base.endswith("/push") else base + "/push"
    key = base.rsplit("/", 1)[-1]
    payload = {
        "device_key": key,
        "title": title[:120],
        "body": body[:1500],
        "group": (group or "Telegram")[:60],
        "level": "active",
        "icon": "https://cdn-icons-png.flaticon.com/512/2111/2111646.png",
        "sound": "bell",
    }
    if url:
        payload["url"] = url
    try:
        r = requests.post(endpoint, json=payload, timeout=20)
        if r.status_code != 200:
            print(f"[bark] HTTP {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[bark] 失败: {exc}")
        return False


def tg_link() -> str | None:
    return f"https://t.me/{BOT_USERNAME}" if BOT_USERNAME else None


def notify(token: str, owner: int, text: str, reply_to=None,
           title: str | None = None, group: str | None = None) -> dict:
    """同时走 Bark（真正能弹的通知）和 bot 对话（用于回复线程）"""
    res = {}
    if token and owner:
        params = {"chat_id": owner, "text": text[:4000], "disable_web_page_preview": True}
        if reply_to:
            params["reply_to_message_id"] = reply_to
        res = bot_call(token, "sendMessage", **params)
    bark_push(title or "📬 Telegram 管家", text, group=group, url=tg_link())
    return res


# ---------------------------------------------------------------- 过滤逻辑
def is_muted(d) -> bool:
    try:
        muted = d.dialog.notify_settings.mute_until
        if not muted:
            return False
        if isinstance(muted, datetime):
            return muted > datetime.now(timezone.utc)
        return True
    except Exception:  # noqa: BLE001
        return False


def watch_dialog(d, cfg) -> bool:
    ent = d.entity
    if ent is None or getattr(ent, "is_self", False) or getattr(ent, "bot", False):
        return False
    only = cfg["watch"].get("only_ids") or []
    if only and d.id not in only:
        return False
    if d.is_user:
        allowed = cfg["watch"].get("private", True)
    elif d.is_group:
        allowed = cfg["watch"].get("groups", True)
    else:
        allowed = cfg["watch"].get("channels", False)
    if not allowed:
        return False
    if cfg["skip"].get("muted") and is_muted(d):
        return False
    return True


def sender_name(msg, d) -> str:
    if msg.sender:
        name = " ".join(
            p for p in [getattr(msg.sender, "first_name", None), getattr(msg.sender, "last_name", None)] if p
        ).strip()
        if not name:
            name = getattr(msg.sender, "title", None) or getattr(msg.sender, "username", None) or "某人"
        return name
    return (d.name or "某人")


def body_of(msg, limit: int) -> str:
    text = (msg.message or "").strip()
    if not text:
        if msg.photo:
            text = "[图片]"
        elif msg.video:
            text = "[视频]"
        elif msg.voice or msg.audio:
            text = "[语音/音频]"
        elif msg.document:
            text = "[文件]"
        elif msg.sticker:
            text = "[贴纸]"
        else:
            text = "[非文本消息]"
    return text if len(text) <= limit else text[:limit] + "…"


# ---------------------------------------------------------------- 处理 bot 指令
CMD_RE = re.compile(r"^(?:回|回复|rr)\s*#?(\d+)\s*[:：,，]?\s*(.+)$", re.S | re.I)


async def handle_commands(client, token, owner, state) -> dict:
    offset = int(state.get("bot_update_id", 0))
    res = bot_call(token, "getUpdates", offset=offset + 1 if offset else 0, timeout=0, limit=50)
    if not res.get("ok"):
        print(f"[bot] getUpdates 异常: {res.get('description')}")
        return state

    for upd in res.get("result", []):
        state["bot_update_id"] = max(int(state.get("bot_update_id", 0)), int(upd["update_id"]))
        msg = upd.get("message") or upd.get("edited_message") or {}
        if not msg or (msg.get("chat") or {}).get("id") != owner:
            continue
        text = (msg.get("text") or "").strip()
        low = text.lower()

        if low in {"/start", "start", "状态", "status"}:
            notify(token, owner,
                   f"管家在线 · {'已暂停' if state.get('paused') else '正在盯消息'}\n"
                   "用法：回「回 3 你要说的话」；「暂停」/「继续」开关。",
                   title="🤖 管家状态")
            continue
        if low in {"暂停", "停", "pause"}:
            state["paused"] = True
            notify(token, owner, "⏸ 已暂停，不再推送。发「继续」恢复。", title="⏸ 已暂停")
            continue
        if low in {"继续", "开", "resume"}:
            state["paused"] = False
            notify(token, owner, "▶️ 已恢复。", title="▶️ 已恢复")
            continue

        target, body = None, text
        reply_to = (msg.get("reply_to_message") or {})
        if reply_to:
            target = state["pending"].pop(str(reply_to.get("message_id")), None)
            body = re.sub(r"^(?:回|回复)\s*[:：]?\s*", "", text).strip()

        m = CMD_RE.match(text)
        if m:
            target = target or state["index"].get(m.group(1))
            body = m.group(2).strip()

        if not target:
            notify(token, owner, "没认出要发给谁～ 发「回 3 内容」这种格式。", title="⚠️ 没听懂")
            continue
        if not body:
            notify(token, owner, "内容为空，没发出去。", title="⚠️ 内容为空")
            continue

        try:
            await client.send_message(int(target["chat"]), body, reply_to=target.get("msg"))
            notify(token, owner, f"✅ 已发给 {target.get('name', '对方')}：{body[:80]}", title="✅ 已发送")
        except Exception as exc:  # noqa: BLE001
            notify(token, owner, f"❌ 发送失败：{exc}", title="❌ 发送失败")
    return state


# ---------------------------------------------------------------- 推送新消息
async def push_new_messages(client, token, owner, state, cfg) -> dict:
    max_per_run = int(cfg["notify"].get("max_per_run", 8))
    max_chars = int(cfg["notify"].get("max_chars", 600))
    max_age = int(cfg["notify"].get("max_age_minutes", 720))
    sent = 0

    if not state.get("initialized"):
        async for d in client.iter_dialogs(limit=None):
            state["last_ids"][str(d.id)] = d.message.id if d.message else 0
        state["initialized"] = True
        notify(token, owner,
               "✅ 管家已启动，之后有新消息会推到你手机。\n回复格式：回 1 你要说的话",
               title="✅ 管家已启动")
        return state

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age)

    async for d in client.iter_dialogs(limit=None):
        if sent >= max_per_run:
            break
        if not watch_dialog(d, cfg):
            continue
        newest = d.message.id if d.message else 0
        key = str(d.id)
        min_id = int(state["last_ids"].get(key, 0) or 0)
        if not min_id:
            state["last_ids"][key] = newest
            continue
        if min_id >= newest:
            continue

        try:
            msgs = await client.get_messages(d.entity, min_id=min_id, limit=10)
        except Exception as exc:  # noqa: BLE001
            print(f"[read] {d.name} 读取失败: {exc}")
            continue

        for m in sorted(msgs, key=lambda x: x.id):
            if m.id > min_id:
                state["last_ids"][key] = m.id
            if m.out or m.id <= min_id or getattr(m, "action", None) is not None:
                continue
            if m.sender and getattr(m.sender, "bot", False):
                continue
            if m.date and m.date < cutoff:
                continue
            if sent >= max_per_run:
                break

            name = sender_name(m, d)
            idx = int(state["next_index"])
            state["next_index"] = idx + 1
            when = m.date.astimezone(TZ).strftime("%H:%M") if m.date else ""
            kind = "私聊" if d.is_user else ("群组" if d.is_group else "频道")
            conv = d.name or name
            head = f"{name}（{kind}）" if d.is_user else f"{conv} · {name}"
            content = body_of(m, max_chars)
            text = f"📩 {head}\n🕐 {when}\n———\n{content}\n———\n回「回 {idx} 你要说的话」"

            auto_note = ""
            for rule in cfg.get("auto_reply", []):
                if rule.get("name") and rule["name"] not in (name, conv):
                    continue
                hits = rule.get("contains") or []
                if hits and not any(h in (m.message or "") for h in hits):
                    continue
                rk = f"{d.id}:{rule.get('name', '*')}"
                last_ts = float(state["auto_reply_last"].get(rk, 0))
                if last_ts and (datetime.now().timestamp() - last_ts) < int(rule.get("cooldown_minutes", 30)) * 60:
                    continue
                try:
                    await client.send_message(d.entity, rule["reply"], reply_to=m.id)
                    state["auto_reply_last"][rk] = datetime.now().timestamp()
                    auto_note = f"\n（已自动回：{rule['reply']}）"
                except Exception as exc:  # noqa: BLE001
                    auto_note = f"\n（自动回复失败：{exc}）"
                break

            res = notify(token, owner, text + auto_note,
                         title=f"📩 {name}", group=conv)
            bot_msg_id = (res.get("result") or {}).get("message_id")
            info = {"chat": int(d.id), "msg": int(m.id), "name": name}
            if bot_msg_id:
                state["pending"][str(bot_msg_id)] = info
            state["index"][str(idx)] = info
            sent += 1

    if len(state["index"]) > 300:
        for k in sorted(state["index"], key=lambda x: int(x))[:-300]:
            state["index"].pop(k, None)
    if len(state["pending"]) > 300:
        for k in list(state["pending"])[: -300]:
            state["pending"].pop(k, None)
    return state


# ---------------------------------------------------------------- 入口
async def main() -> None:
    global BOT_USERNAME
    api_id = int(need("TG_API_ID"))
    api_hash = need("TG_API_HASH")
    session = need("TG_SESSION")
    token = (os.environ.get("TG_BOT_TOKEN") or "").strip()
    owner = int((os.environ.get("TG_OWNER_ID") or "0").strip() or 0)

    if not BARK_URL and not (token and owner):
        sys.exit("[config] 提醒通道没配：至少设置 BARK_URL 或 TG_BOT_TOKEN+TG_OWNER_ID")
    if token and not owner:
        sys.exit("[config] 配了 TG_BOT_TOKEN 就必须配 TG_OWNER_ID（你自己的数字 ID）")

    if token:
        me = bot_call(token, "getMe").get("result") or {}
        BOT_USERNAME = me.get("username", "")

    cfg = load_config()
    state = load_state()

    async with TelegramClient(StringSession(session), api_id, api_hash) as client:
        if token:
            state = await handle_commands(client, token, owner, state)
        if not state.get("paused"):
            state = await push_new_messages(client, token, owner, state, cfg)

    save_state(state)
    print(f"[done] next_index={state['next_index']} paused={state['paused']} bark={'on' if BARK_URL else 'off'}")


if __name__ == "__main__":
    asyncio.run(main())
