"""补齐QQ交互：自动发送指令、归一化回调、种子/目录按钮及提示。"""
import copy
import functools
import inspect
import importlib
import json
import re
import time
import uuid

from .compatibility import session_adapter
from . import _BUTTONS, _SEND, _report, _button_count, _escape

CALLBACK = re.compile(
    r"media:[a-zA-Z0-9_-]{1,64}:(?:(?:select|download|download-dir):[0-9]{1,6}"
    r"(?::[0-9a-f]{10})?|page-prev|page-next)\Z"
)
SLASH_CALLBACK = re.compile(
    r"(?:subscribes:[a-zA-Z0-9_-]{1,64}:(?:page-prev|page-next|search|delete|refresh|refresh-list|metadata|close)"
    r"|sites:[a-zA-Z0-9_-]{1,64}:(?:page-prev|page-next|cookie|enable|disable|refresh|close)"
    r"|skills:[a-zA-Z0-9_-]{1,64}:(?:(?:install|remove|source-remove):[1-9][0-9]{0,5}(?::[a-zA-Z0-9_-]{1,64})?|root|installed|market|sources|search|source-add|clear-search|refresh|page-next|page-prev|close)"
    r"|update:[a-zA-Z0-9_-]{1,64}:(?:close|refresh|(?:download|install)(?::[0-9a-f]{10})?))\Z")
MANAGERS = {"media": ("media", "media_interaction_manager"),
            "subscribes": ("subscribe", "subscribe_interaction_manager"),
            "sites": ("site", "site_interaction_manager"),
            "skills": ("skill", "skill_interaction_manager"),
            "update": ("update", "update_interaction_manager")}
TRANSFER_LINK_LABELS = {"查看整理入库", "查看整理记录"}
TRANSFER_MARKDOWN_LINK = re.compile(r"\[(?:查看整理入库|查看整理记录)\]\(https?://[^\s)]*\)")
TRANSFER_CALLBACK = re.compile(r"transfer_(retry|regenerate|ai_retry)_([1-9][0-9]{0,18})\Z")
AUTH_CALLBACK = re.compile(r"authorization:(apply|bind)\Z")
AGENT_CALLBACK = re.compile(r"(?:agent_interaction:choice|agent_choice):([a-zA-Z0-9_-]{1,64}):([1-9][0-9]{0,5})\Z")
PLUGIN_CALLBACK = re.compile(r"\[PLUGIN\]([a-zA-Z0-9_.-]{1,64})\|([^\x00-\x1f\x7f]{0,256})\Z")


def channel_matches(actual, expected):
    """兼容宿主 Enum（NotificationChannel.QQ）与字符串值（\"QQ\"）比较。"""
    return actual == expected or getattr(actual, "value", actual) == getattr(expected, "value", expected)


def is_group_chat(userid, chat_id=None):
    return str(userid).startswith("group:") or str(chat_id).startswith("group:")


def without_transfer_buttons(buttons):
    """仅移除指定整理记录跳转按钮，保留其他URL和全部操作按钮。"""
    if not isinstance(buttons, list):
        return buttons
    return [kept for row in buttons if isinstance(row, list)
            if (kept := [button for button in row if not (
                isinstance(button, dict) and button.get("url")
                and str(button.get("text", "")).strip() in TRANSFER_LINK_LABELS)])]


def without_transfer_links(text):
    if not isinstance(text, str):
        return text
    return TRANSFER_MARKDOWN_LINK.sub("", text)


def callback(value):
    value = str(value or "").strip()
    if (CALLBACK.fullmatch(value) or SLASH_CALLBACK.fullmatch(value)
            or TRANSFER_CALLBACK.fullmatch(value) or AUTH_CALLBACK.fullmatch(value)
            or AGENT_CALLBACK.fullmatch(value) or PLUGIN_CALLBACK.fullmatch(value)):
        return value
    return None


def as_callback(incoming, command):
    """保留宿主解析出的通道、来源和用户身份。"""
    updates = {"text": "CALLBACK:" + command, "callback_data": command, "is_callback": True}
    if callable(getattr(incoming, "model_copy", None)):
        return incoming.model_copy(update=updates)
    incoming = copy.copy(incoming)
    for key, value in updates.items():
        setattr(incoming, key, value)
    return incoming


