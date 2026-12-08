"""TG模式下载与官方素材上传；无绘图、字体或旧版分片协议。"""
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
import hashlib
import importlib
import inspect
import ipaddress
import os
import re
import socket
import threading
import time
from io import BytesIO
from urllib.parse import urlsplit, urljoin, quote

import requests
from PIL import Image, ImageOps

API_BASE = "https://api.bot.qq.com"
_DIRECT_LOCAL = threading.local()
_DIRECT_SESSIONS = []
_DIRECT_LOCK = threading.Lock()
_CLEANUP_LOCK = threading.Lock()
_CLEANUP_EXECUTOR = None
_CLEANUP_FUTURES = set()
MAX_CLEANUP_WORKERS = 2


def _normalise_proxy_dict(value):
    if isinstance(value, dict):
        cleaned = {k: v.strip() for k, v in value.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}
        return cleaned or None
    if isinstance(value, str):
        host = value.strip()
        if not host:
            return None
        if "://" not in host:
            host = "http://" + host
        return {"http": host, "https": host}
    return None


def host_proxies():
    """下载海外海报时优先读取 MoviePilot/容器 PROXY_HOST；未配置时返回 None 以沿用环境变量代理或透明代理。"""
    for module_name in ("app.sdk.config", "app.core.config"):
        try:
            settings = getattr(importlib.import_module(module_name), "settings", None)
        except Exception:
            continue
        if settings is None:
            continue
        proxies = _normalise_proxy_dict(getattr(settings, "PROXY", None))
        if proxies:
            return proxies
        proxies = _normalise_proxy_dict(getattr(settings, "PROXY_HOST", None))
        if proxies:
            return proxies
    return _normalise_proxy_dict(os.environ.get("PROXY_HOST"))


def _is_real_requests_fn(name):
    fn = getattr(requests, name, None)
    return (inspect.isfunction(fn)
            and getattr(fn, "__module__", "") == "requests.api"
            and callable(getattr(requests, "Session", None)))


def _direct_session():
    """国内 QQ / 腾讯云 COS 专用直连长连接池：忽略环境代理、禁止自动重试。"""
    session = getattr(_DIRECT_LOCAL, "session", None)
    if session is not None:
        return session
    session = requests.Session()
    session.trust_env = False
    adapters = getattr(requests, "adapters", None)
    adapter_cls = getattr(adapters, "HTTPAdapter", None)
    if callable(adapter_cls) and callable(getattr(session, "mount", None)):
        adapter = adapter_cls(pool_connections=4, pool_maxsize=4, max_retries=0)
        session.mount("https://", adapter)
    with _DIRECT_LOCK:
        _DIRECT_SESSIONS.append(session)
        _DIRECT_LOCAL.session = session
    return session


def close_direct_sessions():
    """插件停用或重初始化时关闭全部直连会话并清理当前线程引用。"""
    with _DIRECT_LOCK:
        owned = list(_DIRECT_SESSIONS)
        _DIRECT_SESSIONS.clear()
    if hasattr(_DIRECT_LOCAL, "session"):
        try:
            delattr(_DIRECT_LOCAL, "session")
        except Exception:
            pass
    for session in owned:
        try:
            session.close()
        except Exception:
            pass


def direct_post(api, url, *, body, headers, timeout=30):
    """QQ 开放平台 POST：真实宿主下走直连长连接跳过环境代理；测试/合同模拟时沿用 api.RequestUtils。"""
    req_cls = getattr(api, "RequestUtils", None)
    is_host_req = inspect.isclass(req_cls) and getattr(req_cls, "__module__", "").startswith("app.")
    if is_host_req and _is_real_requests_fn("post"):
        return _direct_session().post(url, json=body, headers=headers, timeout=timeout, allow_redirects=False)
    return req_cls(timeout=timeout).post_res(url, json=body, headers=headers)


