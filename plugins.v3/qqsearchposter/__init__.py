"""MoviePilot QQ搜索：仅TG原生图文模式，素材引用与按钮透传。"""
import functools
import importlib
import inspect
import re
import threading
import time
import uuid
from contextvars import ContextVar
from urllib.parse import quote, urlsplit, urlunsplit

from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

_LOCK = threading.RLock()
_OWNER = "__qq_search_poster_owner__"
_SEND = ContextVar("qqsearchposter_send", default=None)
_BUTTONS = ContextVar("qqsearchposter_buttons", default=None)


def _escape(value, *, brackets=True):
    text = " ".join(str(value or "").split())
    chars = ("\\", "*", "_", "~", "[", "]", "`", "<", ">", "#") if brackets else ("\\", "*", "_", "~", "`", "<", ">", "#")
    for char in chars:
        text = text.replace(char, "\\" + char)
    return text


def _normalise_url(value):
    raw = str(value or "").strip()
    if not raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            return None
        if parts.hostname.lower() == "image.tmdb.org" and parts.path.startswith("/t/p/"):
            segments = parts.path.split("/")
            if len(segments) >= 5 and segments[4]:
                segments[3] = "w500"
                raw = urlunsplit(parts._replace(path="/".join(segments)))
    except ValueError:
        return None
    return quote(raw, safe="/:?=&%+#@!$*,;~-._")


def _button_count(buttons):
    return sum(len(row) for row in buttons if isinstance(row, list)) if isinstance(buttons, list) else 0


def _keyboard_count(keyboard):
    if not isinstance(keyboard, dict):
        return 0
    content = keyboard.get("content", keyboard)
    return sum(len(row.get("buttons", [])) for row in content.get("rows", []) if isinstance(row, dict)) if isinstance(content, dict) else 0


def _report(context, stage, message):
    context["step"] = stage
    logger.info(f"[QQ搜索海报:{context['id']}] [{stage}] {message}，累计耗时={max(0, time.monotonic() - context['started']):.2f}秒")


class _APIError(ValueError):
    def __init__(self, rejected=False, *, fallback=None):
        super().__init__("QQ搜索请求失败，请查看插件步骤日志")
        self.rejected = rejected
        self.fallback = fallback


def _request(api, token, context, path, body, stage, method="POST"):
    from .network import API_BASE, direct_delete, direct_post, response_shape
    _report(context, stage + "请求", f"开始{method}，超时30秒；凭证、目标ID、引用token和签名链接不输出")
    status, code, trace, fallback = 0, "unknown", "unknown", None
    try:
        headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
        if method == "DELETE":
            response = direct_delete(API_BASE + path, headers=headers, timeout=30)
        else:
            response = direct_post(api, API_BASE + path, body=body, headers=headers, timeout=30)
        if response is None:
            raise ValueError("empty response")
        status = response.status_code
        data = {} if status == 204 else response.json()
        trace_value = data.get("trace_id") if isinstance(data, dict) else None
        if not trace_value:
            trace_value = next((v for k, v in (response.headers or {}).items() if k.lower() == "x-tps-trace-id"), "unknown")
        trace = re.sub(r"[^a-zA-Z0-9_.:-]", "", str(trace_value))[:128]
        _report(context, stage + "响应", f"HTTP={status} trace_id={trace}，字段结构={response_shape(data)}")
        if not isinstance(data, dict):
            raise ValueError("invalid response")
        code = data.get("err_code", data.get("code", 0))
        pending = stage == "消息发送" and status in (201, 202) and str(code) in ("304023", "304024")
        if not 200 <= status < 300 or (str(code) not in ("0", "None", "") and not pending):
            if (200 <= status < 300 or 400 <= status < 500) and status not in (408, 429) and str(code) not in ("304023", "304024"):
                message = str(data.get("message") or "").lower()
                if str(code) == "40034141":
                    fallback = "no_cover"
                elif str(code) == "11244" or ("markdown" in message and any(
                        marker in message for marker in ("permission", "unsupported", "not supported", "invalid",
                                                         "rejected", "denied", "不支持", "权限", "格式错误", "拒绝"))):
                    fallback = "plain"
            raise _APIError(rejected=True)
        if pending:
            context["pending"] = True
            _report(context, stage, "异步审核中，不重复发送，不立即释放素材")
        return data
    except Exception as error:
        safe_code = re.sub(r"[^0-9-]", "", str(code))[:16] or "unknown"
        logger.error(f"[QQ搜索海报:{context['id']}] [{stage}] 失败 HTTP={status} code={safe_code} trace_id={trace} exception={type(error).__name__}")
        raise _APIError(rejected=getattr(error, "rejected", False) or status >= 400, fallback=fallback) from None


