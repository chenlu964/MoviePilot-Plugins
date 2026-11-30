"""QQ单聊原生底部菜单分组：按QQ上限（10×5）自动分拆，支持可选智能体菜单；无任何命令执行。"""
import re
import unicodedata

COMMAND = re.compile(r"/[a-zA-Z0-9_-]{1,64}\Z")
MAX_TOP_MENUS = 10
MAX_SUB_ITEMS = 5
SITE_PRIORITY = ("/cookiecloud", "/sites", "/site_signin")
ALLOWED_PLUGIN_COMMANDS = {"/site_signin"}
AGENT_COMMANDS = {"/clear_session", "/stop_agent"}
EXTRA_MANAGE_COMMANDS = {"/redo"}


def is_excluded_plugin_command(command, info):
    """除站点签到（/site_signin）外，排除其他所有第三方插件注册的命令。"""
    if command in ALLOWED_PLUGIN_COMMANDS:
        return False
    return bool(info.get("pid")) or info.get("type") == "plugin"


def short_name(value, limit):
    """按QQ计数字符预算截短；汉字/非ASCII保守计2，不切分Unicode码点。"""
    value = " ".join(str(value or "").split())
    output, used = [], 0
    for char in value:
        if unicodedata.category(char).startswith("C") or unicodedata.combining(char):
            continue
        cost = 1 if ord(char) < 128 else 2
        if used + cost > limit:
            break
        output.append(char)
        used += cost
    return "".join(output).strip()


def _chunk_title(category, chunk_index):
    if chunk_index == 0:
        return short_name(category, 10)
    if category == "管理":
        return short_name("更多管理" if chunk_index == 1 else f"更多管理{chunk_index}", 10)
    suffix = str(chunk_index + 1)
    base = short_name(category, max(2, 10 - len(suffix)))
    return short_name(base + suffix, 10)


def build_menu(commands, *, include_agent=False):
    if not isinstance(commands, dict):
        raise ValueError("命令注册表格式不兼容")
    buckets, agent_native, agent_extra, redo_entries = {}, [], [], []
    skipped = {"hidden": 0, "uncategorized": 0, "invalid": 0, "limit": 0, "agent": 0, "plugin": 0}
    has_agent_slot = False
    for command, info in commands.items():
        if not isinstance(info, dict) or not isinstance(command, str) or not COMMAND.fullmatch(command):
            skipped["invalid"] += 1
            continue
        if info.get("show") is False:
            skipped["hidden"] += 1
            continue
        if is_excluded_plugin_command(command, info):
            skipped["plugin"] += 1
            continue
        raw_cat = info.get("category")
        category = raw_cat.strip() if isinstance(raw_cat, str) else ""
        label = short_name(info.get("description") or command, 14) or short_name(command, 14)
        entry = {"type": "send_message", "name": label, "send_message": command}
        if command == "/site_signin":
            category = "站点"
        elif category == "智能体" or command in AGENT_COMMANDS:
            if not include_agent:
                skipped["agent"] += 1
                continue
            if not has_agent_slot:
                buckets.setdefault("智能体", [])
                has_agent_slot = True
            if category == "智能体":
                agent_native.append(entry)
            else:
                agent_extra.append(entry)
            continue
        elif not category:
            if command in EXTRA_MANAGE_COMMANDS:
                redo_entries.append(entry)
                continue
            skipped["uncategorized"] += 1
            continue
        if not short_name(category, 10):
            skipped["invalid"] += 1
            continue
        buckets.setdefault(category, []).append(entry)

    if include_agent and (agent_native or agent_extra):
        buckets["智能体"] = agent_native + agent_extra
    if redo_entries:
        if "管理" in buckets:
            buckets["管理"].extend(redo_entries)
        elif buckets:
            buckets.setdefault("更多管理", []).extend(redo_entries)
        else:
            skipped["uncategorized"] += len(redo_entries)
    if "站点" in buckets:
        rank = {cmd: idx for idx, cmd in enumerate(SITE_PRIORITY)}
        buckets["站点"] = sorted(
            buckets["站点"],
            key=lambda item: (0, rank[item["send_message"]]) if item["send_message"] in rank else (1, 0),
        )

    # 若启用智能体，保证「智能体」位于订阅/管理之后，保持顺序整洁。
    ordered = [(cat, entries) for cat, entries in buckets.items() if cat != "智能体" and entries]
    if include_agent and buckets.get("智能体"):
        ordered.append(("智能体", buckets["智能体"]))

    items = []
    for category, entries in ordered:
        for chunk_index in range(0, len(entries), MAX_SUB_ITEMS):
            chunk = entries[chunk_index:chunk_index + MAX_SUB_ITEMS]
            if len(items) >= MAX_TOP_MENUS:
                skipped["limit"] += len(chunk)
                continue
            title = _chunk_title(category, chunk_index // MAX_SUB_ITEMS)
            if not title:
                skipped["invalid"] += len(chunk)
                continue
            items.append({"type": "menu", "name": title, "sub_menu_items": chunk})
    if not items:
        raise ValueError("没有可生成菜单的分类命令，保留原线上菜单")
    return {"items": items}, skipped
