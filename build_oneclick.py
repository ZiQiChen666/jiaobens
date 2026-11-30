#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键编译（Windows）

用法（在 F:\\jiaoben\\4 下）：

    python build_oneclick.py            # 增量编译（快，日常用这个）
    python build_oneclick.py --clean    # 全量重编（慢；改了依赖/打包配置时才用）
    python build_oneclick.py --no-check # 跳过版本一致性检查（不建议）

也可以直接双击同目录的「一键编译.bat」。

它做的事：
    1. 先 py_compile 所有 .py，有语法错就直接停（不浪费两分钟打包）；
    2. 检查版本号一致：APP_VERSION == version_info.txt 的 filevers
       （不一致会停下并告诉你怎么改，避免打出版本号不对的 exe）；
    3. 保留旧 exe：把 dist/CreatureCuriosKeyer.exe 按它自己的版本号复制一份；
    4. 调 PyInstaller（**默认不清缓存**，所以第二次开始快很多）；
    5. 把新 exe 复制成 dist/CreatureCuriosKeyer_<版本>.exe；
    6. 打印耗时、大小、两个路径。

提示：
    · 程序正在运行（CreatureCuriosKeyer*.exe）时会把 dist/CreatureCuriosKeyer.exe
      占住，先关掉再编译；
    · 第一次 / 加了新依赖 / 改了 CreatureCuriosKeyer.spec 之后，用 --clean 跑一次。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_PY = ROOT / "creature_curios_keyer.py"
VERSION_TXT = ROOT / "version_info.txt"
SPEC = ROOT / "CreatureCuriosKeyer.spec"
DIST = ROOT / "dist"
BUILD = ROOT / "build"
BASE_EXE = DIST / "CreatureCuriosKeyer.exe"


def log(text: str = "") -> None:
    print(text, flush=True)


def read_app_version() -> str:
    try:
        text = APP_PY.read_text(encoding="utf-8")
    except Exception as exc:
        raise SystemExit(f"读不了 {APP_PY.name}：{exc}")
    m = re.search(r'APP_VERSION\s*=\s*"([0-9.]+)"', text)
    if not m:
        raise SystemExit("creature_curios_keyer.py 里没找到 APP_VERSION")
    return m.group(1)


def read_file_version() -> str:
    try:
        text = VERSION_TXT.read_text(encoding="utf-8")
    except Exception as exc:
        raise SystemExit(f"读不了 {VERSION_TXT.name}：{exc}")
    m = re.search(r"filevers\s*=\s*\((\d+),\s*(\d+),\s*(\d+)", text)
    if not m:
        raise SystemExit("version_info.txt 里没找到 filevers=(x, y, z)")
    return ".".join(m.groups())


def exe_version(path: Path):
    try:
        import win32api
        info = win32api.GetFileVersionInfo(str(path), "\\")
        ms, ls = int(info["FileVersionMS"]), int(info["FileVersionLS"])
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}"
    except Exception:
        return None


def running_keyers() -> list[str]:
    """正在跑的 CreatureCuriosKeyer*.exe（会占住 dist 里的 exe）。"""
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=15)
        names = []
        for line in (out.stdout or "").splitlines():
            name = line.split(",")[0].strip('" ')
            if name.lower().startswith("creaturecurioskeyer"):
                if name not in names:
                    names.append(name)
        return names
    except Exception:
        return []


def check_syntax() -> None:
    bad = []
    for p in sorted(ROOT.glob("*.py")):
        rc = subprocess.run([sys.executable, "-m", "py_compile", str(p)],
                            capture_output=True, text=True)
        if rc.returncode != 0:
            bad.append((p.name, (rc.stderr or rc.stdout).strip()))
    if bad:
        log("[失败] 有语法错误，先修好再编译：")
        for name, err in bad:
            log(f"  · {name}: {err.splitlines()[-1] if err else '?'}")
        raise SystemExit(2)


def main() -> int:
    args = set(sys.argv[1:])
    clean = "--clean" in args or "-c" in args
    no_check = "--no-check" in args

    t_all = time.time()
    app_ver = read_app_version()
    file_ver = read_file_version()
    log(f"==== 一键编译 v{app_ver} ====")
    log(f"目录：{ROOT}")
    if app_ver != file_ver:
        msg = (f"版本号不一致：APP_VERSION={app_ver}，"
               f"version_info.txt filevers={file_ver}")
        if not no_check:
            log(f"[失败] {msg}")
            log("  请把这三处改成同一版本后再编译：")
            log("   1) creature_curios_keyer.py → APP_VERSION / APP_VERSION_DATE")
            log("   2) version_info.txt → filevers/prodvers/FileVersion/ProductVersion")
            log("   3) CHANGELOG.md + README.md 第 1 行")
            log("  （真的想强行编译：python build_oneclick.py --no-check）")
            return 2
        log(f"[警告] {msg}（--no-check，继续）")

    procs = running_keyers()
    if procs:
        log("[提醒] 这些程序还在运行，可能占住 dist 里的 exe：")
        for name in procs:
            log(f"   · {name}")
        log("  建议先关掉再编译；如果只是跑带版本号的 exe，一般不影响。")

    log("[1/4] 检查语法 (py_compile) …")
    check_syntax()
    log("       OK")

    log("[2/4] 保留旧 exe …")
    if BASE_EXE.exists():
        old_ver = exe_version(BASE_EXE)
        if old_ver:
            kept = DIST / f"CreatureCuriosKeyer_{old_ver}.exe"
            if not kept.exists():
                shutil.copy2(BASE_EXE, kept)
                log(f"       旧版本留了一份：{kept.name}")
            else:
                log(f"       旧版本已经有：{kept.name}")
        else:
            log("       读不到旧 exe 的版本号，跳过")
    else:
        log("       dist 里还没有旧 exe")

    if clean and BUILD.exists():
        log(f"[3/4] --clean：删掉打包缓存 {BUILD} …")
        shutil.rmtree(BUILD, ignore_errors=True)
    else:
        log("[3/4] 增量编译（保留打包缓存，比全量快很多；"
            "要全量加 --clean）")

    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm",
           "--distpath", str(DIST), "--workpath", str(BUILD)]
    if clean:
        cmd.append("--clean")
    cmd.append(str(SPEC))
    log("       运行：" + " ".join(cmd))
    t_build = time.time()
    rc = subprocess.call(cmd, cwd=str(ROOT))
    if rc != 0:
        log(f"[失败] PyInstaller 返回 {rc}（上面有具体错误）")
        return rc
    log(f"       PyInstaller 用时 {time.time() - t_build:.1f}s")

    log("[4/4] 生成带版本号的副本 …")
    if not BASE_EXE.exists():
        log(f"[失败] 没找到 {BASE_EXE}")
        return 3
    target = DIST / f"CreatureCuriosKeyer_{app_ver}.exe"
    shutil.copy2(BASE_EXE, target)
    size_mb = BASE_EXE.stat().st_size / 1024 / 1024
    real_ver = exe_version(BASE_EXE) or "?"
    log("")
    log("==== 编译完成 ====")
    log(f"版本：{real_ver}（代码里写的是 {app_ver}）")
    log(f"大小：{size_mb:.0f} MB")
    log(f"主文件：{BASE_EXE}")
    log(f"带版本：{target}")
    log(f"总耗时：{time.time() - t_all:.1f}s")
    if real_ver != app_ver:
        log("[警告] exe 里的版本号和代码里的不一致，检查 version_info.txt")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
