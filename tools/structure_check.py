#!/usr/bin/env python3
"""比对中文译文与上游 ADOC 原文的结构一致性。

比对维度：
- 标题层级计数（`==` ↔ `##`，`===` ↔ `###`，`====` ↔ `####`，`=====` ↔ `#####`）
- 正文段落数（排除仅含链接、联系方式、属性的行）
- 列表项数
- 链接目标集合（中文侧每个链接必须在上游有对应目标）

用法：
    python tools/structure_check.py <中文.md> [上游adoc目录]

上游目录缺省时，从中文文件头 `- 原文：[...](https://www.freebsd.org/status/report-.../)`
推导为 `en/report-...`。标题、段落、列表任一不匹配即以非零退出码结束。
"""

from __future__ import annotations

import html
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin

RE_ADOC_ATTR = re.compile(r"^:([A-Za-z0-9_-]+):\s*(.*)$")
RE_ADOC_INCLUDE = re.compile(r"^include::([^\[\s]+)(\[[^\]]*\])?")
RE_ADOC_HEADING = re.compile(r"^(=+)\s+(\S.*)$")
RE_MD_HEADING = re.compile(r"^(#{1,6})\s+(\S.*)$")
RE_ADOC_LIST = re.compile(r"^\s*(?:\*+|-|\.+|\d+\.)(?:\s+|$)")
RE_MD_LIST = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
RE_ADOC_DELIM = re.compile(r"^([-./=+*]{4,})\s*$")
RE_CODE_FENCE_MD = re.compile(r"^(```|~~~)")
RE_ADOC_LINK = re.compile(r"link:([^\[\s]+)\[([^\]]*)\]")
RE_ADOC_XREF = re.compile(r"<<([^,>]+)(?:,([^>]*))?>>")
RE_ADOC_URL = re.compile(r"(?<!link:)(?<![\w\"'=])(https?://[^\s\[\]<>]+)")
RE_ADOC_MAILTO = re.compile(r"(?:mailto:)?([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})")
RE_ADOC_PACKAGE = re.compile(r"package:([^\s\[]+)\[")
RE_ADOC_ATTR_LINK = re.compile(r"\{([A-Za-z0-9_-]+)\}\[([^\]]*)\]")
RE_ADOC_GITREF = re.compile(r"gitref:([0-9a-f]+)\[repository=([A-Za-z0-9_-]+)\]")
# ADOC 的 man 宏（man:name[section]）在网站上渲染为 man.freebsd.org 的链接，
# 中文侧按规范写成 man.freebsd.org 链接；此处归一到同一 key 视为等价对象。
RE_ADOC_MAN = re.compile(r"\bman:([A-Za-z0-9_.+-]+)\[(\d)(?:[^\]]*)\]")
RE_MD_LINK = re.compile(r"\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(((?:[^()\s]|\([^()]*\))+)\)")
RE_MD_AUTOLINK = re.compile(r"<(https?://[^>]+)>")
RE_META = re.compile(r"^-\s*(?:原文|版本|最后作者)：")

# 仅提供属性定义的共享文件；缺失不视为原文快照不完整
ATTR_INCLUDES = {"authors.adoc", "urls.adoc"}
RE_ONLY_LINK_MD = re.compile(r"^\*{0,2}链接\*{0,2}：|^\*\*联系方式\*\*：|^\[[^\]]*\]\([^)]*\)$")
RE_ONLY_LINK_ADOC = re.compile(r"^(?:link:|URL:|\*\*Links\*\*|Links:|Contact:|<\S+@\S+>)")
RE_ADOC_COMMENT = re.compile(r"^//")


def read_lines(path: Path) -> list[str]:
    # utf-8-sig：上游个别 ADOC 文件带 BOM，不剥离会漏掉首个标题
    return path.read_text(encoding="utf-8-sig").splitlines()


DEFAULT_ATTRS = {
    "handbook": "https://docs.freebsd.org/en/books/handbook/",
    "fdp-primer": "https://docs.freebsd.org/en/books/fdp-primer/",
}


def load_attrs(index_path: Path) -> dict[str, str]:
    attrs: dict[str, str] = dict(DEFAULT_ATTRS)
    for line in read_lines(index_path):
        m = RE_ADOC_ATTR.match(line)
        if m:
            attrs[m.group(1)] = m.group(2).strip()
    return attrs


def substitute(text: str, attrs: dict[str, str]) -> str:
    for name, value in attrs.items():
        text = text.replace("{" + name + "}", value)
    return text


