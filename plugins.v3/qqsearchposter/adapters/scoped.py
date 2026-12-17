"""新版会话保留渠道、连接及聊天地址。"""
LABEL = "按渠道和会话地址"


def route_key(context):
    return context


def address(channel, source, chat_id):
    return {"channel": channel, "source": source, "chat_id": chat_id}