def session_address(channel, source, chat_id=None):
    return session_adapter().address(channel, source, chat_id)


def agent_address_matches(request, userid, channel, source, chat_id=None):
    """3.3.1+ 校验 Agent 交互冻结地址 InteractionKey；旧版无 address 字段时放行。"""
    address = getattr(request, "address", None)
    if address is None:
        return True
    try:
        key_fn = getattr(importlib.import_module("app.application.messaging.interaction"), "interaction_key", None)
        if callable(key_fn):
            return address == key_fn(userid, channel, source, chat_id)
    except Exception:
        pass
    return True


def _is_notification_preflight_active():
    """检测 3.3.1+ 通知预检（preflight）阶段；该阶段只冻结投递计划，不触碰网关或实时查询。"""
    try:
        fn = getattr(importlib.import_module("app.application.messaging.delivery"), "notification_preflight_active", None)
        return bool(fn()) if callable(fn) else False
    except Exception:
        return False


def callback_request(command, userid, *, channel=None, source=None, chat_id=None):
    """只查询对应宿主会话，不创建会话、不执行动作；不消费其他插件命名空间。"""
    agent = AGENT_CALLBACK.fullmatch(command)
    if agent:
        request_id, option_index = agent.groups()
        manager = getattr(importlib.import_module("app.application.messaging.interaction.agent"),
                          "agent_interaction_manager")
        request = manager.get_request(request_id, str(userid))
        if request is not None:
            options = getattr(request, "options", None)
            if isinstance(options, (list, tuple)) and not (1 <= int(option_index) <= len(options)):
                return None
        return request
    kind, request_id, *_ = command.split(":")
    module_name, attribute = MANAGERS[kind]
    manager = getattr(importlib.import_module("app.application.messaging." + module_name), attribute)
    return manager.get_by_id(request_id, userid, **session_address(channel, source, chat_id))


def interaction_buttons(buttons):
    return [b for row in buttons or [] if isinstance(row, list) for b in row
            if isinstance(b, dict) and callback(b.get("callback_data"))]


def media_buttons(buttons):
    return [b for row in buttons or [] if isinstance(row, list) for b in row
            if isinstance(b, dict) and CALLBACK.fullmatch(str(b.get("callback_data", "")))]


def keyboard_mode(keyboard, private, native=False):
    """仅改变已核实的宿主交互按钮，不改变URL按钮或未知命令。"""
    result = copy.deepcopy(keyboard)
    for row in (result or {}).get("content", result or {}).get("rows", []):
        for button in row.get("buttons", []):
            action = button.get("action", {})
            data = action.get("data")
            if action.get("type") == 2 and callback(data):
                if private and native:
                    action["type"] = 1
                    for field in ("enter", "reply", "anchor"):
                        action.pop(field, None)
                elif private:
                    action.update(enter=True, reply=True)
                raw = str(data or "").strip()
                if raw.startswith("media:"):
                    tips = "请回复数字选择，p上一页、n下一页"
                elif AUTH_CALLBACK.fullmatch(raw):
                    tips = "请发送“申请使用”或“绑定账号 关联码”"
                elif AGENT_CALLBACK.fullmatch(raw):
                    tips = "请直接回复你的选择内容"
                else:
                    tips = "请重新打开对应菜单，或按页面提示输入"
                action.setdefault("unsupport_tips", tips)
    return result


def hints(buttons, count=None, userid=None, phase=None, *, source=None):
    entries = media_buttons(buttons)
    if not phase:
        phase = "download-dir" if any(":download-dir:" in b["callback_data"] for b in entries) else (
            "torrent" if any(":download:" in b["callback_data"] for b in entries) else "media")
    page = ""
    if entries and userid is not None:
        try:
            from app.schemas.types import NotificationChannel
            chat_id = str(userid) if is_group_chat(userid) else None
            request = callback_request(entries[0]["callback_data"], userid,
                                       channel=NotificationChannel.QQ, source=source, chat_id=chat_id)
            if request:
                page = f"当前第{request.page + 1}页。\n"
        except Exception:
            pass
    select = f"1–{count}" if count else "对应数字"
    choice = "搜索该影片资源" if phase == "media" else ("选择下载目录" if phase == "download-dir" else "选择资源下载")
    zero = "；0：自动选择下载（不是下一页）" if phase == "torrent" else ""
    return f"{page}操作：点击按钮或回复{select}{choice}{zero}。\np：上一页；n：下一页；q：结束交互。"


