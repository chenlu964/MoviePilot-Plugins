"""QQ私聊指令面板：固定官方接口，只管理本插件标记的面板。"""
import re
import time

import requests

from .menu import COMMAND, is_excluded_plugin_command, short_name
from .transport import API_BASE, MenuAPIError

MARKER = "MoviePilot QQCommandMenu/c2c/v1"
PANEL_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}\Z")
MAX_PANEL_ITEMS = 20
MAX_PANEL_COMMAND_LEN = 14
MESSAGE_CHAIN_SHORTCUTS = (
    ("/ai", "快捷", "调用智能助手"),
    ("/noai", "快捷", "传统交互模式"),
    ("/apply", "快捷", "申请使用权限"),
)


def build_panel(source):
    """直接从宿主命令注册表生成全量短命令面板（最多20条），同时兼容传入旧menu结构。"""
    if not isinstance(source, dict):
        raise MenuAPIError("命令注册表格式不兼容，保留线上面板")
    items, skipped, seen = [], 0, set()
    if "items" in source and isinstance(source.get("items"), list):
        for parent in source["items"]:
            for child in parent.get("sub_menu_items", []):
                command = child["send_message"]
                if command in seen:
                    continue
                if len(command) > MAX_PANEL_COMMAND_LEN:
                    skipped += 1
                    continue  # 不截断实际命令，不创建无法执行的快捷方式。
                if len(items) >= MAX_PANEL_ITEMS:
                    break
                seen.add(command)
                items.append({"type": "command", "name": command,
                              "desc": short_name(parent["name"] + "：" + child["name"], 30),
                              "only_admin": False})
    else:
        for command, info in source.items():
            if not isinstance(info, dict) or not isinstance(command, str) or not COMMAND.fullmatch(command):
                continue
            if info.get("show") is False or command in seen or is_excluded_plugin_command(command, info):
                continue
            if len(command) > MAX_PANEL_COMMAND_LEN:
                skipped += 1
                continue  # 不截断实际命令，不创建无法执行的快捷方式。
            if len(items) >= MAX_PANEL_ITEMS:
                continue
            raw_cat = info.get("category")
            cat = ("站点" if command == "/site_signin"
                   else (raw_cat.strip() if isinstance(raw_cat, str) and raw_cat.strip()
                         else ("整理" if command == "/redo" else "快捷")))
            label = short_name(info.get("description") or command, 14) or short_name(command, 14)
            seen.add(command)
            items.append({"type": "command", "name": command,
                          "desc": short_name(short_name(cat, 10) + "：" + label, 30),
                          "only_admin": False})
        # 补齐消息链内置快捷指令（仅包含核心命令与站点签到，不纳入其他插件）。
        for command, cat, label in MESSAGE_CHAIN_SHORTCUTS:
            if command in seen or len(items) >= MAX_PANEL_ITEMS:
                continue
            seen.add(command)
            items.append({"type": "command", "name": command,
                          "desc": short_name(cat + "：" + label, 30),
                          "only_admin": False})
    if not items:
        raise MenuAPIError("没有符合面板名称长度限制的命令，保留线上面板")
    return {"items": items, "remark": MARKER}, skipped


def panel_request(method, token, panel_id=None, body=None, params=None, report=lambda message: None):
    if not isinstance(token, str) or not token:
        raise MenuAPIError("令牌无效")
    if panel_id is not None and (not isinstance(panel_id, str) or not PANEL_ID.fullmatch(panel_id)):
        raise MenuAPIError("面板ID格式不兼容，不请求")
    if (method not in ("GET", "POST", "PUT") or (method == "POST" and panel_id is not None)
            or (method == "PUT" and panel_id is None)):
        raise MenuAPIError("不允许的面板操作")
    path = "/v2/panels" + ("/" + panel_id if panel_id else "")
    report(f"{method} /v2/panels" + ("/{panel_id}" if panel_id else "") + " 开始；不输出凭证、正文、游标或关联对象")
    try:
        kwargs = {"headers": {"Authorization": "QQBot " + token, "Content-Type": "application/json"},
                  "timeout": (5, 20), "allow_redirects": False}
        if method == "GET":
            kwargs["params"] = params
        else:
            kwargs["json"] = body
        response = getattr(requests, method.lower())(API_BASE + path, **kwargs)
        if response is None:
            raise MenuAPIError("面板请求无响应；结果不明确，不自动重试")
        data = response.json()
        if not isinstance(data, dict):
            raise MenuAPIError("面板响应格式不兼容，不自动重试")
        code = data.get("err_code", data.get("code", 0))
        safe_code = re.sub(r"[^0-9-]", "", str(code))[:16] or "unknown"
        trace = next((value for key, value in (response.headers or {}).items()
                      if key.lower() == "x-tps-trace-id"), "unknown")
        trace = re.sub(r"[^a-zA-Z0-9_.:-]", "", str(trace))[:128]
        report(f"{method} HTTP={response.status_code} code={safe_code} trace_id={trace}")
        report("面板响应字段类型：" + "; ".join(key + "=" +
               (type(data[key]).__name__ if key in data else "缺失")
               for key in ("records", "next_cursor", "is_end", "panel_id", "panel", "version")))
        if not 200 <= response.status_code < 300 or str(code) not in ("0", "None", ""):
            raise MenuAPIError(f"QQ面板接口拒绝 HTTP={response.status_code} code={safe_code}")
        return data
    except MenuAPIError:
        raise
    except Exception as error:
        raise MenuAPIError(f"面板网络/协议异常 exception={type(error).__name__}；结果不明确，不自动重试") from None


