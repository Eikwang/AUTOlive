# -*- coding: UTF-8 -*-
"""PR #16 审查修复守卫（追加到包构建器面）：分块切分正确性。"""
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).parent))
import hashlib
import zipfile

from test_update_pack import build_update_pack  # noqa: F401  同口径导入


def test_slice_zip_chunked_roundtrip(tmp_path):
    """小卷切分：分块拷贝语义正确（卷序拼接哈希 == 原 zip），原 zip 移除。"""
    z = tmp_path / "z.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("a.txt", b"A" * 100)
        f.writestr("b.txt", b"B" * 50)
        f.writestr("c.txt", b"C" * 13)
    orig = z.read_bytes()
    vols = build_update_pack.slice_zip(z, 64)
    n_full, tail = divmod(len(orig), 64)
    expect = [64] * n_full + ([tail] if tail else [])
    assert [v["bytes"] for v in vols] == expect
    blob = b"".join((tmp_path / f"z.zip.part{i + 1:02d}").read_bytes()
                    for i in range(len(vols)))
    assert hashlib.sha256(blob).hexdigest() == hashlib.sha256(orig).hexdigest()
    assert not z.exists(), "切分完成后原 zip 应移除"


def test_slice_zip_exact_multiple_no_empty_tail(tmp_path):
    """整除边界：卷长恰好整除 zip 总字节时不得产生空尾卷。"""
    z = tmp_path / "z2.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("d.txt", b"D" * 128)
    orig = z.read_bytes()
    assert len(orig) % 2 == 0
    vol_size = len(orig) // 2
    vols = build_update_pack.slice_zip(z, vol_size)
    assert [v["bytes"] for v in vols] == [vol_size, vol_size]
    blob = b"".join((tmp_path / f"z2.zip.part{i + 1:02d}").read_bytes()
                    for i in range(len(vols)))
    assert hashlib.sha256(blob).hexdigest() == hashlib.sha256(orig).hexdigest()
