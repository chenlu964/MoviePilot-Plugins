"""QQ文本会话隔离：订阅仅接收相关输入，最近点击的有效会话优先。"""
import copy
import functools
import importlib
import inspect
import re
import time
import uuid
from datetime import datetime

from . import _LOCK, _report
from .interaction import channel_matches, is_group_chat
from .compatibility import session_adapter
from .subscriptions import IDS


def note_callback(plugin, command, incoming):
    kind, request_id = command.split(":")[:2]
    if is_group_chat(incoming.userid, getattr(incoming, "chat_id", None)):
        return
    with _LOCK:
        now = time.monotonic()
        entries = {key: value for key, value in getattr(plugin, "_dialogue_focus", {}).items()
                   if now - value["time"] < 600}
        if len(entries) >= 256:
            return
        entries[(incoming.source, str(incoming.userid))] = {
            "kind": kind, "id": request_id, "time": now, "wall": datetime.now()}
        plugin._dialogue_focus = entries


def subscription_input(request, text):
    text = str(text or "").strip()
    lower = text.lower()
    if lower in {"取消", "cancel", "返回", "back", "退出", "关闭", "q", "quit", "exit",
                 "刷新", "refresh", "刷新列表", "列表", "list", "元数据", "刷新元数据", "metadata",
                 "p", "prev", "上一页", "n", "next", "下一页"}:
        return True
    if re.fullmatch(r"(?:搜索|search|删除|delete)\s+.+", text, re.IGNORECASE):
        return True
    mode = getattr(request, "awaiting_input", None)
    return bool(mode in ("search", "delete") and (IDS.fullmatch(text) or mode == "search" and lower == "all"))


def prepare_patches(plugin):
    try:
        router = importlib.import_module("app.application.messaging.router").InteractionRouter
    except (ImportError, AttributeError):
        raise RuntimeError("QQ文本会话隔离需要宿主InteractionRouter接口") from None
    original = router.dispatch_active_text
    if set(inspect.signature(original).parameters) != {"self", "context", "text"}:
        raise RuntimeError("QQ文本会话路由接口不兼容")
    plugin._dialogue_focus = {}
    route_key = session_adapter().route_key

    def select_router(self, context, text):
        routes = list(self._session_routes)
        eligible = []
        pending_by_name = {}
        for route in routes:
            pending = route.get_pending(route_key(context))
            if route.name == "subscribes" and pending is not None:
                if (not channel_matches(pending.channel, context.channel) or pending.source != context.source
                        or not subscription_input(pending, text)):
                    continue
            eligible.append(route)
            if pending is not None:
                pending_by_name[route.name] = pending
        with _LOCK:
            focus = getattr(plugin, "_dialogue_focus", {}).get((context.source, str(context.user_id)))
        selected = None
        if focus and time.monotonic() - focus["time"] < 600:
            pending = pending_by_name.get(focus["kind"])
            if (pending is not None and pending.request_id == focus["id"]
                    and channel_matches(pending.channel, context.channel) and pending.source == context.source):
                # 新打开的命令会话仍优先于更早的按钮，避免旧操作占用新输入。
                newer = any(getattr(value, "created_at", None) is not None
                            and value.created_at > focus["wall"] for value in pending_by_name.values())
                if not newer:
                    selected = next((route for route in eligible if route.name == focus["kind"]), None)
        if len(eligible) == len(routes) and selected is None:
            return self
        proxy = copy.copy(self)  # 每次调用局部候选，不改共享路由器/会话/数据库。
        proxy._session_routes = [selected] if selected else eligible
        ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
        _report(ctx, "QQ文本路由", "已排除无关订阅会话；优先=" + (selected.name if selected else "宿主其他会话/普通搜索")
                + "；不记录用户输入，不执行业务")
        return proxy

    @functools.wraps(original)
    def routed(self, context, text):
        from app.schemas.types import NotificationChannel
        if (not plugin._enabled or context.channel != NotificationChannel.QQ
                or is_group_chat(context.user_id, getattr(context, "original_chat_id", None))
                or str(text or "").startswith("/")):
            return original(self, context, text)
        try:
            target = select_router(self, context, text)
        except Exception as error:
            _report({"id": uuid.uuid4().hex[:8], "started": time.monotonic()}, "文本路由兼容",
                    "辅助筛选失败，保留宿主原路由；exception=" + type(error).__name__)
            target = self
        # 业务调用在兼容捕获之外：不能在异常后再次执行搜索、删除或下载。
        return original(target, context, text)

    return [(router, "dispatch_active_text", original, routed)]