def add_hints(markdown, buttons, count=None, userid=None, phase=None, *, source=None):
    return markdown + "\n\n" + _escape(hints(buttons, count, userid, phase, source=source)).replace("。 p：", "。\np：")


def prepare_patches(plugin, client, module):
    """只构造钩子；由主模块统一原子安装和恢复，避免覆盖文件或重复启动网关。"""
    patches = []
    plugin._subscription_focus = {}
    parser_original = module.message_parser
    parser_signature = inspect.signature(parser_original)
    if set(parser_signature.parameters) != {"self", "source", "body", "form", "args"}:
        raise RuntimeError("QQ消息解析接口不兼容")

    @functools.wraps(parser_original)
    def parser_patched(*args, **kwargs):
        incoming = parser_original(*args, **kwargs)
        if not plugin._enabled or incoming is None or getattr(incoming, "is_callback", False):
            return incoming
        # 先执行原解析、账号/管理员检查，只识别完整白名单回调，不执行任意输入。
        text = re.sub(r"^<@!?[a-zA-Z0-9_]+>\s*", "", str(getattr(incoming, "text", "") or "").strip())
        raw = text.removeprefix("CALLBACK:").strip()
        transfer = TRANSFER_CALLBACK.fullmatch(raw)
        if transfer or (text.startswith("CALLBACK:") and raw.startswith("transfer_")):
            if not transfer:
                return None
            bound = parser_signature.bind(*args, **kwargs)
            body = bound.arguments["body"]
            body = json.loads(body) if isinstance(body, bytes) else body
            if not isinstance(body, dict) or body.get("type") not in {"C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"}:
                return None
            action, history_id = transfer.groups()
            # 仅借用原QQ斜杠命令权限检查。验证后的 /redo 文本不会被分发。
            bound.arguments["body"] = dict(body, content=f"/redo {history_id}")
            verified = parser_original(*bound.args, **bound.kwargs)
            if verified is None or (verified.channel, verified.source, verified.userid) != (
                    incoming.channel, incoming.source, incoming.userid):
                return None
            ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
            _report(ctx, "入库失败回调", f"动作={action}，已通过QQ命令权限检查，交由宿主整理路由")
            return as_callback(verified, raw)
        auth = AUTH_CALLBACK.fullmatch(raw)
        if auth:
            ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
            _report(ctx, "授权回调", f"动作={auth[1]}，已转为宿主结构化回调，交由宿主渠道授权处理")
            try:
                from .subscriptions import clear_focus
                clear_focus(plugin, incoming)
            except Exception:
                pass
            return as_callback(incoming, raw)
        agent = AGENT_CALLBACK.fullmatch(raw)
        if agent:
            try:
                chat_id = getattr(incoming, "chat_id", None)
                request = callback_request(raw, incoming.userid)
                if request is not None and (
                        not channel_matches(request.channel, incoming.channel) or request.source != incoming.source
                        or not agent_address_matches(request, incoming.userid, incoming.channel, incoming.source, chat_id)):
                    ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
                    _report(ctx, "交互归属拒绝", "智能助手选择不属于当前渠道/来源；不转交，不修改会话")
                    return None
            except (ImportError, AttributeError):
                return incoming
            ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
            _report(ctx, "智能助手回调", "已转为宿主结构化回调，用户/来源/权限保持原值，交由宿主智能助手继续处理")
            try:
                from .subscriptions import clear_focus
                clear_focus(plugin, incoming)
            except Exception:
                pass
            return as_callback(incoming, raw)
        plugin_cb = PLUGIN_CALLBACK.fullmatch(raw)
        if plugin_cb:
            ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
            _report(ctx, "插件回调", f"插件={plugin_cb[1]}，已转为宿主结构化回调，交由宿主插件事件路由")
            try:
                from .subscriptions import clear_focus
                clear_focus(plugin, incoming)
            except Exception:
                pass
            return as_callback(incoming, raw)
        command = callback(raw)
        if not command:
            try:
                from .subscriptions import reply_command, clear_focus
                replacement = reply_command(plugin, incoming)
                if replacement:
                    bound = parser_signature.bind(*args, **kwargs)
                    raw_body = bound.arguments["body"]
                    body = json.loads(raw_body) if isinstance(raw_body, bytes) else raw_body
                    if not isinstance(body, dict) or body.get("type") != "C2C_MESSAGE_CREATE":
                        return incoming
                    # 再走一次原解析，让显式管理命令重新经过原权限检查；不提高管理员身份。
                    bound.arguments["body"] = dict(body, content=replacement)
                    clear_focus(plugin, incoming)  # 一次消费；未知结果不自动重试。
                    verified = parser_original(*bound.args, **bound.kwargs)
                    if verified is not None and (verified.userid != incoming.userid or verified.source != incoming.source
                                                 or verified.channel != incoming.channel):
                        return None
                    ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
                    _report(ctx, "订阅输入续接", "最近明确选择且宿主等待状态匹配，按真实ID转宿主显式命令并重新检查权限；不记录ID或内容，不映射页面序号")
                    return verified
            except (ImportError, AttributeError, TypeError, ValueError):
                pass  # 兼容旧宿主/不明状态，不猜测删除意图。
            return incoming
        request = None
        if not command.startswith("media:"):
            try:
                request = callback_request(command, incoming.userid, channel=incoming.channel,
                                           source=incoming.source, chat_id=getattr(incoming, "chat_id", None))
                if request is not None and (
                        not channel_matches(request.channel, incoming.channel) or request.source != incoming.source):
                    ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
                    _report(ctx, "交互归属拒绝", "管理按钮不属于当前渠道/来源；不转交，不修改会话")
                    return None
            except (ImportError, AttributeError):
                return incoming  # 不支持的旧宿主不猜测业务实现。
        incoming = as_callback(incoming, command)
        ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
        _report(ctx, "交互入站", f"指令已转为宿主结构化回调，类型={command.split(':')[0]}，动作={command.split(':')[2]}；用户/来源/权限保持原值，交由宿主执行及返回结果")
        # 辅助焦点/订阅续接出错不能阻断已解析的其他按钮。
        try:
            if not command.startswith("media:"):
                from .subscriptions import remember_focus
                remember_focus(plugin, command, incoming, request)
            else:
                from .subscriptions import clear_focus
                clear_focus(plugin, incoming)
            from .routing import note_callback
            note_callback(plugin, command, incoming)
        except Exception as error:
            _report(ctx, "交互焦点兼容", f"exception={type(error).__name__}；保留原回调转交，不中断其他按钮")
        return incoming
    patches.append((module, "message_parser", parser_original, parser_patched))

    # 种子列表和下载目录/其他带媒体按钮的普通消息同样会漏传buttons。
    route_names = ["post_torrents_message", "post_message"]
    if callable(getattr(module, "_post_tracked_notification", None)):
        route_names.append("_post_tracked_notification")
    for name in route_names:
        original = getattr(module, name)
        signature = inspect.signature(original)
        if "message" not in signature.parameters or inspect.iscoroutinefunction(original):
            raise RuntimeError(f"QQ {name}接口不兼容")
        def route_factory(original, signature, name):
            @functools.wraps(original)
            def routed(*args, **kwargs):
                if not plugin._enabled:
                    return original(*args, **kwargs)
                message = signature.bind(*args, **kwargs).arguments["message"]
                ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic(), "buttons": getattr(message, "buttons", None)}
                if name in ("post_message", "_post_tracked_notification"):
                    ctx["notice"] = message
                _report(ctx, "按钮-上层消息", f"通道={name}，message.buttons数量={_button_count(ctx['buttons'])}")
                token = _BUTTONS.set(ctx)
                try:
                    return original(*args, **kwargs)
                finally:
                    _BUTTONS.reset(token)
            return routed
        patches.append((module, name, original, route_factory(original, signature, name)))

    def native_ready(owner):
        try:
            return plugin._ensure_callback_gateway(owner)
        except Exception as error:
            ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
            _report(ctx, "回调兼容", f"exception={type(error).__name__}；网关未就绪，暂保留原指令按钮")
            return False

    def prepare_message(values, extras, inherited, native, *, preflight=False):
        if "buttons" not in extras and inherited:
            extras["buttons"] = inherited["buttons"]
        extras["buttons"] = without_transfer_buttons(extras.get("buttons"))
        values["text"] = without_transfer_links(values.get("text"))
        if extras.get("formatted_texts"):
            extras["formatted_texts"] = [without_transfer_links(part) for part in extras["formatted_texts"]]
        if _SEND.get() is not None:
            return None
        buttons = interaction_buttons(extras.get("buttons"))
        notice = inherited.get("notice") if inherited else None
        # 只处理当前 QQ 投递的正文，不写回多渠道共用的 Message。
        specialized = any(not PLUGIN_CALLBACK.fullmatch(str(b.get("callback_data", ""))) for b in buttons)
        if notice is not None and not specialized and not extras.get("formatted_text"):
            from .tgstyle import _DOWNLOADING_TITLE
            if not _DOWNLOADING_TITLE.fullmatch(str(values.get("title") or "").strip()):
                try:
                    from .richtext import render_notice
                    rendered = render_notice(notice, values.get("title"), values.get("text"))
                    if rendered:
                        mode, parts, images = rendered
                        cleaned = [without_transfer_links(part).strip() for part in parts]
                        if all(cleaned):
                            if images:
                                # 此次 QQ 正文已含标题及模板图片，禁止宿主在每段首尾重复拼接。
                                # 保留普通摘要供 Markdown 被拒时回退，不改共享 Message。
                                plain_title = f"【{values['title']}】" if values.get("title") else ""
                                plain = "\n".join(filter(None, (plain_title, values.get("text"))))
                                values.update(title="", image=None, text=plain or images[0])
                            extras["formatted_texts"] = cleaned
                            if not preflight:
                                _report(inherited, "通用富文本", f"来源={mode}，分段={len(cleaned)}，模板图片={len(images)}")
                except Exception as error:
                    if not preflight:
                        _report(inherited, "通用富文本回退", f"异常类型={type(error).__name__}，沿用宿主正文")
        if not preflight and not extras.get("formatted_texts") and not buttons:
            from .tgstyle import _DOWNLOADING_TITLE, render_downloading
            if _DOWNLOADING_TITLE.fullmatch(str(values.get("title") or "").strip()):
                live_tasks = None
                try:
                    download_chain = getattr(importlib.import_module("app.chain.download"), "DownloadChain", None)
                    if callable(download_chain):
                        live_tasks = download_chain().downloading() or None
                except Exception:
                    live_tasks = None
                downloading = render_downloading(values.get("title"), values.get("text"), tasks=live_tasks)
                if downloading:
                    values["title"], rendered_chunks = downloading
                    extras["formatted_texts"] = rendered_chunks
        if not buttons:
            return None
        transfer = next((match for button in buttons
                         if (match := TRANSFER_CALLBACK.fullmatch(button["callback_data"]))), None)
        if transfer:
            command = f"/redo {transfer[2]}"
            text = values.get("text") or "\n\n".join(extras.get("formatted_texts") or [])
            if not re.search(re.escape(command) + r"(?![0-9])", text):
                text = (text + f"\n\n如果按钮不可用，可以回复 {command}").strip()
                chunks = extras.get("formatted_texts")
                if chunks:
                    extras["formatted_texts"] = [*chunks[:-1], chunks[-1] + f"\n\n如果按钮不可用，可以回复 {command}"]
            values["text"] = text
        # 下载目录等原生文本保留宿主格式，只补提示和键盘；普通无交互通知不接管。
        is_private = not str(values.get("userid") or "").startswith("group:")
        slash_buttons = [button for button in buttons
                         if SLASH_CALLBACK.fullmatch(str(button.get("callback_data", "")))]
        if media_buttons(extras["buttons"]):
            footer = hints(extras["buttons"], userid=values.get("userid"),
                           source=getattr(values["self"], "_config_name", None))
            values["text"] = str(values.get("text") or "") + "\n\n" + footer
            if extras.get("formatted_texts"):
                chunks = list(extras["formatted_texts"])
                chunks[-1] += "\n\n" + _escape(footer)
                extras["formatted_texts"] = chunks
        if is_private and not extras.get("formatted_texts") and slash_buttons:
            from .tgstyle import has_inline_command_hints, inline_command_links, render_sites
            use_table = bool(getattr(plugin, "_markdown_table", False))
            if any(str(button.get("callback_data", "")).startswith("subscribes:") for button in slash_buttons):
                from .subscriptions import render_list
                formatted = render_list(values.get("text"), table=use_table)
                if formatted:
                    extras["formatted_texts"] = [formatted]
                    values["text"] = re.sub(r"(?m)^([1-9][0-9]*)\.\s+", r"ID：\1 · ", str(values.get("text") or ""))
            elif any(str(button.get("callback_data", "")).startswith("sites:") for button in slash_buttons):
                formatted = render_sites(values.get("text"), table=use_table)
                if formatted:
                    extras["formatted_texts"] = [formatted]
            if not extras.get("formatted_texts") and has_inline_command_hints(values.get("text")):
                extras["formatted_texts"] = [inline_command_links(values.get("text"))]
        ctx = {"id": inherited["id"] if inherited else uuid.uuid4().hex[:8],
               "started": inherited["started"] if inherited else time.monotonic(), "validated": 0,
               "banner": None, "use_host_markdown": True, "keyboard": client._build_keyboard(extras["buttons"]),
               "native_callback": native}
        if transfer:
            image = str(values.get("image") or "").strip()
            cover = re.compile(r"(?m)^!\[[^\r\n]*\]\(" + re.escape(image) + r"\)[ \t]*\r?$") if image else None
            ctx["transfer_notice"] = {
                "cover": cover,
                "plain": "\n".join(value for value in (values.get("title"), values["text"], values.get("link")) if value),
                "without_cover": set(),
                "plain_results": {},
            }
        return ctx

    send_original = client.send_msg
    send_signature = inspect.signature(send_original)
    if "kwargs" not in send_signature.parameters:
        raise RuntimeError("QQ普通发送参数不兼容")

    @functools.wraps(send_original)
    def send_patched(*args, **kwargs):
        if not plugin._enabled:
            return send_original(*args, **kwargs)
        bound = send_signature.bind(*args, **kwargs)
        bound.apply_defaults()
        values, inherited = bound.arguments, _BUTTONS.get()
        native = native_ready(values["self"])
        if _SEND.get() is not None:
            _SEND.get()["native_callback"] = native
        extras = dict(values["kwargs"])
        ctx = prepare_message(values, extras, inherited, native)
        values["kwargs"] = extras
        if ctx is None:
            return send_original(*bound.args, **bound.kwargs)
        token = _SEND.set(ctx)
        try:
            _report(ctx, "交互提示", f"普通交互消息补充提示，按钮数={_button_count(extras['buttons'])}")
            return send_original(*bound.args, **bound.kwargs)
        finally:
            _SEND.reset(token)
    patches.append((client, "send_msg", send_original, send_patched))

    tracked_original = getattr(client, "send_tracked_message", None)
    if callable(tracked_original):
        tracked_signature = inspect.signature(tracked_original)
        if set(tracked_signature.parameters) != {
                "self", "title", "text", "image", "link", "userid", "formatted_texts",
                "receipt", "part_sender", "plan"}:
            raise RuntimeError("QQ通知投递接口不兼容")

        @functools.wraps(tracked_original)
        def tracked_patched(*args, **kwargs):
            inherited = _BUTTONS.get()
            if not plugin._enabled or inherited is None or _SEND.get() is not None:
                return tracked_original(*args, **kwargs)
            bound = tracked_signature.bind(*args, **kwargs)
            values = bound.arguments
            extras = {"formatted_texts": values["formatted_texts"]}
            preflight = _is_notification_preflight_active()
            native = (native_ready(values["self"])
                      if (not preflight and interaction_buttons(inherited["buttons"])) else False)
            ctx = prepare_message(values, extras, inherited, native, preflight=preflight)
            values["formatted_texts"] = extras["formatted_texts"]
            if ctx is None:
                return tracked_original(*bound.args, **bound.kwargs)

            ctx["tracked"] = True
            part_sender, plan = values["part_sender"], values["plan"]
            # 宿主用分段签名恢复已提交结果，同一正文带不同键盘时也应区分。
            keyboard_signature = json.dumps(ctx["keyboard"], ensure_ascii=False, sort_keys=True)

            def plan_with_keyboard(parts):
                return plan(tuple((target, index, signature + "\n" + keyboard_signature)
                                  for target, index, signature in parts))

            def send_with_keyboard(target, index, signature, should_submit, submit):
                return part_sender(target, index, signature + "\n" + keyboard_signature, should_submit, submit)

            values.update(plan=plan_with_keyboard, part_sender=send_with_keyboard)
            if preflight:
                return tracked_original(*bound.args, **bound.kwargs)
            token = _SEND.set(ctx)
            try:
                return tracked_original(*bound.args, **bound.kwargs)
            finally:
                _SEND.reset(token)
        patches.append((client, "send_tracked_message", tracked_original, tracked_patched))

    torrent_original = client.send_torrents_msg
    torrent_signature = inspect.signature(torrent_original)
    if set(torrent_signature.parameters) != {"self", "torrents", "userid", "title", "link", "kwargs"}:
        raise RuntimeError("QQ种子列表接口不兼容")

    @functools.wraps(torrent_original)
    def torrent_patched(*args, **kwargs):
        if not plugin._enabled:
            return torrent_original(*args, **kwargs)
        bound = torrent_signature.bind(*args, **kwargs)
        bound.apply_defaults()
        values, inherited = bound.arguments, _BUTTONS.get()
        extras = dict(values["kwargs"])
        if "buttons" not in extras and inherited:
            extras["buttons"] = inherited["buttons"]
        values["kwargs"] = extras
        if not values["torrents"] or extras.get("formatted_texts") or extras.get("formatted_text"):
            return torrent_original(*bound.args, **bound.kwargs)
        ctx = {"id": inherited["id"] if inherited else uuid.uuid4().hex[:8],
               "started": inherited["started"] if inherited else time.monotonic(), "validated": 0}
        try:
            from .tgstyle import prepare_torrents
            plain, markdown, banner = prepare_torrents(values["torrents"], values["title"] or "资源列表", values["link"],
                                                      lambda stage, text: _report(ctx, stage, text))
            markdown = add_hints(markdown, extras.get("buttons"), len(values["torrents"]), values["userid"],
                                 "torrent", source=getattr(values["self"], "_config_name", None))
            ctx.update(markdown=markdown, banner=banner, keyboard=client._build_keyboard(extras.get("buttons")))
        except Exception as error:
            _report(ctx, "种子排版回退", f"exception={type(error).__name__}，调用宿主列表并保留按钮")
            return torrent_original(*bound.args, **bound.kwargs)
        token = _SEND.set(ctx)
        try:
            result = values["self"].send_msg(title="", text=plain, userid=values["userid"],
                                           **dict(extras, formatted_texts=[markdown]))
        except Exception as error:
            _report(ctx, "种子发送异常", f"exception={type(error).__name__}，回退宿主列表")
            result = False
        finally:
            _SEND.reset(token)
        if result and ctx["validated"]:
            return result
        return torrent_original(*bound.args, **bound.kwargs)
    patches.append((client, "send_torrents_msg", torrent_original, torrent_patched))

    from app.chain.interaction import MediaInteractionChain
    from app.schemas.types import NotificationChannel
    directory_original = MediaInteractionChain._prompt_download_dir_selection
    directory_signature = inspect.signature(directory_original)
    if (set(directory_signature.parameters) != {
            "self", "request", "download_mode", "channel", "source", "userid", "username",
            "context", "no_exists", "original_message_id", "original_chat_id"}
            or inspect.iscoroutinefunction(directory_original)):
        raise RuntimeError("宿主下载目录交互接口不兼容")

    @functools.wraps(directory_original)
    def directory_patched(*args, **kwargs):
        if not plugin._enabled:
            return directory_original(*args, **kwargs)
        values = directory_signature.bind(*args, **kwargs).arguments
        request = values["request"]
        if (values["channel"] != NotificationChannel.QQ
                or getattr(request, "channel", None) != NotificationChannel.QQ
                or getattr(request, "phase", None) != "torrent"
                or values["download_mode"] not in ("single", "auto")):
            return directory_original(*args, **kwargs)
        ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
        _report(ctx, "目录自动匹配", f"模式={values['download_mode']}；跳过目录选择页，不指定固定save_path；由宿主继续匹配和下载，不改变种子选择或权限")
        # 官方调用方收到False后继续原下载流程，save_path默认None，等价于
        # 目录页的“自动匹配目录”。不改request状态，不调用下载，异常不重试。
        return False

    patches.append((MediaInteractionChain, "_prompt_download_dir_selection", directory_original, directory_patched))
    return patches