def direct_put(url, *, data, headers, timeout=(5, 20)):
    """腾讯云 COS 预签名 PUT：生产走直连长连接跳过环境代理；测试补丁 requests.put 时沿用原调用。"""
    if _is_real_requests_fn("put"):
        return _direct_session().put(url, data=data, headers=headers, timeout=timeout, allow_redirects=False)
    return requests.put(url, data=data, headers=headers, timeout=timeout, allow_redirects=False)


def direct_delete(url, *, headers, timeout=30):
    """QQ 素材释放 DELETE：生产走直连长连接跳过环境代理；测试补丁 requests.delete 时沿用原调用。"""
    if _is_real_requests_fn("delete"):
        return _direct_session().delete(url, headers=headers, timeout=timeout, allow_redirects=False)
    return requests.delete(url, headers=headers, timeout=timeout, allow_redirects=False)


def schedule_cleanup(task):
    """异步执行素材释放，不阻塞搜索结果消息返回。"""
    global _CLEANUP_EXECUTOR
    future = None
    with _CLEANUP_LOCK:
        if _CLEANUP_EXECUTOR is None:
            _CLEANUP_EXECUTOR = ThreadPoolExecutor(
                max_workers=MAX_CLEANUP_WORKERS, thread_name_prefix="qqsearchposter-clean"
            )
        try:
            future = _CLEANUP_EXECUTOR.submit(task)
        except RuntimeError:
            future = None
        if future is not None:
            _CLEANUP_FUTURES.add(future)
    if future is not None:
        def _done(done):
            with _CLEANUP_LOCK:
                _CLEANUP_FUTURES.discard(done)

        future.add_done_callback(_done)
        return True
    task()
    return False


def wait_cleanup_tasks(timeout=5.0):
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        with _CLEANUP_LOCK:
            snapshot = tuple(_CLEANUP_FUTURES)
        if not snapshot:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        _, not_done = wait_futures(snapshot, timeout=remaining)
        if not_done:
            return False


def shutdown_cleanup():
    global _CLEANUP_EXECUTOR
    with _CLEANUP_LOCK:
        executor = _CLEANUP_EXECUTOR
        _CLEANUP_EXECUTOR = None
        _CLEANUP_FUTURES.clear()
    if executor is not None:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            executor.shutdown(wait=False)
        except Exception:
            pass


def public_url(url):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("invalid public URL")
    addresses = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError("non-public address")


def error_reason(error):
    reasons = {"invalid public URL": "URL格式不合法或含凭证", "non-public address": "内网地址已拦截",
               "poster too large": "下载超过3MiB", "too many redirects": "重定向次数超限",
               "poster pixels too large": "图片像素过大", "invalid material preparation": "素材预上传响应缺字段",
               "invalid material reference": "素材完成响应缺少有效image_id或qqbot-media引用",
               "material PUT failed": "素材PUT返回非2xx", "invalid material ETag": "素材PUT的ETag缺失或与文件MD5不符",
               "TG list exceeds message budget": "词条超出消息预算，保留原词条回退"}
    return reasons.get(str(error), "异常原文已隐藏，参见步骤和HTTP状态")


def response_shape(data):
    if not isinstance(data, dict):
        return type(data).__name__
    allowed = {"upload_id", "presigned_url", "image_id", "url", "ttl", "expires_in", "preview_url", "id", "code", "err_code", "message", "data", "result"}
    fields = [f"{k}:{type(data[k]).__name__}" for k in sorted(allowed & data.keys())]
    for key in ("data", "result"):
        if isinstance(data.get(key), dict):
            fields.append(key + "内字段=" + ",".join(f"{k}:{type(data[key][k]).__name__}" for k in sorted(allowed & data[key].keys())))
    return "{" + "; ".join(fields) + f"; 其他字段数:{len(data.keys() - allowed)}" + "}"


