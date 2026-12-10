# -*- coding: utf-8 -*-
"""cjdoc.py — 成均文稿格式 cj-doc/1 的解析、校验与平台化。

单一实现：平台的导入器与 规范/tools/validate_cjdoc.py 共用本模块。
只依赖标准库，便于在 PyInstaller 打包内外同样运行。
"""
import base64
import difflib
import html
import io
import json
import re
import zipfile
from pathlib import Path

FORMAT_VERSION = "cj-doc/1"
ENTITY_CLASSES = {"person", "place", "title", "time"}
LAYER_SIGILS = {"!原注": ("zl", "原注"), "!討論": ("yi", "討論"),
                "!按": ("qu", "按"), "!考證": ("an", "考證")}
RESERVED_SECTIONS = {"實體": "entity", "实体": "entity", "注": "note", "註": "note"}
KNOWN_META = {"format", "title", "collection", "base_title", "base_edition",
              "base_pages", "chars", "lang"}
IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml"}
SOURCE_NAMES = ("底本.txt", "source.txt")

ENTITY_RE = re.compile(r"\[\[([^\[\]]+?)\]\]")
GLYPH_RE = re.compile(r"!g\[([^\]]*)\]\(([^)]+)\)")
NOTE_REF_RE = re.compile(r"\[\^([A-Za-z0-9_-]+)\]")
NOTE_DEF_RE = re.compile(r"^\[\^([A-Za-z0-9_-]+)\]:\s*(.*)$")
HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)

MAX_FOLDER_DEPTH = 3


class CJDocError(Exception):
    pass


class Doc:
    def __init__(self, filename=""):
        self.filename = filename
        self.meta = {}
        self.blocks = []          # {kind, text, line, level?}
        self.entities = {}        # key -> dict
        self.notes = {}           # id -> dict
        self.entity_refs = []     # (key, line, surface)
        self.note_refs = []       # (id, line)
        self.images = []          # (path, line)
        self.errors = []
        self.warnings = []

    def err(self, code, line, msg):
        self.errors.append({"code": code, "line": line, "msg": msg})

    def warn(self, code, line, msg):
        self.warnings.append({"code": code, "line": line, "msg": msg})


# ── 载入 ────────────────────────────────────────────────
def parse_package(data, filename):
    """返回 (md 文本, assets: {相对路径: 字节}, 底本文本或 None)"""
    lower = (filename or "").lower()
    if lower.endswith((".cjdoc", ".zip")):
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise CJDocError("文件不是有效的 zip / .cjdoc 包")
        names = zf.namelist()
        md_candidates = ["doc.cj.md"] if "doc.cj.md" in names else \
            [n for n in names if n.endswith(".md") and not n.startswith("__MACOSX")]
        if not md_candidates:
            raise CJDocError("包里找不到 doc.cj.md")
        md = zf.read(md_candidates[0]).decode("utf-8-sig")
        assets = {}
        for n in names:
            if n.endswith("/") or n.startswith("__MACOSX"):
                continue
            if n == md_candidates[0]:
                continue
            assets[n] = zf.read(n)
        source = None
        for s in SOURCE_NAMES:
            if s in assets:
                source = assets[s].decode("utf-8-sig", errors="replace")
                break
        assets = {k: v for k, v in assets.items() if Path(k).suffix.lower() in IMG_EXT}
        return md, assets, source

    if lower.endswith((".md", ".txt", ".markdown")):
        return data.decode("utf-8-sig"), {}, None
    raise CJDocError("只接受 .cjdoc / .zip / .md 文件")


