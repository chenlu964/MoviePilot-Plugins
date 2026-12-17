"""版本用于交叉检查，回移补丁及未知版本以实际接口为准。"""
import inspect
import re
from types import CodeType


class GatewayMismatch(RuntimeError):
    """无法安全接管原生按钮时保留宿主指令按钮。"""


def host_version():
    try:
        from version import APP_VERSION
    except ImportError:
        return "未知"
    return str(APP_VERSION)


def session_adapter():
    try:
        from app.application.messaging.interaction import scoped_interaction
    except ImportError:
        scoped_interaction = None
    if callable(scoped_interaction):
        from .adapters import scoped
        return scoped
    from .adapters import legacy
    return legacy


def gateway_adapter(run, version):
    if not inspect.isfunction(run) or inspect.iscoroutinefunction(run):
        raise GatewayMismatch("缺少同步 run_gateway 函数")
    try:
        params = inspect.signature(run).parameters
    except (ValueError, TypeError) as exc:
        raise GatewayMismatch("无法读取 run_gateway 参数") from exc
    required = {"app_id", "app_secret", "config_name", "get_token_fn",
                "get_gateway_url_fn", "on_message_fn", "stop_event", "ws_holder"}
    missing = required.difference(params)
    if missing:
        raise GatewayMismatch("缺少必要参数 " + ", ".join(sorted(missing)))
    for name, param in params.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            raise GatewayMismatch("无法确认可变参数 " + name)
        if name not in required and param.default is param.empty:
            raise GatewayMismatch("未知必填参数 " + name)

    group = "receive_group_context" in params
    if group:
        param = params["receive_group_context"]
        if param.kind != param.KEYWORD_ONLY or not isinstance(param.default, bool):
            raise GatewayMismatch("receive_group_context 参数类型或传递方式变更")
        from .adapters import group_context as adapter
    else:
        from .adapters import classic as adapter
    handlers = [code for code in run.__code__.co_consts
                if isinstance(code, CodeType) and code.co_name == "on_ws_message"]
    if len(handlers) != 1 or not adapter.matches(handlers[0]):
        raise GatewayMismatch("on_ws_message 回调上下文不兼容")
    if any(value == "INTERACTION_CREATE" or
           (isinstance(value, (tuple, frozenset)) and "INTERACTION_CREATE" in value)
           for value in handlers[0].co_consts):
        raise GatewayMismatch("宿主已识别 INTERACTION_CREATE，避免重复转交")
    match = re.match(r"^[vV]?(\d+)\.(\d+)\.(\d+)", version)
    mismatch = bool(match and (tuple(map(int, match.groups())) >= (3, 3, 6)) != group)
    return adapter.LABEL + ("（版本与接口不一致，按实际接口）" if mismatch else "")