def download_poster(url, max_size=(500, 500)):
    proxies = host_proxies()
    get_kwargs = {"stream": True, "timeout": (4, 8), "allow_redirects": False}
    if proxies:
        get_kwargs["proxies"] = proxies
    for _ in range(4):
        public_url(url)
        with requests.get(url, **get_kwargs) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["Location"])
                continue
            response.raise_for_status()
            raw_length = str(response.headers.get("Content-Length") or "").strip()
            if raw_length.isdigit() and int(raw_length) > 3 * 1024 * 1024:
                raise ValueError("poster too large")
            raw = bytearray()
            for block in response.iter_content(32768):
                raw.extend(block)
                if len(raw) > 3 * 1024 * 1024:
                    raise ValueError("poster too large")
            with Image.open(BytesIO(raw)) as image:
                if image.width * image.height > 16000000:
                    raise ValueError("poster pixels too large")
                transposed = ImageOps.exif_transpose(image)
                transposed.thumbnail(max_size)
                return transposed.convert("RGB")
    raise ValueError("too many redirects")


def upload_material(jpeg, post, report, owned):
    """owned仅保存本次新建素材ID，供完成发送后释放自身配额。"""
    md5 = hashlib.md5(jpeg).hexdigest()
    prepared = post("/v2/media-images/prepare", {"file_name": "moviepilot-banner.jpg",
        "file_size": len(jpeg), "content_type": "image/jpeg", "md5": md5,
        "sha1": hashlib.sha1(jpeg).hexdigest()}, "素材预上传")
    upload_id, url = prepared.get("upload_id"), prepared.get("presigned_url")
    report("素材预上传解析", f"响应结构={response_shape(prepared)}，upload_id有效={isinstance(upload_id, str) and bool(upload_id)}")
    if not isinstance(upload_id, str) or not upload_id or not isinstance(url, str) or urlsplit(url).scheme != "https":
        raise ValueError("invalid material preparation")
    report("素材地址校验", "检查HTTPS和公网地址，签名URL不输出")
    public_url(url)
    report("素材PUT", f"开始，JPEG={len(jpeg)}字节，Content-Type=image/jpeg，不携带QQ令牌")
    with direct_put(url, data=jpeg, headers={"Content-Type": "image/jpeg"}, timeout=(5, 20)) as response:
        report("素材PUT", f"HTTP={response.status_code}，成功={200 <= response.status_code < 300}")
        if not 200 <= response.status_code < 300:
            raise ValueError("material PUT failed")
        etag = next((v for k, v in response.headers.items() if k.lower() == "etag"), "").strip('"').lower()
        if not re.fullmatch(r"[0-9a-f]{32}", etag) or etag != md5:
            raise ValueError("invalid material ETag")
    report("素材PUT", "ETag与本地MD5校验一致")
    completed = post("/v2/media-images/complete", {"upload_id": upload_id, "md5": etag}, "素材完成")
    image_id, reference = completed.get("image_id"), completed.get("url")
    if isinstance(image_id, str) and image_id and len(image_id) <= 512:
        owned.append(image_id)
    report("素材引用解析", f"响应结构={response_shape(completed)}，image_id有效={bool(owned)}，引用类型={'qqbot-media' if isinstance(reference, str) and reference.startswith('qqbot-media://') else '其他/缺失'}")
    if not owned or not isinstance(reference, str) or len(reference) > 2048 or not re.fullmatch(r"qqbot-media://image/v1/[a-zA-Z0-9_.~=-]+", reference):
        raise ValueError("invalid material reference")
    return reference


def cleanup_material(image_id, request, report):
    """只能删除调用者传入的本次新建ID，不查询/清理用户其他素材。"""
    report("素材释放", "开始删除本次新建素材，已发送消息保留平台转存副本")
    request("/v2/media-images/" + quote(image_id, safe="") + "/delete", {}, "素材释放", method="DELETE")
    report("素材释放", "完成，释放本次素材配额")
