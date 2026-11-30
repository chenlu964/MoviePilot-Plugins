"""TG模式下载与官方素材上传；无绘图、字体或旧版分片协议。"""
import hashlib
import ipaddress
import re
import socket
from io import BytesIO
from urllib.parse import urlsplit, urljoin, quote

import requests
from PIL import Image, ImageOps

API_BASE = "https://api.bot.qq.com"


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
    for _ in range(4):
        public_url(url)
        with requests.get(url, stream=True, timeout=(4, 8), allow_redirects=False) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["Location"])
                continue
            response.raise_for_status()
            if int(response.headers.get("Content-Length", 0)) > 3 * 1024 * 1024:
                raise ValueError("poster too large")
            raw = bytearray()
            for block in response.iter_content(32768):
                raw.extend(block)
                if len(raw) > 3 * 1024 * 1024:
                    raise ValueError("poster too large")
            with Image.open(BytesIO(raw)) as image:
                if image.width * image.height > 16000000:
                    raise ValueError("poster pixels too large")
                image.thumbnail(max_size)
                return ImageOps.exif_transpose(image).convert("RGB")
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
    with requests.put(url, data=jpeg, headers={"Content-Type": "image/jpeg"}, timeout=(5, 20), allow_redirects=False) as response:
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
