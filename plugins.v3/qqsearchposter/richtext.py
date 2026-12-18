"""QQ 普通通知的纯文本转换。预检与投递共用，不取外部资源、不修改 Message。"""
from html.parser import HTMLParser
import re
from urllib.parse import quote, urlsplit

from . import _escape

LIMIT = 1500  # MoviePilot 3.3.6 QQ 渠道正文分段的 UTF-8 字节上限


def _size(text):
    return len(text.encode("utf-8"))


def _read(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _text(value):
    return "" if value is None else str(value).strip()


def _inline(value):
    safe = _text(value).replace("@", "@\u200b").replace("<", "＜").replace(">", "＞")
    return _escape(safe).replace("|", "｜")


def _safe_url(url):
    if not url or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        raise ValueError("invalid URL")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("unsupported URL")
    return quote(url, safe="/:?=&%+#@!$*,;~-._")


def _link(label, url):
    return f"[{label or _inline(url)}]({_safe_url(url)})"


def _image_size(attrs, src, message):
    """只用模板与消息中的信息，避免在预检或重试阶段请求外部图片。"""
    dims = [re.fullmatch(r"([1-9]\d{0,5})(?:px)?", _text(attrs.get(k)), re.I)
            for k in ("width", "height")]
    if all(dims):
        w, h = (int(m[1]) for m in dims)
        scale = min(512 / max(w, h), 1)
        return max(1, round(w * scale)), max(1, round(h * scale))
    if src in (_read(message, "poster"), _read(message, "season_poster")):
        return 320, 480
    if src in (_read(message, "backdrop"), _read(message, "image")):
        return 512, 288
    return 320, 480


def _pack(parts):
    chunks = []
    current = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if _size(part) > LIMIT:
            raise ValueError("oversized atomic block")
        candidate = current + "\n\n" + part if current else part
        if _size(candidate) > LIMIT:
            chunks.append(current)
            current = part
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _table(rows):
    """首行作为 Markdown 表头，分段时保持整行和分隔行配对。"""
    group = []
    width = 0
    for cells in rows:
        line = "| " + " | ".join(cells) + " |"
        if group and (width != len(cells) or _size("\n".join([*group, line])) > LIMIT):
            yield "\n".join(group)
            group = []
        if not group:
            width = len(cells)
            group = [line, "| " + " | ".join(["---"] * width) + " |"]
        else:
            group.append(line)
    if group:
        yield "\n".join(group)


def _fields(fields):
    pairs = []
    for field in fields:
        label, value = _read(field, "label"), _read(field, "value")
        if label is None or value is None:
            raise ValueError("unknown field")
        pairs.append((_inline(label), _inline(value), _read(field, "full_width", False)))
    # 连续短字段两两并排，独占字段和长值单独成行。
    i = 0
    while i < len(pairs):
        label, value, full = pairs[i]
        row = [label, value]
        i += 1
        if not full and i < len(pairs) and not pairs[i][2]:
            other = pairs[i][:2]
            if max(map(len, (*row, *other))) <= 16:
                row.extend(other)
                i += 1
        yield row


def _paragraph(heading, body, quoted=False):
    prefix = "> " if quoted else ""
    current = f"{prefix}**{_inline(heading)}**" if heading else ""
    for raw in body.splitlines():
        if not raw.strip():
            if current:
                yield current
                current = ""
            continue
        # 先切原文再转义，避免截断 Markdown 转义或多字节字符。
        while raw:
            end = min(len(raw), LIMIT)
            while _size(prefix + _inline(raw[:end])) > LIMIT:
                end //= 2
            line = prefix + _inline(raw[:end])
            raw = raw[end:]
            candidate = current + "\n" + line if current else line
            if _size(candidate) > LIMIT:
                yield current
                current = line
            else:
                current = candidate
    if current:
        yield current


def _structured(content, title):
    heading = _text(_read(content, "title"))
    if heading and not title:
        yield f"**{_inline(heading)}**"
    yield from _table(_fields(_read(content, "fields", []) or []))
    for link in _read(content, "links", []) or []:
        yield _link(_inline(_read(link, "label")), _read(link, "url"))
    for block in _read(content, "blocks", []) or []:
        label, text = _text(_read(block, "title")), _text(_read(block, "text"))
        if not label and not text:
            raise ValueError("empty or unknown block")
        yield from _paragraph(label, text, _read(block, "collapsed", False))
    yield from _paragraph("", _text(_read(content, "footer")))


def _code(value):
    """仅为完整安全的单行加反引号。代码中的路径、下划线和空格原样保留。"""
    if not value:
        return ""
    if any(c in value for c in ("`", "<", ">", "|")):
        return _inline(value)
    return "`" + value.replace("@", "@\u200b") + "`"


def _html_table(rows):
    """按模板还原网格。合并格仅在左上角放内容，其余位置留空。"""
    grid = []
    occupied_until = {}  # 列号 -> 该列可再次使用的首行
    width = 0
    for index, row in enumerate(rows):
        if not isinstance(row, list):
            raise ValueError("invalid row")
        cells = []
        for value, colspan, rowspan in row:
            while occupied_until.get(len(cells), 0) > index:
                cells.append("")
            start = len(cells)
            if start + colspan > 100:
                raise ValueError("table too wide")
            for col in range(start, start + colspan):
                if occupied_until.get(col, 0) > index:
                    raise ValueError("overlapping cells")
                occupied_until[col] = index + rowspan
                cells.append(value if col == start else "")
        width = max(width, len(cells))
        grid.append(cells)
    if width:
        yield from _table(row + [""] * (width - len(row)) for row in grid)


class _HTML(HTMLParser):
    """只接收已渲染的模板。装饰标签保留内容，不执行模板或下载图片。"""
    void = {"br", "hr", "img", "input"}
    inline = set("i em u ins mark sub sup span".split())
    sections = {"thead", "tbody", "tfoot"}
    tags = inline | sections | set(
        "p div b strong h1 h2 h3 h4 h5 h6 blockquote footer a ul ol li table tr td th "
        "s del strike code pre caption aside cite tg-spoiler details summary".split())

    def __init__(self, title, message):
        super().__init__()
        self.title = title
        self.message = message
        self.images = {}
        self.leading_heading = False
        self.stack = [("root", {}, [])]

    def handle_startendtag(self, tag, attrs):
        if tag in self.void:
            self.handle_starttag(tag, attrs)
        else:
            super().handle_startendtag(tag, attrs)

    def handle_starttag(self, tag, attrs):
        _, _, items = self.stack[-1]
        attrs = dict(attrs)
        if tag == "br":
            items.append("\n")
        elif tag == "hr":
            items.append("\n\n────────\n\n")
        elif tag == "input":
            if attrs.get("type") != "checkbox":
                raise ValueError("unsupported input")
            items.append("☑ " if "checked" in attrs else "☐ ")
        elif tag == "img":
            src = _text(attrs.get("src"))
            if not src:
                return
            url = _safe_url(src)
            if url not in self.images:
                w, h = _image_size(attrs, src, self.message)
                label = _inline(attrs.get("alt")) or "image"
                markdown = f"![{label} #{w}px #{h}px]({url})"
                self.images[url] = markdown
                items.append("\n\n" + markdown + "\n\n")
        elif tag not in self.tags or len(self.stack) >= 64:
            raise ValueError("unsupported HTML")
        else:
            if tag == "table":
                attrs.pop("_caption", None)
            if tag == "ol":
                attrs["number"] = int(attrs.get("start", 1))
            self.stack.append((tag, attrs, []))

    def handle_data(self, data):
        tag, _, items = self.stack[-1]
        if tag in ("code", "pre"):
            items.append(data)
        elif not data.strip():
            if tag not in self.sections | {"table", "tr", "ul", "ol"}:
                items.append(" ")
        elif tag in ("blockquote", "aside", "details", "p", "div", "footer", "root") and _size(data) > LIMIT - 16:
            # 长简介在原文上切段，避免切断转义符或给后续段落丢掉引用前缀。
            items.append("\n".join(_inline(data[i:i + 200]) for i in range(0, len(data), 200)))
        else:
            items.append((" " if data[0].isspace() else "") + _inline(data) +
                         (" " if data[-1].isspace() else ""))

    def handle_endtag(self, tag):
        if len(self.stack) < 2 or self.stack[-1][0] != tag:
            raise ValueError("unbalanced HTML")
        _, attrs, items = self.stack.pop()
        owner, owner_attrs, parent = self.stack[-1]
        if tag in self.sections:
            parent.extend(items)
            return
        if tag == "tr":
            parent.append(items)
            return
        if tag == "table":
            caption = attrs.get("_caption", "")
            pieces = list(_html_table(items))
            if caption:
                pieces.insert(0, f"**{caption}**")
            parent.append("\n\n" + "\n\n".join(pieces) + "\n\n")
            return
        text = "".join(items).strip()
        if tag == "caption" and owner == "table":
            owner_attrs["_caption"] = text
            return
        if tag in ("td", "th"):
            colspan = int(attrs.get("colspan", 1))
            rowspan = int(attrs.get("rowspan", 1))
            if not (1 <= colspan <= 100 and 1 <= rowspan <= 100):
                raise ValueError("invalid cell span")
            parent.append((" ".join(text.splitlines()), colspan, rowspan))
            return
        if not text:
            return
        if tag == "code" and owner == "pre":
            parent.append(text)
            return
        if tag in ("code", "pre"):
            lines = []
            for line in text.splitlines():
                # 留出引用前缀等空间，超长代码逐段关闭反引号。
                while _size(_code(line)) > LIMIT - 16:
                    lines.append(_code(line[:200]))
                    line = line[200:]
                lines.append(_code(line))
            text = "\n".join(lines)
            if tag == "pre":
                text = "\n\n" + text + "\n\n"
        elif tag in self.inline:
            pass
        elif tag in ("s", "del", "strike"):
            text = f"~~{text}~~"
        elif tag == "tg-spoiler":
            text = "〔剧透〕" + text
        elif tag in ("strong", "b", "summary"):
            text = f"**{text}**"
            if tag == "summary":
                text += "\n"
        elif tag == "a":
            text = _link(text, attrs.get("href"))
        elif tag == "li":
            prefix = "• "
            if owner == "ol":
                number = int(attrs.get("value", owner_attrs["number"]))
                prefix = f"{number}）"
                owner_attrs["number"] = number + 1
            text = prefix + text + "\n"
        else:
            if tag.startswith("h"):
                if owner == "root" and all(not item.strip() or item.strip() in self.images.values()
                                           for item in parent):
                    self.leading_heading = True
                text = f"**{text}**"
            elif tag in ("blockquote", "aside", "cite", "details"):
                text = "\n".join("> " + line for line in text.splitlines() if line.strip())
            text = "\n\n" + text + "\n\n"
        parent.append(text)

    def parts(self, source):
        if len(source) > 131072:
            raise ValueError("oversized HTML")
        self.feed(source)
        self.close()
        if len(self.stack) != 1 or self.rawdata:
            raise ValueError("incomplete HTML")
        parts = [p.strip() for p in re.split(r"\n\s*\n", "".join(self.stack[0][2])) if p.strip()]
        if self.title:
            heading = f"**{_inline(self.title)}**"
            if self.images and not self.leading_heading:
                # 无模板标题时沿用普通标题，前置图片仍排在它前面。
                index = 0
                while index < len(parts) and parts[index] in self.images.values():
                    index += 1
                if parts[index:index + 1] != [heading]:
                    parts.insert(index, heading)
            elif not self.images and self.leading_heading and parts[:1] == [heading]:
                parts.pop(0)
        for part in parts:
            if _size(part) <= LIMIT:
                yield part
            else:
                # 只在完整行间分段，避免截断链接和代码。
                yield from part.splitlines()


def render_notice(message, title, text):
    """返回来源、分段和模板已排版的图片 URL。没有图片时沿用宿主封面。"""
    if _text(title) != _text(_read(message, "title")) or _text(text) != _text(_read(message, "text")):
        return None
    content = _read(message, "rich_content")
    images = ()
    if content is not None:
        mode = "结构化通知"
        chunks = _pack(_structured(content, title))
    elif _read(message, "rich_message_format") == "html" and _read(message, "rich_message"):
        mode = "HTML"
        parser = _HTML(title, message)
        chunks = _pack(parser.parts(_read(message, "rich_message")))
        images = tuple(parser.images)
    else:
        return None
    return (mode, chunks, images) if chunks else None
