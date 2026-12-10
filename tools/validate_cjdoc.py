#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""validate_cjdoc.py — 《成均文稿格式 cj-doc/1》校验器（CLI 外壳）

真正的解析/校验实现只有一份：
  开发信息/jiandu-editor/backend/cjdoc.py
本脚本只负责命令行参数与输出，保证「用户自己跑的校验」与「平台导入时的校验」结果一致。

用法：
    python3 validate_cjdoc.py 某篇.cjdoc
    python3 validate_cjdoc.py 某篇.md --source 底本.txt
    python3 validate_cjdoc.py 某篇.cjdoc --json
    python3 validate_cjdoc.py 某篇.cjdoc --strip     # 输出剥标记后的纯正文

退出码：0 全过（可带告警）；1 有错误；2 找不到 cjdoc 模块。
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CANDIDATES = [
    Path(__file__).resolve().parent,                    # 本仓库：cjdoc.py 与校验器同目录
    ROOT / "开发信息" / "jiandu-editor" / "backend",   # 平台目錄結構（macOS 發佈包）
    ROOT / "app" / "backend",                           # Windows 免安裝包結構
]
CORE_DIR = next((p for p in CANDIDATES if (p / "cjdoc.py").exists()), CANDIDATES[0])
sys.path.insert(0, str(CORE_DIR))
try:
    import cjdoc  # noqa: E402
except ImportError:
    print(f"找不到 cjdoc 模块（应在 {CORE_DIR}/cjdoc.py）。\n"
          f"本脚本需与平台源码放在同一目录结构下。", file=sys.stderr)
    sys.exit(2)


def collect_assets(path):
    """裸 md 场景：把同级目录里的图片按相对路径收进来。"""
    base = Path(path).parent
    assets = {}
    for f in base.rglob("*"):
        if f.is_file() and f.suffix.lower() in cjdoc.IMG_EXT:
            assets[str(f.relative_to(base)).replace("\\", "/")] = f.read_bytes()
    return assets


def main():
    ap = argparse.ArgumentParser(description="校验成均文稿格式 cj-doc/1")
    ap.add_argument("file")
    ap.add_argument("--source", help="底本纯文本，用于逐字守恒校验（E7）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--strip", action="store_true", help="输出剥标记后的纯正文")
    args = ap.parse_args()

    target = Path(args.file)
    try:
        md, assets, packaged_source = cjdoc.load_folder(target)
    except cjdoc.CJDocError as e:
        print(f"读取失败：{e}", file=sys.stderr)
        return 2
    if not assets and target.suffix.lower() == ".md":
        assets = collect_assets(target)

    doc = cjdoc.Doc(filename=target.name)
    cjdoc.parse_markdown(md, doc)

    source_text = packaged_source
    if args.source:
        source_text = Path(args.source).read_text(encoding="utf-8")
    rep = cjdoc.validate(doc, assets=assets, source_text=source_text)
    body = cjdoc.plain_text(doc)

    if args.strip:
        print(body)
        return 0

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"《{rep['title']}》")
        print("  " + " · ".join(f"{k} {v}" for k, v in rep["stats"].items()))
        if rep["warnings"]:
            print(f"\n告警 {len(rep['warnings'])} 条：")
            for w in rep["warnings"]:
                print(f"  [{w['code']}] 第{w['line']}行 {w['msg']}")
        if rep["errors"]:
            print(f"\n错误 {len(rep['errors'])} 条（不通过）：")
            for e in rep["errors"]:
                print(f"  [{e['code']}] 第{e['line']}行 {e['msg']}")
            print("\n结果：不通过")
        else:
            print("\n结果：通过")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