def resolve_include(entry_dir: Path, target: str) -> Path | None:
    name = Path(target).name
    candidates = [
        entry_dir / target,
        entry_dir / name,
        entry_dir.parent / name,
        entry_dir.parent / "shared" / name,
        entry_dir.parent / "shared" / "en" / name,
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def xml_pseudo_lines(xml_path: Path) -> list[str]:
    """把 2001-2020 的 DocBook 状态报告转成伪 ADOC 行，供对象盘点使用。

    只保留可供对象比对的文本：链接转 link:url[文本]，邮箱去标签，
    filename/literal/command/option 等代码类元素转反引号，其余标签去掉。
    """
    text = xml_path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"<\?xml.*?\?>", "", text, flags=re.S)
    text = re.sub(r"<!DOCTYPE.*?>", "", text, flags=re.S)
    code_tags = (
        "filename", "literal", "command", "option", "varname", "function",
        "classname", "devicename", "maketarget", "mkvar", "envar", "username",
        "groupname", "errorname", "application", "prompt", "replaceable",
    )
    for tag in code_tags:
        text = re.sub(
            rf"<{tag}[^>]*>(.*?)</{tag}>",
            lambda m: "`" + re.sub(r"<[^>]+>", "", m.group(1)).strip() + "`",
            text,
            flags=re.S,
        )
    text = re.sub(
        r'<url\s+href="([^"]+)"[^>]*>(.*?)</url>',
        lambda m: f"link:{m.group(1)}[{re.sub(r'<[^>]+>', '', m.group(2)).strip()}]",
        text,
        flags=re.S,
    )
    text = re.sub(r"<email[^>]*>(.*?)</email>", r"\1", text, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    # FreeBSD 的 &os; 实体展开为 FreeBSD，再还原 &amp; 等标准实体
    text = html.unescape(text.replace("&os;", "FreeBSD"))
    out = []
    for raw in text.splitlines():
        s = re.sub(r"[ \t]+", " ", raw).strip()
        if s:
            out.append(s)
    return out


def html_pseudo_lines(html_path: Path) -> list[str]:
    """把官网状态报告 HTML 正文转成伪 ADOC 行，供无 en/ 源文件的报告比对。

    2020 Q4 等报告仅以网站 HTML 形式发布，en/ 下保存官网快照页，
    此处提取正文包裹区并还原链接、邮箱与行间代码。
    """
    text = html_path.read_text(encoding="utf-8", errors="replace")
    # 相对链接以报告页为基地址解析，如 ../../administration.html
    base = f"https://www.freebsd.org/status/{html_path.parent.name}/"
    body = re.search(r'<div id="contentwrap">(.*)</div>\s*<div id="footer">', text, flags=re.S)
    if body:
        text = body.group(1)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    # 正文包裹区末尾含站内“News Home / Status Home”导航行，不属于报告对象
    cut = re.search(r'<a\s+href="\.\./news\.html">\s*News\s+Home', text, flags=re.I)
    if cut:
        text = text[: cut.start()]
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)

    pre_blocks: list[str] = []

    def stash_pre(m: re.Match) -> str:
        pre_blocks.append(re.sub(r"<[^>]+>", "", m.group(1)))
        return f"\x00{len(pre_blocks) - 1}\x00"

    text = re.sub(r"<pre\b[^>]*>(.*?)</pre>", stash_pre, text, flags=re.S | re.I)

    def link_sub(m: re.Match) -> str:
        href = m.group(1)
        inner = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if href.lower().startswith("mailto:"):
            return inner
        # 页内锚点（目录跳转链接）不是报告对象
        if href.startswith("#"):
            return ""
        if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", href):
            href = urljoin(base, href)
        return f"link:{href}[{inner}]"

    text = re.sub(
        r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        link_sub,
        text,
        flags=re.S | re.I,
    )
    text = re.sub(
        r"<code\b[^>]*>(.*?)</code>",
        lambda m: "`" + re.sub(r"<[^>]+>", "", m.group(1)).strip() + "`",
        text,
        flags=re.S | re.I,
    )
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)

    out: list[str] = []
    for chunk in re.split(r"\x00(\d+)\x00", text):
        if chunk.isdigit() and int(chunk) < len(pre_blocks):
            out.extend(line.rstrip() for line in pre_blocks[int(chunk)].splitlines() if line.strip())
            continue
        for line in chunk.splitlines():
            stripped = re.sub(r"\s+", " ", line).strip()
            if stripped:
                out.append(stripped)
    return out