# ── 解析 ────────────────────────────────────────────────
def parse_markdown(text, doc):
    if not text.startswith("---"):
        doc.err("E1", 1, "文件必须以 --- 包围的元信息块开头")
        body, first = text, 1
    else:
        lines = text.split("\n")
        try:
            end = lines.index("---", 1)
        except ValueError:
            doc.err("E1", 1, "元信息块没有闭合的 ---")
            body, first = text, 1
        else:
            for raw in lines[1:end]:
                if not raw.strip():
                    continue
                if ":" not in raw:
                    doc.err("E1", 2, f"元信息行格式应为「键: 值」：{raw}")
                    continue
                k, v = raw.split(":", 1)
                k, v = k.strip(), v.strip()
                doc.meta[k] = v
                if k not in KNOWN_META:
                    doc.warn("W4", 2, f"未知元信息键：{k}（已忽略）")
            body, first = "\n".join(lines[end + 1:]), end + 2

    lines = body.split("\n")
    section = None
    cur_note = None
    i = 0
    while i < len(lines):
        line = lines[i]
        lineno = first + i
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        if line.startswith("\\"):
            doc.blocks.append({"kind": "para", "text": line[1:], "line": lineno})
            cur_note = None
            i += 1
            continue

        m = HEADING_RE.match(line)
        if m:
            level = len(m.group(1))
            title = m.group(2).strip()
            if title in RESERVED_SECTIONS:
                section = RESERVED_SECTIONS[title]
                cur_note = None
                i += 1
                continue
            if level > 3:
                doc.err("E2", lineno, "标题最多三级（###）")
            doc.blocks.append({"kind": "heading", "level": level, "text": title, "line": lineno})
            section = None
            cur_note = None
            i += 1
            continue

        if stripped == "---":
            doc.blocks.append({"kind": "hr", "text": "", "line": lineno})
            i += 1
            continue

        if section == "entity":
            _parse_entity_line(doc, line, lineno)
            i += 1
            continue

        if section == "note":
            m = NOTE_DEF_RE.match(line)
            if m:
                nid, head = m.group(1), m.group(2).strip()
                term, gloss = head, ""
                g = re.match(r"^(.*?)⟪(.*?)⟫\s*$", head)
                if g:
                    term, gloss = g.group(1).strip(), g.group(2).strip()
                if nid in doc.notes:
                    doc.err("E5", lineno, f"注号重复：{nid}")
                doc.notes[nid] = {"head": head, "term": term, "gloss": gloss,
                                  "items": [], "line": lineno}
                cur_note = nid
                i += 1
                continue
            if cur_note is None:
                doc.err("E5", lineno, "注体出现在任何注定义之前（缺 [^id]: 词头）")
                i += 1
                continue
            item = _parse_note_item(line, lineno, doc)
            if item is not None:
                doc.notes[cur_note]["items"].append(item)
            i += 1
            continue

        if line.startswith(">"):
            doc.blocks.append({"kind": "quote", "text": line[1:].lstrip(), "line": lineno})
            i += 1
            continue

        if re.match(r"^-\s+", line):
            doc.blocks.append({"kind": "list", "text": re.sub(r"^-\s+", "", line), "line": lineno})
            i += 1
            continue

        doc.blocks.append({"kind": "para", "text": line, "line": lineno})
        i += 1
    return doc


def _parse_entity_line(doc, line, lineno):
    if "|" not in line:
        doc.err("E4", lineno, "实体行必须用 | 分隔：key | 规范名 | 类别 | 描述 | 别名")
        return
    parts = [x.strip() for x in line.split("|")]
    unused = any("#unused" in x for x in parts)
    parts = [x.replace("#unused", "").strip() for x in parts]
    key = parts[0]
    canonical = parts[1] if len(parts) > 1 else ""
    cls = parts[2] if len(parts) > 2 else ""
    desc = parts[3] if len(parts) > 3 else ""
    aliases = [a.strip() for a in parts[4].split(",") if a.strip()] if len(parts) > 4 else []
    if not re.fullmatch(r"[a-z0-9_-]+", key or ""):
        doc.err("E4", lineno, f"实体键只能用小写字母数字_-：{key!r}")
    if cls not in ENTITY_CLASSES:
        doc.err("E4", lineno, f"实体类别必须是 person/place/title/time：{cls!r}")
    if key in doc.entities:
        doc.err("E4", lineno, f"实体键重复：{key}")
    doc.entities[key] = {"canonical": canonical, "class": cls, "desc": desc,
                         "aliases": aliases, "unused": unused, "line": lineno}


