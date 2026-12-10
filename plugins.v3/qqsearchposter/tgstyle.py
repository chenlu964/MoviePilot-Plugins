"""参考MoviePilot Telegram.send_medias_msg，输出QQ原生Markdown而非截图。"""
from io import BytesIO
import re
from urllib.parse import quote

from . import _escape, _normalise_url
from .network import download_poster, error_reason

_DOWNLOADING_TITLE = re.compile(r"共\s*\d+\s*个任务正在下载[：:]?\Z")
_DOWNLOADING_ROW = re.compile(r"^(\d+)\.\s+(.+?)\s+(\d+(?:\.\d+)?\s*[BKMGTPE]i?B?)\s+(\d+(?:\.\d+)?)%$", re.IGNORECASE)
_DOWNLOADING_SEASON = re.compile(r"S[0-9]{1,4}(?:-S[0-9]{1,4})?", re.IGNORECASE)
_DOWNLOADING_TORRENT_EPISODE = re.compile(
    r"(?<![a-z0-9])(S[0-9]{1,4})[ ._-]*(E[0-9]{1,4}(?:-E[0-9]{1,4})?)(?![a-z0-9])",
    re.IGNORECASE,
)
_SITE_ROW = re.compile(r"^([1-9][0-9]*)\.\s+(.+?)\s*\|\s*(.+)$")
_INLINE_CMD_TOKEN = re.compile(r"`([^`\r\n]{1,120})`")
_INLINE_CMD_HINT = re.compile(r"(?:可输入[：:]|输入\s*`[^`\r\n]+`)")


def _inline_cmd_value(raw):
    text = " ".join(str(raw or "").split())
    match = re.search(r"[<\[]", text)
    if match:
        prefix = text[:match.start()].strip()
        return (prefix + " ") if prefix else text
    return text


def inline_command_links(text):
    """将单行/多行提示中的反引号指令转为 QQ 行内命令链接（点击直接填入输入框）。"""
    lines = []
    for line in str(text or "").splitlines():
        if "`" not in line or not _INLINE_CMD_HINT.search(line):
            lines.append(_escape(line, brackets=False))
            continue
        parts = []
        cursor = 0
        for match in _INLINE_CMD_TOKEN.finditer(line):
            if match.start() > cursor:
                parts.append(_escape(line[cursor:match.start()], brackets=False))
            raw_cmd = match.group(1).strip()
            if raw_cmd:
                cmd = _inline_cmd_value(raw_cmd)
                href = "mqqapi://aio/inlinecmd?command=" + quote(cmd, safe="") + "&reply=false&enter=false"
                parts.append(f"[{_escape(raw_cmd, brackets=True)}]({href})")
            cursor = match.end()
        if cursor < len(line):
            parts.append(_escape(line[cursor:], brackets=False))
        lines.append("".join(parts))
    return "\n".join(lines)


def has_inline_command_hints(text):
    return bool(_INLINE_CMD_HINT.search(str(text or "")) and _INLINE_CMD_TOKEN.search(str(text or "")))


def _progress_bar(percent):
    pct = max(0.0, min(100.0, float(percent)))
    filled = 0 if pct <= 0 else min(10, max(1, round(pct / 10)))
    return "🟦" * filled + "⬛" * (10 - filled)


