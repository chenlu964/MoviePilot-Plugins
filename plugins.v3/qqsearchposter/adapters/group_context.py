"""3.3.6 的群聊开关属于每条连接，只验证，不改写宿主设置。"""
LABEL = "群聊上下文网关"


def matches(handler):
    return {"on_message_fn", "receive_group_context"} <= set(handler.co_freevars)