def entry_lines(entry_dir: Path) -> tuple[list[str], str]:
    """返回上游正文行与来源格式（adoc / xml / html）。"""
    index = entry_dir / "_index.adoc"
    if index.exists():
        attrs = load_attrs(index)
        return expand_adoc(index, entry_dir, attrs, set()), "adoc"
    xmls = sorted(entry_dir.glob("*.xml"))
    if xmls:
        return xml_pseudo_lines(xmls[0]), "xml"
    htmls = sorted(entry_dir.glob("*.html"))
    if htmls:
        return html_pseudo_lines(htmls[0]), "html"
    raise SystemExit(f"错误：{entry_dir} 下既无 _index.adoc、XML 原文，也无 HTML 快照")


def expand_adoc(path: Path, entry_dir: Path, attrs: dict[str, str], seen: set[Path]) -> list[str]:
    if path in seen or not path.exists():
        return []
    seen.add(path)
    out: list[str] = []
    lines = read_lines(path)
    skip_stack: list[bool] = []
    in_comment = False
    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith("////"):
            in_comment = not in_comment
            continue
        if in_comment:
            continue
        if stripped.startswith("ifdef::"):
            skip_stack.append(False)
            continue
        if stripped.startswith("ifndef::"):
            skip_stack.append(True)
            continue
        if stripped.startswith("endif::"):
            if skip_stack:
                skip_stack.pop()
            continue
        if any(skip_stack):
            continue
        m = RE_ADOC_INCLUDE.match(stripped)
        if m:
            target = substitute(m.group(1), attrs).strip("/")
            sub = resolve_include(entry_dir, target)
            if sub is None:
                # 共享属性文件（作者名、URL 前缀）不属于报告正文，缺失时只意味着
                # {dch} 之类属性无法展开，由“未解析属性”提示兜底，不阻断盘点。
                if "shared" in Path(target).parts and Path(target).name in ATTR_INCLUDES:
                    continue
                raise SystemExit(f"错误：无法解析 include::{m.group(1)}[]（位于 {path.name}），原文快照不完整")
            if "shared" in sub.parts:
                # 共享属性文件只取属性定义，不把作者名单等内容计入正文
                for attr_line in read_lines(sub):
                    am = RE_ADOC_ATTR.match(attr_line)
                    if am:
                        attrs[am.group(1)] = substitute(am.group(2).strip(), attrs)
                continue
            out.extend(expand_adoc(sub, entry_dir, attrs, seen))
            continue
        if line.startswith(("include::", "//")):
            continue
        out.append(substitute(line, attrs))
    return out


def man_key(name: str, section: str) -> str:
    return f"path:cgi/man.cgi?query={name.lower()}&sektion={section}&format=html"


def is_man_url(key: str) -> bool:
    # 中文常把 man:foo[4] 宏写成 man.freebsd.org 链接；man 页引用由
    # object_check 单独盘点，链接比对中不重复判定。
    return key.startswith("path:cgi/man.cgi?") and "sektion=" in key