def _send_transfer_notice(request, path, body, notice, report):
    """按目标处理明确拒收的入库通知，保留全文纯文本作为最终回退。"""
    if path in notice["plain_results"]:
        return notice["plain_results"][path]

    cover = notice["cover"]
    content = body["markdown"]["content"]
    without_cover = cover.sub("", content).strip() if cover else content
    if path in notice["without_cover"]:
        body = dict(body, markdown={"content": without_cover})

    try:
        return request(path, body, "消息发送")
    except _APIError as error:
        if error.fallback == "no_cover" and content != without_cover and path not in notice["without_cover"]:
            report("入库通知封面回退", "QQ拒收封面，改发无图通知并保留操作按钮")
            notice["without_cover"].add(path)
            try:
                return request(path, dict(body, markdown={"content": without_cover}), "消息发送")
            except _APIError as retry_error:
                if retry_error.fallback != "plain":
                    raise
        elif error.fallback != "plain":
            raise

    report("入库通知纯文本回退", "QQ拒收Markdown，改发含失败原因和手动重试命令的纯文本")
    plain = {key: value for key, value in body.items() if key not in {"markdown", "keyboard"}}
    plain.update(msg_type=0, content=notice["plain"])
    result = request(path, plain, "消息发送")
    notice["plain_results"][path] = result
    return result


def _apply_keyboard(body, path, context):
    from .interaction import keyboard_mode

    keyboard = body.get("keyboard")
    if not keyboard and context.get("keyboard"):
        keyboard = {"content": context["keyboard"]}
        _report(context, "按钮-补充", "宿主请求未带键盘，使用本次原buttons构造结果补充，不改指令")
    if keyboard:
        keyboard = keyboard_mode(keyboard, "/users/" in path, context.get("native_callback", False))
        body["keyboard"] = keyboard
        content = keyboard.get("content", keyboard)
        native_count = sum(button.get("action", {}).get("type") == 1
                           for row in content.get("rows", []) for button in row.get("buttons", []))
        _report(context, "按钮-交互方式", f"原生回调按钮数={native_count}")


