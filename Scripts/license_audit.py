# -*- coding: utf-8 -*-
"""runtime312 全量环境许可盘点（T5 一次性审计，2026-12-05）。

逐包读 dist-info METADATA 的 License 字段，按宽松度分类输出：
- 结论回填 docs/许可核查清单.md（runtime312 行）
- 非宽松（GPL/AGPL/LGPL/自定义）包逐项列名+许可文本随附判断
"""
import json
import re
from pathlib import Path

SITE = Path(r"D:\AI\AUTOlive\runtime312\Lib\site-packages")
OUT = Path(r"D:\AI\AUTOlive\data\license_audit.json")
LENIENT = ("MIT", "BSD", "APACHE", "PSF", "PYTHON SOFTWARE", "ISC", "ZLIB", "UNLICENSE", "MPL", "CC0", "PUBLIC DOMAIN", "W3C", "BOOST", "CEA CNRS", "HDF5")

rows = []
for dist in SITE.glob("*.dist-info"):
    meta = dist / "METADATA"
    if not meta.is_file():
        continue
    name = dist.name.rsplit("-", 3)[0]
    lic = ""
    for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = re.match(r"License(?:-Expression)?:\s*(.+)", line)
        if m:
            lic = m.group(1).strip()
            break
    upper = lic.upper()
    is_lenient = any(k in upper for k in LENIENT)
    is_strict = any(k in upper for k in ("GPL", "AFFERO", "LGPL", "AGPL", "SSPL"))
    rows.append({"name": name, "license": lic or "(未声明)", "lenient": is_lenient, "strict": is_strict})

strict = [r for r in rows if r["strict"]]
undeclared = [r for r in rows if not r["lenient"] and not r["strict"]]
OUT.parent.mkdir(exist_ok=True)
OUT.write_text(json.dumps({"total": len(rows), "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"total packages: {len(rows)}")
print(f"strict (GPL/AGPL/LGPL): {len(strict)}")
for r in strict:
    print(f"  [STRICT] {r['name']}: {r['license']}")
print(f"undeclared/non-lenient: {len(undeclared)}")
for r in undeclared[:20]:
    print(f"  [?] {r['name']}: {r['license'][:60]}")
