"""在公开 HTML 中定位交件关键词。默认仅查正文，不摘录周边段落或执行脚本。"""
import argparse
import gzip
import hashlib
import html
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import zlib

LIMIT = 16 * 1024 * 1024


class Page(HTMLParser):
    def __init__(self, embedded=False):
        super().__init__(convert_charrefs=True)
        self.embedded = embedded
        self.content = []
        self.scripts = []
        self.section = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.section = tag

    def handle_endtag(self, tag):
        if tag == self.section:
            self.section = None

    def handle_data(self, data):
        if self.section == "script" and self.embedded:
            self.scripts.append(data)
        elif self.section is None:
            self.content.append(data)


def inspect(path, terms, *, embedded=False):
    if not path.is_file() or path.is_symlink():
        raise ValueError("需要本地公开网页文件")
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("响应大于 16 MiB")
    compressed = raw.startswith(b"\x1f\x8b")
    if compressed:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as source:
            body = source.read(LIMIT + 1)
    else:
        body = raw
    if len(body) > LIMIT:
        raise ValueError("解压后的页面大于 16 MiB")
    enc = "utf-8-sig"
    try:
        text = body.decode(enc)
    except UnicodeDecodeError:
        enc = "gb18030"
        text = body.decode(enc)
    page = Page(embedded)
    page.feed(text)
    page.close()
    sources = [("page_text", " ".join(page.content))]
    if embedded:
        scripts = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)),
                         " ".join(page.scripts))
        sources.append(("embedded_hints", html.unescape(re.sub(r"<[^<>]{1,500}>", " ", scripts))))
    out = dict(sha256=hashlib.sha256(raw).hexdigest(), gzip=compressed,
               bytes=len(raw), decoded_bytes=len(body), encoding=enc, embedded_hints={})
    for key, data in sources:
        clean = re.sub(r"\s+", "", data)
        matches = {}
        for term in terms:
            needle = re.sub(r"\s+", "", term)
            if not needle:
                raise ValueError("关键词不能为空")
            if needle in clean:
                matches[term] = needle
        out[key] = matches
    return out


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--embedded", action="store_true", help="同时定位正文缺少的交付字段")
    cli.add_argument("path", type=Path)
    cli.add_argument("keywords", nargs="+")
    args = cli.parse_args()
    try:
        result = inspect(args.path, args.keywords, embedded=args.embedded)
    except (OSError, EOFError, ValueError, zlib.error) as err:
        cli.error(str(err))
    print(json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8", "replace").decode())