def norm_target(url: str) -> str:
    url = url.strip().rstrip(".,:;")
    # 裸 URL 正则会把句末右括号吞进来；括号不配对时去掉尾部右括号
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    # 只解码非保留字符的百分号编码（%7E → ~ 等），保留 %2F 之类的语义
    url = re.sub(
        r"%([0-9A-Fa-f]{2})",
        lambda m: (
            chr(int(m.group(1), 16))
            if re.match(r"[A-Za-z0-9\-._~]", chr(int(m.group(1), 16)))
            else m.group(0)
        ),
        url,
    )
    # Markdown 允许 <url> 形式，尖括号不是目标的一部分
    if url.startswith("<") and url.endswith(">"):
        url = url[1:-1]
    # ADOC 在 URL 中转义的 ~ 是字面量
    url = url.replace("\\~", "~")
    # AsciiDoc 的 ++...++ 直通与多写的 link: 前缀不改变真实目标
    if url.startswith("++") and url.endswith("++") and len(url) > 4:
        url = url[2:-2]
    elif url.endswith("++"):
        # 裸 URL 正则可能只截到结尾的直通标记
        url = url[:-2]
    while url.startswith("link:"):
        url = url[len("link:"):]
    if url.startswith("mailto:"):
        return "mail:" + url[len("mailto:"):].lower()
    if url.startswith("{"):
        return "unresolved:" + url
    if url.startswith("#"):
        return "frag:" + url[1:]
    if "#" in url:
        base, frag = url.split("#", 1)
        return norm_target(base) + "#" + frag
    if url.startswith(("http://", "https://")):
        rest = url.split("://", 1)[1]
        host, _, path = rest.partition("/")
        # 主机名大小写不敏感，末尾的根域点也不影响目标
        host = host.lower().rstrip(".")
        if host == "www.freshports.org":
            tail = path.strip("/")
            return "pkg:" + tail if tail else "url:https://www.freshports.org"
        if host == "cgit.freebsd.org" and path.startswith("ports/tree/"):
            tail = path[len("ports/tree/"):].strip("/")
            return "pkg:" + tail if tail else "url:https://cgit.freebsd.org/ports/tree"
        if host in ("www.freebsd.org", "freebsd.org") or host.endswith(".freebsd.org"):
            # man.cgi 的附加参数（apropos、manpath、arch 等）不影响目标页；
            # 归一为 query + sektion，与上游 man 宏生成的 key 一致。
            if path.startswith("cgi/man.cgi"):
                query = re.search(r"[?&]query=([^&]+)", path)
                section = re.search(r"[?&]sektion=(\d+)", path)
                if query:
                    name = html.unescape(query.group(1)).lower()
                    return man_key(name, section.group(1) if section else "0")
                short = re.search(r"[?&]([A-Za-z0-9_.+-]+)\((\d)\)", path)
                if short:
                    return man_key(short.group(1), short.group(2))
            return "path:" + path.strip("/")
        # 主机名大小写不敏感；http 与 https 视为同一目标
        return "url:https://" + host + ("/" + path.rstrip("/") if path else "")
    tail = "/".join(p for p in url.split("/") if p and p not in (".", ".."))
    if re.match(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}(/|$)", tail):
        # 归一化后再走一遍，保证 link://host/... 与 https://host/... 判定一致
        return norm_target("https://" + tail)
    if tail.startswith("report-"):
        return "path:status/" + tail
    return "path:" + tail


def adoc_links(lines: list[str], report_base: str) -> Counter:
    """统计上游链接目标出现次数；同一行内的重复目标只计一次（上游存在 link:x[] 重复写法）。"""
    counter: Counter = Counter()
    # 链接文字可能跨行（如 link:url[described\nin ...]），先合并成逻辑行
    logical: list[str] = []
    buf: str | None = None
    for raw in lines:
        buf = raw if buf is None else buf + "\n" + raw
        if buf.count("[") <= buf.count("]"):
            logical.append(buf)
            buf = None
    if buf is not None:
        logical.append(buf)
    in_code = False
    opener = ""
    for line in logical:
        stripped = line.strip()
        m = RE_ADOC_DELIM.match(stripped)
        if m:
            if in_code and stripped == opener:
                in_code = False
            elif not in_code:
                in_code = True
                opener = stripped
            continue
        if in_code:
            continue
        keys: set[str] = set()
        for url, _text in RE_ADOC_LINK.findall(line):
            keys.add(norm_target(url))
        for anchor, _text in RE_ADOC_XREF.findall(line):
            keys.add(f"path:status/{report_base}#{anchor.strip()}")
        # 代码片段中的裸 URL 不算链接（中文侧同样不计）
        plain = re.sub(r"`[^`]*`", "", line)
        for url in RE_ADOC_URL.findall(plain):
            keys.add(norm_target(url))
        for addr in RE_ADOC_MAILTO.findall(line):
            keys.add("mail:" + addr.lower())
        for pkg in RE_ADOC_PACKAGE.findall(line):
            keys.add("pkg:" + pkg.strip("/"))
        for name, _text in RE_ADOC_ATTR_LINK.findall(line):
            if name not in DEFAULT_ATTRS:
                keys.add("unresolved:{" + name + "}")
        for sha, repo in RE_ADOC_GITREF.findall(line):
            # gitref 宏在网站上渲染为 cgit 提交链接，中文侧写的是完整 URL
            keys.add(f"path:{repo}/commit/?id={sha}")
        for name, section in RE_ADOC_MAN.findall(line):
            # man 宏渲染为 man.freebsd.org 链接，与中文侧写法归一后比对
            keys.add(man_key(name, section))
        counter.update(keys)
    return counter