def _parse_note_item(line, lineno, doc):
    body = line[2:] if line.startswith("  ") else line
    for sig, (layer, label) in LAYER_SIGILS.items():
        if body.startswith(sig):
            return ("layer", layer, body[len(sig):].strip())
    if body.startswith("!來源"):
        return ("src", None, body[len("!來源"):].strip())
    if body.startswith("!圖"):
        return ("fig", None, body[len("!圖"):].strip())
    if body.startswith("@"):
        return ("cite_src", None, body[1:].strip())
    if body.startswith(">"):
        return ("cite", None, body[1:].strip())
    if line.startswith(("  ", "\t")):
        return ("plain", None, line.strip())
    doc.err("E5", lineno,
            f"注体行必须以 !原注/!討論/!按/!考證/!來源/!圖/@/>/两格缩进 开头：{line[:30]}")
    return None


# ── 行内扫描 ────────────────────────────────────────────
def scan_inline(doc, block):
    text, line = block["text"], block["line"]
    if re.search(r"\*\*|__", text):
        doc.err("E9", line, "不支持 **粗体** / __下划线__（版式归平台样式）")
    if re.search(r"<[a-zA-Z/][^>]*>", text):
        doc.err("E9", line, "不支持内嵌 HTML 标签（<!-- 注释 --> 除外）")
    if text.count("[[") != text.count("]]"):
        doc.err("E3", line, "实体标记 [[ ]] 未闭合")
    if len(re.findall(r"\[\^", text)) > len(NOTE_REF_RE.findall(text)) and "\\[^" not in text:
        doc.err("E3", line, "注标记 [^id] 写法不完整")

    for m in GLYPH_RE.finditer(text):
        alt, path = m.group(1).strip(), m.group(2).strip()
        if not alt:
            doc.err("E3", line, "图片字缺替代文字：!g[替代文字](路径)")
        doc.images.append((path.split("|")[0].strip(), line))

    text_for_entities = GLYPH_RE.sub(lambda m: m.group(1).strip(), text)
    for m in ENTITY_RE.finditer(text_for_entities):
        inner = m.group(1)
        key = inner.split("|")[0].strip()
        surface = inner.split("|", 1)[1].strip() if "|" in inner else None
        if surface == "":
            doc.err("E3", line, "实体标记竖线后缺表面文字")
        doc.entity_refs.append((key, line, surface))

    for m in NOTE_REF_RE.finditer(text):
        doc.note_refs.append((m.group(1), line))


def plain_text(doc):
    out = []
    for b in doc.blocks:
        if b["kind"] == "hr":
            continue
        t = HTML_COMMENT_RE.sub("", b["text"])
        t = GLYPH_RE.sub(lambda m: m.group(1).strip(), t)
        t = ENTITY_RE.sub(lambda m: (m.group(1).split("|", 1)[1].strip()
                                     if "|" in m.group(1) else m.group(1).strip()), t)
        t = NOTE_REF_RE.sub("", t)
        t = re.sub(r"\s+", "", t)
        t = t.replace("\\[", "[").replace("\\!", "!")
        if t:
            out.append(t)
    return "".join(out)