def _format_bytes(num_bytes):
    value = max(0.0, float(num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024.0 or unit == "PB":
            return f"{int(value)} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} PB"


def _parse_size_bytes(size_text):
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([BKMGTPE])i?B?\s*", str(size_text or ""), re.IGNORECASE)
    if not match:
        return None
    units = {"B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4, "P": 1024 ** 5, "E": 1024 ** 6}
    return float(match.group(1)) * units[match.group(2).upper()]


def _format_speed(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.endswith("/s"):
        return text
    return text + "/s"


def _format_download_number(value, prefix):
    if value is None:
        return ""
    text = "、".join(map(str, value)) if isinstance(value, list) else str(value)
    text = re.sub(r"\s+", "", text.upper())
    number = rf"{prefix}?([0-9]{{1,4}})"
    if not re.fullmatch(rf"{number}(?:[-,、]{number})*", text):
        return ""
    return re.sub(number, lambda match: f"{prefix}{int(match[1]):02d}", text).replace(",", "、")


def _task_display_name(task):
    media = getattr(task, "media", None)
    media_title = str(getattr(media, "title", None) or "").strip() if media is not None else ""
    base_name = media_title or str(getattr(task, "name", None) or "").strip() or str(getattr(task, "title", None) or "未知任务").strip()
    year = str(getattr(task, "year", None) or "").strip()
    if year and f"({year})" not in base_name and year not in base_name:
        base_name = f"{base_name} ({year})"
    se = str(getattr(task, "season_episode", None) or "").strip()
    if not se or _DOWNLOADING_SEASON.fullmatch(se):
        episode = _format_download_number(getattr(media, "episode", None), "E")
        season = _format_download_number(getattr(media, "season", None), "S") or se
        torrent_episode = _DOWNLOADING_TORRENT_EPISODE.search(str(getattr(task, "title", None) or ""))
        if torrent_episode:
            torrent_season = _format_download_number(torrent_episode[1], "S")
            if episode:
                season = season or torrent_season
            else:
                season = torrent_season
                episode = _format_download_number(torrent_episode[2], "E")
        if episode:
            if season and base_name.upper().endswith(f" {season}"):
                return f"{base_name} {episode}"
            se = " ".join(filter(None, (season, episode)))
    if se and se.upper().replace(" ", "") not in base_name.upper().replace(" ", ""):
        base_name = f"{base_name} {se}"
    return base_name


def _format_downloading_card(item, index=None, compact=False):
    name = _escape(item["name"], brackets=False)
    pct = max(0.0, min(100.0, float(item["progress"])))
    pct_int = int(round(pct))
    bar = _progress_bar(pct)
    prefix = f"**{index}.** " if index is not None else ""
    size_line = item.get("size_line") or ""
    speed = item.get("speed") or ""
    left_time = item.get("left_time") or ""
    if compact:
        lines = [
            f"> {prefix}🎬 **{name}**",
            f"> {bar} **{pct:.1f}%**",
        ]
        meta = []
        if size_line:
            meta.append(f"📦 {size_line}")
        if speed:
            meta.append(f"⚡ {_escape(speed, brackets=False)}")
        if left_time:
            meta.append(f"⏳ {_escape(left_time, brackets=False)}")
        if meta:
            lines.append("> " + " · ".join(meta))
        return "\n".join(lines)
    lines = [
        f"{prefix}🎬 影视名称：**{name}**",
        f"📊 下载进度：**{pct:.2f}%**",
        f"{bar} {pct_int}%",
    ]
    if size_line:
        lines.append(f"📦 已下载：{size_line}")
    if speed:
        lines.append(f"⚡ 下载速度：{_escape(speed, brackets=False)}")
    if left_time:
        lines.append(f"⏳ 剩余时间：{_escape(left_time, brackets=False)}")
    return "\n\n".join(lines)


MAX_DOWNLOADING_PER_CHUNK = 8
MAX_DOWNLOADING_CHUNK_BYTES = 2200


def _split_downloading_chunks(cards, separator):
    chunks = []
    current = []
    current_bytes = 0
    sep_bytes = len(separator.encode("utf-8"))
    for card in cards:
        card_bytes = len(card.encode("utf-8"))
        projected = current_bytes + (sep_bytes if current else 0) + card_bytes
        if current and (len(current) >= MAX_DOWNLOADING_PER_CHUNK or projected > MAX_DOWNLOADING_CHUNK_BYTES):
            chunks.append(separator.join(current))
            current = [card]
            current_bytes = card_bytes
        else:
            current.append(card)
            current_bytes = projected
    if current:
        chunks.append(separator.join(current))
    if len(chunks) > 1:
        total = len(chunks)
        chunks = [f"第 {idx}/{total} 段\n\n{part}" for idx, part in enumerate(chunks, 1)]
    return chunks


def render_downloading(title, text, tasks=None):
    """将 /downloading 列表排成带 🟦⬛ 进度条、已下载/总大小、速度与剩余时间的 QQ 原生 Markdown，多任务自动分段。"""
    if not _DOWNLOADING_TITLE.fullmatch(str(title or "").strip()):
        return None
    items = []
    if tasks:
        for task in tasks:
            pct = max(0.0, min(100.0, float(getattr(task, "progress", 0) or 0)))
            total = float(getattr(task, "selected_size", None) or getattr(task, "size", 0) or 0)
            size_line = f"{_format_bytes(total * pct / 100.0)} / {_format_bytes(total)}" if total > 0 else ""
            items.append({
                "name": _task_display_name(task),
                "progress": pct,
                "size_line": size_line,
                "speed": _format_speed(getattr(task, "dlspeed", None)),
                "left_time": str(getattr(task, "left_time", None) or "").strip(),
            })
    if not items:
        for raw_line in str(text or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            match = _DOWNLOADING_ROW.fullmatch(line)
            if not match:
                return None
            _, name, size_text, pct_text = match.groups()
            pct = max(0.0, min(100.0, float(pct_text)))
            total = _parse_size_bytes(size_text)
            size_line = (f"{_format_bytes(total * pct / 100.0)} / {_format_bytes(total)}"
                         if total is not None and total > 0 else _escape(size_text, brackets=False))
            items.append({
                "name": name,
                "progress": pct,
                "size_line": size_line,
                "speed": "",
                "left_time": "",
            })
    if not items:
        return None
    compact = len(items) > 3
    cards = [
        _format_downloading_card(item, index=None if len(items) == 1 else idx, compact=compact)
        for idx, item in enumerate(items, 1)
    ]
    separator = "\n\n" if compact else "\n\n***\n\n"
    chunks = _split_downloading_chunks(cards, separator)
    new_title = "📥 资源下载中" if len(items) == 1 else f"📥 资源下载中（共 {len(items)} 个）"
    return new_title, chunks


def _table_cell(value):
    text = _escape(value, brackets=False).replace("|", r"\|")
    return text or "-"


def render_sites(text, *, table=False):
    """将 /sites 站点列表排成 QQ 引用卡片（默认）或原生 Markdown 表格，保留真实 ID 并转换可点击行内指令。"""
    entries, footer = [], []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("|"):
            cells = [cell.strip().replace("\\|", "|").replace("<br>", " ")
                     for cell in re.split(r"(?<!\\)\|", line.strip("|"))]
            if cells and (cells[0] == "ID" or re.fullmatch(r":?-{3,}:?", cells[0])):
                continue
            if len(cells) >= 6 and cells[0].isdigit() and int(cells[0]) > 0:
                site_id, name, status, cookie, render_flag, domain = cells[:6]
                entries.append((site_id, name, status, cookie, render_flag, domain))
                continue
        match = _SITE_ROW.fullmatch(line)
        if match:
            site_id, name, rest = match.groups()
            fields = [part.strip() for part in rest.split("|") if part.strip()]
            status, cookie, render_flag, domain = "-", "-", "-", ""
            for field in fields:
                if field.startswith(("状态：", "状态:")):
                    status = field[3:].strip() or "-"
                elif field.startswith(("Cookie：", "Cookie:")):
                    cookie = field[7:].strip() or "-"
                elif field.startswith(("渲染：", "渲染:")):
                    render_flag = field[3:].strip() or "-"
                elif field.startswith(("域名：", "域名:")):
                    domain = field[3:].strip()
            entries.append((site_id, name, status, cookie, render_flag, domain))
            continue
        if line.startswith("当前操作："):
            footer.append("**" + _escape(line.replace("`", ""), brackets=False) + "**")
        elif has_inline_command_hints(line):
            footer.append(inline_command_links(line))
        else:
            footer.append(_escape(line.replace("`", ""), brackets=False))
    if not entries:
        return None
    tail = "\n".join(item for item in footer if item).strip()
    if table:
        table_rows = [
            f"| {_table_cell(site_id)} | {_table_cell(name)} | {_table_cell(status)} | {_table_cell(cookie)} | {_table_cell(domain)} |"
            for site_id, name, status, cookie, _render_flag, domain in entries
        ]
        body = "\n".join([
            "| ID | 站点 | 状态 | Cookie | 域名 |",
            "| --- | --- | --- | --- | --- |",
            *table_rows,
        ])
        return body + (f"\n\n{tail}" if tail else "")
    cards = []
    for site_id, name, status, cookie, render_flag, domain in entries:
        head = f"> **ID：{site_id}** · {_escape(name, brackets=False)}" + (f"（{_escape(domain, brackets=False)}）" if domain else "")
        meta = f"状态：{_escape(status, brackets=False)} · Cookie：{_escape(cookie, brackets=False)}"
        if render_flag and render_flag != "-":
            meta += f" · 渲染：{_escape(render_flag, brackets=False)}"
        cards.append(f"{head}\n> {meta}")
    return "\n\n".join(cards) + (f"\n\n***\n\n{tail}" if tail else "")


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
