"""QQ订阅输入续接及真实ID排版；不执行搜索/删除，不做序号映射。"""
import importlib
import re
import time
from datetime import datetime

from . import _LOCK, _escape

IDS = re.compile(r"[1-9][0-9]{0,9}(?:[\s,，]+[1-9][0-9]{0,9})*\Z")
ROW = re.compile(r"([1-9][0-9]*)\.\s+(.+)\Z")


def clear_focus(plugin, incoming):
    with _LOCK:
        getattr(plugin, "_subscription_focus", {}).pop((incoming.source, str(incoming.userid)), None)


def remember_focus(plugin, command, incoming, request):
    """只记录经现有会话验证的操作意图；后续仍须宿主已进入对应等待状态。"""
    if command.split(":")[0] != "subscribes":
        clear_focus(plugin, incoming)
        return
    _, request_id, action = command.split(":")
    clear_focus(plugin, incoming)
    if action not in ("search", "delete") or request is None or str(incoming.userid).startswith("group:"):
        return
    with _LOCK:
        now = time.monotonic()
        entries = {key: value for key, value in getattr(plugin, "_subscription_focus", {}).items()
                   if now - value["time"] < 600}
        if len(entries) >= 256:
            return
        entries[(incoming.source, str(incoming.userid))] = {
            "id": request_id, "action": action, "time": now, "wall": datetime.now()}
        plugin._subscription_focus = entries


def reply_command(plugin, incoming):
    """把近期明确选择后的纯ID续接为宿主显式命令，避免被其他活动文本会话截获。"""
    text = str(incoming.text or "").strip()
    if text.startswith("/") or text.lower() in {"取消", "返回", "退出", "关闭", "cancel", "back", "q", "quit", "exit"}:
        clear_focus(plugin, incoming)
        return None
    if str(incoming.userid).startswith("group:"):
        return None
    key = (incoming.source, str(incoming.userid))
    with _LOCK:
        entry = getattr(plugin, "_subscription_focus", {}).get(key)
    if not entry:
        return None
    manager = getattr(importlib.import_module("app.application.messaging.subscribe"), "subscribe_interaction_manager")
    request = manager.get_by_id(entry["id"], incoming.userid)
    if (time.monotonic() - entry["time"] >= 600 or request is None
            or request.channel != incoming.channel or request.source != incoming.source
            or getattr(request, "awaiting_input", None) != entry["action"]):
        clear_focus(plugin, incoming)
        return None
    # 新打开的其他会话优先，不拿旧“删除”意图消费新影片选择。
    for module_name, attribute in (("media", "media_interaction_manager"), ("site", "site_interaction_manager"),
                                    ("skill", "skill_interaction_manager"), ("update", "update_interaction_manager")):
        manager = getattr(importlib.import_module("app.application.messaging." + module_name), attribute)
        pending = manager.get_by_user(incoming.userid)
        created = getattr(pending, "created_at", None)
        if pending is not None and (created is None or created > entry["wall"]):
            clear_focus(plugin, incoming)
            return None
    if not IDS.fullmatch(text) and not (entry["action"] == "search" and text.lower() == "all"):
        return None
    action = "搜索" if entry["action"] == "search" else "删除"
    return f"/subscribes {action} {text}"


def render_list(text):
    """避免QQ有序列表自动编号；只使用官方支持的引用块/加粗/分隔线。"""
    rows, footer = [], []
    for line in str(text or "").splitlines():
        if line.strip().startswith("|"):
            cells = [cell.strip().replace("\\|", "|").replace("<br>", " ")
                     for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
            if cells and (cells[0] == "ID" or re.fullmatch(r":?-{3,}:?", cells[0])):
                continue
            if len(cells) >= 2 and cells[0].isdigit() and int(cells[0]) > 0:
                line = cells[0] + ". " + " | ".join(cells[1:])
        match = ROW.fullmatch(line.strip())
        if match:
            item_id, content = match.groups()
            parts = content.rsplit(" | ", 3)
            rows.append(f"> **ID：{item_id}** · {_escape(parts[0])}" +
                        ("\n> " + _escape(" · ".join(parts[1:])) if len(parts) > 1 else ""))
        else:
            safe = _escape(line.replace("`", ""))
            footer.append("**" + safe + "**" if line.strip().startswith("当前操作：") else safe)
    if not rows:
        return None
    return "\n\n".join(rows) + "\n\n***\n\n" + "\n".join(footer).strip()