# ── 校验 ────────────────────────────────────────────────
def validate(doc, assets=None, source_text=None):
    if doc.meta.get("format") != FORMAT_VERSION:
        doc.err("E1", 1, f"format 必须是 {FORMAT_VERSION}，实际：{doc.meta.get('format')!r}")
    if not doc.meta.get("title"):
        doc.err("E1", 1, "缺 title")

    for b in doc.blocks:
        if b["kind"] != "hr":
            scan_inline(doc, b)

    last_level = 0
    for b in doc.blocks:
        if b["kind"] == "heading":
            if last_level and b["level"] > last_level + 1:
                doc.err("E2", b["line"], f"标题跳级：{last_level} → {b['level']}")
            last_level = b["level"]

    used = set()
    for key, line, _ in doc.entity_refs:
        used.add(key)
        if key not in doc.entities:
            doc.err("E4", line, f"实体键未在 ## 實體 中定义：{key}")
    for key, e in doc.entities.items():
        if key not in used and not e["unused"]:
            doc.err("E4", e["line"], f"实体未在正文中出现：{key}（如确无用处，行尾加 #unused）")

    defined = set(doc.notes)
    referenced = set()
    for nid, line in doc.note_refs:
        referenced.add(nid)
        if nid not in defined:
            doc.err("E5", line, f"注号未定义：{nid}")
    for nid, n in doc.notes.items():
        if nid not in referenced:
            doc.err("E5", n["line"], f"注定义未被正文引用：{nid}")

    if assets is not None:
        for path, line in doc.images:
            rel = path.replace("\\", "/").lstrip("./")
            if Path(rel).suffix.lower() not in IMG_EXT:
                doc.err("E6", line, f"图片后缀不支持：{path}")
            elif rel not in assets:
                doc.err("E6", line, f"包内找不到图片：{rel}")

    body = plain_text(doc)
    if doc.meta.get("chars"):
        try:
            declared = int(re.sub(r"[^0-9]", "", doc.meta["chars"]))
            if declared != len(body):
                doc.err("E8", 1, f"chars 声明 {declared}，实测 {len(body)}")
        except ValueError:
            doc.err("E8", 1, f"chars 不是整数：{doc.meta['chars']!r}")

    if source_text is None:
        doc.warn("W0", 0, "未提供底本，跳过逐字守恒校验（E7）")
    else:
        src = re.sub(r"\s+", "", HTML_COMMENT_RE.sub("", source_text))
        if src != body:
            doc.err("E7", 0, f"字数/文字不守恒：底本 {len(src)} 字，产物 {len(body)} 字（已忽略空白）")
            sm = difflib.SequenceMatcher(None, src, body, autojunk=False)
            shown = 0
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag == "equal":
                    continue
                ctx = src[max(0, i1 - 8):i1]
                doc.err("E7", 0,
                        f"差异（{tag}）…{ctx}[底本:{src[i1:i2][:40]!r} → 产物:{body[j1:j2][:40]!r}]")
                shown += 1
                if shown >= 5:
                    doc.err("E7", 0, "……差异过多，仅列前 5 处")
                    break

    for b in doc.blocks:
        if b["kind"] == "para":
            n = len(plain_text_of(b))
            if n < 4:
                doc.warn("W1", b["line"], f"段落过短（{n} 字）：{b['text'][:20]}")
    if not doc.entities and doc.blocks:
        doc.warn("W2", 1, "全篇没有实体（## 實體 缺失或为空）")
    layered = [n for n in doc.notes.values() if any(it[0] == "layer" for it in n["items"])]
    if doc.notes and not layered:
        doc.warn("W3", 1, "所有注都没有分层（!原注/!討論/!按），建议至少区分原注与按语")

    return report(doc, body)


def plain_text_of(block):
    t = HTML_COMMENT_RE.sub("", block["text"])
    t = GLYPH_RE.sub(lambda m: m.group(1).strip(), t)
    t = ENTITY_RE.sub(lambda m: (m.group(1).split("|", 1)[1].strip()
                                 if "|" in m.group(1) else m.group(1).strip()), t)
    t = NOTE_REF_RE.sub("", t)
    return re.sub(r"\s+", "", t)


def report(doc, body=None):
    body = plain_text(doc) if body is None else body
    return {
        "ok": not doc.errors,
        "title": doc.meta.get("title", ""),
        "stats": {
            "字数": len(body),
            "段落": sum(1 for b in doc.blocks if b["kind"] == "para"),
            "标题": sum(1 for b in doc.blocks if b["kind"] == "heading"),
            "引文": sum(1 for b in doc.blocks if b["kind"] == "quote"),
            "列表": sum(1 for b in doc.blocks if b["kind"] == "list"),
            "实体": len(doc.entities),
            "实体提及": len(doc.entity_refs),
            "注": len(doc.notes),
            "图片字": len(doc.images),
        },
        "errors": doc.errors,
        "warnings": doc.warnings,
    }


# ── 平台化 ──────────────────────────────────────────────
def _data_uri(path, assets):
    rel = path.replace("\\", "/").lstrip("./")
    blob = assets.get(rel)
    if blob is None:
        return ""
    mime = MIME.get(Path(rel).suffix.lower(), "image/png")
    return f"data:{mime};base64," + base64.b64encode(blob).decode("ascii")


INLINE_TOKEN_RE = re.compile(
    r"!g\[(?P<alt>[^\]]*)\]\((?P<path>[^)]+)\)"
    r"|\[\[(?P<ent>[^\[\]]+?)\]\]"
    r"|\[\^(?P<note>[A-Za-z0-9_-]+)\]"
)