def _send_native(api, values, context):
    from .network import upload_material, cleanup_material, error_reason, schedule_cleanup
    context["pending"] = False
    report = lambda stage, message: _report(context, stage, message)
    request = lambda path, body, stage, **kwargs: _request(api, values["access_token"], context, path, body, stage, **kwargs)
    if context.get("use_host_markdown"):
        context["markdown"] = values["body"]["markdown"]["content"]
    owned, markdown = [], context["markdown"]
    image_in_message, ambiguous = False, False
    try:
        if context["banner"]:
            try:
                jpeg, width, height = context["banner"]
                reference = upload_material(jpeg, request, report, owned)
                rich = f"![横幅 #{width}px #{height}px]({reference})\n\n{markdown}"
                if len(rich.encode("utf-8")) <= 3500:
                    markdown, image_in_message = rich, True
                else:
                    report("横幅预算", "引用加入后超预算，保留完整原生词条，不截断")
            except Exception as error:
                report("横幅退化", f"上传失败 exception={type(error).__name__}，原因={error_reason(error)}；仅发送词条和按钮")
        body = dict(values["body"])
        body.pop("content", None)
        body.pop("media", None)
        body["msg_type"] = 2
        body["markdown"] = {"content": markdown}
        if image_in_message:
            body["markdown"]["force_verify_image_resource"] = True
        report("按钮-宿主请求", f"宿主键盘按钮数={_keyboard_count(body.get('keyboard'))}")
        _apply_keyboard(body, values["path"], context)
        report("TG消息", f"msg_type=2，横幅={image_in_message}，源图w500/JPEG85，最终按钮数={_keyboard_count(body.get('keyboard'))}")
        try:
            notice = context.get("transfer_notice")
            data = (_send_transfer_notice(request, values["path"], body, notice, report)
                    if notice else request(values["path"], body, "消息发送"))
        except _APIError as error:
            if not image_in_message or not error.rejected:
                ambiguous = image_in_message and not error.rejected
                raise
            report("横幅拒收回退", "QQ已明确拒收图片消息，仅重发原生词条和原按钮，不重发图片")
            body = dict(body, markdown={"content": context["markdown"]})
            data = request(values["path"], body, "消息发送")
        context["validated"] += 1
        report("完成", "QQ接口已接收TG原生消息；最终展示以客户端为准")
        return data
    finally:
        # 仅清理本次新建素材；已接受的正常消息已被QQ转存。异步/不明确时保留。
        if owned and not context.get("pending") and not ambiguous:
            to_delete = list(owned)

            def _cleanup_async():
                for image_id in to_delete:
                    try:
                        cleanup_material(image_id, request, report)
                    except Exception as error:
                        report("素材释放", f"清理未完成 exception={type(error).__name__}；不影响已发送消息，不删除其他素材")

            schedule_cleanup(_cleanup_async)
        elif owned:
            report("素材释放", "消息异步或结果不明确，暂保留本次素材；注意平台100张配额")


