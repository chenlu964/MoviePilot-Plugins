"""只操作QQ官方全局菜单GET/PUT，不发送聊天、不处理回调、不执行系统命令。"""
import re

import requests

MENU_URL = "https://api.bot.qq.com/v2/menu"
API_BASE = "https://api.bot.qq.com"


class MenuAPIError(RuntimeError):
    pass


def control_request(method, path, token, body, report=lambda message: None):
    """仅允许私聊消息POST和本次互动PUT；固定官方域名，无跳转和重试。"""
    if not ((method == "POST" and re.fullmatch(r"/v2/users/[a-zA-Z0-9_-]{1,256}/messages", path))
            or (method == "PUT" and re.fullmatch(r"/interactions/[a-zA-Z0-9_-]{1,256}", path))):
        raise MenuAPIError("不允许的控制请求")
    try:
        call = requests.put if method == "PUT" else requests.post
        response = call(API_BASE + path, json=body,
                        headers={"Authorization": "QQBot " + token, "Content-Type": "application/json"},
                        timeout=(2, 3) if method == "PUT" else (3, 8), allow_redirects=False)
        if response is None:
            raise ValueError("empty response")
        data = {} if response.status_code == 204 else response.json()
        code = data.get("err_code", data.get("code", 0)) if isinstance(data, dict) else "unknown"
        safe = re.sub(r"[^0-9-]", "", str(code))[:16] or "unknown"
        report(f"{method} HTTP={response.status_code} code={safe}")
        if not 200 <= response.status_code < 300 or str(code) not in ("0", "None", ""):
            raise MenuAPIError("QQ接口拒绝 HTTP=" + str(response.status_code) + " code=" + safe)
        return data
    except MenuAPIError:
        raise
    except Exception as error:
        raise MenuAPIError(f"exception={type(error).__name__}；结果不明确，不自动重试") from None


def menu_request(method, token, body=None, report=lambda message: None):
    if method not in ("GET", "PUT"):
        raise ValueError("不支持的菜单请求")
    if not isinstance(token, str) or not token:
        raise MenuAPIError("令牌无效")
    headers = {"Authorization": "QQBot " + token, "Content-Type": "application/json"}
    report(method + " /v2/menu 开始；凭证、请求体和响应内容不输出")
    try:
        if method == "GET":
            response = requests.get(MENU_URL, headers=headers, timeout=(5, 20), allow_redirects=False)
        else:
            response = requests.put(MENU_URL, headers=headers, json=body, timeout=(5, 20), allow_redirects=False)
        if response is None:
            raise MenuAPIError("无响应，结果不明确，不自动重试")
        status = response.status_code
        try:
            data = response.json()
        except (ValueError, TypeError):
            raise MenuAPIError(f"HTTP={status} 响应无法解析，结果不明确，不自动重试") from None
        if not isinstance(data, dict):
            raise MenuAPIError(f"HTTP={status} 响应格式不兼容")
        code = data.get("err_code", data.get("code", 0))
        safe_code = re.sub(r"[^0-9-]", "", str(code))[:16] or "unknown"
        trace = next((value for key, value in (response.headers or {}).items()
                      if key.lower() == "x-tps-trace-id"), "unknown")
        trace = re.sub(r"[^a-zA-Z0-9_.:-]", "", str(trace))[:128]
        report(f"{method} HTTP={status} code={safe_code} trace_id={trace}")
        if not 200 <= status < 300 or str(code) not in ("0", "None", ""):
            raise MenuAPIError(f"QQ菜单接口拒绝 HTTP={status} code={safe_code}")
        # 仅输出已知字段的类型，绝不输出完整响应/菜单或任意字段值。
        report("响应字段类型：" + "; ".join(
            key + "=" + (type(data[key]).__name__ if key in data else "缺失")
            for key in ("version", "menu", "data", "result")))
        payload = data
        if "menu" not in data and "version" not in data:
            candidates = [data[key] for key in ("data", "result")
                          if isinstance(data.get(key), dict)
                          and ("menu" in data[key] or "version" in data[key])]
            if len(candidates) == 1:
                payload = candidates[0]
                nested_code = payload.get("err_code", payload.get("code", 0))
                if str(nested_code) not in ("0", "None", ""):
                    raise MenuAPIError("QQ菜单内层业务状态失败，不覆盖")
                report("已解析单层菜单响应；version类型=" + type(payload.get("version")).__name__
                       + "；menu类型=" + type(payload.get("menu")).__name__)
            elif candidates:
                raise MenuAPIError("菜单响应有多个候选，无法确认，不覆盖")
        raw_version = payload.get("version")
        version = None
        if isinstance(raw_version, int) and not isinstance(raw_version, bool) and raw_version >= 0:
            version = raw_version
        elif isinstance(raw_version, str) and re.fullmatch(r"[0-9]{1,20}", raw_version):
            version = int(raw_version)
        if version is None:
            report("版本元数据缺失或格式不兼容；不用于菜单备份/发布校验")
        if method == "GET":
            # 未设置菜单可以明确返回null；未知响应不能擅自当作空菜单。
            if "menu" not in payload and version is None:
                raise MenuAPIError("无法确认线上菜单字段，不覆盖；请提供字段类型日志")
            menu = payload.get("menu")
            if isinstance(menu, dict):
                items_type = type(menu["items"]).__name__ if "items" in menu else "缺失"
                items_count = len(menu["items"]) if isinstance(menu.get("items"), list) else "不可用"
                report(f"menu内部结构：字段数={len(menu)}；items类型={items_type}；items数量={items_count}；"
                       f"其他字段数={len(menu) - int('items' in menu)}；不输出字段名称或值")
                if not menu:
                    report("menu为空对象，按空菜单继续；保留原始空对象用于备份")
            # 只为明确的{}放宽，不把含未知字段/错误items的非空对象当空菜单。
            if menu is not None and (not isinstance(menu, dict)
                                     or (bool(menu) and not isinstance(menu.get("items"), list))):
                raise MenuAPIError("线上菜单字段格式不兼容，不覆盖")
            return {"version": version, "menu": menu}
        return {"version": version}
    except MenuAPIError:
        raise
    except Exception as error:
        raise MenuAPIError(f"网络/协议异常 exception={type(error).__name__}，结果不明确，不自动重试") from None
