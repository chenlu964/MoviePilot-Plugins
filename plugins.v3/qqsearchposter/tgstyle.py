"""参考MoviePilot Telegram.send_medias_msg，输出QQ原生Markdown而非截图。"""
from io import BytesIO

from . import _escape, _normalise_url
from .network import download_poster, error_reason


def prepare(medias, title, link, report):
    rows, plain = [], []
    for index, media in enumerate(medias, 1):
        name = str(getattr(media, "title_year", None) or getattr(media, "title", None) or "未知片名")
        url = _normalise_url(getattr(media, "detail_link", ""))
        label = f"[{_escape(name)}]({url})" if url else _escape(name)
        kind = getattr(media, "type", None)
        kind = getattr(kind, "value", kind) or "未知类型"
        metadata = f"类型：{kind}"
        score = getattr(media, "vote_average", None)
        if score:
            metadata += f"，评分：{score}"
        rows.append(f"{index}. {label}\n_{_escape(metadata)}_")
        plain.append(f"{index}. {name}\n{metadata}")
    markdown = f"**{_escape(title)}**\n\n" + "\n\n".join(rows)
    detail = _normalise_url(link)
    if detail:
        markdown += f"\n\n[查看详情]({detail})"
    if len(markdown.encode("utf-8")) > 3000:
        # 保留全部词条，不截断或重新编号；交给宿主原列表回退。
        raise ValueError("TG list exceeds message budget")
    report("TG列表", f"词条={len(medias)}，原生Markdown={len(markdown.encode('utf-8'))}字节，链接来自detail_link")
    return "\n".join(plain), markdown, _banner(medias, report)


def _banner(medias, report):
    banner = None
    # 与TG一致，选择第一个get_message_image有返回值的条目；最多尝试3个有图候选。
    candidates = []
    for media in medias:
        try:
            getter = getattr(media, "get_message_image", None)
            value = getter() if callable(getter) else (getattr(media, "backdrop_path", None) or getattr(media, "poster_path", None))
            url = _normalise_url(value)
            if url and url not in candidates:
                candidates.append(url)
        except Exception:
            report("TG横幅", "选图方法异常，继续检查下一词条")
    for number, url in enumerate(candidates[:3], 1):
        report("TG横幅", f"候选#{number} 开始下载，背景图优先，TMDB使用w500")
        try:
            image = download_poster(url, max_size=(500, 500))
            output = BytesIO()
            image.save(output, "JPEG", quality=85, optimize=True)
            banner = (output.getvalue(), image.width, image.height)
            report("TG横幅", f"下载成功，尺寸={image.width}x{image.height}，JPEG={output.tell()}字节，未绘制文字")
            break
        except Exception as error:
            report("TG横幅", f"候选#{number} 失败 exception={type(error).__name__}，原因={error_reason(error)}")
    if not banner:
        report("TG横幅", "没有可用横幅，继续发送原生链接列表和按钮")
    return banner


def prepare_torrents(torrents, title, link, report):
    """沿用TG种子字段，不更换站点详情链接或下载会话。"""
    from app.domain.metainfo import MetaInfo
    from app.foundation import size as size_tools
    rows, plain, medias = [], [], []
    for index, context in enumerate(torrents, 1):
        torrent = context.torrent_info
        meta = MetaInfo(torrent.title, getattr(torrent, "description", None))
        label = " ".join(str(getattr(meta, key, "") or "") for key in ("season_episode", "resource_term", "video_term", "release_group"))
        label = " ".join(label.split()) or str(torrent.title)
        url = _normalise_url(getattr(torrent, "page_url", None))
        label_link = f"[{_escape(label)}]({url})" if url else _escape(label)
        site = str(getattr(torrent, "site_name", "") or "未知站点")
        size = size_tools.format_compact_size(getattr(torrent, "size", 0) or 0)
        free = str(getattr(torrent, "volume_factor", "") or "")
        seeders = str(getattr(torrent, "seeders", 0) or 0)
        rows.append(f"{index}.【{_escape(site)}】{label_link}\n_{_escape(f'{size} {free} {seeders}↑')}_")
        plain.append(f"{index}.【{site}】{label} {size} {free} {seeders}↑")
        if getattr(context, "media_info", None):
            medias.append(context.media_info)
    markdown = f"**{_escape(title)}**\n\n" + "\n\n".join(rows)
    detail = _normalise_url(link)
    if detail:
        markdown += f"\n\n[查看详情]({detail})"
    if len(markdown.encode("utf-8")) > 3000:
        raise ValueError("TG list exceeds message budget")
    report("TG种子列表", f"资源={len(torrents)}，显示站点/规格/体积/促销/做种数，链接取page_url")
    return "\n".join(plain), markdown, _banner(medias, report)
