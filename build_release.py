#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包脚本：只用 build/ 和 dist/ 两个目录。

以前每个版本会额外生成 build_vXXXX / dist_vXXXX 文件夹，越攒越乱。
现在固定：
  · 工作目录：build/
  · 输出目录：dist/
  · 不删除 dist/ 里的历史版本，新包额外复制一份
    dist/CreatureCuriosKeyer_<版本号>.exe
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def read_version() -> str:
    text = (ROOT / "version_info.txt").read_text(encoding="utf-8")
    m = re.search(r"filevers=\((\d+),\s*(\d+),\s*(\d+)", text)
    if not m:
        raise SystemExit("version_info.txt 里没找到 filevers=(x, y, z)")
    return ".".join(m.groups())


def _exe_version(path: Path):
    """读 exe 的 FileVersion，读不到返回 None。"""
    try:
        import win32api
        info = win32api.GetFileVersionInfo(str(path), "\\")
        ms, ls = int(info["FileVersionMS"]), int(info["FileVersionLS"])
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}"
    except Exception:
        return None


def _preserve_base(base: Path) -> None:
    """构建会覆盖 dist/CreatureCuriosKeyer.exe，先把它按真实版本号留一份。"""
    if not base.exists():
        return
    version = _exe_version(base)
    if not version:
        return
    kept = base.parent / f"CreatureCuriosKeyer_{version}.exe"
    if not kept.exists():
        shutil.copy2(base, kept)
        print(f"保留已有版本：{kept.name}")


def main() -> int:
    version = read_version()
    base = ROOT / "dist" / "CreatureCuriosKeyer.exe"
    _preserve_base(base)
    build_dir = ROOT / "build"
    # 只清 build 工作目录；dist 里的历史版本要保留
    if build_dir.exists():
        print(f"[1/2] 清理工作目录 {build_dir} ...")
        shutil.rmtree(build_dir, ignore_errors=True)
    else:
        print("[1/2] 没有旧的 build 目录，跳过清理")

    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(build_dir),
        str(ROOT / "CreatureCuriosKeyer.spec"),
    ]
    print("[2/2] 开始打包：", " ".join(cmd))
    rc = subprocess.call(cmd, cwd=str(ROOT))
    if rc != 0:
        print(f"[失败] PyInstaller 返回 {rc}")
        return rc

    if base.exists():
        dst = ROOT / "dist" / f"CreatureCuriosKeyer_{version}.exe"
        shutil.copy2(base, dst)
        print(f"打包完成：{dst}")
    else:
        print(f"[警告] 没找到 {base}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
