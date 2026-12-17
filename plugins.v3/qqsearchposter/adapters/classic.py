"""旧版网关直接持有消息回调。"""
LABEL = "经典网关"


def matches(handler):
    return "on_message_fn" in handler.co_freevars
