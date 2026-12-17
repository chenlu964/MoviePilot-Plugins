"""早期会话以用户 ID 查询。"""
LABEL = "按用户"


def route_key(context):
    return context.user_id


def address(channel, source, chat_id):
    return {}