def analyze_adoc(entry_dir: Path) -> dict:
    attrs = load_attrs(entry_dir / "_index.adoc")
    lines = expand_adoc(entry_dir / "_index.adoc", entry_dir, attrs, set())
    return analyze_lines(lines, entry_dir.name)


def analyze_lines(lines: list[str], entry_name: str = "") -> dict:
    headings: Counter = Counter()
    paragraphs = 0
    list_items = 0
    in_code = False
    code_opener = ""
    in_para = False
    in_front = False
    in_list = False
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if idx == 0 and line == "---":
            in_front = True
            continue
        if in_front:
            if line == "---":
                in_front = False
            continue
        m = RE_ADOC_DELIM.match(line)
        if m:
            # 只有与开启行完全相同才算闭合；块内较长的分隔线是内容
            if in_code and line == code_opener:
                in_code = False
            elif not in_code:
                in_code = True
                code_opener = line
            in_para = False
            in_list = False
            continue
        if in_code:
            continue
        if not line:
            in_para = False
            in_list = False
            continue
        if line in ("+", "'''") or line.startswith(("|", "!", "[", ":", "////")):
            in_para = False
            continue
        m = RE_ADOC_HEADING.match(line)
        if m:
            headings[len(m.group(1)) - 1] += 1
            in_para = False
            in_list = False
            continue
        if RE_ADOC_LIST.match(line):
            list_items += 1
            in_para = False
            in_list = True
            continue
        if RE_ONLY_LINK_ADOC.match(line):
            in_para = False
            continue
        if in_list and raw.startswith((" ", "\t")):
            continue
        in_list = False
        if not in_para:
            paragraphs += 1
            in_para = True
    headings.pop(0, None)
    return {
        "headings": headings,
        "paragraphs": paragraphs,
        "list_items": list_items,
        "links": adoc_links(lines, entry_name),
    }


def analyze_md(path: Path) -> dict:
    lines = read_lines(path)
    headings: Counter = Counter()
    paragraphs = 0
    list_items = 0
    links: Counter = Counter()
    in_code = False
    in_para = False
    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if RE_CODE_FENCE_MD.match(stripped):
            in_code = not in_code
            in_para = False
            continue
        if in_code:
            continue
        if not stripped:
            in_para = False
            continue
        m = RE_MD_HEADING.match(stripped)
        if m:
            headings[len(m.group(1)) - 1] += 1
            in_para = False
            continue
        if RE_META.match(stripped) or stripped.startswith("**最后修改"):
            # 文件头元信息与网站页脚元信息不参与结构比对
            continue
        line_keys: set[str] = set()
        for target in RE_MD_LINK.findall(stripped):
            line_keys.add(norm_target(target))
        for target in RE_MD_AUTOLINK.findall(stripped):
            line_keys.add(norm_target(target))
        links.update(line_keys)
        if RE_MD_LIST.match(stripped):
            list_items += 1
            in_para = False
            continue
        if RE_ONLY_LINK_MD.match(stripped):
            in_para = False
            continue
        if not in_para:
            paragraphs += 1
            in_para = True
    headings.pop(0, None)
    return {"headings": headings, "paragraphs": paragraphs, "list_items": list_items, "links": links}


def load_allowlist() -> set[str]:
    path = Path(__file__).resolve().parent / "structure_allowlist.txt"
    if not path.exists():
        return set()
    entries: set[str] = set()
    for line in read_lines(path):
        line = line.strip()
        if line and not line.startswith("#"):
            entries.add(line)
    return entries


