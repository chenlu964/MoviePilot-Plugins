"""QQ订阅输入续接及真实ID排版；不执行搜索/删除，不做序号映射。"""
import importlib
import re
import time
from datetime import datetime

from . import _LOCK, _escape
from .interaction import MANAGERS, channel_matches, is_group_chat, session_address

IDS = re.compile(r"[1-9][0-9]{0,9}(?:[\s,，]+[1-9][0-9]{0,9})*\Z")
ROW = re.compile(r"([1-9][0-9]*)\.\s+(.+)\Z")


def clear_focus(plugin, incoming):
    if is_group_chat(incoming.userid, getattr(incoming, "chat_id", None)):
        return
    with _LOCK:
        getattr(plugin, "_subscription_focus", {}).pop((incoming.source, str(incoming.userid)), None)


def remember_focus(plugin, command, incoming, request):
    """只记录经现有会话验证的操作意图；后续仍须宿主已进入对应等待状态。"""
    if command.split(":")[0] != "subscribes":
        clear_focus(plugin, incoming)
        return
    _, request_id, action = command.split(":")
    clear_focus(plugin, incoming)
    if (action not in ("search", "delete") or request is None
            or is_group_chat(incoming.userid, getattr(incoming, "chat_id", None))):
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
    if is_group_chat(incoming.userid, getattr(incoming, "chat_id", None)):
        return None
    key = (incoming.source, str(incoming.userid))
    with _LOCK:
        entry = getattr(plugin, "_subscription_focus", {}).get(key)
    if not entry:
        return None
    manager = getattr(importlib.import_module("app.application.messaging.subscribe"), "subscribe_interaction_manager")
    address = session_address(incoming.channel, incoming.source, getattr(incoming, "chat_id", None))
    request = manager.get_by_id(entry["id"], incoming.userid, **address)
    if (time.monotonic() - entry["time"] >= 600 or request is None
            or not channel_matches(request.channel, incoming.channel) or request.source != incoming.source
            or getattr(request, "awaiting_input", None) != entry["action"]):
        clear_focus(plugin, incoming)
        return None
    # 新打开的其他会话优先，不拿旧“删除”意图消费新影片选择。
    for kind in ("media", "sites", "skills", "update"):
        module_name, attribute = MANAGERS[kind]
        manager = getattr(importlib.import_module("app.application.messaging." + module_name), attribute)
        pending = manager.get_by_user(incoming.userid, **address)
        created = getattr(pending, "created_at", None)
        if pending is not None and (created is None or created > entry["wall"]):
            clear_focus(plugin, incoming)
            return None
    if not IDS.fullmatch(text) and not (entry["action"] == "search" and text.lower() == "all"):
        return None
    action = "搜索" if entry["action"] == "search" else "删除"
    return f"/subscribes {action} {text}"


def _cell(value):
    text = _escape(value, brackets=False).replace("|", r"\|")
    return text or "-"


def _clean_state(value):
    text = str(value or "").strip()
    if text.startswith(("状态：", "状态:")):
        text = text[3:].strip()
    return text or "-"


def render_list(text, *, table=False):
    """输出 QQ 引用卡片（默认）或原生 Markdown 表格，避免有序列表自动重排并保留数据库真实 ID。"""
    from .tgstyle import has_inline_command_hints, inline_command_links
    entries, footer = [], []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("|"):
            cells = [cell.strip().replace("\\|", "|").replace("<br>", " ")
                     for cell in re.split(r"(?<!\\)\|", line.strip("|"))]
            if cells and (cells[0] == "ID" or re.fullmatch(r":?-{3,}:?", cells[0])):
                continue
            if len(cells) >= 6 and cells[0].isdigit() and int(cells[0]) > 0:
                item_id, name, kind, year, progress, state = cells[:6]
                title = f"{name}（{year}）" if year and year != "-" and year not in name else name
                entries.append((item_id, title, kind, progress, _clean_state(state)))
                continue
            if len(cells) >= 2 and cells[0].isdigit() and int(cells[0]) > 0:
                line = cells[0] + ". " + " | ".join(cells[1:])
        match = ROW.fullmatch(line)
        if match:
            item_id, content = match.groups()
            parts = [part.strip() for part in content.rsplit(" | ", 3)]
            title = parts[0] if parts else "-"
            kind = parts[1] if len(parts) > 1 else ""
            progress = parts[2] if len(parts) > 2 else ""
            state = _clean_state(parts[3]) if len(parts) > 3 else ""
            entries.append((item_id, title, kind, progress, state))
        else:
            if line.startswith("当前操作："):
                footer.append("**" + _escape(line.replace("`", ""), brackets=False) + "**")
            elif has_inline_command_hints(line):
                footer.append(inline_command_links(line))
            else:
                footer.append(_escape(line.replace("`", ""), brackets=False))
    if not entries:
        return None
    tail = "\n".join(item for item in footer if item).strip()
    if table:
        table_rows = [
            f"| {_cell(item_id)} | {_cell(title)} | {_cell(kind)} | {_cell(progress)} | {_cell(state)} |"
            for item_id, title, kind, progress, state in entries
        ]
        body = "\n".join([
            "| ID | 名称 | 类型 | 进度 | 状态 |",
            "| --- | --- | --- | --- | --- |",
            *table_rows,
        ])
        return body + (f"\n\n{tail}" if tail else "")
    cards = []
    for item_id, title, kind, progress, state in entries:
        details = []
        if kind:
            details.append(_escape(kind, brackets=False))
        if progress and progress != kind:
            details.append(_escape(progress, brackets=False))
        if state and state != "-":
            details.append(f"状态：{_escape(state, brackets=False)}")
        cards.append(
            f"> **ID：{item_id}** · {_escape(title, brackets=False)}"
            + (f"\n> {' · '.join(details)}" if details else "")
        )
    return "\n\n".join(cards) + (f"\n\n***\n\n{tail}" if tail else "")
