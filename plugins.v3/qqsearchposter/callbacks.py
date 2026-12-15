"""私聊原生按钮：仅扩展宿主网关工厂和intent，复用原心跳/重连/消息入口。"""
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from datetime import datetime, timezone
import functools
import importlib
import inspect
import json
import re
import threading
import time
import types
import uuid
import weakref

from . import _LOCK, _OWNER, _report
from . import interaction as _interaction
from .interaction import callback, callback_request

INTERACTION = 1 << 26
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,256}\Z")
PRE_REFRESH_WINDOW_MS = 5 * 60 * 1000
SAFE_TOKEN_MARGIN_MS = 30 * 1000
MAX_CALLBACK_WORKERS = 4
MAX_INFLIGHT_CALLBACKS = 16


class OwnedInt(int):
    """允许生命周期管理标记intent快照的所有者。"""


def _event_delay_seconds(event):
    """计算事件时间戳与本地收包时间差；缺失、格式无效或时钟偏差过大时返回None。"""
    raw = event.get("timestamp") if isinstance(event, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        delay = (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return None
    return delay if -60.0 <= delay <= 300.0 else None


def prepare_gateway_patches(plugin, client):
    gateway = importlib.import_module("app.modules.qqbot.gateway")
    api = importlib.import_module("app.modules.qqbot.api")
    if not callable(getattr(api, "get_access_token", None)):
        raise RuntimeError("QQ访问凭证接口不兼容")
    run = gateway.run_gateway
    if set(inspect.signature(run).parameters) != {
            "app_id", "app_secret", "config_name", "get_token_fn", "get_gateway_url_fn",
            "on_message_fn", "stop_event", "ws_holder"}:
        raise RuntimeError("QQ网关接口不兼容")
    handlers = [code for code in run.__code__.co_consts
                if isinstance(code, types.CodeType) and code.co_name == "on_ws_message"]
    if not handlers or "on_message_fn" not in handlers[0].co_freevars:
        raise RuntimeError("QQ网关回调上下文不兼容")
    original_ws, original_intent = gateway.websocket, gateway.INTENT_GROUP_AND_C2C
    if not callable(getattr(original_ws, "WebSocketApp", None)) or not isinstance(original_intent, int):
        raise RuntimeError("QQ网关工厂不兼容")
    plugin._gateway_bindings = []
    plugin._callback_seen = {}
    plugin._callback_lock = threading.Lock()
    generation = plugin._callback_generation = object()
    executor = ThreadPoolExecutor(max_workers=MAX_CALLBACK_WORKERS, thread_name_prefix="qqsearchposter-cb")
    inflight = threading.BoundedSemaphore(MAX_INFLIGHT_CALLBACKS)
    pending_futures = set()
    futures_lock = threading.Lock()
    session_local = threading.local()
    sessions = []
    session_lock = threading.Lock()
    refresh_lock = threading.Lock()
    refreshing_apps = set()
    plugin._callback_executor = executor
    plugin._callback_sessions = sessions
    plugin._callback_session_lock = session_lock

    def active():
        return plugin._enabled and getattr(plugin, "_callback_generation", None) is generation

    def track_future(future):
        with futures_lock:
            pending_futures.add(future)

        def cleanup(done):
            with futures_lock:
                pending_futures.discard(done)

        future.add_done_callback(cleanup)

    def wait_callback_tasks(timeout=5.0):
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with futures_lock:
                snapshot = tuple(pending_futures)
            if not snapshot:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _, not_done = wait_futures(snapshot, timeout=remaining)
            if not_done:
                return False

    plugin._wait_callback_tasks = wait_callback_tasks

    def refresh_token_async(app_id, app_secret):
        with refresh_lock:
            if app_id in refreshing_apps or not active():
                return
            refreshing_apps.add(app_id)

        def run_refresh():
            try:
                if active():
                    api.get_access_token(app_id, app_secret)
            except Exception:
                pass
            finally:
                with refresh_lock:
                    refreshing_apps.discard(app_id)

        try:
            track_future(executor.submit(run_refresh))
        except RuntimeError:
            with refresh_lock:
                refreshing_apps.discard(app_id)

    def resolve_token(owner):
        cached = getattr(api, "_cached_token", None)
        if isinstance(cached, dict) and cached.get("app_id") == owner._app_id:
            token = cached.get("token")
            expires_at = cached.get("expires_at")
            if isinstance(token, str) and token.strip() and isinstance(expires_at, (int, float)):
                remaining_ms = expires_at - int(time.time() * 1000)
                if SAFE_TOKEN_MARGIN_MS < remaining_ms <= PRE_REFRESH_WINDOW_MS:
                    # 处于宿主5分钟预刷新窗内且令牌仍有效：先秒发确认，后台异步刷新，避免阻塞3秒交互窗口。
                    refresh_token_async(owner._app_id, owner._app_secret)
                    return token, True
        token = api.get_access_token(owner._app_id, owner._app_secret)
        if not isinstance(token, str) or not token.strip():
            raise ValueError("missing access token")
        return token, False

    def ack_put(requests_mod, url, headers, payload):
        put_fn = getattr(requests_mod, "put", None)
        use_session = (inspect.isfunction(put_fn)
                       and getattr(put_fn, "__module__", "") == "requests.api"
                       and callable(getattr(requests_mod, "Session", None)))
        if not use_session:
            return requests_mod.put(url, headers=headers, json=payload, timeout=(2, 3), allow_redirects=False), False
        session = getattr(session_local, "session", None)
        if session is None:
            session = requests_mod.Session()
            # QQ开放平台回调接口直连国内节点，避免读取环境代理造成额外延迟；不自动重试。
            session.trust_env = False
            adapters = getattr(requests_mod, "adapters", None)
            adapter_cls = getattr(adapters, "HTTPAdapter", None)
            if callable(adapter_cls) and callable(getattr(session, "mount", None)):
                adapter = adapter_cls(pool_connections=MAX_CALLBACK_WORKERS, pool_maxsize=MAX_CALLBACK_WORKERS, max_retries=0)
                session.mount("https://", adapter)
            with session_lock:
                if not active():
                    try:
                        session.close()
                    except Exception:
                        pass
                    return None, True
                sessions.append(session)
                session_local.session = session
        return session.put(url, headers=headers, json=payload, timeout=(2, 3), allow_redirects=False), True

    def process(ctx, event, command, event_id, user, owner, forward, event_delay):
        try:
            if not active():
                return
            transfer_re = getattr(_interaction, "TRANSFER_CALLBACK", None)
            auth_re = getattr(_interaction, "AUTH_CALLBACK", None)
            agent_re = getattr(_interaction, "AGENT_CALLBACK", None)
            plugin_re = getattr(_interaction, "PLUGIN_CALLBACK", None)
            match_channel = getattr(_interaction, "channel_matches",
                                    lambda actual, expected: actual == expected or getattr(actual, "value", actual) == getattr(expected, "value", expected))
            transfer = transfer_re.fullmatch(command) if transfer_re else None
            auth = auth_re.fullmatch(command) if auth_re else None
            agent = agent_re.fullmatch(command) if agent_re else None
            plugin_cb = plugin_re.fullmatch(command) if plugin_re else None
            reject_code = 4
            if transfer:
                # 整理按钮属于历史记录，没有交互会话。交给原QQ解析器校验实际发言人权限。
                allowed = str(event.get("application_id", owner._app_id)) == str(owner._app_id)
                _report(ctx, "原生回调", f"私聊整理动作={transfer[1]}，机器人校验={allowed}")
            elif auth:
                # 渠道授权按钮面向未授权/待绑定用户，没有交互会话；交由宿主渠道授权链路处理。
                allowed = str(event.get("application_id", owner._app_id)) == str(owner._app_id)
                _report(ctx, "原生回调", f"私聊授权动作={auth[1]}，机器人校验={allowed}")
            elif plugin_cb:
                # 第三方插件按钮由宿主统一权限检查后派发插件事件。
                allowed = str(event.get("application_id", owner._app_id)) == str(owner._app_id)
                _report(ctx, "原生回调", f"私聊插件按钮={plugin_cb[1]}，机器人校验={allowed}")
            elif agent:
                from app.schemas.types import NotificationChannel
                addr_ok = getattr(_interaction, "agent_address_matches", lambda *_args, **_kwargs: True)
                try:
                    request = callback_request(command, user)
                except (ImportError, AttributeError):
                    request = None
                if request is None:
                    allowed, reject_code = False, 1
                else:
                    allowed = (match_channel(request.channel, NotificationChannel.QQ)
                               and request.source == owner._config_name
                               and addr_ok(request, user, NotificationChannel.QQ, owner._config_name))
                _report(ctx, "原生回调", f"私聊智能助手选择已收到，会话归属/通道/来源校验={bool(allowed)}；不发送聊天指令")
            else:
                from app.schemas.types import NotificationChannel
                try:
                    request = callback_request(command, user, channel=NotificationChannel.QQ,
                                               source=owner._config_name)
                except (ImportError, AttributeError):
                    request = None
                if request is None:
                    allowed, reject_code = False, 1
                else:
                    allowed = (match_channel(request.channel, NotificationChannel.QQ)
                               and request.source == owner._config_name)
                _report(ctx, "原生回调", f"私聊按钮事件已收到，类型={command.split(':')[0]}，动作={command.split(':')[2]}，会话归属/通道/来源校验={bool(allowed)}；不发送聊天指令")
            from .network import API_BASE, requests
            # 连接建立时的凭证可能已过期，确认请求沿用宿主的令牌缓存和刷新流程。
            token_started = time.monotonic()
            try:
                token, token_fast = resolve_token(owner)
            except Exception as error:
                _report(ctx, "回调凭证失败", f"exception={type(error).__name__}，未提交确认；可回复数字继续")
                return
            token_elapsed = max(0.0, time.monotonic() - token_started)
            if not active():
                return
            put_started = time.monotonic()
            response, used_session = ack_put(
                requests,
                API_BASE + "/interactions/" + event_id,
                {"Authorization": "QQBot " + token, "Content-Type": "application/json"},
                {"code": 0 if allowed else reject_code},
            )
            put_elapsed = max(0.0, time.monotonic() - put_started)
            if not active():
                return
            if response is None:
                raise ValueError("empty acknowledgment")
            status = response.status_code
            result = {} if status == 204 else response.json()
            code = result.get("err_code", result.get("code", 0)) if isinstance(result, dict) else "unknown"
            success = (200 <= status < 300 and isinstance(result, dict)
                       and str(code) in ("0", "None", ""))
            safe_code = re.sub(r"[^0-9-]", "", str(code))[:16] or "unknown"
            timing = f"取凭证={token_elapsed:.2f}秒"
            if token_fast:
                timing += "(预刷新避让)"
            timing += f"，PUT={put_elapsed:.2f}秒"
            if used_session:
                timing += "(长连接直连)"
            if event_delay is not None:
                timing += f"，事件时差={event_delay:+.2f}秒"
            _report(ctx, "回调确认", f"PUT HTTP={status} code={safe_code}，成功={success}，{timing}；仅确认本次事件，无聊天回显")
            if not success or not allowed or not active():
                return
            # 内部归一化，不调用任何消息发送API。继续原QQ解析/权限/会话业务链。
            forward({"type": "C2C_MESSAGE_CREATE", "content": command,
                     "author": {"user_openid": user}, "id": "qq-native-interaction:" + event_id})
            if command.startswith("subscribes:"):
                current = callback_request(command, user, channel=NotificationChannel.QQ,
                                           source=owner._config_name)
                phase = getattr(current, "awaiting_input", None)
                phase = phase if phase in ("search", "delete", None) else "unknown"
                _report(ctx, "订阅回调状态", f"宿主等待输入={phase}；为空不等于操作已执行，后续输入仍需校验")
            _report(ctx, "回调转交", "已调用宿主消息入口，未直接执行下载；后续转发/执行结果以宿主日志为准")
        except Exception as error:
            _report(ctx, "回调失败", f"exception={type(error).__name__}；不重复提交，可回复数字重试；凭证/事件ID/用户ID不输出")
        finally:
            inflight.release()

    def handle(payload, owner, forward):
        if not active() or not isinstance(payload, dict):
            return
        if payload.get("op") != 0 or payload.get("t") != "INTERACTION_CREATE":
            return
        event = payload.get("d")
        if not isinstance(event, dict) or event.get("type") != 11:
            return
        # 只实现单聊消息按钮；不消费菜单、频道、群聊或其他插件事件。
        if event.get("scene") not in (None, "c2c") or event.get("chat_type") not in (None, 2):
            return
        if event.get("scene") != "c2c" and event.get("chat_type") != 2:
            return
        data = event.get("data")
        resolved = data.get("resolved") if isinstance(data, dict) else None
        command = callback(resolved.get("button_data")) if isinstance(resolved, dict) else None
        event_id, user = event.get("id"), event.get("user_openid")
        if (not command or not isinstance(event_id, str) or not IDENTIFIER.fullmatch(event_id)
                or not isinstance(user, str) or not IDENTIFIER.fullmatch(user)):
            return
        if str(event.get("application_id", owner._app_id)) != str(owner._app_id):
            return
        ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
        now = time.monotonic()
        key = (str(owner._app_id), event_id)
        with plugin._callback_lock:
            plugin._callback_seen = {k: expiry for k, expiry in plugin._callback_seen.items() if expiry > now}
            if key in plugin._callback_seen:
                _report(ctx, "回调去重", "重复事件已忽略，不重复确认或执行")
                return
            if len(plugin._callback_seen) >= 4096:
                _report(ctx, "回调限流", "短期事件缓存已满，不执行；可稍后回复数字")
                return
            if not inflight.acquire(blocking=False):
                _report(ctx, "回调限流", "并发回调处理已满，不执行；可稍后回复数字")
                return
            # ACK结果不明确时也不自动重试或执行，避免重复下载。
            plugin._callback_seen[key] = now + 600
        event_delay = _event_delay_seconds(event)
        try:
            track_future(executor.submit(process, ctx, event, command, event_id, user, owner, forward, event_delay))
        except RuntimeError:
            inflight.release()

    def attach(ws, original, subscribed=False):
        if (getattr(original, _OWNER, None) is plugin
                and getattr(original, "native_generation", None) is generation):
            return original
        if not inspect.isfunction(original):
            return None
        forward = inspect.getclosurevars(original).nonlocals.get("on_message_fn")
        owner = getattr(forward, "__self__", None)
        if (not isinstance(owner, client) or not getattr(owner, "_app_id", None)
                or not getattr(owner, "_app_secret", None) or not getattr(owner, "_config_name", None)):
            return None

        @functools.wraps(original)
        def received(socket, message):
            # 原函数先更新序列号/心跳等状态；原3.1.8会忽略INTERACTION_CREATE。
            original(socket, message)
            if not active():
                return
            try:
                payload = json.loads(message) if isinstance(message, (str, bytes)) and len(message) <= 65536 else None
                handle(payload, owner, forward)
            except Exception as error:
                ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
                _report(ctx, "回调失败", f"exception={type(error).__name__}；不重复提交，可回复数字重试；凭证/事件ID/用户ID不输出")
        setattr(received, _OWNER, plugin)
        received.native_generation = generation
        received.native_subscribed = subscribed
        received.reconnect_requested = False
        with _LOCK:
            if not active():
                return None
            ws.on_message = received
            plugin._gateway_bindings = [entry for entry in plugin._gateway_bindings if entry[0]() is not None]
            plugin._gateway_bindings.append((weakref.ref(ws), original, received))
        return received

    class WebSocketProxy:
        def __getattr__(self, name):
            return getattr(original_ws, name)

        def WebSocketApp(self, *args, **kwargs):
            ws = original_ws.WebSocketApp(*args, **kwargs)
            if active():
                attach(ws, getattr(ws, "on_message", None), subscribed=True)
            return ws

    def ensure(owner):
        if not active():
            return False
        holders = getattr(owner, "_gateway_ws_holder", None)
        if not holders:
            return False
        ws = holders[0]
        received = attach(ws, getattr(ws, "on_message", None))
        if received is None:
            return False
        if not received.native_subscribed and not received.reconnect_requested:
            # 不创建线程；让宿主现有重连循环使用扩展intent和工厂。
            ws.close()
            received.reconnect_requested = True
            ctx = {"id": uuid.uuid4().hex[:8], "started": time.monotonic()}
            _report(ctx, "网关回调订阅", "已请求现有网关重连一次，订阅INTERACTION；不启动第二个连接，稍候使用新列表按钮")
        return True

    plugin._ensure_callback_gateway = ensure
    return [(gateway, "websocket", original_ws, WebSocketProxy()),
            (gateway, "INTENT_GROUP_AND_C2C", original_intent, OwnedInt(original_intent | INTERACTION))]


def restore_gateway_callbacks(plugin):
    plugin._callback_generation = None
    for reference, original, patched in getattr(plugin, "_gateway_bindings", []):
        ws = reference()
        if ws is not None and getattr(ws, "on_message", None) is patched:
            ws.on_message = original
    plugin._gateway_bindings = []
    executor = getattr(plugin, "_callback_executor", None)
    plugin._callback_executor = None
    if executor is not None:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            executor.shutdown(wait=False)
        except Exception:
            pass
    session_lock = getattr(plugin, "_callback_session_lock", None)
    sessions = getattr(plugin, "_callback_sessions", None)
    plugin._callback_sessions = []
    if sessions:
        if session_lock is not None:
            with session_lock:
                to_close = list(sessions)
                sessions.clear()
        else:
            to_close = list(sessions)
            sessions.clear()
        for session in to_close:
            try:
                session.close()
            except Exception:
                pass