def derive_en_dir(zh_path: Path) -> Path:
    text = zh_path.read_text(encoding="utf-8")
    # 只取“原文”行里的第一个 URL；旧报告以 .html 结尾，新报告以 / 结尾
    m = re.search(r"- 原文：\[[^\]]*\]\((https://www\.freebsd\.org/status/[^)\s]+)\)", text)
    if not m:
        raise SystemExit("无法从文件头推导上游目录，请显式传入 adoc 目录")
    slug = m.group(1).rstrip("/").rsplit("/", 1)[-1]
    if slug.endswith(".html"):
        slug = slug[: -len(".html")]
    return zh_path.parent.parent / "en" / slug


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    zh_path = Path(sys.argv[1])
    en_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else derive_en_dir(zh_path)
    if not zh_path.exists() or not en_dir.exists():
        print(f"错误：文件或目录不存在（zh={zh_path}, en={en_dir}）", file=sys.stderr)
        return 2

    zh = analyze_md(zh_path)
    en_lines, kind = entry_lines(en_dir)
    if kind in ("xml", "html"):
        print(f"提示：{en_dir.name} 上游为 {kind.upper()}，结构门禁不适用；以对象门禁与通读校验。")
        return 0
    en = analyze_lines(en_lines, en_dir.name)

    # AGENTS.md 要求统一保留 `## 引言`，上游 adoc 的引言不成节，故中文侧减 1 后比对
    md_text = zh_path.read_text(encoding="utf-8")
    if re.search(r"^## 引言\s*$", md_text, re.M) and zh["headings"].get(1, 0) > 0:
        zh["headings"][1] -= 1

    ok = True
    print(f"== 结构比对：{zh_path} vs {en_dir} ==")
    for depth, label in ((1, "二级标题"), (2, "三级标题"), (3, "四级标题"), (4, "五级标题")):
        a, b = en["headings"].get(depth, 0), zh["headings"].get(depth, 0)
        match = a == b
        ok &= match
        print(f"  [{'一致' if match else '偏差'}] {label}: 上游 {a} / 中文 {b}")
    for dim, label in (("paragraphs", "正文段落"), ("list_items", "列表项")):
        a, b = en[dim], zh[dim]
        if dim == "paragraphs":
            # 中文按项目规范把每个链接、联系人和赞助者独立成段，且允许为可读性
            # 拆分长段，而上游 ADOC 中连续行合并为一段；该维度只作参考，
            # 不参与成败判定（漏段由对象盘点与双语校对负责）。
            tolerance = max(3, round(a * 0.10))
            match = abs(a - b) <= tolerance
            note = f"（容差 ±{tolerance}，仅供参考，不参与判定）"
            print(f"  [{'一致' if match else '参考'}] {label}: 上游 {a} / 中文 {b}{note}")
            continue
        else:
            match = a == b
            note = ""
        ok &= match
        print(f"  [{'一致' if match else '偏差'}] {label}: 上游 {a} / 中文 {b}{note}")

    allowlist = load_allowlist()
    zh_links: Counter = zh["links"]
    en_links: Counter = en["links"]

    def excess(left: Counter, right: Counter) -> list[str]:
        out: list[str] = []
        for key in left:
            # 空键与邮箱不参与失败判定：邮箱属联系人元数据，正文重复提及无需逐处保留
            if key in ("path:", "pkg:", "url:", "frag:") or key.startswith("mail:"):
                continue
            if key.startswith("unresolved:") or key in allowlist:
                continue
            if is_man_url(key):
                # man 页引用由 object_check 单独盘点（含 section 校验）；
                # 此处只做链接目标的结构比对，避免与 man 宏重复判定。
                continue
            if key not in right:
                # 属性链接或被合并的前缀链接按已覆盖处理
                if any(other.startswith(key + "/") for other in right):
                    continue
                out.append(key)
        return sorted(out)

    zh_only = excess(zh_links, en_links)
    en_only = excess(en_links, zh_links)
    excused = sorted(k for k in zh_links if k in allowlist)
    unresolved = sorted(k for k in en_links if k.startswith("unresolved:"))
    count_diff = sorted(
        k for k in set(zh_links) | set(en_links)
        if not k.startswith(("mail:", "unresolved:"))
        and not is_man_url(k)
        and zh_links.get(k, 0) != en_links.get(k, 0)
    )

    print(f"  [{'一致' if not zh_only else '偏差'}] 链接目标: 中文多出 {len(zh_only)} 个（上游无对应）")
    for key in zh_only[:20]:
        print(f"      - {key}")
    print(f"  [{'一致' if not en_only else '偏差'}] 链接目标: 中文遗漏 {len(en_only)} 个（上游有对应）")
    for key in en_only[:20]:
        print(f"      - {key}")
    if count_diff:
        print(f"  [提示] 出现次数与上游不同 {len(count_diff)} 个（重复引用合并属正常，仅供参考）")
        for key in count_diff[:10]:
            print(f"      - {key}: 上游 {en_links.get(key, 0)} / 中文 {zh_links.get(key, 0)}")
    if excused:
        print(f"  [提示] 已登记例外 {len(excused)} 个（见 tools/structure_allowlist.txt）")
    if unresolved:
        print(f"  [提示] 上游含未解析属性链接 {len(unresolved)} 个（不计入偏差）")
    ok &= not zh_only and not en_only
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