def render_inline(raw, doc, assets, surfaces, depth=0):
    """把一行带标记的文字渲染成平台 HTML。"""
    out = []
    pos = 0
    for m in INLINE_TOKEN_RE.finditer(raw):
        out.append(html.escape(raw[pos:m.start()]))
        out.append(_render_token(m, doc, assets, surfaces, depth))
        pos = m.end()
    out.append(html.escape(raw[pos:]))
    return "".join(out)


def _render_token(m, doc, assets, surfaces, depth):
    if m.group("path") is not None:
        alt = m.group("alt").strip()
        path = m.group("path").split("|")[0].strip()
        src = _data_uri(path, assets)
        if not src:
            return f'<span class="glyph-missing">［缺圖：{html.escape(alt or path)}］</span>'
        return (f'<span data-glyph-image="" src="{src}" alt="{html.escape(alt)}">'
                f'<img class="glyph-img" src="{src}" alt="{html.escape(alt)}"></span>')

    if m.group("note") is not None:
        nid = m.group("note")
        return (f'<span data-type="comment" data-comment-id="{html.escape(nid)}" '
                f'data-fn="1" class="fn-mark">【FN】</span>')

    inner = m.group("ent")
    key, _, rest = inner.partition("|")
    key = key.strip()
    entry = doc.entities.get(key)
    surface = rest.strip() if rest else (entry["canonical"] if entry else key)
    cls = (entry or {}).get("class") or "person"
    surfaces.setdefault(key, [])
    if surface and surface not in surfaces[key]:
        surfaces[key].append(surface)
    body = render_inline(surface, doc, assets, surfaces, depth + 1) if depth < 3 else html.escape(surface)
    return (f'<span data-type="entity" data-entity-class="{html.escape(cls)}" '
            f'data-entity-id="{html.escape(key)}">{body}</span>')


def render_blocks(doc, assets, surfaces):
    out = []
    i = 0
    blocks = doc.blocks
    while i < len(blocks):
        b = blocks[i]
        if b["kind"] == "heading":
            lvl = b["level"]
            out.append(f'<h{lvl}>{render_inline(b["text"], doc, assets, surfaces)}</h{lvl}>')
        elif b["kind"] == "hr":
            out.append("<hr>")
        elif b["kind"] == "quote":
            buf = []
            while i < len(blocks) and blocks[i]["kind"] == "quote":
                buf.append(f'<p>{render_inline(blocks[i]["text"], doc, assets, surfaces)}</p>')
                i += 1
            out.append("<blockquote>" + "".join(buf) + "</blockquote>")
            continue
        elif b["kind"] == "list":
            items = []
            while i < len(blocks) and blocks[i]["kind"] == "list":
                items.append(f'<li><p>{render_inline(blocks[i]["text"], doc, assets, surfaces)}</p></li>')
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue
        else:
            out.append(f'<p>{render_inline(b["text"], doc, assets, surfaces)}</p>')
        i += 1
    return "".join(out)


def render_note(note, doc, assets, surfaces):
    """按 6.2 的映射生成注 HTML。"""
    parts = [f'<div class="note-head"><span class="note-term">{html.escape(note["term"])}</span>']
    if note["gloss"]:
        parts.append(f'<span class="note-gloss">{html.escape(note["gloss"])}</span>')
    parts.append("</div>")

    cur_layer = None          # (cls, label) 当前可并入的层
    cur_paras = []            # 当前层内待写出的段落
    pending_src = None
    src_line = None

    def flush_block():
        nonlocal cur_layer, cur_paras
        if cur_layer and cur_paras:
            cls, label = cur_layer
            ps = "".join(f'<p class="note-p">{render_inline(p, doc, assets, surfaces)}</p>'
                         for p in cur_paras)
            parts.append(f'<div class="note-block note-{cls}">'
                         f'<span class="note-pill note-pill-{cls}">{label}</span>{ps}</div>')
        cur_paras = []

    for item in note["items"]:
        kind = item[0]
        if kind == "layer":
            _, layer, text = item
            if cur_layer is None or cur_layer[0] != layer:
                flush_block()
                cur_layer = (layer, dict((v[0], v[1]) for v in LAYER_SIGILS.values())[layer])
            cur_paras.append(text)
        elif kind == "plain":
            if cur_layer is None:
                cur_layer = ("zl", "原注")
            cur_paras.append(item[2])
        elif kind == "cite_src":
            pending_src = item[2]
        elif kind == "cite":
            flush_block()
            div = '<div class="note-cite">'
            if pending_src:
                div += f'<div class="note-cite-src">{html.escape(pending_src)}</div>'
                pending_src = None
            div += f'<blockquote><p>{render_inline(item[2], doc, assets, surfaces)}</p></blockquote></div>'
            parts.append(div)
        elif kind == "fig":
            src = _data_uri(item[2], assets)
            if src:
                parts.append(f'<img class="note-fig" src="{src}" alt="圖">')
            else:
                parts.append(f'<p class="note-p">［缺圖：{html.escape(item[2])}］</p>')
        elif kind == "src":
            src_line = item[2]
    flush_block()
    if src_line:
        parts.append(f'<div class="note-src">{html.escape(src_line)}</div>')
    return "".join(parts)