class QQSearchPoster(_PluginBase):
    plugin_name = "QQ搜索海报增强"
    plugin_desc = "类tg式qq交互增强"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "3.1.0"
    plugin_author = "chenlu964"
    author_url = "https://github.com/chenlu964"
    plugin_config_prefix = "qqsearchposter_"
    plugin_order = 50
    auth_level = 1

    def init_plugin(self, config=None):
        self.stop_service()
        cfg = config or {}
        self._enabled = cfg.get("enabled") in (True, 1, "true", "True", "1")
        self._markdown_table = cfg.get("markdown_table") in (True, 1, "true", "True", "1")
        if not self._enabled:
            return
        try:
            client = importlib.import_module("app.modules.qqbot.qqbot").QQBot
            module = importlib.import_module("app.modules.qqbot.module").QQBotModule
            api = importlib.import_module("app.modules.qqbot.api")
            media_original, route_original, api_original = client.send_medias_msg, module.post_medias_message, api._api_request
            signature, route_signature, api_signature = map(inspect.signature, (media_original, route_original, api_original))
            if set(signature.parameters) != {"self", "medias", "userid", "title", "link", "kwargs"}:
                raise RuntimeError("QQ媒体列表接口不兼容")
            if set(route_signature.parameters) != {"self", "message", "medias"} or inspect.iscoroutinefunction(route_original):
                raise RuntimeError("QQ上层媒体接口不兼容")
            if set(api_signature.parameters) != {"access_token", "method", "path", "body", "timeout"}:
                raise RuntimeError("QQ API接口不兼容")
            if not callable(getattr(client, "_build_keyboard", None)) or "formatted_texts" not in inspect.unwrap(client.send_msg).__code__.co_consts:
                raise RuntimeError("QQ缺少原生键盘/富文本能力")
            if any(getattr(f, _OWNER, None) for f in (media_original, route_original, api_original)):
                raise RuntimeError("另一实例已启用，请勿创建分身")

            @functools.wraps(route_original)
            def route_patched(*args, **kwargs):
                if not self._enabled:
                    return route_original(*args, **kwargs)
                bound = route_signature.bind(*args, **kwargs)
                message = bound.arguments["message"]
                ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic(), "buttons": getattr(message, "buttons", None)}
                _report(ctx, "按钮-上层消息", f"message.buttons数量={_button_count(ctx['buttons'])}")
                token = _BUTTONS.set(ctx)
                try:
                    return route_original(*args, **kwargs)
                finally:
                    _BUTTONS.reset(token)

            @functools.wraps(api_original)
            def api_patched(*args, **kwargs):
                ctx = _SEND.get()
                if not self._enabled or ctx is None:
                    return api_original(*args, **kwargs)
                bound = api_signature.bind(*args, **kwargs)
                bound.apply_defaults()
                values = bound.arguments
                if (str(values["method"]).upper() == "POST" and re.fullmatch(r"/v2/(users|groups)/[^/]+/messages", values["path"])
                        and isinstance(values["body"], dict) and isinstance(values["body"].get("markdown"), dict)):
                    if ctx.get("tracked"):
                        body = values["body"] = dict(values["body"])
                        path = values["path"]
                        _apply_keyboard(body, path, ctx)
                        notice = ctx.get("transfer_notice")
                        if not notice or not notice["cover"]:
                            return api_original(*bound.args, **bound.kwargs)
                        # 新宿主负责识别 Markdown 拒收、补发纯文本和记录投递回执。
                        markdown = body["markdown"]
                        without_cover = notice["cover"].sub("", markdown["content"]).strip()
                        if path in notice["without_cover"]:
                            body["markdown"] = dict(markdown, content=without_cover)
                        try:
                            return api_original(*bound.args, **bound.kwargs)
                        except api.QQRequestRejected as error:
                            if (error.code != "40034141" or markdown["content"] == without_cover
                                    or path in notice["without_cover"]):
                                raise
                            _report(ctx, "入库通知封面回退", "QQ拒收封面，改发无图通知并保留操作按钮")
                            notice["without_cover"].add(path)
                            body["markdown"] = dict(markdown, content=without_cover)
                            return api_original(*bound.args, **bound.kwargs)
                    return _send_native(api, values, ctx)
                return api_original(*args, **kwargs)

            @functools.wraps(media_original)
            def media_patched(*args, **kwargs):
                if not self._enabled:
                    return media_original(*args, **kwargs)
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                values = bound.arguments
                medias, extras = values["medias"], dict(values["kwargs"])
                if not isinstance(medias, (list, tuple)) or not medias or extras.get("formatted_texts") or extras.get("formatted_text"):
                    return media_original(*args, **kwargs)
                inherited = _BUTTONS.get()
                ctx = {"id": inherited["id"] if inherited else uuid.uuid4().hex[:8],
                       "started": inherited["started"] if inherited else time.monotonic(), "validated": 0}
                if "buttons" not in extras and inherited:
                    extras["buttons"] = inherited["buttons"]
                _report(ctx, "开始", f"词条={len(medias)}，仅TG模式，TMDB源图w500，最多一张横幅")
                _report(ctx, "按钮-媒体列表", f"客户端收到/补充后的buttons数量={_button_count(extras.get('buttons'))}")
                # 回退同样保留从上层补回的按钮。
                values["kwargs"] = extras
                def fallback():
                    _report(ctx, "原文字回退", "开始调用宿主，保留编号和原按钮")
                    result = media_original(*bound.args, **bound.kwargs)
                    _report(ctx, "原文字回退", f"结束，宿主成功={bool(result)}")
                    return result
                try:
                    from .tgstyle import prepare
                    plain, markdown, banner = prepare(medias, values["title"] or "媒体列表", values["link"],
                                                       lambda stage, text: _report(ctx, stage, text))
                    from .interaction import add_hints
                    markdown = add_hints(markdown, extras.get("buttons"), len(medias), values["userid"],
                                         "media", source=getattr(values["self"], "_config_name", None))
                    ctx.update(markdown=markdown, banner=banner, keyboard=client._build_keyboard(extras.get("buttons")))
                except Exception as error:
                    from .network import error_reason
                    _report(ctx, "准备失败", f"exception={type(error).__name__}，原因={error_reason(error)}")
                    return fallback()
                token = _SEND.set(ctx)
                try:
                    extras = dict(extras, formatted_texts=[markdown])
                    result = values["self"].send_msg(title="", text=plain, userid=values["userid"], **extras)
                    if result and ctx["validated"]:
                        return result
                    _report(ctx, "发送未完成", f"宿主成功={bool(result)}，插件已接收请求数={ctx['validated']}")
                except Exception as error:
                    _report(ctx, "发送异常", f"exception={type(error).__name__}，原文不输出")
                finally:
                    _SEND.reset(token)
                return fallback()

            patches = [(client, "send_medias_msg", media_original, media_patched),
                       (module, "post_medias_message", route_original, route_patched),
                       (api, "_api_request", api_original, api_patched)]
            from .interaction import prepare_patches
            from .compatibility import GatewayMismatch, host_version, session_adapter
            patches.extend(prepare_patches(self, client, module))
            from .routing import prepare_patches as prepare_routing_patches
            patches.extend(prepare_routing_patches(self))
            from .callbacks import prepare_gateway_patches
            try:
                patches.extend(prepare_gateway_patches(self, client))
            except GatewayMismatch as error:
                self._ensure_callback_gateway = lambda owner: False
                self._gateway_mode = "回退到宿主指令按钮"
                logger.warning(f"[QQ搜索海报] MoviePilot={host_version()}，QQ网关接口不兼容：{error}，原生按钮回调未启用")
            if any(getattr(original, _OWNER, None) for obj, name, original, patched in patches):
                raise RuntimeError("交互接口已被另一实例接管")
            with _LOCK:
                if any(getattr(obj, name) is not original for obj, name, original, patched in patches):
                    raise RuntimeError("初始化期间其他插件替换了接口")
                self._patches = patches
                for obj, name, original, patched in patches:
                    setattr(patched, _OWNER, self)
                    setattr(obj, name, patched)
            self._status = f"已启用 v{self.plugin_version}"
            logger.info(f"[QQ搜索海报] {self._status}，MoviePilot={host_version()}，"
                        f"交互会话={session_adapter().LABEL}，网关适配={self._gateway_mode}，"
                        f"原生回调接入={'已启用' if self._callback_generation else '未启用'}")
        except Exception as error:
            self.stop_service()
            self._status = f"未生效：{type(error).__name__}：{error}"
            logger.warning(f"[QQ搜索海报] {self._status}")

    def stop_service(self):
        self._enabled = False
        with _LOCK:
            from .callbacks import restore_gateway_callbacks
            from .network import close_direct_sessions, shutdown_cleanup
            restore_gateway_callbacks(self)
            shutdown_cleanup()
            close_direct_sessions()
            for obj, name, original, patched in getattr(self, "_patches", []):
                if getattr(obj, name) is patched:
                    setattr(obj, name, original)
            self._patches = []
        self._status = "未启用"

    def get_state(self):
        return bool(getattr(self, "_enabled", False))

    @staticmethod
    def get_command():
        return []

    def get_api(self):
        return []

    def get_form(self):
        return [{"component": "VForm", "content": [
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                    {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}
                ]},
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                    {"component": "VSwitch", "props": {"model": "markdown_table", "label": "Markdown渲染"}}
                ]}
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    {"component": "VAlert", "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": "启用插件，然后保存即可；Markdown渲染按需开启。"
                    }}
                ]}
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    {"component": "VAlert", "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": "开启Markdown渲染后站点管理与订阅管理以表格样式呈现，受 QQ 聊天气泡宽度限制需横向滑动查看完整列。"
                    }}
                ]}
            ]}
        ]}], {"enabled": False, "markdown_table": False}

    def get_page(self):
        pass