def publish_panel(plugin, token, app_key, desired, cancel, report):
    rate_key = "panel_rate_" + app_key
    previous = plugin.get_data(rate_key)
    now = time.time()
    if isinstance(previous, (int, float)) and now - previous < 7:
        return "skipped", "面板操作间隔不足7秒，请稍后重新勾选"
    plugin.save_data(rate_key, now)
    records, cursor, seen = [], None, set()
    for _ in range(10):
        if cancel.is_set():
            raise MenuAPIError("任务已停止，未修改面板")
        params = {"scope": "c2c", "limit": 50}
        if cursor:
            params["cursor"] = cursor
        page = panel_request("GET", token, params=params, report=report)
        cursor = page.get("next_cursor")
        terminal = page.get("is_end")
        terminal_text = str(terminal).lower() if isinstance(terminal, bool) else "未知"
        report(f"面板分页状态：is_end={terminal_text}；next_cursor类型={type(cursor).__name__}；"
               f"游标为空={cursor is None or cursor == ''}；records存在={'records' in page}")
        if cursor is not None and not isinstance(cursor, str):
            raise MenuAPIError("面板分页游标格式不兼容，不修改")
        if (terminal is True and cursor not in (None, "")) or (terminal is False and not cursor):
            raise MenuAPIError("面板结束标记与游标矛盾，不创建或覆盖")
        batch = page.get("records")
        if "records" not in page and terminal is True and cursor in (None, ""):
            # QQ空列表响应可能只保留is_end=true；不将其他未知数据结构当空列表。
            allowed = {"is_end", "next_cursor", "code", "err_code", "message", "msg"}
            unknown_count = len(set(page) - allowed)
            report(f"面板空列表检查：其他字段数={unknown_count}；不输出字段名称或值")
            if unknown_count:
                raise MenuAPIError("缺失records且存在未知字段，不推断为空列表")
            batch = []
            report("末页明确且records被省略，按本页空列表继续；保留此前分页记录")
        if not isinstance(batch, list) or any(not isinstance(record, dict) for record in batch):
            raise MenuAPIError("面板列表records格式不兼容，不创建或覆盖")
        records.extend(batch)
        if terminal is True or cursor == "":
            break
        if not cursor or cursor in seen:
            raise MenuAPIError("面板列表未确认完整或游标重复，不修改")
        seen.add(cursor)
    else:
        raise MenuAPIError("面板列表超过安全分页上限，不修改")
    owned = [record for record in records if record.get("scope") == "c2c"
             and record.get("target_type") == "all" and isinstance(record.get("panel"), dict)
             and record["panel"].get("remark") == MARKER]
    report(f"面板列表完成：记录={len(records)}，本插件标记面板={len(owned)}；其他面板不修改")
    if len(owned) > 1:
        raise MenuAPIError("存在多个本插件标记面板，请人工核对，不自动覆盖")
    panel_id = None
    if owned:
        record = owned[0]
        panel_id = record.get("panel_id")
        if not isinstance(panel_id, str) or not PANEL_ID.fullmatch(panel_id):
            raise MenuAPIError("线上面板ID格式不兼容，不修改")
        detail = panel_request("GET", token, panel_id, report=report)
        current = detail.get("panel")
        if (detail.get("panel_id") != panel_id or detail.get("scope") != "c2c"
                or detail.get("target_type") != "all" or not isinstance(current, dict)
                or current.get("remark") != MARKER or not isinstance(current.get("items"), list)):
            raise MenuAPIError("面板详情归属或结构不兼容，不覆盖")
        # 只忽略服务端版本元数据；未知内容仍按整体变更备份。
        comparable = {key: value for key, value in current.items() if key != "version"}
        if comparable == desired:
            return "skipped", "指令面板内容一致，无需更新"
        key = "panel_backups_" + app_key
        history = plugin.get_data(key)
        history = history if isinstance(history, list) else []
        plugin.save_data(key, (history + [{"time": now, "detail": detail}])[-5:])
        report("面板备份已持久化，保留最近5份；不输出内容")
    if cancel.is_set():
        raise MenuAPIError("任务已停止，未修改面板")
    if panel_id:
        panel_request("PUT", token, panel_id, body={"panel": desired}, report=report)
    else:
        response = panel_request("POST", token, body={"scope": "c2c", "target_type": "all", "panel": desired}, report=report)
        panel_id = response.get("panel_id")
        if not isinstance(panel_id, str) or not PANEL_ID.fullmatch(panel_id):
            raise MenuAPIError("创建请求返回但面板ID不明确，不自动重建；下次先查询")
    plugin.save_data("panel_id_" + app_key, panel_id)
    report(f"面板下发成功：命令={len(desired['items'])}，场景=私聊全局；未执行命令，未操作其他面板")
    return "success", "QQ已接受指令面板；请在私聊输入/查看，实际展示以客户端为准"