def build_platform(doc, assets=None, scope_entities=None, extra_meta=None):
    assets = assets or {}
    scope_entities = scope_entities or {}
    surfaces = {}
    body_html = render_blocks(doc, assets, surfaces)

    registry = {}
    for key, e in doc.entities.items():
        scope_entry = scope_entities.get(key) or {}
        registry[key] = {
            "key": key,
            "canonical": e["canonical"] or scope_entry.get("canonical", key),
            "entityClass": e["class"] or scope_entry.get("entityClass") or scope_entry.get("class") or "person",
            "description": e["desc"] or scope_entry.get("description", ""),
            "aliases": list(dict.fromkeys(e["aliases"] + list(scope_entry.get("aliases") or []))),
            "textVariants": surfaces.get(key, []),
        }

    notes = {}
    for nid, note in doc.notes.items():
        notes[nid] = {"text": note["term"], "note": render_note(note, doc, assets, surfaces)}

    meta = {
        "title": doc.meta.get("title", ""),
        "format": doc.meta.get("format", FORMAT_VERSION),
        "collection": re.sub(r"\s*/\s*", "/", (doc.meta.get("collection") or "").strip()),
        "baseTitle": doc.meta.get("base_title", ""),
        "baseEdition": doc.meta.get("base_edition", ""),
        "basePages": doc.meta.get("base_pages", ""),
        "lang": doc.meta.get("lang", "lzh"),
        "source": doc.filename,
        "paragraphCount": sum(1 for b in doc.blocks if b["kind"] != "hr"),
        "entityCount": len(registry),
        "commentCount": len(notes),
    }
    if extra_meta:
        meta.update(extra_meta)

    return {
        "html": body_html,
        "entityRegistry": registry,
        "commentaryNotes": notes,
        "meta": meta,
    }


def import_bytes(data, filename, scope_entities=None):
    """导入主入口：解析 → 校验 → 平台化。返回 (payload, report)。"""
    doc = Doc(filename=filename)
    md, assets, source = parse_package(data, filename)
    parse_markdown(md, doc)
    rep = validate(doc, assets=assets, source_text=source)
    payload = build_platform(doc, assets, scope_entities=scope_entities)
    # 有底本可对账 → A 级；否则一律 B 级（待人工校对），这是平台「机器结果不当权威」的底线
    payload["meta"]["trust"] = "A" if source is not None else "B"
    payload["meta"]["hasSource"] = source is not None
    payload["report"] = rep
    return payload, rep


def load_folder(path):
    """读入某目录作为校验输入（.cjdoc 或 含 doc.cj.md 的目录）。"""
    p = Path(path)
    if p.is_dir():
        md_file = p / "doc.cj.md"
        if not md_file.exists():
            cands = sorted(p.glob("*.md"))
            if not cands:
                raise CJDocError(f"目录里没有 .md：{p}")
            md_file = cands[0]
        assets = {}
        for f in p.rglob("*"):
            if f.is_file() and f.suffix.lower() in IMG_EXT:
                assets[str(f.relative_to(p)).replace("\\", "/")] = f.read_bytes()
        return md_file.read_text(encoding="utf-8-sig"), assets, None
    data = p.read_bytes()
    return parse_package(data, p.name)
