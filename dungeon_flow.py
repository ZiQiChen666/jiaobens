#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""副本流程引擎：地图1 进本 → 地图2 BOSS 点挂机 → 退出副本

一轮流程（就 3 步，没有乱七八糟的分支）：

    ① 进本：开地图1 → 点「副本入口」点位 → 等自动寻路 →
       检测「进本弹窗」出现 → 点「进入游戏」按钮
    ② 挂机：开地图2 → 点「BOSS 点」点位 → 等自动寻路 →
       挂机 N 秒（可每个多开单独设）：平A + 技能 + 血量低喝药(默认 6s 间隔) + 定时拾取
    ③ 退出：点「退出副本」→ 点「确认」→ 回地图1

特点：
    * 全程 PostMessage 后台点击/按键，不移动真实鼠标、不抢前台；
    * 弹窗识别用「锚点相似度」，不需要 OCR、不吃 CPU，多开也不卡；
    * 血量用 OCR（只在配了血量区域时启用）；
    * 失败/超时会存截图快照，便于回溯。

用法：
    python dungeon_flow.py --list
    python dungeon_flow.py --calibrate --window CreatureCurios
    python dungeon_flow.py --run --window CreatureCurios --rounds 3
    python dungeon_flow.py --run --window CreatureCurios --boss-seconds 90
    python dungeon_flow.py --probe --window CreatureCurios --seconds 5
"""

from __future__ import annotations

import argparse
import copy
import datetime
import json
import math
import os
import re
import sys
import threading
import time
from typing import Callable, Optional

import numpy as np

import boss_batch
import flow_log

import creature_curios_keyer as app

try:
    import win32api
    import win32con
    import win32gui
except ImportError:  # pragma: no cover
    raise SystemExit("缺少 pywin32：pip install pywin32")


PROFILE_NAME = "dungeon_profile.json"
SNAPSHOT_DIR_NAME = "runs"
SNAPSHOT_KEEP = 100          # runs 里最多留多少张 png（不然跑一晚上几个 G）
DUNGEON_DIR_NAME = "dungeons"
ACTIVE_NAME_FILE = "dungeon_active.txt"


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

# 多开时所有窗口共用：谁要切前台/借光标，都必须先拿到这把锁。
# 这样 A 窗口在点地图时，B 窗口不会同时把光标/前台抢走。
_INPUT_LOCK = threading.RLock()

# 多开时几个窗口会同时想 OCR；RapidOCR 那个引擎不是多线程安全的，串起来。
_OCR_LOCK = threading.RLock()


def is_game_title(title: str, keyword: str = "CreatureCurios") -> bool:
    """标题里有没有游戏关键字（用来识别「多开的兄弟窗口」）。"""
    t = str(title or "").lower()
    k = str(keyword or "CreatureCurios").lower()
    return bool(k) and k in t


def block_user_input(block: bool) -> bool:
    """短暂屏蔽真实鼠标/键盘（需要管理员权限；失败返回 False）。

    只在「用真实鼠标点一下」的那一小段时间里用：
    防止你正好动鼠标/点键盘，把这一下点到别的窗口上去。
    """
    try:
        return bool(app._USER32.BlockInput(bool(block)))
    except Exception:
        return False

DEFAULT_PROFILE: dict = {
    "name": "默认副本",
    "window_title": "CreatureCurios",
    "keys": {
        "open_map": "m",     # 开地图键（地图1/地图2 都用它）
        "pickup": "space",   # 拾取键
    },
    "allow_grab": False,      # 是否允许抢占鼠标键盘（引路宏/前台模式等需要）
    "block_input": True,      # 真实点击那一瞬间短暂屏蔽外部鼠标键盘（需管理员）
    "input_mode": "hybrid",   # hybrid=只在点击时借鼠标（键盘走后台）；foreground=全程占用；background=纯后台
    "click_mode": "real",     # 标定点位的点击方式：real=真实鼠标（借前台/光标，点完还原）；background=只发后台消息
                               # 后台 PostMessage 在有的游戏里会点歪/角色走乱，所以默认用 real
    "prime_activate": True,   # 后台模式下补发 WM_ACTIVATE/焦点消息
    "action_gap": 1.0,        # 动作之间的缓冲（秒）
    "nav_macro": {
        "enabled": False,     # 用录制的鼠标宏引路（地图点识别不准时用）
        "events": [],         # 录制下来的点击/按键（归一化客户区坐标）
        "meta": {},           # 录制时的整窗尺寸（换分辨率也能回放）
        "speed": 1.0,         # 回放速度 0.25~3.0
        "fallback": False,    # 宏跑完没到 BOSS 时，是否回退到地图点位
    },
    "enter": {
        # 副本「限制次数」识别：框一块显示剩余次数的小区域，用完就去跨图打BOSS
        "limit_roi": None,        # 归一化区域 [x, y, w, h]
        "limit_max": 0,           # 每天/每轮总次数（0 = 不按总数判断，只看“剩余0”）
        "limit_keys": ["已达上限", "次数不足", "次数用完", "今日已用完",
                       "无法进入", "挑战次数"],
        "dungeon_pt": None,        # 地图1 上的副本入口 [nx, ny]
        "travel_wait": 40.0,       # 走路/寻路到副本口要多久
        "dialog": {"roi": None, "sig": [], "grid": 12, "sim": 0.90},
        "confirm_pt": None,        # 弹窗里「进入游戏」按钮 [nx, ny]
        "dialog_timeout": 24.0,    # 点完副本入口后，这么久还没弹窗就重新寻路
        "loaded": {"roi": None, "sig": [], "grid": 12, "sim": 0.90},  # 可选：进本后特征
        "progress": {"roi": None, "min_fill": 0.90, "samples": 3,
                     "interval": 0.25},  # 加载进度条区域 + 满多少算加载完
        "blind_confirm_after": 3.0,  # 这么久还没识别到弹窗 → 先盲点一次确认
        "still_diff": 0.02,        # 相邻两帧差异小于它才算"画面静止"（静止了才比对弹窗）
        "assume_entered": True,    # 测不到进度条时，点过「进入游戏」就先当已进本
        "load_wait": 10.0,         # 点完确认后的加载时间
        "retry": 3,                # 没识别到弹窗 → 重新开图重点，最多几次
        "map_radius": 0.02,        # 重试时在副本入口周围绕圈微调（归一化半径）
    },
    "mount": {
        "enabled": True,           # 每次寻路前按一下 S，检查宠物是否骑乘
        "key": "s",
        "dialog": {"roi": None, "sig": [], "grid": 12, "sim": 0.90},  # 骑乘弹窗
        "text_roi": None,          # 宠物文本区域（OCR：未骑乘写「骑乘」，已骑乘写「休息」）
        "mount_text": "骑乘",      # 文本里出现它 = 还没骑，需要点
        "rest_text": "休息",       # 文本里出现它 = 已经骑了，不用点
        "state": {"roi": None, "sig": [], "grid": 12, "sim": 0.90},   # 旧的：图形标记（可不标）
        "mount_pt": None,          # 未骑乘时点这个「骑乘」按钮
        "wait": 4.0,               # 等骑乘弹窗出现
        "settle": 1.2,             # 点完骑乘等多久
        "close_key": "",           # 关弹窗的键（空 = 再按一次 key）
    },
    "farm": {
        "farm_pt": None,           # 地图2 上的「打怪点」[nx, ny]（在这里判断疲劳）
        "boss_pt": None,           # 地图2 上的 BOSS 点 [nx, ny]
        "travel_wait": 30.0,       # 点完后等自动寻路（有「到达标记」就提前结束）
        "arrived": {"roi": None, "sig": [], "grid": 12, "sim": 0.90},  # 可选：到达标记
        "boss_present": {"roi": None, "sig": [], "sigs": [], "grid": 12,
                         "sim": 0.60, "min_sim": 0.75, "search": 1.6,
                         "tol": 30.0, "still_seconds": 0.8,
                         "still_timeout": 12.0, "still_diff": 0.05},
        # ↑ BOSS 身形：只在「画面完全不动」时比对，相似度要 ≥ max(sim, 0.75)，
        #   防止路过的「小怪」被当成 BOSS
        "boss_hp": {"roi": None, "mode": "ocr", "kill_hp": 0, "miss": 3,
                    "ocr_every": 3.0, "grace": 6.0, "min_fill": 0.15},
        # ↑ BOSS 死亡判定（默认 mode=ocr，和主程序 BossWatcher 同一套）：
        #   对框住的区域 OCR 读「名字 + 当前/最大血量」；
        #   读到 0（或 ≤kill_hp）→ 死；连续 miss 次读不到（血条/名字消失）→ 死。
        #   mode=bright 是 v3.24 tag 的亮度占比；mode=icon 才是"开打拍基准比图标"。
        "boss_retry": 3,           # 没识别到「打怪点BOSS」就重新寻路几次
        "map_radius": 0.02,        # 重试时在 BOSS 点周围绕圈微调（归一化半径）
        "pickup_on_a": True,       # 每次平A后都按一次拾取
        "seconds": 30.0,           # 兼容旧标定；实际 BOSS 战上限用 loop.boss_seconds
        "interval_ms": 250,
        "use_skills": True,
        "skill1": "1", "skill1_every": 12.0,
        "skill2": "2", "skill2_every": 6.0,
        "hp_roi": None,            # 血量数字区域（框了才按血量喝药）
        "hp_threshold": 1600,
        "hp_check_every": 3.0,
        "potion_keys": ["q", "w", "e"],  # 低于阈值时依次按 Q、W、E
        "potion_every": 6.0,             # 低于阈值时，每 6 秒喝一次
        "potion_timer_enabled": False,   # 定时喝药（不管血量，每 N 秒按一次）
        "potion_timer_every": 60.0,      # 定时喝药间隔（默认 60 秒）
        "pickup_every": 8.0,       # 挂机期间每隔几秒按一次拾取
        "pickup_times": 3,         # 打完 BOSS、退出前再拾取几次
    },
    "loop": {
        "link_fatigue": True,      # 打怪点挂机 ↔ 打BOSS 联动（按疲劳上下限切换）
        "fatigue_every": 90.0,     # 打怪/挂机时每隔多少秒查一次疲劳（默认 90 秒 = 1 分半）
        "boss_seconds": 120.0,     # BOSS 战上限（血条一直不消失时兜底；最大 1000s）
        "default_action": "farm",  # 疲劳在中间区间时做哪个：boss / farm
        # BOSS 死亡备选：只在到达 BOSS 点后生效。打 BOSS 时每 N 秒查一次疲劳，
        # 相邻两次差值 > delta → 认为 BOSS 已打完（防止血条/图标识别不到）。
        "fatigue_delta_enabled": True,
        "fatigue_delta_every": 15.0,
        "fatigue_delta_kill": 50,
        # 退出副本前核对：当前疲劳 - 进本时疲劳 > fatigue_exit_gain 才允许退出。
        # 不够就原地挂机到 fatigue_exit_wait 秒（0 = 用 boss_seconds）再退。
        "fatigue_exit_gain": 60,
        "fatigue_exit_wait": 0.0,
        # 连续几次读不到疲劳就当作「疲劳到底了」，先切去打BOSS。
        # 不然 OCR 一直失败 → 永远挂在打怪点，永远不去 BOSS（日志里就是这样）。
        "fatigue_fail_limit": 3,
        # 分批打 BOSS：同一时间最多几个窗口进副本（0 = 不限制）。
        # 4 开同时打 BOSS 算力不够（OCR+截图+点击抢 CPU），1~2 个很稳，
        # 其余窗口在打怪点后台挂机，等前面的打完再轮换上去。
        "boss_batch_size": 2,
        "boss_batch_poll": 20.0,      # 等名额时多久重试一次（秒）
        "boss_batch_lease": 900.0,    # 名额租约（秒）：窗口崩溃也能自动回收
    },
    "warehouse": {
        "enabled": True,
        "icon_pt": None,       # 仓库图标（点它打开仓库）
        "deposit_pt": None,    # 「一键放入」按钮
        "gap": 0.5,            # 每步之间缓冲
        "open_wait": 1.5,      # 点完仓库图标等界面出来
        "esc_times": 2,        # 放完按几下 ESC 回主界面（默认 2，不多不少）
        "after": "exit",       # 什么时候放：exit=退出副本后
    },
    "exit": {
        "exit_pt": None,           # 「退出副本」按钮（第一下）[nx, ny]
        "confirm_pt": None,        # 二次确认弹窗的「确认」按钮（第二下）[nx, ny]
        # 退出确认弹窗的识别区域（和进本弹窗分开，各框各的）
        "dialog": {"roi": None, "sig": [], "grid": 12, "sim": 0.90},
        "dialog_timeout": 10.0,    # 等退出确认弹窗最多多久
        "retry": 3,                # 没识别到 → 再点一次「退出副本」
        "exit_wait": 1.0,          # 点完第一下等弹窗出现
        "confirm_wait": 1.0,       # 点完确认等
        "settle": 10.0,            # 退出副本的加载时间
    },
    "fatigue": {
        "enabled": True,           # 是否按疲劳自动切换分支
        "pt": None,                # 疲劳图标点位 [nx, ny]（点一下弹提示）
        "roi": None,               # 疲劳提示文字区域；空则用主界面已框的
        "low": -600,               # 疲劳下限：< 下限 → 去打BOSS
        "high": 600,               # 疲劳上限：> 上限 → 回打怪点打小怪
        "hold_seconds": 3.0,       # 点住疲劳图标等提示框的时间（太短读不到）
        "poll": 0.3,               # 期间每隔多久截一次图
        "retry": 2,                # 读不到就再点几次
    },
    "detect": {
        "poll": 0.2,        # 轮询间隔（越小越灵敏）
        "sim": 0.80,        # 主相似度阈值
        "sim_loose": 0.60,  # 宽松阈值（配合 ink 占比一起判断）
        "ink_min": 0.05,    # 宽松判定时要求的“区域有东西”比例
        # 画面突然变灰（设置/菜单界面）时自动按 ESC 退出。
        # 默认关闭：之前会把灰色地图/画面误判成设置菜单，导致乱按 ESC。
        "settings_esc": False,
        "settings_check_every": 12.0,   # 挂机时多久看一眼（秒）
        "settings_cooldown": 30.0,      # 退出设置后多久内不再重复查
        # 地图点下去后如果画面几乎没变就再点一次。默认关闭（先观察日志）。
        "click_retry": False,
        "safe_esc_ver": 0,
    },
    "retry": {"rounds": 0, "gap": 8.0, "max_fail": 8},
}


def _base_dir() -> str:
    """标定数据根目录（测试里可以替换）。"""
    return app._data_folder()


def profile_path() -> str:
    return os.path.join(_base_dir(), PROFILE_NAME)


# ---------------------------------------------------------------------------
# 副本方案：命名保存 / 切换 / 删除
# ---------------------------------------------------------------------------


def dungeons_dir() -> str:
    path = os.path.join(_base_dir(), DUNGEON_DIR_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def _safe_name(name: str) -> str:
    clean = "".join(
        ch for ch in str(name or "").strip()
        if ch not in '\\/:*?"<>|' and ch not in "\r\n\t"
    ).strip()
    return clean[:40]


def dungeon_file(name: str) -> str:
    return os.path.join(dungeons_dir(), f"{_safe_name(name)}.json")


def list_dungeons() -> list[str]:
    try:
        names = [
            os.path.splitext(f)[0]
            for f in os.listdir(dungeons_dir())
            if f.lower().endswith(".json")
        ]
    except Exception:
        return []
    return sorted(names)


def active_name() -> str:
    try:
        with open(os.path.join(_base_dir(), ACTIVE_NAME_FILE),
                  "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def set_active(name: str) -> None:
    try:
        with open(os.path.join(_base_dir(), ACTIVE_NAME_FILE),
                  "w", encoding="utf-8") as fh:
            fh.write(str(name or "").strip())
    except Exception:
        pass


def save_dungeon(name: str, profile: dict) -> str:
    name = _safe_name(name)
    if not name:
        raise ValueError("名字不能为空")
    path = dungeon_file(name)
    save_profile(profile, path)
    set_active(name)
    return path


def load_dungeon(name: str) -> Optional[dict]:
    name = _safe_name(name)
    if not name:
        return None
    path = dungeon_file(name)
    if not os.path.exists(path):
        return None
    return load_profile(path)


def delete_dungeon(name: str) -> bool:
    name = _safe_name(name)
    if not name:
        return False
    path = dungeon_file(name)
    try:
        os.remove(path)
    except OSError:
        return False
    if active_name() == name:
        set_active("")
    return True


def _merge(base: dict, over: dict) -> dict:
    """深拷贝后再合并：避免改到结果里的嵌套字典时污染默认配置。"""
    out = copy.deepcopy(base) if isinstance(base, dict) else {}
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_profile(path: Optional[str] = None) -> dict:
    if not path:
        name = active_name()
        if name:
            candidate = dungeon_file(name)
            if os.path.exists(candidate):
                path = candidate
    path = path or profile_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return json.loads(json.dumps(DEFAULT_PROFILE))
    except Exception as exc:
        print(f"[警告] 读取标定失败：{type(exc).__name__}: {exc}")
        return json.loads(json.dumps(DEFAULT_PROFILE))
    # 旧版只有 fatigue.threshold（±一个数）：先折成 low/high，别被默认值盖掉
    try:
        fat = data.get("fatigue")
        if isinstance(fat, dict) and fat.get("threshold") is not None:
            th = abs(int(fat.get("threshold") or 0))
            if th:
                fat.setdefault("low", -th)
                fat.setdefault("high", th)
    except Exception:
        pass
    merged = _merge(DEFAULT_PROFILE, data)
    return _normalize_profile(merged)


def _normalize_profile(p: dict) -> dict:
    """把旧版标定的“太严”阈值调松，否则弹窗明明在也识别不到。"""
    # v3.27.10：盲按 ESC 会打开设置菜单，对旧标定强制关一次：
    # 变灰自动ESC / 点击重试 / 回收界面ESC 全关；以后在界面/配置里重新打开会保留。
    try:
        det = p.setdefault("detect", {})
        if isinstance(det, dict) and int(det.get("safe_esc_ver", 0) or 0) < 2:
            det["settings_esc"] = False
            det["click_retry"] = False
            det["safe_esc_ver"] = 2
        enter_cfg = p.setdefault("enter", {})
        if (isinstance(enter_cfg, dict)
                and int(det.get("safe_esc_ver", 0) or 0) == 2
                and not det.get("recover_esc_migrated")):
            enter_cfg["recover_esc"] = 0
            det["recover_esc_migrated"] = True
    except Exception:
        pass
    loose_defaults = {"sim": 0.80, "sim_loose": 0.60, "ink_min": 0.05}
    try:
        for group, key in (("enter", "dialog"), ("exit", "dialog"),
                           ("mount", "dialog"), ("mount", "state")):
            spec = ((p.get(group) or {}).get(key) or {})
            if not isinstance(spec, dict) or not spec.get("roi"):
                continue
            if not spec.get("sim") or float(spec.get("sim", 0)) >= 0.85:
                spec["sim"] = loose_defaults["sim"]
            spec.setdefault("sim_loose", loose_defaults["sim_loose"])
            spec.setdefault("ink_min", loose_defaults["ink_min"])
            (p.setdefault(group, {}) or {})[key] = spec
        body = ((p.get("farm") or {}).get("boss_present") or {})
        if isinstance(body, dict) and body.get("roi"):
            body["sim"] = min(float(body.get("sim") or 0.60), 0.65)
            body["search"] = max(float(body.get("search") or 1.0), 1.6)
            body["tol"] = max(float(body.get("tol") or 18.0), 30.0)
            body.setdefault("min_sim", 0.75)      # v3.25.15 严格下限，防小怪
            body.setdefault("still_seconds", 0.8)
            if float(body.get("still_diff", 0.05) or 0.05) < 0.03:
                # 0.015 太严：站着时环境里的树叶/粒子都会超，永远等不到"静止"
                body["still_diff"] = 0.05
            p.setdefault("farm", {})["boss_present"] = body
        farm_cfg = (p.get("farm") or {})
        if isinstance(farm_cfg, dict):
            keys = farm_cfg.get("potion_keys")
            if keys == ["q"]:
                # v3.25.12：默认改成 Q/W/E（老标定升级）
                farm_cfg["potion_keys"] = ["q", "w", "e"]
            p.setdefault("farm", {}).update(farm_cfg)
        loop_cfg = (p.get("loop") or {})
        if isinstance(loop_cfg, dict):
            try:
                fe = float(loop_cfg.get("fatigue_every", 90.0) or 90.0)
            except (TypeError, ValueError):
                fe = 90.0
            if fe in (60.0, 64.0, 66.0):
                # v3.25.13：默认改成 90 秒（1 分半）查一次疲劳
                loop_cfg["fatigue_every"] = 90.0
            p.setdefault("loop", {}).update(loop_cfg)
        farm_cfg2 = (p.get("farm") or {})
        if isinstance(farm_cfg2, dict):
            if float(farm_cfg2.get("hp_check_every", 3.0) or 3.0) <= 2.0:
                farm_cfg2["hp_check_every"] = 3.0
            p.setdefault("farm", {}).update(farm_cfg2)
        fat = (p.get("fatigue") or {})
        if isinstance(fat, dict):
            if fat.get("low") is None or fat.get("high") is None:
                th = abs(int(fat.get("threshold", 600) or 0))
                if fat.get("low") is None:
                    fat["low"] = -th
                if fat.get("high") is None:
                    fat["high"] = th
            p.setdefault("fatigue", {}).update(fat)
        hp = ((p.get("farm") or {}).get("boss_hp") or {})
        if isinstance(hp, dict) and hp.get("roi"):
            # v3.25.6：判死回到 v3.24.0 tag 的「亮像素占比」。
            # 只有标定里明确写 mode=icon 才用「开打拍基准比图标」那套。
            if hp.get("use_icon"):
                hp["mode"] = "icon"
            elif str(hp.get("mode", "")).lower() == "bright":
                hp["mode"] = "bright"
            else:
                # 之前自动写进去的 icon / bar / ink 统统回到 OCR（最可靠那个）
                hp["mode"] = "ocr"
            hp.setdefault("kill_hp", 0)
            if float(hp.get("ocr_every", 3.0) or 3.0) <= 2.0:
                hp["ocr_every"] = 3.0     # v3.25.17：多开时别 2 秒读一次
            hp.setdefault("ocr_every", 3.0)
            hp.setdefault("grace", 6.0)
            hp.setdefault("sim", 0.75)
            hp.setdefault("grid", 12)
            hp.setdefault("tol", 30.0)
            hp.setdefault("min_same", 0.35)
            hp.setdefault("color_tol", 40)
            p.setdefault("farm", {})["boss_hp"] = hp
    except Exception:
        pass
    return p


def profile_test_points(p: dict) -> list[dict]:
    """把标定里能点的位置整理成「试运行标定点」列表（按界面顺序）。

    每项：{label, pt, open_map, wait}。只收已经标过的点。
    """
    p = p or {}
    enter = p.get("enter") or {}
    exit_cfg = p.get("exit") or {}
    farm = p.get("farm") or {}
    fatigue = p.get("fatigue") or {}
    mount = p.get("mount") or {}
    warehouse = p.get("warehouse") or {}
    try:
        farm_travel = max(2.0, float(farm.get("travel_wait", 25.0) or 25.0))
    except (TypeError, ValueError):
        farm_travel = 25.0
    try:
        enter_travel = max(2.0, float(enter.get("travel_wait", 40.0) or 40.0))
    except (TypeError, ValueError):
        enter_travel = 40.0
    items = [
        ("① 打怪点", farm.get("farm_pt"), True, farm_travel),
        ("① 副本入口", enter.get("dungeon_pt"), True, enter_travel),
        ("①「进入游戏」按钮", enter.get("confirm_pt"), False, 2.0),
        ("② BOSS 点", farm.get("boss_pt"), True, farm_travel),
        ("③「退出副本」按钮", exit_cfg.get("exit_pt"), False, 2.0),
        ("③「确认」按钮", exit_cfg.get("confirm_pt"), False, 2.0),
        ("④ 疲劳图标", fatigue.get("pt"), False, 2.0),
        ("⑤「骑乘」按钮", mount.get("mount_pt"), False, 2.0),
        ("⑥ 仓库图标", warehouse.get("icon_pt"), False, 2.0),
        ("⑥「一键放入」按钮", warehouse.get("deposit_pt"), False, 2.0),
    ]
    out = []
    for label, pt, open_map, wait in items:
        if not pt:
            continue
        out.append({"label": label, "pt": pt,
                    "open_map": bool(open_map), "wait": float(wait)})
    return out


def save_profile(profile: dict, path: Optional[str] = None) -> str:
    path = path or profile_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(profile, fh, ensure_ascii=False, indent=2)
    return path


def copy_profile_for_slot(profile: dict, boss_seconds: Optional[float] = None) -> dict:
    """多开：每个窗口复制一份（不再按窗口设挂机时长）。

    保留 boss_seconds 参数只是为了兼容旧调用：它现在表示 BOSS 战上限，
    不再是「挂机多久」。
    """
    p = json.loads(json.dumps(profile))
    if boss_seconds is not None:
        try:
            p.setdefault("loop", {})["boss_seconds"] = max(
                5.0, min(1000.0, float(boss_seconds))
            )
        except (TypeError, ValueError):
            pass
    return p


# ---------------------------------------------------------------------------
# 判据（纯计算，方便单测）
# ---------------------------------------------------------------------------


def frame_array(frame: tuple[int, int, bytes]) -> np.ndarray:
    w, h, data = frame
    return np.frombuffer(data, dtype=np.uint8).reshape(h, w, 4)


def crop_norm(frame: tuple[int, int, bytes], roi_norm) -> np.ndarray:
    w, h, _data = frame
    x, y, rw, rh = app.roi_from_norm(
        (float(roi_norm[0]), float(roi_norm[1]),
         float(roi_norm[2]), float(roi_norm[3])), w, h,
    )
    return frame_array(frame)[y:y + rh, x:x + rw, :3]


def ink_ratio(patch: np.ndarray, tol: int = 36) -> float:
    """区域里「不像背景」的像素占比（外圈像素当背景参考）。"""
    if patch.size == 0:
        return 0.0
    border = np.concatenate([
        patch[0, :, :].reshape(-1, 3),
        patch[-1, :, :].reshape(-1, 3),
        patch[:, 0, :].reshape(-1, 3),
        patch[:, -1, :].reshape(-1, 3),
    ]).astype(np.int16)
    bg = np.median(border, axis=0)
    flat = patch.reshape(-1, 3).astype(np.int16)
    dev = np.abs(flat - bg).max(axis=1)
    return float((dev > tol).mean())


def color_signature(patch: np.ndarray, grid: int = 12) -> list[float]:
    """按格降采样成 RGB 特征（灰度签名对"只变颜色"不敏感，这里补上）。"""
    if patch is None or patch.size == 0:
        return []
    h, w = patch.shape[:2]
    gh = max(1, min(int(grid), h))
    gw = max(1, min(int(grid), w))
    ys = np.linspace(0, h, gh + 1).astype(int)
    xs = np.linspace(0, w, gw + 1).astype(int)
    out: list[float] = []
    for i in range(gh):
        y0, y1 = ys[i], max(ys[i] + 1, ys[i + 1])
        for j in range(gw):
            x0, x1 = xs[j], max(xs[j] + 1, xs[j + 1])
            m = patch[y0:y1, x0:x1].reshape(-1, 3).mean(axis=0)
            out.extend([round(float(m[0]), 1), round(float(m[1]), 1),
                        round(float(m[2]), 1)])
    return out


def color_similarity(a, b, tol: float = 30.0) -> float:
    """1.0 = 每格三个通道都一样；按「变色格子比例」算。"""
    if not a or not b or len(a) != len(b) or len(a) % 3:
        return 0.0
    da = np.asarray(a, np.float32).reshape(-1, 3)
    db = np.asarray(b, np.float32).reshape(-1, 3)
    return float(1.0 - (np.abs(da - db).max(axis=1) > tol).mean())


def same_color_ratio(patch: np.ndarray, ref, tol: int = 40) -> float:
    """和参考主色接近的像素占比（0~1）。

    BOSS 血量条/图标这类 HUD，形状会随掉血/特效一直变（结构相似度靠不住），
    但「整块还是不是那个颜色」很稳：BOSS 活着时一片暖色，死后变回背景色。
    """
    if patch is None or ref is None or patch.size == 0:
        return 0.0
    try:
        dev = np.abs(patch.astype(np.int16) - np.asarray(ref, np.int16)).max(axis=2)
        return float((dev <= max(1, int(tol))).mean())
    except Exception:
        return 0.0


def bar_mask(patch: np.ndarray) -> np.ndarray:
    """找出「像血条」的红/橙/黄/绿像素。

    游戏里血条通常是高饱和的红/橙/绿，背景是蓝色天空/灰色场景。
    只按亮度判断会被亮背景骗过去，所以这里按颜色找条带。
    """
    if patch.size == 0:
        return np.zeros(patch.shape[:2], dtype=bool)
    p = patch.astype(np.int16)
    r, g, b = p[:, :, 0], p[:, :, 1], p[:, :, 2]
    red = (r > 90) & (r > g + 25) & (r > b + 25)
    green = (g > 90) & (g > r + 20) & (g > b + 10)
    yellow = ((r > 120) & (g > 90) & (b < 110)
              & (r >= g - 20) & (g > b + 30))
    return red | green | yellow


def bar_row_scores(patch: np.ndarray) -> np.ndarray:
    mask = bar_mask(patch)
    if mask.size == 0:
        return np.zeros(0, dtype=float)
    return mask.mean(axis=1)


def bar_score(patch: np.ndarray, band=None) -> float:
    """血条内容分数：条带里最像血条的那一行占整行的比例。

    取「最大行」而不是整块平均：ROI 框大了也没关系，只要血条那一行有内容。
    """
    if patch.size == 0:
        return 0.0
    if band:
        try:
            y0, y1 = float(band[0]), float(band[1])
            h = patch.shape[0]
            a = max(0, min(h, int(round(y0 * h))))
            b = max(a + 1, min(h, int(round(y1 * h))))
            patch = patch[a:b]
        except (TypeError, ValueError, IndexError):
            pass
    scores = bar_row_scores(patch)
    return float(scores.max()) if scores.size else 0.0


def bar_band(patch: np.ndarray, min_score: float = 0.05):
    """从框选时的截图里找血条所在的行带，存成 ROI 内的相对坐标。"""
    scores = bar_row_scores(patch)
    if scores.size == 0 or float(scores.max()) < min_score:
        return None
    h = patch.shape[0]
    best = int(scores.argmax())
    y0 = max(0, best - 2)
    y1 = min(h, best + 3)
    return [round(y0 / max(1, h), 4), round(y1 / max(1, h), 4)]


def signature(patch: np.ndarray, grid: int = 12) -> list[float]:
    """把区域降采样成 grid×grid 灰度特征，用于锚点比对。"""
    if patch.size == 0:
        return []
    gray = patch.astype(np.float32).mean(axis=2)
    h, w = gray.shape
    gh = max(1, min(int(grid), h))
    gw = max(1, min(int(grid), w))
    ys = np.linspace(0, h, gh + 1).astype(int)
    xs = np.linspace(0, w, gw + 1).astype(int)
    out: list[float] = []
    for i in range(gh):
        y0, y1 = ys[i], max(ys[i] + 1, ys[i + 1])
        for j in range(gw):
            x0, x1 = xs[j], max(xs[j] + 1, xs[j + 1])
            out.append(round(float(gray[y0:y1, x0:x1].mean()), 2))
    return out


def similarity(a, b, tol: float = 18.0) -> float:
    """1.0 = 完全一样；按「变化格子比例」算，一小块图标出现/消失也能看出来。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    diff = np.abs(np.asarray(a, np.float32) - np.asarray(b, np.float32))
    return float(1.0 - (diff > tol).mean())


# ---------------------------------------------------------------------------
# 游戏窗口（后台 PostMessage）
# ---------------------------------------------------------------------------


class WinGame:
    """真实游戏窗口：后台截图 + 后台点击/按键，不动鼠标、不抢前台。"""

    def __init__(self, hwnd: int, profile: dict,
                 log: Callable[[str], None] = print, dry: bool = False,
                 snapshot_dir: Optional[str] = None, prefix: str = "",
                 stop_event=None):
        self.hwnd = int(hwnd)
        self.profile = profile
        self.log = log
        self.dry = bool(dry)
        self.snapshot_dir = snapshot_dir
        self.prefix = prefix
        self.stop_event = stop_event
        self.last_error = ""
        self._focus_saved = 0
        self._user_fg = 0
        self._logged_target = False
        self._block_input_ok: Optional[bool] = None   # None=还没试过
        self._hold_saved_cursor = None
        self._hold_saved_focus = 0
        self._grab_lock = threading.RLock()
        self.force_grab = False        # 跨图宏回放时强制真实鼠标
        self._snapshot_count = 0
        # 窗口客户区尺寸：和标定时的尺寸不一致时，点位/按钮容易点偏
        try:
            _l, _t, _cw, _ch = win32gui.GetClientRect(self.hwnd)
            self.client_size = (int(_cw), int(_ch))
        except Exception:
            self.client_size = (0, 0)
        _cal = (profile or {}).get("calib_client_size")
        if _cal and self.client_size[0] > 0 and self.client_size[1] > 0:
            try:
                # 这个游戏整体按比例缩放，只要宽高比一样，缩放窗口不影响点位；
                # 只有宽高比变了才提醒。
                a1 = self.client_size[0] / self.client_size[1]
                a2 = int(_cal[0]) / int(_cal[1])
                if abs(a1 - a2) > 0.08:
                    self.log(f"⚠ 当前窗口客户区 {self.client_size[0]}x"
                             f"{self.client_size[1]}，标定时是 "
                             f"{int(_cal[0])}x{int(_cal[1])}（宽高比不同）"
                             "→ 点位/按钮可能点偏")
            except (TypeError, ValueError, IndexError, ZeroDivisionError):
                pass

    # -- 基础 --
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        """可被 stop 立刻打断的 sleep（100ms 粒度）。"""
        remain = max(0.0, float(seconds))
        if remain <= 0:
            return
        while remain > 0:
            if self.stop_event is not None and self.stop_event.is_set():
                return
            step = min(0.1, remain)
            time.sleep(step)
            remain -= step

    def alive(self) -> bool:
        return bool(win32gui.IsWindow(self.hwnd))

    def minimized(self) -> bool:
        try:
            return bool(win32gui.IsIconic(self.hwnd))
        except Exception:
            return False

    # -- 截图 --
    def grab(self):
        with self._grab_lock:          # 后台 OCR 线程也会截图，串起来
            cap, err = app.capture_client_bgra(self.hwnd)
            self.last_error = err or ""
            return cap

    def snapshot(self, tag: str) -> None:
        if not self.snapshot_dir:
            return
        cap = self.grab()
        if cap is None:
            return
        try:
            from PIL import Image
            w, h, data = cap
            img = Image.frombuffer(
                "RGBA", (w, h), bytes(data), "raw", "BGRA", 0, 1
            ).convert("RGB")
            os.makedirs(self.snapshot_dir, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%H%M%S")
            safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in tag)[:40]
            # 多开时 runs/ 是共用的：文件名带窗口句柄，避免几个窗口的截图混在一起
            img.save(os.path.join(
                self.snapshot_dir, f"{stamp}_{int(self.hwnd):X}_{safe}.png"))
            self._snapshot_count += 1
            # 每次都清一下：多开时每个线程各算各的，只靠 %20 会越攒越多
            _prune_snapshots(self.snapshot_dir)
        except Exception:
            pass

    # -- 前台模式 --
    def allow_grab(self) -> bool:
        """是否允许抢占鼠标键盘（勾了才借鼠标/切前台）。"""
        return bool(self.profile.get("allow_grab", False))

    def _post_aux(self, hwnd: int, message: int, wparam: int, lparam: int) -> bool:
        try:
            result = win32api.PostMessage(hwnd, message, wparam, lparam)
            if result is None or int(result) != 0:
                return True
            return bool(_USER32.PostMessageW(hwnd, message, wparam, lparam))
        except Exception:
            try:
                return bool(_USER32.PostMessageW(hwnd, message, wparam, lparam))
            except Exception:
                return False

    def _cursor_inside(self) -> bool:
        try:
            x, y = win32api.GetCursorPos()
            cx, cy = win32gui.ScreenToClient(self.hwnd, (x, y))
            left, top, right, bottom = win32gui.GetClientRect(self.hwnd)
            return left <= cx < right and top <= cy < bottom
        except Exception:
            return True

    def prime_background_input(self) -> None:
        """让游戏以为自己是激活/有焦点的（不切前台、不动光标）。

        Unity 类游戏失去前台后会丢弃 WM_KEYDOWN，必须补这几条激活/焦点消息；
        鼠标不在窗口里时再补一条 WM_MOUSEMOVE，让“鼠标在窗口内”的状态恢复。
        """
        if not win32gui.IsWindow(self.hwnd):
            return
        try:
            fg = int(win32gui.GetForegroundWindow() or 0)
        except Exception:
            fg = 0
        if fg != self.hwnd:
            self._post_aux(self.hwnd, 0x001C, 1, 0)      # WM_ACTIVATEAPP
            self._post_aux(self.hwnd, 0x0086, 1, 0)      # WM_NCACTIVATE
            self._post_aux(self.hwnd, 0x0006, 1, fg)     # WM_ACTIVATE / WA_ACTIVE
            self._post_aux(self.hwnd, 0x0007, fg, 0)     # WM_SETFOCUS
        if not self._cursor_inside():
            try:
                _l, _t, cw, ch = win32gui.GetClientRect(self.hwnd)
                x, y = int(cw) // 2, int(ch) // 2
                self._post_aux(self.hwnd, 0x0200, 0,
                               (x & 0xFFFF) | ((y & 0xFFFF) << 16))
            except Exception:
                pass

    def message_target(self) -> int:
        """真正接收键盘消息的窗口（Unity 常把焦点放在子窗口上）。"""
        root = self.hwnd
        try:
            pid = wt.DWORD()
            tid = int(_USER32.GetWindowThreadProcessId(root, ctypes.byref(pid)))
            if tid:
                info = app.GUITHREADINFO()
                info.cbSize = ctypes.sizeof(app.GUITHREADINFO)
                if _USER32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndFocus:
                    focus = int(info.hwndFocus)
                    if focus == root or _USER32.IsChild(root, focus):
                        return focus
        except Exception:
            pass
        return root

    def input_mode(self) -> str:
        mode = str(self.profile.get("input_mode", "hybrid") or "hybrid").lower()
        return mode if mode in ("hybrid", "foreground", "background") else "hybrid"

    def foreground_mode(self) -> bool:
        """真正需要切前台/动鼠标的两种情况（hybrid 只在点击时借）。"""
        return self.input_mode() in ("foreground", "hybrid")

    def hybrid_mode(self) -> bool:
        return self.input_mode() == "hybrid"

    def _restore_saved_focus(self, quiet: bool = False) -> bool:
        """把本次点击前的前台窗口还回去（借鼠标点击后调用）。"""
        with _INPUT_LOCK:
            saved = int(getattr(self, "_focus_saved", 0) or 0)
            self._focus_saved = 0
            if not saved:
                return False
            try:
                if saved == self.hwnd or not win32gui.IsWindow(saved):
                    return False
                if int(win32gui.GetForegroundWindow() or 0) != self.hwnd:
                    return False
                app._force_foreground_window(saved)
                if not quiet:
                    self.log("已把前台/光标还给原来的窗口（键盘继续后台发送）")
                return True
            except Exception:
                return False

    def release_focus(self, quiet: bool = False) -> None:
        """把前台还给抢占之前那个窗口（混合模式点完立刻调用）。"""
        if not self.hybrid_mode():
            return
        self._restore_saved_focus(quiet=quiet)

    def pin_user_foreground(self) -> None:
        """记下「你正在用的窗口」，挂机时用它把前台还给你。

        多开时前台很可能是**另一个游戏窗口**——那个不能记，否则一会儿
        就把兄弟窗口抢到前台，打断它的打怪节奏。
        """
        try:
            fg = int(win32gui.GetForegroundWindow() or 0)
        except Exception:
            fg = 0
        if not fg or fg == self.hwnd:
            fg = 0
        elif self._is_sibling_window(fg):
            fg = 0
        self._user_fg = fg

    def _is_sibling_window(self, hwnd: int) -> bool:
        """这个窗口是不是同一个游戏（多开的兄弟窗口）。"""
        try:
            title = win32gui.GetWindowText(hwnd) or ""
        except Exception:
            return False
        return is_game_title(title, (self.profile or {}).get("window_title"))

    def restore_user_foreground(self, quiet: bool = False) -> None:
        """把前台还给你（前台/混合模式都生效）；按键本身一直是后台发送的。"""
        fg = int(getattr(self, "_user_fg", 0) or 0)
        self._user_fg = 0
        if not fg:
            return
        with _INPUT_LOCK:
            try:
                if not win32gui.IsWindow(fg):
                    return
                if int(win32gui.GetForegroundWindow() or 0) != self.hwnd:
                    return
                app._force_foreground_window(fg)
                if not quiet:
                    self.log("已把前台还给你（挂机按键继续走后台 PostMessage）")
            except Exception:
                pass

    def _activate_foreground(self) -> bool:
        """强制把游戏切到前台（真实点击前用，不看输入模式）。"""
        with _INPUT_LOCK:
            try:
                if int(win32gui.GetForegroundWindow() or 0) == self.hwnd:
                    return True
            except Exception:
                pass
            try:
                if win32gui.IsIconic(self.hwnd):
                    win32gui.ShowWindow(self.hwnd, win32con.SW_RESTORE)
                    self.sleep(0.25)
            except Exception:
                pass
            ok = bool(app._force_foreground_window(self.hwnd))
            if not ok:
                self.sleep(0.2)
                ok = bool(app._force_foreground_window(self.hwnd))
            if not ok:
                self.log("警告：没能把游戏切到前台，本次不点击（避免点到别的窗口）")
            return ok

    def activate(self) -> bool:
        """把游戏窗口切到前台（只有允许抢占时才真的切）。"""
        if not self.foreground_mode() or self.dry:
            return True
        if not self.allow_grab() and not getattr(self, "force_grab", False):
            return True   # 纯后台模式：不切前台，只发消息
        return self._activate_foreground()

    def click_real(self) -> bool:
        """标定点位是否用真实鼠标点击（默认是；click_mode=background 才走后台）。"""
        mode = str(self.profile.get("click_mode", "real") or "real").lower()
        return mode != "background"

    def _point_belongs_to_self(self, x: int, y: int) -> bool:
        """屏幕点 (x,y) 最上层是不是本游戏窗口（多开窗口重叠时很关键）。"""
        try:
            if not win32gui.IsWindow(int(self.hwnd)):
                return True   # 假窗口/自检：没法查，按“属于自己”处理
            under = int(win32gui.WindowFromPoint((int(x), int(y))) or 0)
            if not under:
                return False
            root = int(win32gui.GetAncestor(under, win32con.GA_ROOT))
            return root == int(self.hwnd)
        except Exception:
            return True   # 查不到时不阻止点击

    def _covering_root(self, x: int, y: int) -> int:
        """屏幕点 (x,y) 上最上层那个窗口的根窗口句柄。"""
        try:
            under = int(win32gui.WindowFromPoint((int(x), int(y))) or 0)
            if not under:
                return 0
            return int(win32gui.GetAncestor(under, win32con.GA_ROOT))
        except Exception:
            return 0

    def _release_topmost_and_cover(self, topmost_set: bool, cover: int) -> None:
        if cover:
            try:
                win32gui.ShowWindow(int(cover), win32con.SW_SHOW)
            except Exception:
                pass
        if topmost_set:
            try:
                win32gui.SetWindowPos(
                    self.hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0,
                    win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
                    | win32con.SWP_NOACTIVATE)
            except Exception:
                pass

    def ensure_foreground(self) -> bool:
        """把游戏窗口切到前台（不看输入模式）。

        多开时后台窗口对 PostMessage 的 M/点击处理可能很慢，甚至画面不更新；
        开地图前先切前台，游戏才会真的处理 M 并把地图渲染出来。
        """
        return self._activate_foreground()

    def _client_to_screen(self, client_x: int, client_y: int):
        try:
            sx, sy = win32gui.ClientToScreen(self.hwnd, (int(client_x), int(client_y)))
            return int(sx), int(sy)
        except Exception:
            return 0, 0

    # -- 输入 --
    def _post(self, message: int, wparam: int, lparam: int) -> bool:
        try:
            win32api.PostMessage(self.hwnd, message, wparam, lparam)
            return True
        except Exception as exc:
            self.last_error = f"PostMessage 失败：{exc}"
            return False

    def click_norm(self, point, keep_cursor: bool = False) -> bool:
        """按**客户区**归一化坐标点击（和标定截图用的同一个坐标系）。

        重要：`capture_client_bgra` 虽然用 PrintWindow 抓了整个窗口，
        但最后会**裁成客户区**再返回（见它里面的 ox/oy + cw/ch 裁剪），
        所以标定截图 / 框选得到的是「客户区归一化坐标」。

        v3.26.4 曾误以为截图是整窗，改成用 GetWindowRect 换算 → 每次点击
        都偏一个标题栏（上边 31px、左边 8px 的量级），标定点就又点不准了。
        这里改回客户区换算：客户区原点 + 归一化 × 客户区宽高。
        """
        if not point:
            return False
        try:
            cl, ct = win32gui.ClientToScreen(self.hwnd, (0, 0))
            _l, _t, cw, ch = win32gui.GetClientRect(self.hwnd)
            cw, ch = int(cw), int(ch)
        except Exception as exc:
            self.last_error = f"取客户区失败：{exc}"
            return False
        if cw <= 0 or ch <= 0:
            return False
        cx = int(round(float(point[0]) * cw))
        cy = int(round(float(point[1]) * ch))
        cx = max(1, min(cw - 2, cx))
        cy = max(1, min(ch - 2, cy))
        sx, sy = int(cl) + cx, int(ct) + cy
        if self.dry:
            self.log(f"[DRY] click client({cx},{cy}) screen({sx},{sy})")
            return True
        # 排查“寻不到路”：这一行说明点算得对不对、窗口是不是前台、点上压着谁
        try:
            fg = int(win32gui.GetForegroundWindow() or 0)
        except Exception:
            fg = 0
        try:
            under = int(win32gui.WindowFromPoint((sx, sy)) or 0)
            root = (int(win32gui.GetAncestor(under, win32con.GA_ROOT))
                    if under else 0)
        except Exception:
            root = 0
        _owner = "本窗口" if root == int(self.hwnd) else f"0x{root:X}"
        _fg = "本窗口" if fg == int(self.hwnd) else f"0x{fg:X}"
        self.last_click_info = {"客户区": (cx, cy), "屏幕": (sx, sy),
                                "前台": _fg, "压着": _owner,
                                "尺寸": f"{cw}x{ch}"}
        self.log(f"[点击] 客户区({cx},{cy}) → 屏幕({sx},{sy})"
                 f" / 客户区 {cw}x{ch} / 前台 {_fg} / 点击点上压着 {_owner}")
        if self.force_grab or self.click_real():
            # 标定点位一律用真实鼠标：切前台 → 移光标点一下 → 光标/前台还原。
            # 后台 PostMessage 在有的游戏里会点歪，角色就“跑乱”。
            return self._grab_click(sx, sy, keep_cursor=keep_cursor,
                                    borrow=True)
        if self.profile.get("prime_activate", True):
            app.prime_background_input(self.hwnd, activate=True)
        ok = app.post_click_client(self.hwnd, cx, cy)
        if not ok:
            self.last_error = "后台点击发送失败"
        return ok

    def _grab_click(self, x: int, y: int, keep_cursor: bool = False,
                    borrow: bool = False) -> bool:
        """真实鼠标点击。x/y 是**屏幕坐标**（click_norm 已按客户区换算好）。

        borrow=True：临时把游戏切到前台、借光标点一下，点完把光标和前台还回去。
        这是标定点位的默认方式；后台 PostMessage 在有的游戏里会点歪，
        角色就“跑乱”。

        整段拿全局输入锁，多开时 4 个窗口共用 _INPUT_LOCK，不会出现
        A 窗口把光标移到地图上、B 窗口又还回去的情况。
        """
        hybrid = self.hybrid_mode()
        with _INPUT_LOCK:
            saved_cursor = None
            blocked = False
            topmost_set = False
            hidden_cover = 0
            if self.profile.get("block_input", True) and self._block_input_ok is not False:
                blocked = block_user_input(True)
                if self._block_input_ok is None:
                    self._block_input_ok = blocked
                    if blocked:
                        self.log("点击时已临时屏蔽外部鼠标键盘"
                                 "（点完立刻恢复；若点击失效请取消勾选）")
                    else:
                        self.log("点击时屏蔽外部鼠标键盘失败（需要以管理员运行）"
                                 "→ 不屏蔽，继续点击")
            if borrow or hybrid or keep_cursor:
                try:
                    saved_cursor = win32api.GetCursorPos()
                except Exception:
                    saved_cursor = None
            try:
                fg = int(win32gui.GetForegroundWindow() or 0)
            except Exception:
                fg = 0
            self._focus_saved = (fg if (borrow or hybrid) and fg
                                 and fg != self.hwnd else 0)
            try:
                ok_fg = (self._activate_foreground() if borrow
                         else self.activate())
                if not ok_fg:
                    self.last_error = "游戏窗口不在前台，已跳过这次点击"
                    return False
                # 多开窗口经常互相重叠：如果目标点上压着的是别的游戏窗口，
                # 这一下就不能点（会把别的窗口的角色点走）。
                topmost_set = False
                hidden_cover = 0
                if not self._point_belongs_to_self(x, y):
                    self._activate_foreground()
                    self.sleep(0.12)
                if not self._point_belongs_to_self(x, y):
                    # 临时把本窗口置顶再点，点完取消置顶
                    try:
                        win32gui.SetWindowPos(
                            self.hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
                            | win32con.SWP_NOACTIVATE)
                        topmost_set = True
                        self.sleep(0.08)
                    except Exception:
                        topmost_set = False
                if not self._point_belongs_to_self(x, y):
                    # 不再隐藏兄弟游戏窗口：隐藏会让它的截图/输入全废，
                    # 多开互相影响。直接跳过这一次，让流程自己重试。
                    cover = self._covering_root(x, y)
                    try:
                        title = (win32gui.GetWindowText(cover) or "") if cover else ""
                    except Exception:
                        title = ""
                    self.last_error = "点击目标被其它窗口挡住"
                    self.log(f"点击目标 ({int(x)},{int(y)}) 被其它窗口挡住"
                             + (f"（0x{cover:X} {title[:24]}）" if cover else "")
                             + " → 跳过这次点击（不隐藏兄弟窗口，避免影响别的号）")
                    self._release_topmost_and_cover(topmost_set, hidden_cover)
                    return False
                # 真正按下鼠标之前再确认一次，并打**当前**前台/压着谁
                try:
                    now_fg = int(win32gui.GetForegroundWindow() or 0)
                except Exception:
                    now_fg = 0
                try:
                    real_window = bool(win32gui.IsWindow(int(self.hwnd)))
                except Exception:
                    real_window = False
                cover_now = (self._covering_root(x, y)
                             if real_window else 0)
                if cover_now and cover_now != int(self.hwnd):
                    self.last_error = "点击前一刻目标点被其它窗口挡住"
                    self.log(f"点击前一刻 ({int(x)},{int(y)}) 上压着 0x{cover_now:X}"
                             " → 跳过这次点击，避免点到别的号")
                    self._release_topmost_and_cover(topmost_set, hidden_cover)
                    return False
                try:
                    self.log(f"[真实点击] 光标 → 屏幕({int(x)},{int(y)})，前台 "
                             + ("本窗口" if now_fg == self.hwnd
                                else f"0x{now_fg:X}")
                             + " / 压着 "
                             + ("本窗口" if (not cover_now
                                            or cover_now == int(self.hwnd))
                                else f"0x{cover_now:X}"))
                    win32api.SetCursorPos((int(x), int(y)))
                    self.sleep(0.05)
                    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                    self.sleep(0.04)
                    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                    self.sleep(0.08)
                    if keep_cursor:
                        # 「按住不放」：光标/前台先别还原，让游戏把提示框弹出来
                        self._hold_saved_cursor = saved_cursor
                        self._hold_saved_focus = self._focus_saved
                        self._focus_saved = 0
                    return True
                except Exception as exc:
                    self.last_error = f"真实鼠标点击失败：{exc}"
                    self.log(self.last_error)
                    return False
            finally:
                if not keep_cursor:
                    if (borrow or hybrid) and saved_cursor is not None:
                        try:
                            win32api.SetCursorPos(saved_cursor)
                        except Exception:
                            pass
                    # 用户要求：抢完鼠标键盘要回到原来的界面。
                    if borrow:
                        self._restore_saved_focus(quiet=True)
                    elif hybrid:
                        self.release_focus(quiet=True)
                self._release_topmost_and_cover(topmost_set, hidden_cover)
                if blocked:
                    block_user_input(False)

    def release_hold(self) -> None:
        """结束「按住不放」（疲劳提示那种）：把光标/前台还原。"""
        saved = getattr(self, "_hold_saved_cursor", None)
        focus = int(getattr(self, "_hold_saved_focus", 0) or 0)
        self._hold_saved_cursor = None
        self._hold_saved_focus = 0
        if saved is None and not focus:
            return
        with _INPUT_LOCK:
            if saved is not None:
                try:
                    win32api.SetCursorPos(saved)
                except Exception:
                    pass
            if focus:
                try:
                    if int(win32gui.GetForegroundWindow() or 0) == self.hwnd:
                        app._force_foreground_window(focus)
                except Exception:
                    pass

    def tap(self, name: str, hold: float = 0.05) -> bool:
        """后台投递按键（前台模式下也用投递，避免输入法把按键吃掉）。"""
        if not name:
            return False
        vk = app._vk_from_key_name(str(name))
        if vk is None:
            self.log(f"[警告] 不认识的按键名：{name}")
            return False
        if self.dry:
            return True
        try:
            scan = int(win32api.MapVirtualKey(vk, 0)) & 0xFF
        except Exception:
            scan = 0
        # 按键一律走 PostMessage：真实 keybd_event 会被中文输入法截成
        # VK_PROCESSKEY(229)，游戏就收不到 A / M 了；点击才需要真实鼠标。
        self.prime_background_input()
        target = self.message_target()
        if target != self.hwnd and not getattr(self, "_logged_target", False):
            self._logged_target = True
            self.log(f"按键投递到焦点子窗口 0x{target:X}（Unity 常见）")
        down_lp = 1 | (scan << 16)
        up_lp = down_lp | 0xC0000000
        ok = self._post_aux(target, win32con.WM_KEYDOWN, vk, down_lp)
        if hold > 0:
            self.sleep(hold)
        ok = self._post_aux(target, win32con.WM_KEYUP, vk, up_lp) and ok
        return ok


# ---------------------------------------------------------------------------
# 流程
# ---------------------------------------------------------------------------


class _OcrWorker(threading.Thread):
    """后台读血量（玩家 / BOSS 血量）：攻击循环只读缓存，不会被 OCR 卡住。

    以前 hp_now()/BOSS 血量 OCR 是在攻击循环里同步做的（截图 ~0.1-0.3s +
    OCR ~0.5s），所以每 2 秒就停一下，手感就是"平A一顿一顿的"。
    """

    def __init__(self, runner: "DungeonRunner"):
        super().__init__(daemon=True)
        self.runner = runner
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        r = self.runner
        while not self._stop.wait(0.1):
            jobs = list(getattr(r, "_ocr_jobs", []))
            now = time.monotonic()
            for key, every in jobs:
                if self._stop.is_set():
                    return
                if now < r._ocr_next.get(key, 0.0):
                    continue
                r._ocr_next[key] = now + max(0.5, float(every))
                try:
                    if key == "hp":
                        val = r._read_hp_sync()
                    elif key == "boss_hp":
                        val = r._read_boss_hp_text_sync()
                    else:
                        continue
                except Exception:
                    val = None
                with r._ocr_res_lock:
                    r._ocr_results[key] = (val, time.monotonic())


class DungeonRunner:
    """三步流程：进本 → BOSS 点挂机 → 退出。"""

    def __init__(self, game, profile: dict,
                 log: Optional[Callable[[str], None]] = None,
                 stop_event=None, verbose: bool = False):
        self.game = game
        self.p = profile
        self._log = log or print
        self.stop_event = stop_event
        self.verbose = bool(verbose)
        self.stats = {"ok": 0, "fail": 0, "failed_streak": 0}
        self.stopped = False
        self._last_frame = None
        self._last_map_frame = None    # 按过开图键之后的一帧（给点击日志/对比用）
        # 按 3.25.17 的做法，不靠画面猜：按了 M、但还没成功点到地图点
        # → 地图很可能还开着，下一次不要再按 M（再按一次会关掉）。
        self._map_assumed_open = False
        # 设置/菜单界面：上次处理时间 + OCR 探测节流（只在画面很灰时才 OCR）
        self._settings_cleared_at = 0.0
        self._last_settings_probe = -999.0
        self._last_settings_text_probe = -999.0
        # 进本时的疲劳值（退出前用来核对有没有真的打完）
        self._entry_fatigue = None
        self._entry_fatigue_checked = False   # 这次进本有没有尝试读过疲劳
        self._fatigue_fail = 0                # 连续多少次没读到疲劳
        self._boss_slot_held = False           # 当前是否占着「分批」名额
        self._waiting_at_farm = False          # 等名额时是否已经在打怪点
        self.limit_reached_flag = False        # 副本次数是否已用完（给 UI 用）
        self._fail_retryable = False           # 这次失败是不是“可以重试”的
        self._last_ocr_area = ("", None)      # 上一次 OCR 读的是哪块区域
        self._last_fatigue_value = None
        # 上一次 BOSS 战从什么时候开始 / 上限多少（退出前原地挂机算剩余时间用）
        self._last_fight_started = None
        self._last_fight_limit = 0.0
        # 这一轮 BOSS 是否已经被「疲劳差值」确认打完（确认了就直接退，不再拦）
        self._boss_dead_confirmed = False
        self.log_tag = "[副本]"
        self._switch_to: Optional[str] = None
        self._mode: Optional[str] = None   # 联动模式：farm / boss
        # 开打时拍下来的「BOSS 血量图标」基准；图标没了就判死
        self._boss_icon_sigs: list[list[float]] = []
        self._boss_icon_color = None
        self._hp_seen = False
        self._hp_ocr_at = -1.0
        self._hp_ocr_visible = True
        self._hp_ocr_skips = 0
        self._hp_skipped = False
        self._hp_ocr_logged = False
        self._hp_ocr_busy = 0
        self._last_progress_seen = False
        self._ocr_worker = None
        self._ocr_jobs: list = []
        self._ocr_next: dict = {}
        self._ocr_results: dict = {}
        self._ocr_res_lock = threading.Lock()
        self._last_hp_detail = ""
        self._icon_checks = 0
        self._icon_miss_shot = False
        self._last_hp_metric = "图标相似度"
        # 上一次点击的坐标/前台/压着谁（步骤日志用）
        self.last_click_info: dict = {}
        self._fail_reason = ""
        self._round_no = 0
        # 结构化步骤日志（每轮建一个 trace 文件，见 flow_log.py）
        self.trace = None

    # -- 日志 / 工具 --
    def log(self, text: str) -> None:
        text = f"{self.log_tag} {text}"
        trace = getattr(self, "trace", None)
        if trace is not None:
            trace.note(text)
        else:
            self._log(text)

    def kind_name(self) -> str:
        return "副本"

    def _new_trace(self, title: str = "") -> None:
        """开一个新 trace（每轮一个文件；上一轮没走完就先收掉）。"""
        old = getattr(self, "trace", None)
        if old is not None and not getattr(old, "closed", True):
            try:
                old.summary(False, "上一轮中断（没走完）")
            except Exception:
                pass
        try:
            hwnd = int(getattr(self.game, "hwnd", 0) or 0)
        except Exception:
            hwnd = 0
        if hwnd <= 0:
            # 自检用的假窗口（hwnd=0）：不写 trace 文件，别把真日志挤掉
            self.trace = None
            return
        try:
            self.trace = flow_log.StepLog(
                self.kind_name(), hwnd, log=self._log,
                title=str(title or self.log_tag),
            )
        except Exception:
            self.trace = None

    def _stopping(self) -> bool:
        if self.stop_event is not None and self.stop_event.is_set():
            self.stopped = True
        return self.stopped

    def _sec(self, group: str, key: str, default: float) -> float:
        return float((self.p.get(group) or {}).get(key, default))

    def _key(self, name: str, default: str = "") -> str:
        return str((self.p.get("keys") or {}).get(name, default) or default)

    def _farm(self) -> dict:
        return self.p.get("farm") or {}

    # -- 画面 --
    def grab(self):
        frame = self.game.grab()
        if frame is None:
            self.log(f"截图失败：{getattr(self.game, 'last_error', '')}")
            return None
        self._last_frame = frame
        return frame

    def frame_diff(self, a, b) -> float:
        """两张截图不一样的程度（0=完全一样，1=差很多）。用于判断“人停下来了没”。"""
        try:
            w = min(a[0], b[0])
            h = min(a[1], b[1])
            pa = frame_array(a)[:h, :w, :3].astype(np.int16)
            pb = frame_array(b)[:h, :w, :3].astype(np.int16)
            step_y = max(1, h // 32)
            step_x = max(1, w // 32)
            pa = pa[::step_y, ::step_x]
            pb = pb[::step_y, ::step_x]
            return float(np.abs(pa - pb).mean() / 255.0)
        except Exception:
            return 1.0

    def gray_metrics(self, frame=None):
        """返回画面灰度指标 dict，拿不到返回 None。只计算、不按 ESC。"""
        fr = self.grab() if frame is None else frame
        if fr is None:
            return None
        try:
            arr = frame_array(fr)[:, :, :3].astype(np.int16)
            h, w = arr.shape[:2]
            if h <= 0 or w <= 0:
                return None
            step = max(1, min(h, w) // 48)
            small = arr[::step, ::step]
            b, g, r = small[..., 0], small[..., 1], small[..., 2]
            mx = np.maximum(np.maximum(r, g), b)
            mn = np.minimum(np.minimum(r, g), b)
            sat = mx - mn
            val = (r + g + b) // 3
            return {
                "frac": float((sat <= 16).mean()),
                "sat": float(sat.mean()),
                "std": float(val.std()),
                "val": float(val.mean()),
            }
        except Exception:
            return None

    def log_gray_probe(self, where: str, frame=None) -> None:
        """把当前画面的灰度指标写日志（用于调阈值，不按 ESC）。"""
        m = self.gray_metrics(frame)
        if not m:
            return
        self.log(f"[灰检测] {where}: 近灰 {m['frac'] * 100:.0f}% / "
                 f"饱和 {m['sat']:.0f} / 亮度波动 {m['std']:.0f} / "
                 f"亮度 {m['val']:.0f}")

    # OCR 里出现这些词就当成“设置/系统菜单”真的开了（正面证据，不是盲猜）
    SETTINGS_TEXT_KEYS = ("设置", "音效", "画质", "分辨率", "返回游戏",
                          "退出游戏", "按键设置", "音量", "界面设置")

    def looks_like_settings_text(self, text) -> bool:
        """注意：不能只看 “设置” 两个字——疲劳提示里本身就带“设置”
        （OCR 会把背后的设置按钮一起读进来），之前就因此误按了 ESC。
        """
        t = str(text or "")
        if any(k in t for k in ("疲劳", "击杀", "掉落", "经验", "血量")):
            return False
        return any(k in t for k in ("音效", "画质", "分辨率", "返回游戏",
                                    "退出游戏", "音量", "按键设置", "界面设置"))

    def settings_text_evidence(self, frame=None, where: str = "") -> str:
        """用 OCR 找“设置/菜单真的开着”的正面证据；读到返回文字，读不到返回 ""。

        只做识别、不按键。设置菜单整屏都是字，所以疲劳区域没读到时再全屏读一次
        （只有画面很灰时才会走到这里，正常打怪不会多花 OCR 时间）。
        """
        if not hasattr(self.game, "client_size"):   # 假窗口（自检）不做真 OCR
            return ""
        fr = self.grab() if frame is None else frame
        if fr is None:
            return ""
        w, h, data = fr
        # 只读「已经框选好的区域」，不再整屏 OCR：
        #   · 疲劳区域（设置菜单开着时它会被菜单文字盖住）
        #   · 进本弹窗 / 退出弹窗 的 ROI
        #   · 玩家血量区域
        # 这些都读不到才退回整屏（保底，保证“有没有设置菜单”这个判断不丢）。
        norms = []
        rois = [self.fatigue_roi(),
                (self.p.get("enter") or {}).get("dialog"),
                (self.p.get("exit") or {}).get("dialog"),
                self._farm().get("dialog"),
                None]
        for item in rois:
            if isinstance(item, dict):
                item = item.get("roi")
            if item:
                norms.append(item)
        hp_roi = self._farm().get("hp_roi")
        if hp_roi:
            norms.append(hp_roi)
        rects = []
        for norm in norms:
            try:
                rects.append(app.roi_from_norm(
                    tuple(float(v) for v in norm), w, h))
            except Exception:
                continue
        # 保底：以上都推不出来（也没框过）才整屏
        if not rects:
            rects.append((0, 0, w, h))
        for rect in rects:
            try:
                if not _OCR_LOCK.acquire(timeout=2.0):
                    return ""
                try:
                    text = app.ocr_text_from_bgra(data, w, h, rect)
                finally:
                    _OCR_LOCK.release()
            except Exception:
                continue
            if self.looks_like_settings_text(text):
                self.log(f"OCR 读到设置/菜单文字（{text.strip()[:40]}）"
                         + (f"（{where}）" if where else ""))
                return text
        return ""

    def _press_esc_close_settings(self, where: str = "") -> bool:
        """**有 OCR 证据后**才按 ESC 关设置；按完再 OCR 确认，最多 2 下。

        ESC 在这个游戏里是“打开设置”的键：没证据就按会把菜单按出来。
        """
        for i in range(2):
            if self._stopping():
                return True
            self.log("检测到设置/菜单界面"
                     + (f"（{where}）" if where else "")
                     + f" → 按 ESC 关掉（{i + 1}/2，有 OCR 证据才按）")
            self.game.tap("esc")
            self.game.sleep(0.6)
            if not self.settings_text_evidence(where=where):
                self.log("设置界面已关闭，继续")
                self._settings_cleared_at = self.game.now()
                return True
        self._settings_cleared_at = self.game.now()
        self.log("按了 2 下 ESC 仍读到设置文字 → 先继续（不再盲按）")
        return True

    def detect_settings_by_ocr(self, where: str = "",
                               press: bool = True) -> bool:
        """OCR 读到“设置/音效…”才算设置界面开着；press=True 时按 ESC 关掉。"""
        if not self.settings_text_evidence(where=where):
            return False
        if not press:
            return True
        self._press_esc_close_settings(where)
        return True

    def settings_overlay_visible(self, frame=None, force: bool = False) -> bool:
        """画面是不是“整片变灰”的菜单/设置界面（**只判断，不按键**）。

        正常游戏画面近灰只有 2~8%；这里要求 >= 75% 近灰 + 低饱和 + 亮度均匀。
        force 参数保留兼容（以前区分两套阈值，现在不再需要）。
        """
        m = self.gray_metrics(frame)
        if not m:
            return False
        gray = (m["frac"] >= 0.75 and m["sat"] <= 25.0
                and m["std"] <= 55.0 and 45.0 <= m["val"] <= 210.0)
        if gray:
            self.log(f"画面变灰：近灰 {m['frac'] * 100:.0f}% / "
                     f"饱和 {m['sat']:.0f} / 波动 {m['std']:.0f} / "
                     f"亮度 {m['val']:.0f}")
        return gray

    def _recover_settings_if_visible(self, where: str = "",
                                     frame=None,
                                     force_probe: bool = False) -> bool:
        """等待/挂机时兜底：画面灰到像菜单才 OCR 找证据，有证据才按 ESC。

        正常彩色画面只看一眼灰度就返回，不 OCR、不按键。
        force_probe=True：等待快超时（已经卡住）时，即使画面不够灰也 OCR 一次，
        防止半透明菜单/浅灰场景把锚点挡住没人管（15 秒最多一次）。
        """
        m = self.gray_metrics(frame)
        if not m:
            return False
        gray_like = (m["frac"] >= 0.75 and m["sat"] <= 25.0
                     and m["std"] <= 55.0 and 45.0 <= m["val"] <= 210.0)
        if not gray_like:
            if not force_probe:
                return False
            if self.game.now() - self._last_settings_text_probe < 15.0:
                return False
            self._last_settings_text_probe = self.game.now()
        else:
            if self.game.now() - self._last_settings_probe < 3.0:
                return False
            self._last_settings_probe = self.game.now()
        if not self.settings_text_evidence(frame=frame, where=where):
            if gray_like:
                self.log(f"画面很灰（{where}）但 OCR 没读到设置文字 "
                         "→ 不按 ESC（避免把设置菜单按出来）")
            return False
        return self._press_esc_close_settings(where)

    def clear_settings_overlay(self, where: str = "",
                               force: bool = False) -> bool:
        """画面像设置/菜单时，**OCR 有证据才**按 ESC 关掉。"""
        if self._stopping():
            return False
        visible = self.settings_overlay_visible(force=force)
        if not visible:
            return False
        if not self.settings_text_evidence(where=where):
            self.log("画面很灰，但 OCR 没读到设置文字 "
                     "→ 不按 ESC（避免把设置按出来）")
            return False
        return self._press_esc_close_settings(where)

    def wait_scene_still(self, seconds: float = 0.8, timeout: float = 12.0,
                         diff_thresh: float = 0.015) -> bool:
        """等人停下来：连续 seconds 秒画面几乎不变就算静止。"""
        poll = max(0.05, float((self.p.get("detect") or {}).get("poll", 0.2)))
        start = self.game.now()
        still_since = None
        prev = self.grab()
        while not self._stopping() and self.game.now() - start < timeout:
            self.game.sleep(poll)
            cur = self.grab()
            if prev is None or cur is None:
                prev = cur
                continue
            diff = self.frame_diff(prev, cur)
            prev = cur
            if diff <= diff_thresh:
                if still_since is None:
                    still_since = self.game.now()
                if self.game.now() - still_since >= seconds:
                    self.log(f"画面已静止 {seconds:.1f}s（差异 {diff:.3f}）→ 到位")
                    return True
            else:
                still_since = None
        self.log(f"等了 {timeout:.0f}s 画面还在动（可能在走路/打架）")
        return False

    def _detect_cfg(self, key: str, default: float) -> float:
        return float((self.p.get("detect") or {}).get(key, default))

    def anchor_metrics(self, spec: dict, frame) -> tuple[float, float]:
        """返回 (相似度, 非背景占比)。没 sig 时相似度返回 -1。"""
        roi = (spec or {}).get("roi")
        if not roi or frame is None:
            return -1.0, 0.0
        patch = crop_norm(frame, roi)
        ink = ink_ratio(patch)
        sig = spec.get("sig")
        if not sig:
            return -1.0, ink
        grid = int(spec.get("grid", 12))
        tol = float(spec.get("tol", 18.0))
        cur = signature(patch, grid)
        templates = [t for t in (spec.get("sigs") or []) if t]
        if sig:
            templates.insert(0, sig)
        if not templates:
            return -1.0, ink
        best = max(similarity(t, cur, tol) for t in templates)
        search = float(spec.get("search", 1.0) or 1.0)
        if search > 1.02:
            best = max(best, self._search_similarity(spec, frame, search))
        return best, ink

    def _search_similarity(self, spec: dict, frame, search: float) -> float:
        """在放大后的区域里滑动搜索，取所有样本里最像的。"""
        """在大一圈的区域里滑动找最像的位置（BOSS 会走会晃，不能只比原位）。"""
        try:
            rx, ry, rw, rh = (float(v) for v in spec["roi"])
            dx = rw * (search - 1.0) / 2.0
            dy = rh * (search - 1.0) / 2.0
            bx = max(0.0, rx - dx)
            by = max(0.0, ry - dy)
            big = [bx, by, min(1.0 - bx, rw + 2 * dx), min(1.0 - by, rh + 2 * dy)]
            arr = crop_norm(frame, big)
            if arr.size == 0:
                return 0.0
            templates = [t for t in (spec.get("sigs") or []) if t]
            if spec.get("sig"):
                templates.insert(0, spec["sig"])
            if not templates:
                return 0.0
            grid = int(spec.get("grid", 12))
            tol = float(spec.get("tol", 30.0))
            h, w = arr.shape[:2]
            cell = max(3, min(h, w) // grid)
            span = cell * grid
            if span > h or span > w:
                whole = signature(arr, grid)
                return max(similarity(t, whole, tol) for t in templates)
            step = max(1, cell // 2)
            best = 0.0
            y = 0
            while y + span <= h:
                x = 0
                while x + span <= w:
                    patch = arr[y:y + span, x:x + span]
                    win = signature(patch, grid)
                    for t in templates:
                        sim = similarity(t, win, tol)
                        if sim > best:
                            best = sim
                            if best >= 0.99:
                                return best
                    x += step
                y += step
            whole = signature(arr, grid)
            for t in templates:
                best = max(best, similarity(t, whole, tol))
            return best
        except Exception:
            return 0.0

    def anchor_visible(self, spec: dict, frame) -> bool:
        """锚点是否“和标定时一样”。

        判定用两条路（任一条满足即可，解决“明明在、就是差一点”的问题）：
          1) 相似度 ≥ sim（默认 0.80）
          2) 相似度 ≥ sim_loose（默认 0.60）且区域内容占比 ≥ ink_min（默认 0.05）
        """
        if not isinstance(spec, dict):
            return False
        sim_th = float(spec.get("sim") or self._detect_cfg("sim", 0.80))
        loose = float(spec.get("sim_loose")
                      or self._detect_cfg("sim_loose", 0.60))
        ink_min = float(spec.get("ink_min")
                        or self._detect_cfg("ink_min", 0.05))
        sim, ink = self.anchor_metrics(spec, frame)
        if sim < 0:
            return ink > max(0.15, ink_min)
        return sim >= sim_th or (sim >= loose and ink >= ink_min)

    def enter_dialog_spec(self) -> dict:
        return ((self.p.get("enter") or {}).get("dialog") or {})

    def exit_dialog_spec(self) -> dict:
        return ((self.p.get("exit") or {}).get("dialog") or {})

    def dialog_visible(self, frame) -> bool:
        """进本弹窗是否出现（只认「进本」那份区域）。"""
        return self.anchor_visible(self.enter_dialog_spec(), frame)

    def exit_dialog_visible(self, frame) -> bool:
        """退出副本的确认弹窗是否出现（只认「退出」那份区域）。"""
        return self.anchor_visible(self.exit_dialog_spec(), frame)

    def wait_anchor(self, spec: dict, timeout: float, poll: float,
                    desc: str) -> bool:
        """等某个锚点出现（连续 2 帧命中就算）。

        如果等到一半被 ESC 打开了设置菜单，先 OCR 找证据关掉，再重新计时。
        """
        if not (spec or {}).get("roi"):
            return False
        start = self.game.now()
        hits = 0
        recovered = 0
        while not self._stopping() and self.game.now() - start < timeout:
            frame = self.grab()
            if (frame is not None and recovered < 2
                    and self._recover_settings_if_visible(
                        desc, frame,
                        force_probe=(self.game.now() - start) >= timeout * 0.6)):
                recovered += 1
                hits = 0
                start = self.game.now()
                continue
            if self.anchor_visible(spec, frame):
                hits += 1
                if hits >= 2:
                    self.log(f"识别到{desc}（{self.game.now() - start:.1f}s）")
                    return True
            else:
                hits = 0
            self.game.sleep(poll)
        return False

    # ---- 后台 OCR（血量）----
    def start_ocr_worker(self, jobs) -> None:
        """启动后台 OCR；jobs = [(key, every_seconds), ...]。

        任务没变就复用现有线程（farm_round 会反复调 combat，别反复起停线程）。
        """
        jobs = [(str(k), float(e)) for k, e in (jobs or [])]
        if self._ocr_worker is not None and list(self._ocr_jobs) == jobs:
            return
        self.stop_ocr_worker()
        self._ocr_jobs = list(jobs)
        self._ocr_next = {}
        self._ocr_results = {}
        if not self._ocr_jobs:
            return
        worker = _OcrWorker(self)
        self._ocr_worker = worker
        worker.start()

    def stop_ocr_worker(self) -> None:
        worker = getattr(self, "_ocr_worker", None)
        self._ocr_worker = None
        if worker is not None:
            worker.stop()
            try:
                worker.join(1.0)
            except Exception:
                pass

    def _ocr_value(self, key):
        with self._ocr_res_lock:
            item = self._ocr_results.get(key)
        return item[0] if item else None

    def _read_hp_sync(self):
        """同步读一次玩家血量（后台 OCR 线程用）。"""
        fn = self.hp_now
        try:
            return fn(from_worker=True)
        except TypeError:          # 单测里可能把 hp_now 换成无参 lambda
            return fn()

    def _read_boss_hp_text_sync(self) -> str:
        return self.boss_hp_ocr_text()

    def hp_now(self, from_worker: bool = False):
        """OCR 当前血量；没配区域返回 None。

        有后台 OCR 线程时**直接读缓存**（不阻塞攻击循环）；没有线程时
        （probe / 单测 / CLI）才现场截图 + OCR。

        两个坑（都会导致"永远不喝药"）已修：
          · 必须**现拍一张**：_last_frame 在打怪阶段还是进本前的旧图（血是满的）；
          · ocr_hp_from_bgra 要的是**归一化**区域，以前又换算成像素 rect 传进去，
            等于把 (139,96,196,54) 当成 0.139/0.096/... 去裁图 → 永远读不到数字。
        """
        roi = self._farm().get("hp_roi")
        if not roi:
            return None
        if self._ocr_worker is not None and not from_worker:
            return self._ocr_value("hp")
        frame = self.grab()
        if frame is None:
            return None
        w, h, data = frame
        try:
            roi_norm = tuple(float(v) for v in roi)
            # 多开时 OCR 引擎是共用的：先不阻塞抢一下，抢不到再等 0.6 秒，
            # 还抢不到就这轮跳过（不让某个窗口一直霸占/一直等）。
            got_lock = _OCR_LOCK.acquire(blocking=False)
            if not got_lock:
                got_lock = _OCR_LOCK.acquire(timeout=0.6)
            if not got_lock:
                self._hp_ocr_busy += 1
                return None
            try:
                current, maximum, text = app.ocr_hp_from_bgra(
                    data, w, h, roi_norm)
            finally:
                _OCR_LOCK.release()
            if not self._hp_ocr_logged:
                self._hp_ocr_logged = True
                if current is None:
                    self.log(f"血量识别失败：{text}（区域 {roi}）")
                else:
                    self.log(f"血量识别 OK：{current}"
                             + (f"/{maximum}" if maximum else "")
                             + f"（阈值 {self._farm().get('hp_threshold') or 0}）")
            return current
        except Exception as exc:
            self.log(f"血量识别异常：{type(exc).__name__}: {exc}")
            return None

    def probe(self) -> dict:
        """给界面用：进本弹窗 / 退出弹窗 / 血量 分别报告。"""
        frame = self.grab()
        if frame is None:
            return {}
        out = {}
        checks = (
            ("进本弹窗", self.enter_dialog_spec()),
            ("退出弹窗", self.exit_dialog_spec()),
            ("BOSS身形", self._anchor_of("boss_present")),
        )
        for name, spec in checks:
            if not (spec or {}).get("roi"):
                out[name] = "未标定"
                continue
            sim, ink = self.anchor_metrics(spec, frame)
            th = float((spec or {}).get("sim")
                       or self._detect_cfg("sim", 0.80))
            hit = self.anchor_visible(spec, frame)
            out[name] = (f"{'命中' if hit else '未命中'}"
                         f"(相似度 {sim:.2f}/{th:.2f} 占比 {ink:.2f})")
        hp_spec = self._anchor_of("boss_hp")
        if (hp_spec or {}).get("roi"):
            patch = crop_norm(frame, hp_spec["roi"])
            ratio = self.boss_hp_ratio()
            ink = ink_ratio(patch)
            extra = ""
            if self._boss_icon_sigs:
                grid = int((hp_spec or {}).get("grid", 12) or 12)
                tol = float((hp_spec or {}).get("tol", 30.0) or 30.0)
                csig = color_signature(patch, grid)
                best = max(color_similarity(csig, ref, tol)
                           for ref in self._boss_icon_sigs)
                same = same_color_ratio(
                    patch, getattr(self, "_boss_icon_color", None),
                    int((hp_spec or {}).get("color_tol", 40) or 40))
                extra = (f" / 同色 {same * 100:.0f}%"
                         f" / 图标相似度 {best * 100:.0f}%")
            out["BOSS血量图标"] = (
                (f"亮度 {ratio * 100:.0f}%" if ratio is not None else "亮度读取失败")
                + f" / 内容 {ink * 100:.0f}%" + extra
            )
        prog = self._progress_spec()
        if (prog or {}).get("roi"):
            out["加载进度条"] = f"{self.progress_fill() * 100:.0f}%"
        hp = self.hp_now()
        if hp is not None:
            out["hp"] = hp
        return out

    # -- 骑乘检查 --
    def mount_text_now(self) -> str:
        """OCR 宠物文本区域，返回识别到的文字（没标区域 / 失败返回空）。"""
        cfg = self.p.get("mount") or {}
        roi = cfg.get("text_roi")
        if not roi:
            return ""
        frame = self._last_frame or self.grab()
        if frame is None:
            return ""
        w, h, data = frame
        try:
            rect = app.roi_from_norm(tuple(float(v) for v in roi), w, h)
            return (app.ocr_text_from_bgra(data, w, h, rect) or "").strip()
        except Exception as exc:
            self.log(f"骑乘文本识别异常：{type(exc).__name__}: {exc}")
            return ""

    def mount_state(self):
        """返回 'mounted' / 'need_mount' / 'unknown'。

        规则（按你说的）：宠物文本上写「骑乘」= 还没骑，要点；
        写「休息」= 已经在骑，不用点。
        """
        cfg = self.p.get("mount") or {}
        need = str(cfg.get("mount_text") or "骑乘")
        rest = str(cfg.get("rest_text") or "休息")
        text = self.mount_text_now()
        if text:
            compact = "".join(text.split())
            self.log(f"宠物文本：{compact}")
            if rest and rest in compact:
                return "mounted"
            if need and need in compact:
                return "need_mount"
            self.log(f"文本「{compact}」里既没有「{need}」也没有「{rest}」，按未骑乘处理")
            return "need_mount"
        # 没框文本区域：退回旧的图形标记判断
        spec = cfg.get("state") or {}
        if (spec or {}).get("roi"):
            frame = self._last_frame or self.grab()
            if frame is not None and self.anchor_visible(spec, frame):
                return "mounted"
            return "need_mount"
        return "unknown"

    def mount_ok(self) -> bool:
        """True = 已经骑乘（文本是「休息」）。"""
        return self.mount_state() == "mounted"

    def ensure_mount(self) -> None:
        """每次寻路前按一下 S，看宠物文本：写「骑乘」就点一下，写「休息」就不动。"""
        cfg = self.p.get("mount") or {}
        if not cfg.get("enabled", True):
            return
        has_text = bool(cfg.get("text_roi"))
        has_anchor = bool((cfg.get("state") or {}).get("roi")
                          or (cfg.get("dialog") or {}).get("roi"))
        if not (has_text or has_anchor):
            self.log("没标骑乘文本区域，跳过骑乘检查")
            return

        key = str(cfg.get("key") or "s")
        close_key = str(cfg.get("close_key") or key)
        dialog = cfg.get("dialog") or {}
        poll = max(0.2, float((self.p.get("detect") or {}).get("poll", 0.5)))
        mount_pt = cfg.get("mount_pt")
        settle = float(cfg.get("settle", 1.2))

        self.log(f"按「{key}」打开骑乘面板，看宠物文本")
        self.game.tap(key)
        if (dialog or {}).get("roi"):
            if not self.wait_anchor(dialog, float(cfg.get("wait", 4.0)), poll,
                                    "骑乘弹窗"):
                self.log("没识别到骑乘弹窗，跳过骑乘检查")
                return
        else:
            self.game.sleep(1.0)

        state = self.mount_state()
        if state == "mounted":
            self.log("宠物文本是「休息」→ 已经骑乘，不用点")
        elif state == "need_mount":
            if mount_pt:
                self.log("宠物文本是「骑乘」→ 点一下骑乘")
                if not self.game.click_norm(mount_pt):
                    self.log("点「骑乘」失败（窗口可能不在前台）")
                self.game.sleep(settle)
                self.log("骑乘后："
                         + ("宠物文本是「休息」✓" if self.mount_ok()
                            else "文本还不是「休息」，下一轮再查"))
            else:
                self.log("文档是「骑乘」但没标「骑乘」按钮位置，无法自动骑")
        else:
            self.log("没标骑乘文本区域，跳过")

        self.game.tap(close_key)
        self.game.sleep(0.6)

    # -- 动作 --
    # -- 动作 --
    # 地图面板里一定有的栏目名（判断“这是不是地图”用）
    MAP_PANEL_TEXTS = ("当前位置", "当前所在", "自动寻路", "传送门", "危险区域")

    def map_ocr_roi(self):
        """「地图面板」在客户区里的归一化区域 (x, y, w, h)；推不出来返回 None。

        优先用配置 detect.map_ocr_roi（想省事/更准可以在界面里框一次）；
        否则用**已有标定**自动推：
          · 取「副本入口 / 打怪点 / BOSS 点」这几个地图点，它们在面板里；
          · 面板比这几个点大一圈，所以左右各扩 25%、上下各扩 55%/35%；
          · 最后限制在屏幕内，并保证不小于 0.15 x 0.10。
        这样不用新框任何东西，就能把整屏 OCR 缩到一块区域。
        """
        det = self.p.get("detect") or {}
        roi = det.get("map_ocr_roi")
        if isinstance(roi, (list, tuple)) and len(roi) == 4:
            try:
                x, y, rw, rh = (float(v) for v in roi)
                if rw >= 0.05 and rh >= 0.04:
                    return (max(0.0, x), max(0.0, y),
                            min(1.0 - max(0.0, x), rw),
                            min(1.0 - max(0.0, y), rh))
            except (TypeError, ValueError):
                pass
        pts = []
        for group, key in (("enter", "dungeon_pt"), ("farm", "farm_pt"),
                           ("farm", "boss_pt")):
            pt = (self.p.get(group) or {}).get(key)
            try:
                if pt and len(pt) >= 2:
                    pts.append((float(pt[0]), float(pt[1])))
            except (TypeError, ValueError):
                pass
        if not pts:
            return None
        xs = [p0[0] for p0 in pts]
        ys = [p0[1] for p0 in pts]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        # 面板比点位大一圈（边距按实测日志调的：
        # 地图面板文字大约在 x 0.47~0.75 / y 0.16~0.47，点位在面板中间偏下）
        left = max(0.0, x0 - 0.15)
        right = min(1.0, x1 + 0.22)
        top = max(0.0, y0 - 0.28)
        bottom = min(1.0, y1 + 0.12)
        w = max(0.15, right - left)
        h = max(0.10, bottom - top)
        # 面积最多占 40% 屏：万一标定点很分散，也别退化成“几乎整屏”
        if w * h > 0.40:
            scale = (0.40 / (w * h)) ** 0.5
            cx, cy = left + w / 2.0, top + h / 2.0
            w *= scale
            h *= scale
            left = max(0.0, min(1.0 - w, cx - w / 2.0))
            top = max(0.0, min(1.0 - h, cy - h / 2.0))
        if left + w > 1.0:
            left = max(0.0, 1.0 - w)
        if top + h > 1.0:
            top = max(0.0, 1.0 - h)
        return (left, top, w, h)

    def ocr_region_text(self, roi_norm, frame=None) -> str:
        """只 OCR 一块归一化区域（拿不到区域/失败返回 ""）。"""
        if not roi_norm:
            return ""
        fr = self.grab() if frame is None else frame
        if fr is None:
            return ""
        w, h, data = fr
        try:
            rect = app.roi_from_norm(tuple(float(v) for v in roi_norm), w, h)
        except Exception:
            return ""
        if rect[2] < 8 or rect[3] < 8:
            return ""
        try:
            if not _OCR_LOCK.acquire(timeout=4.0):
                return ""
            try:
                return (app.ocr_text_from_bgra(data, w, h, rect) or "").strip()
            finally:
                _OCR_LOCK.release()
        except Exception:
            return ""

    def ocr_map_text(self, frame=None) -> str:
        """OCR「地图面板」那一块（不再整屏）。

        整屏 OCR 要缩放到 1280 宽跑 ONNX，4 开时很吃 CPU/内存；
        地图面板只占屏幕一部分，点位/说明都在里面。
        连面板区域都推不出来时，才退回整屏（保底，不改变功能）。
        """
        roi = self.map_ocr_roi()
        if roi:
            # 推得出面板区域就只用它：读不到字也返回 ""，
            # 不再退回整屏（退回整屏等于优化白做，而且照样读不到）。
            self._last_ocr_area = ("地图区域", roi)
            return self.ocr_region_text(roi, frame)
        self._last_ocr_area = ("整屏（没推不出发地图区域）", None)
        return self.ocr_full_text(frame)

    def ocr_full_text(self, frame=None) -> str:
        """整屏 OCR（**只用于排查问题**，不参与任何判定）。"""
        fr = self.grab() if frame is None else frame
        if fr is None:
            return ""
        w, h, data = fr
        try:
            if not _OCR_LOCK.acquire(timeout=4.0):
                return ""
            try:
                return app.ocr_text_from_bgra(data, w, h, (0, 0, w, h)) or ""
            finally:
                _OCR_LOCK.release()
        except Exception:
            return ""

    # -- 开地图 --
    def open_map_key(self) -> str:
        """开地图键（跨图流程会换成自己的 cross.map_key）。"""
        return self._key("open_map", "m")

    def _foreground_desc(self) -> str:
        """当前前台窗口的描述（排查“谁在抢前台”用）。"""
        try:
            fg = int(win32gui.GetForegroundWindow() or 0)
            if not fg:
                return ""
            title = win32gui.GetWindowText(fg) or ""
            return f"「{title[:20]}」(0x{fg:X})"
        except Exception:
            return ""

    def _ensure_foreground_strict(self) -> bool:
        """真的要抢到前台才算 True（QQ / 浏览器会抢前台，PostMessage 的 M 会被吃）。

        只在本窗口真能拿到前台时按 M 才有意义；抢不到也要继续试，因为后台
        PostMessage 有时也能被游戏收下。
        """
        hwnd = int(getattr(self.game, "hwnd", 0) or 0)
        if not hwnd:
            try:
                self.game.ensure_foreground()
            except Exception:
                pass
            return True
        for _ in range(3):
            try:
                if int(win32gui.GetForegroundWindow() or 0) == hwnd:
                    return True
            except Exception:
                return True
            try:
                self.game.ensure_foreground()
            except Exception:
                return False
            self.game.sleep(0.25)
        try:
            return int(win32gui.GetForegroundWindow() or 0) == hwnd
        except Exception:
            return True

    def open_map(self) -> bool:
        """开地图（3.25.17 的做法：抢前台 → 按 M → 等一下 → 返回）。

        和 3.25.17 唯一的区别是「不重复按 M」：
          · `_map_assumed_open` = 上次按了 M、但还没成功点到地图点
            （地图很可能还开着）→ 这次不再按 M（再按一次会关掉，
            接着点就会点到世界里，角色就走偏）；
          · 只有点击真的发出去了（_click_map_point 成功）才清成 False。
        没抢到前台时按 M 大概率被游戏丢掉 → 返回 False，调用方**不要点**。

        多开时整段拿住 _INPUT_LOCK，免得别的窗口在中间把前台抢走。
        """
        key = self.open_map_key()
        st = self.trace.start("开图", 开图键=key,
                             已开过=bool(self._map_assumed_open))             if self.trace is not None else None
        with _INPUT_LOCK:
            if self._map_assumed_open:
                self.log("上次按「" + key + "」后还没点成功 → 地图应该还开着，"
                         "这次不再按（再按一次会关掉，接着点就会走偏）")
                self._last_map_frame = self.grab()
                if st is not None:
                    st.ok(已开过=True, 按M=False)
                return True
            if not self._ensure_foreground_strict():
                now_fg = self._foreground_desc() or "其它窗口"
                self.log(f"⚠ 开地图前没抢到前台（现在前台是{now_fg}）→ "
                         "开图键会被吃掉，这次不点地图点位（避免走偏）")
                self._last_map_frame = None
                if st is not None:
                    st.fail("没抢到前台", 前台=False, 现在前台=now_fg)
                return False
            self.log(f"按「{key}」开地图"
                     f"（窗口 {getattr(self.game, 'client_size', '?')}）")
            before = self.grab()
            self.game.tap(key)          # 抢到前台就立刻按，别拖
            self._map_assumed_open = True
            self.game.sleep(0.8)        # 和 3.25.17 一样等一下
            after = self.grab()
            self.game.sleep(0.25)
            after2 = self.grab()
            diff = (self.frame_diff(before, after)
                    if before is not None and after is not None else -1.0)
            still = (self.frame_diff(after, after2)
                     if after is not None and after2 is not None else -1.0)
            if diff < 0:
                hint = "拿不到截图"
            elif diff >= 0.12:
                hint = "像真的开了"
            elif diff < 0.04:
                hint = "画面几乎没变（M 可能被吃掉了）"
            else:
                hint = "分不清（可能开了也可能只是世界在动）"
            self.log(f"[开图] 按M后画面变化 {diff:.2f}（{hint}）；"
                     f"之后 0.25s 又变化 {still:.3f}")
            self._last_map_frame = after2
            if st is not None:
                st.ok(diff=round(diff, 3), still=round(still, 3), hint=hint,
                      按M=True)
            return True

    def recover_ui(self, reason: str = "") -> None:
        """点歪了 / 超时没等到弹窗：把可能还开着的地图关掉，让下一次开图是干净的。

        用状态判断（不靠画面猜）：只有「按了 M 但还没成功点」才认为地图
        很可能还开着 → 按 recover_esc 次 ESC（默认 0 次，需要就自己调大）。
        没按过开图键 / 已经点成功了 → 一下都不按，避免把设置菜单按出来。
        """
        enter = self.p.get("enter") or {}
        esc_times = max(0, int(enter.get("recover_esc", 0) or 0))
        if reason:
            self.log(f"回收界面：{reason}")
        if esc_times <= 0:
            self.log("回收界面：「回收界面按 ESC」是 0 次 → 一下都不按"
                     "（避免把设置菜单按出来；地图状态已经记着，下次直接点）")
            self.gap("回收界面后缓冲")
            return
        if not self._map_assumed_open:
            self.log("回收界面：上一次点击已经发出去了；按配置收一下旧界面"
                     "（不想按就把「回收界面按 ESC」设成 0）")
        for i in range(esc_times):
            if self._stopping():
                return
            self.log(f"[ESC] 回收界面 → 按 ESC（{i + 1}/{esc_times}）")
            self.game.tap(self._key("close_ui", "esc"))
            self.game.sleep(0.35)
        self.log_gray_probe("回收界面ESC后")
        self.clear_settings_overlay("回收界面后")
        self._map_assumed_open = False
        self.gap("回收界面后缓冲")

    def wait_anchor_still(self, spec, timeout: float, desc: str,
                          need: int = 2, matcher=None,
                          still_seconds: float = 0.5) -> bool:
        """先确认画面**真的没在动**，再比对锚点；在动就一直不判定。

        走路/攻击/旁边有小怪在动时每帧都不一样，那时候任何比对都不可信
        （以前会拿"最像的一帧"兜底，结果把小怪认成 BOSS）。现在：
          1) 连续 still_seconds 秒相邻帧差异都 ≤ still_diff 才算"静止"；
          2) 静止之后才开始比对，连续 need 帧命中才算识别到；
          3) 画面又动了 → 之前的命中清零；
          4) 超时都没等到静止 → 直接 False（绝不拿"动的帧"下结论）。
        matcher: 自定义判定 (spec, frame) -> bool，默认 anchor_visible。
        """
        if not (spec or {}).get("roi"):
            return False
        poll = max(0.1, float((self.p.get("detect") or {}).get("poll", 0.3)))
        still_d = float(spec.get("still_diff", 0.02) or 0.02)
        try:
            still_seconds = float(
                still_seconds if still_seconds is not None
                else spec.get("still_seconds", 0.5))
        except (TypeError, ValueError):
            still_seconds = 0.5
        still_seconds = max(0.0, still_seconds)
        match = matcher or (lambda sp, fr: self.anchor_visible(sp, fr))
        start = self.game.now()
        prev = None
        still_since = None
        hits = 0
        best = -1.0
        next_log = 0.0
        recovered = 0
        while not self._stopping() and self.game.now() - start < timeout:
            frame = self.grab()
            if frame is None:
                self.game.sleep(poll)
                continue
            # 被 ESC 打开了设置菜单时，锚点永远识别不到：先有证据地关掉再继续
            if (recovered < 2
                    and self._recover_settings_if_visible(
                        desc, frame,
                        force_probe=(self.game.now() - start) >= timeout * 0.6)):
                recovered += 1
                prev = None
                still_since = None
                hits = 0
                start = self.game.now()
                continue
            diff = None if prev is None else self.frame_diff(prev, frame)
            prev = frame
            sim, ink = self.anchor_metrics(spec, frame)
            best = max(best, sim)
            elapsed = self.game.now() - start
            if diff is None or diff > still_d:
                still_since = None
                hits = 0                      # 画面在动：一律不认
            else:
                if still_since is None:
                    still_since = self.game.now()
                still_for = self.game.now() - still_since
                if still_for < still_seconds:
                    hits = 0                  # 还没站够时间，先等着
                elif match(spec, frame):
                    hits += 1
                    if hits >= max(1, int(need)):
                        self.log(f"画面静止后识别到{desc}"
                                 f"（相似度 {sim:.2f} / 占比 {ink:.2f}"
                                 f" / 画面差异 {diff:.3f}）")
                        return True
                else:
                    hits = 0
            if elapsed >= next_log:
                next_log = elapsed + 3.0
                self.log(f"等{desc}… 相似度 {sim:.2f} / 占比 {ink:.2f}"
                         + ("（画面还在动，先不判定）"
                            if still_since is None else ""))
            self.game.sleep(poll)
        if still_since is None:
            self.log(f"画面一直在动，没敢判定{desc}"
                     f"（最高相似度 {max(0.0, best):.2f}）")
            return False
        self.log(f"画面不动了但没识别到{desc}"
                 f"（最高相似度 {max(0.0, best):.2f}）")
        return False

    def wait_until(self, spec: Optional[dict], timeout: float, desc: str,
                   need: int = 2) -> bool:
        """边等边看：区域内连续 need 次命中就立刻返回 True；超时返回 False。"""
        if not (spec or {}).get("roi"):
            return False
        poll = max(0.05, float((self.p.get("detect") or {}).get("poll", 0.2)))
        start = self.game.now()
        hits = 0
        best_sim = -2.0
        best_ink = 0.0
        next_log = 0.0
        recovered = 0
        while not self._stopping() and self.game.now() - start < timeout:
            frame = self.grab()
            if frame is not None:
                # 设置菜单盖住时先关掉（OCR 有证据才按），否则永远等不到
                if (recovered < 2
                        and self._recover_settings_if_visible(
                            desc, frame,
                            force_probe=(self.game.now() - start)
                            >= timeout * 0.6)):
                    recovered += 1
                    hits = 0
                    start = self.game.now()
                    continue
                sim, ink = self.anchor_metrics(spec, frame)
                best_sim = max(best_sim, sim)
                best_ink = max(best_ink, ink)
                if self.anchor_visible(spec, frame):
                    hits += 1
                    if hits >= max(1, int(need)):
                        self.log(f"识别到{desc}（{self.game.now() - start:.1f}s，"
                                 f"相似度 {sim:.2f}）")
                        return True
                else:
                    hits = 0
                    elapsed = self.game.now() - start
                    if elapsed >= next_log:
                        next_log = elapsed + 1.0
                        self.log(f"等{desc}… 相似度 {sim:.2f}"
                                 + (f" / 占比 {ink:.2f}" if ink else ""))
            self.game.sleep(poll)
        self.log(f"没等到{desc}（最高相似度 {best_sim:.2f}，最高占比 {best_ink:.2f}）")
        return False

    def _offset_point(self, point, index: int, radius: float = 0.02):
        """V3.2 的做法：地图点第一次没点中时，在它周围绕圈微调。

        index=0 返回原点；1..8 是半径 radius 的 8 个方向；
        9..16 再转 22.5° 再来一圈（和旧版 5% 半径绕圈一致）。
        坐标是窗口客户区归一化坐标。
        """
        if not point:
            return point
        try:
            bx, by = float(point[0]), float(point[1])
            r = max(0.002, float(radius or 0.0))
            if index <= 0:
                return (bx, by)
            k = (index - 1) % 8
            loop = (index - 1) // 8
            angle = 2.0 * math.pi * k / 8.0 + loop * math.pi / 8.0
            nx = max(0.0, min(1.0, bx + r * math.cos(angle)))
            ny = max(0.0, min(1.0, by + r * math.sin(angle)))
            return (nx, ny)
        except (TypeError, ValueError):
            return point

    def _click_map_point(self, point, reference=None) -> bool:
        """点地图点位；日志记录点击是不是生效了（默认不重试）。"""
        try:
            self.log(f"点地图 ({(float(point[0])):.3f}, {(float(point[1])):.3f})"
                     f" 窗口 {getattr(self.game, 'client_size', '?')}")
        except (TypeError, ValueError, IndexError):
            pass
        ok = self.game.click_norm(point)
        if not ok:
            self.log("点地图：点击发送失败（地图可能还开着，下次直接点）")
            return False
        # 点击发出去了：游戏点完会自动关图，状态回到“没开”
        self._map_assumed_open = False
        if reference is None:
            return True
        self.game.sleep(0.35)
        fr = self.grab()
        if fr is None:
            return True
        diff = self.frame_diff(reference, fr)
        self.log(f"点地图后画面差异 {diff:.2f}")
        cfg = self.p.get("detect") or {}
        if bool(cfg.get("click_retry", False)) and diff < 0.03:
            self.log("[重试] 点击后画面几乎没变化 → 再点一次")
            self.game.sleep(0.25)
            ok = self.game.click_norm(point)
            self.log("[重试] " + ("成功" if ok else "失败"))
        return ok

    def _goto(self, point, wait: float, desc: str,
              arrived_spec: Optional[dict] = None,
              watch_spec: Optional[dict] = None,
              watch_desc: Optional[str] = None,
              sleep_after: bool = True,
              radius: float = 0.02) -> bool:
        """点地图点位 → 边走边看（可传要盯的锚点）→ 最多等 wait 秒。

        watch_spec：路上要盯的东西（比如 BOSS 身形 / 进入弹窗），
                   一出现就立刻返回 True，不用等走完。
        sleep_after：没盯到东西时，要不要把剩余时间等完（进本那边不等）。
        radius：这一下没走动 / 游戏提示“该位置无法到达”时，在周围微调重点的半径。

        判“没走动”：点完 0.6s / 1.2s 画面变化都 < 0.10，或者是点地图但 OCR
        认到地图还开着 / 提示「该位置无法到达」。这时**不会站着干等**，
        会立刻换个附近的点重点一次（最多 3 次），避免“停在原地打怪”。
        """
        st = self.trace.start("寻路", 描述=desc,
                             点=(float(point[0]), float(point[1])) if point else None,
                             等待=round(float(wait), 1))             if self.trace is not None else None
        if not point:
            self.log(f"「{desc}」没有标定，跳过")
            if st is not None:
                st.fail("没有标定点")
            return False
        self.ensure_mount()

        watch = watch_spec if (watch_spec or {}).get("roi") else arrived_spec
        name = (watch_desc
                or (f"{desc}到达标记" if watch is arrived_spec else f"{desc}目标"))
        tries = 3
        for attempt in range(1, tries + 1):
            if self._stopping():
                return False
            pt = self._offset_point(point, attempt - 1, radius)
            self.log(f"点「{desc}」({float(pt[0]):.3f}, {float(pt[1]):.3f})"
                     f" → 边走边看（最多 {wait:.0f}s）"
                     + (f"（第 {attempt}/{tries} 次微调）" if attempt > 1 else ""))
            # 整段「切前台 → 开地图 → 点地图」拿住输入锁：多开时别的窗口
            # 不能在这中间把前台/光标抢走，避免地图开了但点没落到本窗口。
            with _INPUT_LOCK:
                if not self.open_map():
                    self.log(f"「{desc}」：开地图失败（没抢到前台）→ "
                             "这次不点，避免走偏")
                    if st is not None:
                        st.fail("开图失败（没抢到前台）", 开图=False)
                    return False
                map_ref = self._last_map_frame
                self.game.snapshot(f"点击前_{desc}")
                if not self._click_map_point(pt, map_ref):
                    self.log(f"点击「{desc}」失败")
                    self.game.snapshot(f"fail_点击_{desc}")
                    if st is not None:
                        st.fail("点击失败", **self.last_click_info)
                    return False
                # 点完看画面有没有动：0.6s / 1.2s 都没变化 = 这一下没生效
                self.game.sleep(0.6)
                fr1 = self.grab()
                self.game.sleep(0.6)
                fr2 = self.grab()
                d1 = (self.frame_diff(map_ref, fr1)
                      if map_ref is not None and fr1 is not None else -1.0)
                d2 = (self.frame_diff(map_ref, fr2)
                      if map_ref is not None and fr2 is not None else -1.0)
                moved = "角色应该在走（画面变了）" if d2 >= 0.10 else (
                    "画面几乎没变 → 这一下可能没生效（点空了/在后台）")
                self.log(f"[寻路] 点完 0.6s 变化 {d1:.2f} / 1.2s {d2:.2f} → {moved}")
                if st is not None:
                    st.metric(d06=round(d1, 3), d12=round(d2, 3),
                              走动=moved,
                              前台=self.last_click_info.get("前台"),
                              压着=self.last_click_info.get("压着"),
                              屏幕=self.last_click_info.get("屏幕"))
                # 只有拿到“硬证据”（地图还开着 / 提示该位置无法到达）才重试点，
                # 单纯画面没变可能只是世界没刷新，交给外层重试，避免乱点。
                bad = False
                if 0.0 <= d2 < 0.10:
                    self.game.snapshot(f"fail_没走动_{desc}")
                    # 只读「地图面板」那块，不整屏 OCR（省 CPU/内存）
                    txt = self.ocr_map_text(fr2).strip().replace(chr(10), " ")
                    _area, _roi = getattr(self, "_last_ocr_area", ("?", None))
                    _which = (_area if not _roi else
                              f"地图区域 {_roi[0]:.2f},{_roi[1]:.2f} "
                              f"{_roi[2]:.2f}x{_roi[3]:.2f}")
                    self.log(f"[寻路][诊断] OCR（{_which}）："
                             f"{txt[:90] or '（没读到字）'}")
                    # 关键字：游戏实际 OCR 出来的是「当前位置」，旧代码只认
                    # 「当前所在」→ 地图开着也判不出来。这里补齐，但只放
                    # 地图面板独有的字（「任务目标/地图」世界画面里也有，不能放）。
                    looks_map = any(k in txt for k in self.MAP_PANEL_TEXTS)
                    if st is not None:
                        st.metric(ocr_像地图=looks_map, ocr=txt[:60])
                    if "无法到达" in txt:
                        bad = True
                        self.log("[寻路][诊断] 游戏提示「该位置无法到达」→ "
                                 "换附近的地图点重点（不能站在原地打怪）")
                    elif looks_map:
                        bad = True
                        self.log("[寻路][诊断] OCR 认到地图界面 → 点没落到地图上"
                                 "（或者地图没关/没开），换附近点重点")
                    else:
                        self.log("[寻路][诊断] OCR 没认到地图界面 → 画面更像游戏世界"
                                 "（说明点在世界里，角色只是没走到）")
                if not bad:
                    self.game.snapshot(f"点击后_{desc}")
                self.release_focus()
                self.after_map_click(reference=map_ref)
            if bad and attempt < tries:
                self.log(f"「{desc}」这个点走不过去 → 微调重点"
                         f"（第 {attempt + 1}/{tries} 次）")
                self.gap("寻路重试点缓冲")
                continue

            start = self.game.now()
            if (watch or {}).get("roi"):
                if self.wait_anchor_still(watch, wait, name):
                    if st is not None:
                        st.ok(到达="锚点命中",
                              第几次=attempt if bad else 1)
                    return True
                if st is not None:
                    st.metric(到达="锚点没命中")
            if sleep_after:
                left = wait - (self.game.now() - start)
                if left > 0:
                    self.game.sleep(left)
            if st is not None:
                st.ok(到达=("按时长" if not bad else "没走动·已重点"),
                      第几次=attempt)
            return True
        if st is not None:
            st.fail(f"{tries} 次都没走动（位置无法到达）")
        return True

    def after_map_click(self, reference=None) -> None:
        """点完地图点位之后的钩子（副本流程不用，跨图流程会拿它关地图）。

        reference：点击前「地图开着」的截图，用来判断点完地图是否已自动关闭。
        """
        return None

    def _arrived_spec(self) -> dict:
        return (self._farm().get("arrived") or {})

    def _loaded_spec(self) -> dict:
        return ((self.p.get("enter") or {}).get("loaded") or {})

    # ---- 引路宏（鼠标宏）：播放录制的点击/按键 ----
    def nav_macro(self) -> dict:
        return self.p.get("nav_macro") or {}

    def nav_macro_enabled(self) -> bool:
        cfg = self.nav_macro()
        return bool(cfg.get("enabled")) and bool(cfg.get("events"))

    def play_nav_macro(self) -> bool:
        """回放录制的鼠标宏（点击 + 按键），用归一化客户区坐标。

        点击走 WinGame.click_norm：允许抢占时是真实鼠标（点完还原光标/前台），
        不允许抢占时是后台 PostMessage。多开时每次点击各自拿 _INPUT_LOCK，
        不会和别的窗口同时抢鼠标（但两个窗口的宏仍会交错执行）。
        """
        cfg = self.nav_macro()
        events = [e for e in (cfg.get("events") or []) if isinstance(e, dict)]
        if not events:
            self.log("引路宏是空的")
            return False
        try:
            speed = max(0.25, min(3.0, float(cfg.get("speed", 1.0) or 1.0)))
        except (TypeError, ValueError):
            speed = 1.0
        clicks = sum(1 for e in events if e.get("type") == "down"
                     and str(e.get("button", "left")) == "left")
        keys = sum(1 for e in events if e.get("type") == "key_down")
        self.log(f"—— 引路宏：{len(events)} 个事件（{clicks} 次点击 / {keys} 个按键，"
                 f"速度 {speed * 100:.0f}%）——")
        start = self.game.now()
        last_t = 0.0
        try:
            base_t = min(float(e.get("t", 0.0)) for e in events)
        except (TypeError, ValueError):
            base_t = 0.0
        for ev in events:
            if self._stopping():
                return False
            try:
                target_t = max(0.0, (float(ev.get("t", 0.0)) - base_t) / speed)
            except (TypeError, ValueError):
                target_t = last_t
            wait = target_t - (self.game.now() - start)
            if wait > 0:
                self.game.sleep(wait)
            last_t = max(last_t, target_t)
            typ = str(ev.get("type", ""))
            if typ == "down" and str(ev.get("button", "left")) == "left":
                nx, ny = ev.get("nx"), ev.get("ny")
                if nx is None or ny is None:
                    continue
                if not self.game.click_norm((float(nx), float(ny))):
                    self.log("引路宏点击失败，停止回放")
                    return False
            elif typ == "key_down":
                name = str(ev.get("name", "")).strip()
                if name:
                    self.game.tap(name)
        self.gap("引路宏结束缓冲")
        self.release_focus()
        self.log("引路宏回放完成")
        return True

    def _progress_spec(self) -> dict:
        return ((self.p.get("enter") or {}).get("progress") or {})

    # ---- 动作缓冲 ----
    def release_focus(self) -> None:
        """把前台还给用户（混合模式下纯键盘阶段用）。"""
        fn = getattr(self.game, "release_focus", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def restore_user_foreground(self) -> None:
        """把前台还给用户（挂机/打架时窗口不用留在前台）。"""
        fn = getattr(self.game, "restore_user_foreground", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def gap(self, name: str = "动作缓冲") -> None:
        seconds = float(self.p.get("action_gap", 1.0) or 0.0)
        if seconds > 0:
            self.log(f"{name} {seconds:.1f}s")
            self.game.sleep(seconds)

    # ---- 加载进度条判定 ----
    def progress_fill(self) -> Optional[float]:
        """量一次进度条填充比例（0~1）。

        做法：把框住的条子按列扫一遍，某一列里超过 30% 的像素和背景色不同
        就算“这一列是亮的”，亮列占比 = 进度（横向进度条）。这样即使截图
        只截到半截、条子正好铺满整个框，也能量出 0.9x 这种数值。
        """
        spec = self._progress_spec()
        roi = spec.get("roi")
        if not roi:
            return None
        patch = self._progress_patch()
        if patch is None:
            return 0.0
        return self._fill_from_patch(patch)

    def _progress_patch(self):
        """抓一张进度条区域（像素）。"""
        roi = (self._progress_spec() or {}).get("roi")
        if not roi:
            return None
        frame = self.grab()
        if frame is None:
            return None
        try:
            patch = crop_norm(frame, roi)
            if patch.size == 0:
                return None
            return patch.astype(np.int16)
        except Exception:
            return None

    @staticmethod
    def _fill_from_patch(patch) -> float:
        """静态量法：和「四条边的中位色」比，看有多少列和背景不一样。

        （框里带一点背景/空槽时最准；如果框得正好只有条子，就得靠
        _fill_vs_ref 那种「和第一帧比」的办法。）
        """
        try:
            # 背景参考只取「上/下两行」：进度条是横条，上下通常是背景/空槽；
            # 左右两列会有一半是条子，取进来反而把背景算错。
            border = np.concatenate([patch[0], patch[-1]])
            # 背景取「出现次数最多的颜色」（众数），比中位数稳：
            # 条子占一半时中位数会落在条子和空槽中间，结果把两色都算成“有内容”。
            q = (border // 24) * 24
            uniq, counts = np.unique(q, axis=0, return_counts=True)
            bg = uniq[counts.argmax()].astype(np.int16)
            dev = np.abs(patch - bg).max(axis=2)          # H×W
            col_lit = (dev > 36).mean(axis=0) > 0.30
            fill_dev = float(col_lit.mean())
            bright_th = max(90, int(bg.max()) + 20)
            col_bright = (patch.max(axis=2) > bright_th).mean(axis=0) > 0.30
            return max(fill_dev, float(col_bright.mean()))
        except Exception:
            return 0.0

    @staticmethod
    def _fill_vs_ref(patch, ref) -> float:
        """和「加载刚开始那一帧」比：有多少列变了（框得只剩条子时的唯一办法）。"""
        try:
            if patch is None or ref is None or patch.shape != ref.shape:
                return 0.0
            dev = np.abs(patch - ref).max(axis=2)
            col = (dev > 36).mean(axis=0) > 0.30
            return float(col.mean())
        except Exception:
            return 0.0

    def wait_progress(self, timeout: float) -> bool:
        """等进度条到 min_fill（默认 90%）；多采几帧取最大值，避免截图半截。"""
        spec = self._progress_spec()
        if not (spec or {}).get("roi"):
            return False
        min_fill = float(spec.get("min_fill", 0.90) or 0.90)
        samples = max(1, int(spec.get("samples", 3) or 1))
        interval = max(0.05, float(spec.get("interval", 0.25) or 0.25))
        poll = max(0.2, float((self.p.get("detect") or {}).get("poll", 0.5)))
        start = self.game.now()
        seen_bar = False
        best = 0.0
        ref_patch = None
        while not self._stopping() and self.game.now() - start < timeout:
            patch = self._progress_patch()
            fill = 0.0
            if patch is not None:
                if ref_patch is None:
                    ref_patch = patch
                static_fill = self._fill_from_patch(patch)
                grow_fill = self._fill_vs_ref(patch, ref_patch)
                fill = max(static_fill, grow_fill)
                if fill > 0.02:
                    seen_bar = True
                # 连采几帧取最大，避免刚好截到半截进度条
                for _ in range(max(0, samples - 1)):
                    self.game.sleep(interval)
                    more_patch = self._progress_patch()
                    if more_patch is not None:
                        fill = max(fill, self._fill_from_patch(more_patch),
                                   self._fill_vs_ref(more_patch, ref_patch))
                best = max(best, fill)
                if fill >= min_fill:
                    self._last_progress_seen = True
                    self.log(f"进度条 {fill * 100:.0f}% ≥ {min_fill * 100:.0f}% → 加载完成")
                    return True
                self.log(f"进度条 {fill * 100:.0f}%…（等加载）")
            self.game.sleep(poll)
        self._last_progress_seen = seen_bar
        if not seen_bar:
            self.log("没看到加载进度条 → 认为没有进入副本")
        else:
            self.log(f"进度条最高只有 {best * 100:.0f}%，没到 "
                     f"{min_fill * 100:.0f}% → 也不算加载完成")
        return False

    # ---- 副本「限制次数」识别 ----
    LIMIT_ZERO_KEYS = ("已达上限", "次数不足", "次数用完", "今日已用完",
                       "次数已满", "无法进入")

    def limit_stats(self) -> dict:
        """量一次「副本次数」区域：OCR 文字 + 红字占比。

        游戏显示的是 **「已参与/总次数」**：
          · `0/50`  = 已用 0 次，还剩 50 次 → 还能进
          · `50/50` = 已用 50 次，剩 0 次  → 进不去
        文字变红也表示「进不去」。
        """
        enter = self.p.get("enter") or {}
        roi = enter.get("limit_roi")
        out = {"text": "", "red": 0.0, "stroke": 0}
        if not roi:
            return out
        fr = self.grab()
        if fr is None:
            return out
        w, h, data = fr
        try:
            rect = app.roi_from_norm(tuple(float(v) for v in roi), w, h)
        except Exception:
            return out
        x, y, rw, rh = rect
        if rw < 6 or rh < 6:
            return out
        # 1) 红字占比（不用 OCR，很快）
        try:
            arr = np.frombuffer(data, dtype=np.uint8).reshape((h, w, 4))
            crop = arr[y:y + rh, x:x + rw, :3].astype(np.int16)   # BGRA
            b, g, r = crop[..., 0], crop[..., 1], crop[..., 2]
            med = np.median(crop.reshape(-1, 3), axis=0)
            stroke = np.abs(crop - med).sum(axis=2) > 90
            out["stroke"] = int(stroke.sum())
            if out["stroke"] >= 10:
                sr, sg, sb = r[stroke], g[stroke], b[stroke]
                red = (sr - sg > 60) & (sr - sb > 60) & (sg < 140)
                out["red"] = float(red.mean() * 100.0)
        except Exception:
            pass
        # 2) OCR 文字
        try:
            if _OCR_LOCK.acquire(timeout=2.0):
                try:
                    out["text"] = (app.ocr_text_from_bgra(data, w, h, rect)
                                   or "").strip()
                finally:
                    _OCR_LOCK.release()
        except Exception:
            pass
        return out

    def read_limit_text(self) -> str:
        """OCR「副本限制次数」那块小区域；没框/失败返回 ""。"""
        return self.limit_stats().get("text") or ""

    def limit_reached(self) -> bool:
        """副本次数是不是进不去了（只在框了 limit_roi 时才判断）。

        游戏显示 **「已参与/总次数」**：
          · `0/50`  → 还剩 50 次 → 还能进
          · `50/50` → 还剩 0 次  → 进不去
        文字标红也表示进不去（OCR 认不出时靠它兜底）。

        读不到字、也不红 → 当作**还能进**（宁可多试一次，别误判停掉）。
        """
        enter = self.p.get("enter") or {}
        if not enter.get("limit_roi"):
            return False
        st = self.limit_stats()
        txt = str(st.get("text") or "")
        red = float(st.get("red") or 0.0)
        compact = "".join(ch for ch in txt if not ch.isspace())
        red_th = float(enter.get("limit_red_ratio", 25.0) or 25.0)
        red_txt = f"（红字 {red:.0f}%）"

        if not compact:
            if red >= red_th:
                self.log(f"[次数] 没读到字，但红字 {red:.0f}% ≥ "
                         f"{red_th:.0f}% → 判定次数已用完")
                return True
            self.log(f"[次数] 没读到字、也不红（红字 {red:.0f}%）→ 当作还有次数")
            return False

        keys = [str(k) for k in (enter.get("limit_keys") or []) if str(k)]
        keys += list(self.LIMIT_ZERO_KEYS)
        if any(k and k in compact for k in keys):
            self.log(f"[次数] OCR：{compact[:60]} → 命中「没法进」关键字")
            return True

        _m = re.search(r"(\d{1,3})\s*/\s*(\d{1,3})",
                       compact.replace("／", "/").replace("|", "/"))
        if _m:
            used, total = int(_m.group(1)), int(_m.group(2))
            left = total - used
            if total > 0 and left <= 0:
                self.log(f"[次数] OCR：{compact[:60]} → 已用 {used}/{total}，"
                         f"剩余 0 次 → 用完了{red_txt}")
                return True
            self.log(f"[次数] OCR：{compact[:60]} → 已用 {used}/{total}，"
                     f"还剩 {left} 次 → 继续打{red_txt}")
            return False
        _m2 = re.search(r"剩余\D{0,4}(\d{1,3})", compact)
        if _m2:
            left = int(_m2.group(1))
            if left <= 0:
                self.log(f"[次数] OCR：{compact[:60]} → 剩余 0 次，用完了")
                return True
            self.log(f"[次数] OCR：{compact[:60]} → 剩余 {left} 次")
            return False
        if red >= red_th:
            self.log(f"[次数] OCR：{compact[:40]}（认不出次数），但红字 "
                     f"{red:.0f}% ≥ {red_th:.0f}% → 判定次数已用完")
            return True
        self.log(f"[次数] OCR：{compact[:40]}（认不出次数、也不红 "
                 f"{red:.0f}%）→ 当作还有次数")
        return False

    def enter_dungeon(self) -> bool:
        """① 点副本入口 → 立刻盯弹窗（出现就点）→ 进度条 ≥90% 才算进本。

        识别不到弹窗时不会傻等：过了 blind_confirm_after 秒就先盲点一次
        「进入游戏」，再看有没有进度条；进度条出来了就说明确实进本了。
        """
        enter = self.p.get("enter") or {}
        farm = self._farm()
        confirm_pt = enter.get("confirm_pt")
        travel = float(enter.get("travel_wait", 40.0))
        timeout = float(enter.get("dialog_timeout", 24.0))
        watch = min(travel, timeout) if timeout > 0 else travel
        load_wait = float(enter.get("load_wait", 15.0))
        blind_after = float(enter.get("blind_confirm_after", 3.0))
        attempts = max(1, int(enter.get("retry", 3) or 1))
        spec = self.enter_dialog_spec() or {}
        poll = max(0.2, float((self.p.get("detect") or {}).get("poll", 0.4)))

        # 先看副本次数用完没有：用完就不进本了，交给上层转跨图
        if self.limit_reached():
            self.limit_reached_flag = True
            self._fail_reason = "副本次数已用完"
            self.log("⚠ 副本挑战次数已用完 → 本轮不再进本"
                     "（会自动去「跨图打BOSS」）")
            return False

        if not enter.get("dungeon_pt"):
            self.log("没有标定「副本入口」，跳过进本这一步")
            return True
        if not confirm_pt:
            self.log("没有标定「进入游戏」按钮，无法确认进本")
            return False

        # 记录进本时的疲劳值：退出副本前要拿它核对“有没有真的打完”。
        self._remember_entry_fatigue("进本前")

        for attempt in range(1, attempts + 1):
            if self._stopping():
                return False
            radius = float(enter.get("map_radius", 0.02) or 0.02)
            pt = self._offset_point(enter.get("dungeon_pt"), attempt - 1, radius)
            if attempt > 1:
                self.log(f"—— 进本第 {attempt}/{attempts} 次：地图点微调 "
                         f"({pt[0]:.3f}, {pt[1]:.3f}) ——")
            else:
                self.log(f"—— 进本第 {attempt}/{attempts} 次：点副本入口 ——")
            # 点完就开始盯弹窗：寻路过程中就识别，弹窗一出现马上点
            if not self._goto(pt, watch, "副本入口",
                              watch_spec=spec, watch_desc="进入弹窗",
                              sleep_after=False):
                return False
            blind_done = False
            start = self.game.now()
            prev = None
            hits = 0
            best = -1.0
            still_d = float(enter.get("still_diff", 0.02) or 0.02)
            next_log = 0.0
            while not self._stopping() and self.game.now() - start < timeout:
                # 弹窗一出现就点（只在画面相对不动时认，避免走路/动画帧误判）
                if (spec or {}).get("roi"):
                    frame = self.grab()
                    if frame is not None:
                        diff = None if prev is None else self.frame_diff(prev, frame)
                        prev = frame
                        sim, ink = self.anchor_metrics(spec, frame)
                        best = max(best, sim)
                        if diff is not None and diff > still_d:
                            hits = 0
                        elif self.anchor_visible(spec, frame):
                            hits += 1
                            if hits >= 2:
                                self.log(f"识别到进入弹窗（{self.game.now() - start:.1f}s"
                                         f"，相似度 {sim:.2f}）→ 点「进入游戏」")
                                self.game.click_norm(confirm_pt)
                                self.release_focus()
                                break
                        else:
                            hits = 0
                        if self.game.now() - start >= next_log:
                            next_log = self.game.now() - start + 3.0
                            self.log(f"等进入弹窗… 相似度 {sim:.2f} / 占比 {ink:.2f}")
                # 识别不到就早点盲点一次（不傻等 24s）
                if (not blind_done
                        and self.game.now() - start >= blind_after):
                    self.log(f"{blind_after:.0f}s 没识别到弹窗 → 先盲点一次「进入游戏」")
                    self.game.click_norm(confirm_pt)
                    self.release_focus()
                    blind_done = True
                elif blind_done:
                    # 盲点后只要看到进度条出现，就说明弹窗点对了、确实进本了
                    fill = self.progress_fill()
                    if fill is not None and fill > 0.02:
                        self.log(f"盲点后看到加载进度条（{fill * 100:.0f}%）→ 确认进本")
                        break
                self.game.sleep(poll)
            else:
                self.log(f"{timeout:.0f}s 没等到「进入弹窗」→ 回地图重新点副本入口"
                         f"（{attempt}/{attempts}）")
                self.recover_ui("进本超时（可能点歪了，或者地图没开）")
                continue

            # 用进度条验证到底进没进
            self.gap("点进入后缓冲")
            if self.wait_progress(load_wait):
                self.gap("进本完成后缓冲")
                self.release_focus()
                return True
            loaded = self._loaded_spec()
            if (loaded or {}).get("roi") and self.wait_until(loaded, 3.0, "副本内特征"):
                self.gap("进本完成后缓冲")
                self.release_focus()
                return True
            if (bool(enter.get("assume_entered", True))
                    and not getattr(self, "_last_progress_seen", False)):
                self.log("没测到加载进度条 → 但已经点过「进入游戏」，"
                         "先按已进本继续（到 BOSS 点再看结果）")
                return True
            self.log("没看到加载进度条 → 认为没进副本，重新寻路")
        self.log(f"进本失败：{attempts} 次都没能进副本")
        return False

    # -- ② 打怪点：看疲劳决定去 BOSS 还是打怪 --
    def fatigue_limits(self) -> tuple[int, int]:
        """疲劳下限/上限（旧标定只有 threshold 时，按 ±threshold 折算）。"""
        cfg = self.p.get("fatigue") or {}
        low, high = cfg.get("low"), cfg.get("high")
        if low is None or high is None:
            th = abs(int(cfg.get("threshold", 600) or 0))
            if low is None:
                low = -th
            if high is None:
                high = th
        try:
            return int(low), int(high)
        except (TypeError, ValueError):
            return -600, 600

    def next_action_for(self, current, action: Optional[str]) -> Optional[str]:
        """疲劳 → 该不该换分支（滞回，不来回跳）。

        · 正在打小怪：只有 疲劳 < 下限 才换去「打BOSS」，中间区间一直打怪；
        · 正在打BOSS：只有 疲劳 > 上限 才换回「打怪」，中间区间一直打BOSS；
        · 还没定分支（action 为空）：按 action_for_fatigue 选初始分支。
        返回 None = 保持当前分支。
        """
        if current is None:
            return None
        low, high = self.fatigue_limits()
        if action == "farm":
            return "boss" if current < low else None
        if action == "boss":
            return "farm" if current > high else None
        return self.action_for_fatigue(current)

    def action_for_fatigue(self, current) -> str:
        """疲劳值 → 该做哪个：< 下限 去打BOSS；> 上限 去打怪；其余用默认。"""
        loop = self.p.get("loop") or {}
        default = str(loop.get("default_action") or "boss")
        if current is None:
            return default
        low, high = self.fatigue_limits()
        if current < low:
            return "boss"
        if current > high:
            return "farm"
        return default

    def fatigue_fail_streak(self) -> int:
        """连续多少次没读到疲劳。"""
        return int(getattr(self, "_fatigue_fail", 0) or 0)

    def _note_fatigue(self, current) -> None:
        """记录一次疲劳读取结果：读到就清零，读不到就 +1。"""
        if current is not None:
            self._fatigue_fail = 0
        else:
            self._fatigue_fail = int(getattr(self, "_fatigue_fail", 0) or 0) + 1

    def _fatigue_fail_limit(self) -> int:
        """连续多少次读不到疲劳就切去打BOSS（默认 3）。"""
        try:
            return max(1, int((self.p.get("loop") or {})
                              .get("fatigue_fail_limit", 3) or 3))
        except (TypeError, ValueError):
            return 3

    def fatigue_value(self):
        """读一次疲劳值，返回当前值（读不到返回 None）。"""
        cfg = self.p.get("fatigue") or {}
        if not cfg.get("enabled", True):
            return None
        current, maximum, msg = self.fatigue_check()
        self._note_fatigue(current)
        if current is None:
            self.log(f"疲劳读不到（{msg}）")
            return None
        self.log(f"当前疲劳 {current}/{maximum}")
        return current

    def resolve_mode(self) -> str:
        """联动：现在的模式该是「farm」还是「boss」。

        滞回切换（不会来回跳）：
          · 挂机中：疲劳 < 下限  → 去打 BOSS
          · 打BOSS中：疲劳 > 上限 → 回打怪点挂机
        """
        loop = self.p.get("loop") or {}
        default = str(loop.get("default_action") or "farm")
        low, high = self.fatigue_limits()
        if self._mode is None:
            self._mode = default
        current = self.fatigue_value()
        if current is None:
            self.log(f"按当前模式继续：{self._mode}")
            return self._mode
        if self._mode == "farm" and current < low:
            self._mode = "boss"
            self.log(f"疲劳 {current} < 下限 {low} → 切到打BOSS")
            return "boss"
        if self._mode == "boss" and current > high:
            self._mode = "farm"
            self.log(f"疲劳 {current} > 上限 {high} → 切回打怪点挂机")
            return "farm"
        self.log(f"疲劳 {current}（下限 {low} / 上限 {high}）→ 继续 {self._mode}")
        return self._mode

    def _anchor_of(self, key: str) -> dict:
        return (self._farm().get(key) or {})

    def boss_hp_bar_score(self) -> Optional[float]:
        """BOSS 血条区域的「条带内容」分数（0~1）；没框/截图失败返回 None。"""
        spec = self._anchor_of("boss_hp")
        roi = (spec or {}).get("roi")
        if not roi:
            return None
        frame = self.grab()
        if frame is None:
            return None
        try:
            patch = crop_norm(frame, roi)
            return float(bar_score(patch, (spec or {}).get("band")))
        except Exception:
            return None

    def boss_hp_ink(self) -> Optional[float]:
        """BOSS 血条区域的「内容占比」（和背景不同的像素比例）；没框/截图失败返回 None。

        boss_hp_visible() 里 mode=ink 会调它；之前只调不定义，
        用旧标定（mode=ink）会直接 AttributeError。
        """
        spec = self._anchor_of("boss_hp")
        roi = (spec or {}).get("roi")
        if not roi:
            return None
        frame = self.grab()
        if frame is None:
            return None
        try:
            patch = crop_norm(frame, roi)
            return float(ink_ratio(patch, int(spec.get("tol", 36) or 36)))
        except Exception:
            return None

    def boss_hp_ratio(self) -> Optional[float]:
        """BOSS 血条区域的亮度占比（0~1）；没框/截图失败返回 None。"""
        spec = self._anchor_of("boss_hp")
        roi = (spec or {}).get("roi")
        if not roi:
            return None
        frame = self.grab()
        if frame is None:
            return None
        try:
            patch = crop_norm(frame, roi).astype(np.float32)
            bright = patch.max(axis=2)
            return float((bright > 70).mean())
        except Exception:
            return None

    def _save_patch(self, patch, tag: str) -> str:
        """把一块区域存成 png（排错用：确认程序截到的到底是哪块）。"""
        folder = getattr(self.game, "snapshot_dir", "") or ""
        if not folder:
            return ""
        try:
            from PIL import Image
            os.makedirs(folder, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%H%M%S")
            safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in tag)[:40]
            path = os.path.join(folder, f"{stamp}_{safe}.png")
            img = np.ascontiguousarray(patch[:, :, :3]).astype(np.uint8)
            Image.fromarray(img).save(path)
            self._patch_saved = int(getattr(self, "_patch_saved", 0)) + 1
            _prune_snapshots(folder)
            return path
        except Exception as exc:
            self.log(f"区域截图保存失败：{exc}")
            return ""

    def capture_boss_icon(self, samples: int = 3, gap: float = 0.25) -> list:
        """开打时把「你框住的那个 BOSS 血量图标」拍几张当基准。

        存两样东西：
          · 主色（这块区域开打时的颜色）→ 判死看「同色占比」；
          · 结构签名 → 作为补充，形状没变也算还在。
        原因是血条/图标会随掉血、特效一直变，单看形状会一开打就误判。
        """
        spec = self._anchor_of("boss_hp")
        roi = (spec or {}).get("roi")
        self._boss_icon_sigs = []
        self._boss_icon_color = None
        self._icon_checks = 0
        self._icon_miss_shot = False
        self._last_hp_detail = ""
        if not roi:
            self.log("没框「BOSS 血量图标」→ 判死只能按打BOSS上限停"
                     "（到「点位」里框一下打 BOSS 时出现的血量图标）")
            return []
        mode = str((spec or {}).get("mode", "icon") or "icon")
        sim = float((spec or {}).get("sim", 0.75) or 0.75)
        miss = max(1, int((spec or {}).get("miss", 3) or 3))
        min_same = float((spec or {}).get("min_same", 0.35) or 0.35)
        grid = int((spec or {}).get("grid", 12) or 12)
        self.log(f"BOSS 血量图标已加载：x={float(roi[0]):.4f} y={float(roi[1]):.4f} "
                 f"w={float(roi[2]):.4f} h={float(roi[3]):.4f}"
                 f" / 方式 {mode} / 同色≥{min_same * 100:.0f}%"
                 f" 或 相似度≥{sim * 100:.0f}% / miss {miss}")
        sigs: list[list[float]] = []
        patches = []
        for i in range(max(1, int(samples))):
            if self._stopping():
                break
            frame = self.grab()
            if frame is not None:
                try:
                    patch = crop_norm(frame, roi)
                    if not patches:
                        self.log(f"图标区域实际像素：{patch.shape[1]}×{patch.shape[0]}")
                    patches.append(patch)
                    sig = color_signature(patch, grid)
                    if sig and all(color_similarity(sig, old, 30.0) < 0.98
                                   for old in sigs):
                        sigs.append(sig)
                except Exception as exc:
                    self.log(f"图标区域解析失败：{exc}")
            if i + 1 < samples:
                self.game.sleep(max(0.0, float(gap)))
        self._boss_icon_sigs = sigs
        if patches:
            try:
                self._boss_icon_color = np.median(
                    patches[0].reshape(-1, 3), axis=0
                ).astype(np.int16)
            except Exception:
                self._boss_icon_color = None
        if sigs and self._boss_icon_color is not None:
            color = self._boss_icon_color
            base_same = same_color_ratio(
                patches[0], color, int((spec or {}).get("color_tol", 40) or 40))
            self.log(f"BOSS 血量图标基准：主色 RGB"
                     f"({color[0]},{color[1]},{color[2]})"
                     f" / 开打同色 {base_same * 100:.0f}%"
                     f" / 结构样本 {len(sigs)} 张")
            path = self._save_patch(patches[0], "boss_icon_base")
            if path:
                self.log(f"基准截图已存：{path}")
        else:
            self._boss_icon_sigs = []
            self.log("BOSS 血量图标基准没拍到 → 回退到亮度占比判死")
        return self._boss_icon_sigs

    def boss_icon_visible(self) -> bool:
        """框住的 BOSS 血量图标还在不在（和开打时的样子比）。

        两条信号，任一成立就算「还在」：
          1) 和开打主色相同的像素占比 ≥ min_same（默认 35%）；
          2) 结构相似度 ≥ sim（默认 75%）。
        只用第 2 条会出问题：血条掉血/特效会把形状改掉，开打 1 秒就误判死亡。
        """
        spec = self._anchor_of("boss_hp")
        roi = (spec or {}).get("roi")
        sigs = self._boss_icon_sigs
        color = getattr(self, "_boss_icon_color", None)
        if not roi or (not sigs and color is None):
            return True
        frame = self.grab()
        if frame is None:
            return True
        try:
            patch = crop_norm(frame, roi)
        except Exception:
            return True
        color_tol = int((spec or {}).get("color_tol", 40) or 40)
        min_same = float((spec or {}).get("min_same", 0.35) or 0.35)
        sim = float((spec or {}).get("sim", 0.75) or 0.75)
        tol = float((spec or {}).get("tol", 30.0) or 30.0)
        grid = int((spec or {}).get("grid", 12) or 12)

        same = same_color_ratio(patch, color, color_tol)
        best = 0.0
        if sigs:
            try:
                sig = color_signature(patch, grid)
                best = max(color_similarity(sig, ref, tol) for ref in sigs)
            except Exception:
                best = 0.0
        visible = (same >= min_same) or (best >= sim)
        detail = (f"同色 {same * 100:.0f}%（<{min_same * 100:.0f}%）"
                  f" / 相似 {best * 100:.0f}%（<{sim * 100:.0f}%）")
        self._last_hp_detail = detail
        self._last_hp_ratio = max(same, best)
        self._last_hp_need = min_same
        self._last_hp_metric = "同色/相似"

        self._icon_checks = int(getattr(self, "_icon_checks", 0)) + 1
        if self._icon_checks <= 3 or not visible:
            self.log(f"图标比对 {self._icon_checks}：{detail} → "
                     + ("还在" if visible else "不见了"))
        if not visible and not getattr(self, "_icon_miss_shot", False):
            self._icon_miss_shot = True
            path = self._save_patch(patch, "boss_icon_miss")
            if path:
                self.log(f"「不像了」那一刻的截图已存：{path}")
        return visible

    def boss_hp_ocr_text(self) -> str:
        """对「BOSS 血量图标」区域做 OCR（和主程序 BossWatcher 一样）。"""
        spec = self._anchor_of("boss_hp")
        roi = (spec or {}).get("roi")
        if not roi:
            return ""
        frame = self.grab()
        if frame is None:
            return ""
        w, h, data = frame
        try:
            rect = app.roi_from_norm(tuple(float(v) for v in roi), w, h)
            if not _OCR_LOCK.acquire(timeout=1.5):
                return ""             # 别的窗口在 OCR，这次算了
            try:
                return app.ocr_text_from_bgra(data, w, h, rect)
            finally:
                _OCR_LOCK.release()
        except Exception as exc:
            self.log(f"血量 OCR 失败：{type(exc).__name__}: {exc}")
            return ""

    def boss_hp_ocr_visible(self) -> bool:
        """按 OCR 读到的 BOSS 血量判断还在不在。

        返回 False 只表示「这一次没读到」——连续 miss 次才由外层判死，
        这样偶发 OCR 失败不会直接误杀。
        """
        spec = self._anchor_of("boss_hp")
        every = max(0.5, float((spec or {}).get("ocr_every", 2.0) or 2.0))
        now = self.game.now()
        if now < self._hp_ocr_at:
            return self._hp_ocr_visible
        if self._ocr_worker is not None:
            # 后台线程在读：只读缓存，绝不在这里阻塞（攻击节奏优先）
            text = self._ocr_value("boss_hp")
            if text is None:
                self._hp_skipped = True
                return self._hp_ocr_visible
            self._hp_ocr_at = now + every
            self._hp_skipped = False
            return self._apply_boss_hp_text(text)
        # 没有后台线程（probe / CLI）：同步读，但抢不到锁就跳过
        if not _OCR_LOCK.acquire(blocking=False):
            self._hp_ocr_skips += 1
            self._hp_skipped = True
            if self._hp_ocr_skips == 1:
                self.log("另一个窗口正在 OCR 血量 → 本轮跳过（不挡攻击节奏）")
            return self._hp_ocr_visible
        self._hp_skipped = False
        try:
            self._hp_ocr_at = now + every
            text = self.boss_hp_ocr_text()
        finally:
            _OCR_LOCK.release()
        return self._apply_boss_hp_text(text)

    def _apply_boss_hp_text(self, text: str) -> bool:
        """把 OCR 到的一行文字变成「BOSS 还在不在」。"""
        spec = self._anchor_of("boss_hp")
        current, maximum = app.parse_hp_text(text)
        if maximum is not None and (current is None
                                    or maximum < current
                                    or maximum > max(current * 20, 20)):
            maximum = None          # 把等级数字读进最大值了，丢掉
        kill_hp = max(0, int((spec or {}).get("kill_hp", 0) or 0))
        if current is None:
            self._hp_ocr_visible = False
            snippet = "".join(str(text or "").split())[:24]
            self._last_hp_detail = f"OCR 没读到血量（{snippet or '空'}）"
        else:
            first = not self._hp_seen
            self._hp_seen = True
            self._hp_ocr_visible = current > kill_hp
            self._last_hp_detail = (f"血量 {current}/{maximum}" if maximum
                                    else f"血量 {current}")
            if first:
                self.log(f"BOSS 血量 OCR 已生效：{self._last_hp_detail}")
        self._last_hp_ratio = 1.0 if self._hp_ocr_visible else 0.0
        self._last_hp_need = 1.0
        self._last_hp_metric = "血量OCR"
        return self._hp_ocr_visible

    def boss_hp_visible(self) -> bool:
        """BOSS 还在不在（在=没死）。

        默认 mode=ocr：OCR 读「名字 + 当前/最大血量」（主程序 BossWatcher 同款）。
        mode=bright：v3.24.0 tag 的亮像素占比；mode=icon：开打拍基准比图标。
        """
        spec = self._anchor_of("boss_hp")
        if not (spec or {}).get("roi"):
            return True  # 没框血条 → 用时间上限
        mode = str(spec.get("mode", "ocr") or "ocr").lower()
        if mode != "ocr":
            self._hp_skipped = False
        if mode == "ocr":
            return self.boss_hp_ocr_visible()
        if mode == "icon":
            if self._boss_icon_sigs:
                return self.boss_icon_visible()
            mode = "bright"      # 没基准 → 用 tag 的亮度占比兼底
        if mode == "bright":
            ratio = self.boss_hp_ratio()
            if ratio is None:
                return True
            need = float(spec.get("min_fill",
                                  spec.get("min_ink", 0.15)) or 0.15)
            self._last_hp_ratio = ratio
            self._last_hp_need = need
            self._last_hp_metric = "亮度"
            self._last_hp_detail = (f"亮度 {ratio * 100:.0f}%"
                                    f"（<{need * 100:.0f}%）")
            self._last_hp_bright = ratio
            return ratio >= need
        if mode == "ink":
            ink = self.boss_hp_ink()
            if ink is None:
                return True
            need = float(spec.get("min_ink", 0.02) or 0.02)
            self._last_hp_ratio = ink
            self._last_hp_need = need
            self._last_hp_metric = "内容"
            self._last_hp_detail = ""
            return ink >= need
        score = self.boss_hp_bar_score()
        if score is None:
            return True
        need = float(spec.get("min_bar", 0.10) or 0.10)
        self._last_hp_ratio = score
        self._last_hp_need = need
        self._last_hp_metric = "条带"
        self._last_hp_detail = ""
        return score >= need

    def boss_body_visible(self, spec=None, frame=None) -> bool:
        """严格版「BOSS 身形」判定（防止把小怪认成 BOSS）。

        只用相似度，不走 anchor_visible 里「相似度 ≥ 0.60 且区域有内容」的宽松兜底；
        阈值取 max(标定 sim, min_sim=0.75)。调用方还要保证画面静止。
        """
        spec = spec if spec is not None else self._anchor_of("boss_present")
        if not (spec or {}).get("roi"):
            return True
        if frame is None:
            frame = self.grab()
        if frame is None:
            return False
        sim, ink = self.anchor_metrics(spec, frame)
        if sim < 0:
            return False
        try:
            sim_th = max(float(spec.get("sim") or 0.60),
                         float(spec.get("min_sim", 0.75) or 0.75))
        except (TypeError, ValueError):
            sim_th = 0.75
        self._last_body_sim = sim
        self._last_body_ink = ink
        return sim >= sim_th

    def boss_present(self) -> bool:
        """「BOSS 身形」在不在（确认真的站到 BOSS 面前了）。"""
        spec = self._anchor_of("boss_present")
        if not (spec or {}).get("roi"):
            return True  # 没标就默认到了
        frame = self.grab()
        return bool(frame is not None and self.anchor_visible(spec, frame))

    def goto_boss_point(self) -> bool:
        """② 走到副本内 BOSS 点；没识别到「打怪点BOSS」就重新寻路。"""
        farm = self._farm()
        tries = max(1, int(farm.get("boss_retry", 3) or 1))
        travel = float(farm.get("travel_wait", 30.0))
        spec = self._anchor_of("boss_present")
        st = (self.trace.start("找BOSS", 次数=tries, 等寻路=round(travel, 1))
              if self.trace is not None else None)
        for attempt in range(1, tries + 1):
            if self._stopping():
                return False
            radius = float(farm.get("map_radius", 0.02) or 0.02)
            pt = self._offset_point(farm.get("boss_pt"), attempt - 1, radius)
            self.log(f"前往 BOSS 点（第 {attempt}/{tries} 次"
                     + (f"，地图点微调 {pt[0]:.3f},{pt[1]:.3f}" if attempt > 1 else "")
                     + f"）  地图状态 assumed_open={self._map_assumed_open}")
            self.log("[环境] " + self.env_banner())
            # 走路时画面一直在动，先不识别；等停下来再看 BOSS
            if not self._goto(pt, travel, "BOSS 点", sleep_after=False):
                return False
            if self._map_assumed_open:
                self.log("地图还开着（这一下没点成功）→ 不识别 BOSS，重新点")
                self.recover_ui("地图还开着（点击没生效）")
                continue
            if not (spec or {}).get("roi"):
                self.game.sleep(travel)
                if st is not None:
                    st.ok(到达="没框 BOSS 身形，按时间等")
                return True
            self.release_focus()
            self.log("等角色停下（画面不动了再识别 BOSS 身形/小鹿）")
            sim, ink = self.anchor_metrics(spec, self.grab())
            if self.wait_anchor_still(
                    spec, 10.0, "BOSS 身形", need=3,
                    matcher=self.boss_body_visible,
                    still_seconds=float(spec.get("still_seconds", 0.8) or 0.8)):
                if st is not None:
                    st.ok(第几次=attempt, 最相似=round(sim, 2),
                          占比=round(ink, 2))
                return True
            if st is not None:
                st.metric(第几次=attempt, 最相似=round(sim, 2),
                          占比=round(ink, 2))
            self.game.snapshot(f"fail_找BOSS_{attempt}")
            self.log(f"没识别到「BOSS 身形」（第 {attempt} 次）→ 回地图重新点 BOSS 点；"
                     "截图已存 runs/")
            self.recover_ui("到点后没看到 BOSS（可能走歪了）")
        self.log(f"BOSS 点确认失败：{tries} 次都没识别到 BOSS 身形")
        if st is not None:
            st.fail(f"{tries} 次都没认到 BOSS 身形")
        return False

    def fight_until_finish(self) -> bool:
        """③ 在 BOSS 点挂机打怪。

        判死**只认疲劳值**：到 BOSS 点后先读一次疲劳作为基线，之后每 N 秒
        （默认 15s）读一次，相邻两次差值 > 50（可调）→ 判定 BOSS 已打完。
        「BOSS 身形」只用来判断有没有到 BOSS 点 / 要不要开始打 / 要不要重新寻路，
        不再用血量、血条图标、身形消失来判断死亡（识别不准，容易提前退出）。
        兜底：打到 boss_seconds 上限就停。
        """
        farm = self._farm()
        loop = self.p.get("loop") or {}
        seconds = min(1000.0,
                      float(loop.get("boss_seconds", 120.0) or 120.0))
        interval = max(0.05, float(farm.get("interval_ms", 250)) / 1000.0)
        pickup_key = str(farm.get("pickup_key") or self._key("pickup", "space"))
        pickup_on_a = bool(farm.get("pickup_on_a", True))
        pickup_every = float(farm.get("pickup_every", 8.0) or 0.0)
        potion_every = float(farm.get("potion_every", 6.0) or 0.0)
        potion_keys = [str(k) for k in (farm.get("potion_keys") or ["q"]) if str(k)]
        hp_threshold = int(farm.get("hp_threshold", 0) or 0)
        hp_every = float(farm.get("hp_check_every", 2.0) or 2.0)
        use_skills = bool(farm.get("use_skills", True))
        timer_on = bool(farm.get("potion_timer_enabled", False))
        timer_every = float(farm.get("potion_timer_every", 60.0) or 0.0)
        self._hp_ocr_logged = False

        # 疲劳差值判死（唯一的判死方式）
        delta_on = bool(loop.get("fatigue_delta_enabled", True))
        try:
            delta_every = max(5.0, float(
                loop.get("fatigue_delta_every", 15.0) or 15.0))
        except (TypeError, ValueError):
            delta_every = 15.0
        try:
            delta_kill = max(1, int(
                loop.get("fatigue_delta_kill", 50) or 50))
        except (TypeError, ValueError):
            delta_kill = 50
        if delta_on and (not (self.p.get("fatigue") or {}).get(
                "enabled", True) or not self.fatigue_roi()):
            self.log("BOSS 死亡判定需要疲劳值：没开疲劳检测 / 没框疲劳区域 "
                     "→ 这条判死不起作用，只能按时间停")
            delta_on = False
        if not delta_on:
            self.log("⚠ 疲劳差值判死没开 → BOSS 只能按时间停，"
                     "建议在 BOSS 区域勾上「BOSS 死亡备选：打怪时查疲劳差值」")

        if self._map_assumed_open:
            self.log("地图还开着（上一次点击没生效）→ 不开打，先退出去重新寻路")
            if self.trace is not None:
                self.trace.start("打BOSS", 地图还开着=True).fail(
                    "地图还开着，不开打")
            return False
        st = (self.trace.start("打BOSS", 上限=round(seconds, 0),
                               判死=("疲劳差值" if delta_on else "只按时间"))
              if self.trace is not None else None)
        self.release_focus()
        self.log(f"开始打怪（上限 {seconds:.0f}s；判死=疲劳差值"
                 + (f"：每 {delta_every:.0f}s 读一次，相邻两次差值 > "
                    f"{delta_kill} 算打完" if delta_on else "：只按时间停")
                 + "）")
        self.restore_user_foreground()
        self.log("打BOSS：A/技能/拾取全部后台 PostMessage 发送"
                 "（窗口不用在前台）")
        _jobs = []
        if hp_threshold > 0 and farm.get("hp_roi"):
            _jobs.append(("hp", hp_every))
        self.start_ocr_worker(_jobs)
        if hp_threshold > 0 and farm.get("hp_roi"):
            self.log(f"自动喝药：血量 < {hp_threshold} → 每 {potion_every:.0f}s 按"
                     f"「{'、'.join(potion_keys)}」，血够了就停")
        elif hp_threshold > 0:
            self.log("自动喝药：填了「血量阈值」但没点「框血量区域」→ "
                     "不会喝药（只认血量低于阈值才喝）")
        if timer_on and timer_every > 0:
            self.log(f"定时喝药：开打先按一次「{'、'.join(potion_keys)}」，之后每 "
                     f"{timer_every:.0f}s 一次")

        start = self.game.now()
        self._last_fight_started = start
        self._last_fight_limit = seconds
        self._boss_dead_confirmed = False
        next_s1 = next_s2 = 0.0
        next_potion = next_hp = 0.0
        next_pickup = pickup_every
        next_timer_potion = 0.0
        hp_low = False
        hp_low_logged = False
        hp_miss = 0
        hp_fallback_logged = False
        death_reason = "按时间停"
        prev_fatigue = None
        next_fatigue = delta_every

        # 开打前先读一次基线：否则 BOSS 15 秒内就死了，第一次 15s 读只能记基线，
        # 会一直打到超时才停。
        if delta_on:
            base = self.fatigue_value()
            if base is None and self._entry_fatigue is not None:
                base = self._entry_fatigue
                self.log(f"[疲劳判死] 开打读不到 → 用进本基线 {base} 当对比起点")
            if base is not None:
                prev_fatigue = int(base)
                self.log(f"[疲劳判死] 开打基线 {base}；之后每 {delta_every:.0f}s "
                         f"对比一次，差值 > {delta_kill} 算打完")
            else:
                self.log("[疲劳判死] 开打基线没读到 → 第一次 15s 读只记基线")

        while not self._stopping():
            elapsed = self.game.now() - start
            if elapsed >= seconds:
                self.log(f"打怪到上限 {seconds:.0f}s"
                         + (f"（疲劳差值一直没超过 {delta_kill}）"
                            if delta_on else "（没开疲劳差值判死）"))
                break
            self.game.tap("a")
            if pickup_on_a:
                self.game.tap(pickup_key)
            if use_skills:
                if elapsed >= next_s1:
                    self.game.tap(str(farm.get("skill1", "1")))
                    next_s1 = elapsed + float(farm.get("skill1_every", 12.0))
                if elapsed >= next_s2:
                    self.game.tap(str(farm.get("skill2", "2")))
                    next_s2 = elapsed + float(farm.get("skill2_every", 6.0))

            if hp_threshold > 0 and farm.get("hp_roi"):
                if elapsed >= next_hp:
                    current = self.hp_now()
                    next_hp = elapsed + hp_every
                    if current is not None:
                        hp_miss = 0
                        hp_low = current < hp_threshold
                        if hp_low and not hp_low_logged:
                            hp_low_logged = True
                            self.log(f"血量 {current} < {hp_threshold} → 喝药"
                                     f"「{'、'.join(potion_keys)}」"
                                     f"（每 {potion_every:.0f}s 一次，"
                                     "血够了就停）")
                        elif not hp_low:
                            hp_low_logged = False
                    else:
                        hp_miss += 1
                        hp_low = False          # 读不到血量就不喝，绝不按间隔盲喝
                        if hp_miss == 3:
                            self.log("血量连续 3 次读不到（可能别的窗口在 OCR）"
                                     "→ 不喝药，等读到血量低于阈值再喝")
            else:
                hp_low = False                   # 没框血量区域 → 不自动喝药
            if hp_low and potion_every > 0 and elapsed >= next_potion:
                for key in potion_keys:
                    self.game.tap(key)
                next_potion = elapsed + potion_every

            if (timer_on and timer_every > 0 and potion_keys
                    and elapsed >= next_timer_potion):
                for key in potion_keys:
                    self.game.tap(key)
                next_timer_potion = elapsed + timer_every

            if not pickup_on_a and pickup_every > 0 and elapsed >= next_pickup:
                self.game.tap(pickup_key)
                next_pickup = elapsed + pickup_every

            if delta_on and elapsed >= next_fatigue:
                next_fatigue = elapsed + delta_every
                current, maximum, _msg = self.fatigue_check(keep_attacking=True)
                if current is not None:
                    if prev_fatigue is None:
                        prev_fatigue = int(current)
                        self.log(f"[疲劳判死] 记下基线 {current}/{maximum}"
                                 f"（下一次开始对比）")
                    else:
                        diff = abs(int(current) - int(prev_fatigue))
                        self.log(f"[疲劳判死] 疲劳 {prev_fatigue}/{maximum} → "
                                 f"{current}/{maximum}，差值 {diff}")
                        if diff > delta_kill:
                            self.log(f"疲劳差值 {diff} > {delta_kill} → "
                                     "判定 BOSS 已打完")
                            death_reason = "疲劳差值"
                            self._boss_dead_confirmed = True
                            try:
                                self.game.snapshot("boss_dead_fatigue")
                            except Exception:
                                pass
                            break
                        prev_fatigue = int(current)
                else:
                    self.log("[疲劳判死] 这次疲劳没读到 → 跳过，不算差值")

            self.game.sleep(interval)

        self.stop_ocr_worker()
        if st is not None:
            st.ok(用时=round(self.game.now() - start, 0),
                  判死=death_reason)
        return True

    def run_loops(self) -> bool:
        """②③ 走到 BOSS 点 → 打怪到完成。"""
        if not self.goto_boss_point():
            return False
        return self.fight_until_finish()

    def farm_round(self) -> bool:
        """挂机：在「打怪点」一直打，每 fatigue_every 秒查一次疲劳。

        · 不设挂机总时长；疲劳 < -阈值 才结束挂机（下一轮自动去打 BOSS）
        · 疲劳在中间区间就一直打；> +阈值 也继续打（本来就在打小怪）
        """
        farm = self._farm()
        loop = self.p.get("loop") or {}
        every = max(10.0, float(loop.get("fatigue_every", 90.0) or 90.0))
        if not farm.get("farm_pt"):
            self.log("没标「打怪点」，没法挂机（请到「副本流程」页标一下）")
            return False
        low, high = self.fatigue_limits()
        self.log(f"—— 打怪点挂机（不设时长；每 {every:.0f}s 查一次疲劳，"
                 f"疲劳 < 下限 {low} 就去打BOSS）——")
        if not self._goto(farm.get("farm_pt"),
                          float(farm.get("travel_wait", 30.0)), "打怪点"):
            return False
        self.gap("到打怪点后缓冲")
        self.release_focus()
        self.restore_user_foreground()
        self.log("打怪点挂机：A/技能/拾取全部后台 PostMessage 发送"
                 "（窗口不用在前台，鼠标也不用在游戏里）")
        while not self._stopping():
            self.combat(every, desc="打怪点挂机", action="farm")
            if self._stopping():
                return True
            if self._switch_to == "boss":
                self._switch_to = None
                self._mode = "boss"
                self.log(f"疲劳 < 下限 {low} → 切到打BOSS（结束挂机）")
                return True
        return True

    def combat(self, seconds: float, desc: str = "挂机",
               action: Optional[str] = None) -> bool:
        """通用挂机：平A + 技能 + 血量低喝药 + 定时拾取。

        action 不为空时，每 loop.fatigue_every 秒查一次疲劳，
        发现该换分支（打BOSS <-> 打怪）就提前结束本次挂机。
        """
        self._switch_to = None
        loop = self.p.get("loop") or {}
        fatigue_every = float(loop.get("fatigue_every", 90.0) or 0.0)
        fatigue_cfg = self.p.get("fatigue") or {}
        watch = bool(
            action and fatigue_every > 0 and fatigue_cfg.get("enabled", True)
        )
        next_fatigue = fatigue_every
        farm = self._farm()
        interval = max(0.05, float(farm.get("interval_ms", 250)) / 1000.0)
        pickup_key = str(farm.get("pickup_key") or self._key("pickup", "space"))
        pickup_every = float(farm.get("pickup_every", 8.0) or 0.0)
        potion_every = float(farm.get("potion_every", 6.0) or 0.0)
        potion_keys = [str(k) for k in (farm.get("potion_keys") or ["q"]) if str(k)]
        hp_threshold = int(farm.get("hp_threshold", 0) or 0)
        hp_every = float(farm.get("hp_check_every", 2.0) or 2.0)
        use_skills = bool(farm.get("use_skills", True))
        timer_on = bool(farm.get("potion_timer_enabled", False))
        timer_every = float(farm.get("potion_timer_every", 60.0) or 0.0)

        self._hp_ocr_logged = False
        self.release_focus()
        st = (self.trace.start("挂机", 描述=desc, 时长=round(seconds, 0))
              if self.trace is not None else None)
        self.log(f"{desc}：{seconds:.0f}s（喝药 {potion_every:.0f}s / "
                 f"拾取 {pickup_every:.0f}s）")
        if hp_threshold > 0 and farm.get("hp_roi"):
            self.log(f"自动喝药：血量 < {hp_threshold} → 每 {potion_every:.0f}s 按"
                     f"「{'、'.join(potion_keys)}」，血够了就停")
        elif hp_threshold > 0:
            self.log("自动喝药：填了「血量阈值」但没点「框血量区域」→ "
                     "不会喝药（只认血量低于阈值才喝）")
        if timer_on and timer_every > 0:
            self.log(f"定时喝药：开打先按一次「{'、'.join(potion_keys)}」，之后每 "
                     f"{timer_every:.0f}s 一次")
        _jobs = []
        if hp_threshold > 0 and farm.get("hp_roi"):
            _jobs.append(("hp", hp_every))
        self.start_ocr_worker(_jobs)
        start = self.game.now()
        next_s1 = next_s2 = 0.0
        next_potion = 0.0
        next_pickup = pickup_every
        next_hp_check = 0.0
        _detect_cfg = self.p.get("detect") or {}
        try:
            ui_every = max(3.0, float(
                _detect_cfg.get("settings_check_every", 12.0) or 12.0))
        except (TypeError, ValueError):
            ui_every = 12.0
        try:
            ui_cool = max(0.0, float(
                _detect_cfg.get("settings_cooldown", 30.0) or 0.0))
        except (TypeError, ValueError):
            ui_cool = 30.0
        next_ui_check = ui_every
        next_timer_potion = 0.0
        hp_low = False
        hp_low_logged = False
        hp_miss = 0
        hp_fallback_logged = False

        pickup_on_a = bool(farm.get("pickup_on_a", True))
        bg_warned = False
        check_ui = bool(_detect_cfg.get("settings_esc", False))
        while not self._stopping():
            elapsed = self.game.now() - start
            # 兜底：挂机时每隔 settings_check_every 秒看一眼是不是被 ESC
            # 打开了设置/菜单界面。变灰只是信号，OCR 有证据才按 ESC。
            if check_ui and elapsed >= next_ui_check:
                next_ui_check = elapsed + ui_every
                last = getattr(self, "_settings_cleared_at", 0.0)
                if not last or (self.game.now() - last) >= ui_cool:
                    self.clear_settings_overlay(f"{desc}中")
            # 先查疲劳：farm_round 里 seconds 可能正好等于 fatigue_every，
            # 如果先判断「到点结束」就永远查不到疲劳，会死在挂机循环里。
            if watch and elapsed >= next_fatigue:
                next_fatigue = elapsed + fatigue_every
                self.clear_settings_overlay(f"{desc}·查疲劳前")
                current, maximum, msg = self.fatigue_check(keep_attacking=True)
                self._note_fatigue(current)
                if current is None:
                    # 连续读不到不能一直挂下去（会“死等”永远不去打BOSS）
                    fail = self.fatigue_fail_streak()
                    limit = self._fatigue_fail_limit()
                    self.log(f"疲劳读不到（{msg}），继续{desc}"
                             f"（连续第 {fail} 次，超过 {limit} 次就先去打BOSS）")
                    if fail >= limit and action == "farm":
                        self.log(f"⚠ 连续 {fail} 次读不到疲劳 → 判定「疲劳到底了」，"
                                 "先切去打BOSS（不然会一直挂在这里）")
                        self._switch_to = "boss"
                        self._fatigue_fail = 0
                        break
                else:
                    low, high = self.fatigue_limits()
                    want = self.next_action_for(current, action)
                    self.log(f"{desc}中查疲劳 {current}/{maximum}"
                             f"（下限 {low} / 上限 {high}）"
                             + (" → 该换分支了："
                                + ("打BOSS" if want == "boss" else "打怪")
                                if want else " → 继续" + desc))
                    if want:
                        self._switch_to = want
                        break
            if elapsed >= seconds:
                break
            if not self.game.tap("a") and not bg_warned:
                bg_warned = True
                self.log("后台平A发送失败：点「测试后台平A」看目标窗口；"
                         "游戏要用管理员运行，窗口别最小化")
            if pickup_on_a:
                self.game.tap(pickup_key)
            if use_skills:
                if elapsed >= next_s1:
                    self.game.tap(str(farm.get("skill1", "1")))
                    next_s1 = elapsed + float(farm.get("skill1_every", 12.0))
                if elapsed >= next_s2:
                    self.game.tap(str(farm.get("skill2", "2")))
                    next_s2 = elapsed + float(farm.get("skill2_every", 6.0))

            if hp_threshold > 0 and farm.get("hp_roi"):
                if elapsed >= next_hp_check:
                    current = self.hp_now()
                    next_hp_check = elapsed + hp_every
                    if current is not None:
                        hp_miss = 0
                        hp_low = current < hp_threshold
                        if hp_low and not hp_low_logged:
                            hp_low_logged = True
                            self.log(f"血量 {current} < {hp_threshold} → 喝药"
                                     f"「{'、'.join(potion_keys)}」"
                                     f"（每 {potion_every:.0f}s 一次，"
                                     "血够了就停）")
                        elif not hp_low:
                            hp_low_logged = False
                    else:
                        hp_miss += 1
                        hp_low = False          # 读不到血量就不喝，绝不按间隔盲喝
                        if hp_miss == 3:
                            self.log("血量连续 3 次读不到（可能别的窗口在 OCR）"
                                     "→ 不喝药，等读到血量低于阈值再喝")
            else:
                hp_low = False                   # 没框血量区域 → 不自动喝药

            if hp_low and potion_every > 0 and elapsed >= next_potion:
                for key in potion_keys:
                    self.game.tap(key)
                next_potion = elapsed + potion_every

            # 定时喝药（不管血量）：每 N 秒按一次
            if (timer_on and timer_every > 0 and potion_keys
                    and elapsed >= next_timer_potion):
                for key in potion_keys:
                    self.game.tap(key)
                next_timer_potion = elapsed + timer_every

            if pickup_every > 0 and elapsed >= next_pickup:
                self.game.tap(pickup_key)
                next_pickup = elapsed + pickup_every

            self.game.sleep(interval)

        self.stop_ocr_worker()
        self.log(f"{desc}：结束（{self.game.now() - start:.0f}s）")
        if st is not None:
            st.ok(实际秒=round(self.game.now() - start, 0),
                  切换=(self._switch_to or "继续"))
        return True

    # -- 疲劳检测（退出副本后） --
    def fatigue_roi(self):
        cfg = self.p.get("fatigue") or {}
        roi = cfg.get("roi")
        if roi:
            return roi
        try:
            return app.load_fatigue_roi_norm()
        except Exception:
            return None

    def fatigue_check(self, keep_attacking: bool = False):
        """点住疲劳图标 → 等提示框弹出来 → OCR 读「当前疲劳值」。

        返回 (当前, 最大, 说明)。要点：
          · 点完**光标停在图标上不还原**（hold_seconds，默认 3 秒），
            否则鼠标一移开游戏就把提示框收起来，OCR 永远读到空的；
          · 这 3 秒里每 poll 秒截一次图，读到就提前结束；
          · 还是读不到就再点一次（retry，默认 2 次）；
          · 多开时整段（点击 → 按住 → OCR → 松开）都拿全局输入锁：
            否则别的窗口一点鼠标，光标/前台被抢走，提示框立刻消失，
            日志里就会大量出现“OCR：设置”（其实提示框没开）。
        """
        roi = self.fatigue_roi()
        if not roi:
            return None, None, "没有疲劳区域（主界面也没框过）"
        # 读疲劳前先确认没被 ESC 打开设置界面，否则点图标也读不到
        self.clear_settings_overlay("读疲劳前")
        cfg = self.p.get("fatigue") or {}
        pt = cfg.get("pt")
        if not pt:
            pt = [
                float(roi[0]) + float(roi[2]) / 2.0,
                float(roi[1]) + float(roi[3]) / 2.0,
            ]
        hold = max(0.5, float(cfg.get("hold_seconds", 3.0) or 3.0))
        poll = max(0.1, float(cfg.get("poll", 0.3) or 0.3))
        tries = max(1, int(cfg.get("retry", 2) or 2))
        farm = self._farm()
        pickup_key = str(farm.get("pickup_key") or self._key("pickup", "space"))
        pickup_on_a = bool(farm.get("pickup_on_a", True))
        last_msg = "没读到疲劳"
        for attempt in range(1, tries + 1):
            if self._stopping():
                break
            got_lock = _INPUT_LOCK.acquire(timeout=10.0)
            if not got_lock:
                last_msg = "别的窗口一直在点（等输入锁超时）"
                continue
            got = None
            try:
                try:
                    clicked = self.game.click_norm(pt, keep_cursor=True)
                except TypeError:      # 兼容没有 keep_cursor 的假窗口/旧实现
                    clicked = self.game.click_norm(pt)
                if not clicked:
                    last_msg = "点疲劳图标失败"
                end = self.game.now() + hold
                while not self._stopping() and self.game.now() < end:
                    self.game.sleep(poll)
                    # 读疲劳的这几秒别站着发呆：继续后台平A（+拾取）
                    if keep_attacking:
                        self.game.tap("a")
                        if pickup_on_a:
                            self.game.tap(pickup_key)
                    frame = self.grab()
                    if frame is None:
                        last_msg = "截图失败"
                        continue
                    w, h, data = frame
                    try:
                        rect = app.roi_from_norm(
                            tuple(float(v) for v in roi), w, h)
                        if _OCR_LOCK.acquire(timeout=2.0):
                            try:
                                cur, mx, msg = app.ocr_fatigue_from_bgra(
                                    data, w, h, rect)
                            finally:
                                _OCR_LOCK.release()
                        else:
                            cur, mx, msg = None, None, "OCR 正忙（别的窗口）"
                    except Exception as exc:
                        cur, mx, msg = (None, None,
                                        f"疲劳识别异常：{type(exc).__name__}: {exc}")
                    last_msg = msg
                    if cur is not None:
                        # OCR 会把 “-459” 读成 “-4591”（多一个 1），以前会拿错值
                        # 直接判定“该去打BOSS了”。范围外就丢弃，继续等下次 OCR。
                        if mx is None or int(mx) <= 0:
                            last_msg = f"疲劳最大值不合理（{cur}/{mx}）→ 重试"
                            continue
                        if int(cur) < -int(mx) or int(cur) > int(mx):
                            last_msg = f"疲劳数值不合理（{cur}/{mx}）→ 重试"
                            self.log(f"疲劳 OCR 读到 {cur}/{mx}，"
                                     "超出范围 → 不用这次结果")
                            continue
                        got = (cur, mx, msg)
                        break
            finally:
                # 松开：光标/前台还给你（必须在释放输入锁之前做）
                fn = getattr(self.game, "release_hold", None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
                _INPUT_LOCK.release()
            if got:
                self._last_fatigue_value = got[0]
                if attempt > 1 or self.verbose:
                    self.log(f"疲劳：第 {attempt} 次点击读到了 {got[0]}/{got[1]}")
                return got
            if attempt < tries:
                self.log(f"疲劳：点住 {hold:.0f}s 没读到（{last_msg}）→ 再点一次")
                self.game.sleep(0.4)
        return None, None, last_msg

    # -- ③ 退出副本 --
    def loot_before_exit(self) -> None:
        """打完 BOSS 再捡一轮，然后缓冲 1~2 秒（按 action_gap）。"""
        farm = self._farm()
        key = str(farm.get("pickup_key") or self._key("pickup", "space"))
        times = max(0, int(farm.get("pickup_times", 3) or 0))
        if times:
            self.log(f"打完再拾取 {times} 次")
            for _ in range(times):
                if self._stopping():
                    return
                self.game.tap(key)
                self.game.sleep(0.4)
        self.gap("拾取后缓冲")

    def deposit_to_warehouse(self) -> bool:
        """一键放入仓库：点仓库图标 → 点「一键放入」→ 按 2 下 ESC 回主界面。"""
        cfg = self.p.get("warehouse") or {}
        if not cfg.get("enabled", True):
            return True
        icon = cfg.get("icon_pt")
        deposit = cfg.get("deposit_pt")
        if not icon or not deposit:
            self.log("没标「仓库图标 / 一键放入」点位，跳过放仓库")
            return True
        gap = max(0.0, float(cfg.get("gap", 0.5) or 0.0))
        esc_times = max(0, int(cfg.get("esc_times", 2) or 0))
        open_wait = max(0.0, float(cfg.get("open_wait", 1.5) or 0.0))

        self.log("—— 一键放入仓库 ——")
        self.log("点「仓库图标」打开仓库")
        if not self.game.click_norm(icon):
            self.log("点仓库图标失败，跳过放仓库")
            return False
        self.game.sleep(gap + open_wait)
        self.log("点「一键放入」")
        if not self.game.click_norm(deposit):
            self.log("点「一键放入」失败，跳过")
            return False
        self.game.sleep(gap)
        for i in range(esc_times):
            self.log(f"[ESC] 放仓库后回主界面（{i + 1}/{esc_times}）")
            self.game.tap("esc")
            self.game.sleep(gap)
        self.log_gray_probe("放仓库ESC后")
        self.clear_settings_overlay("放仓库后")
        self.release_focus()
        return True

    def _fatigue_exit_gain(self) -> int:
        try:
            return max(1, int((self.p.get("loop") or {})
                              .get("fatigue_exit_gain", 60) or 60))
        except (TypeError, ValueError):
            return 60

    def _remember_entry_fatigue(self, where: str = "") -> None:
        """记录“点进入按钮之前”的疲劳值，退出副本前拿它核对。"""
        self._entry_fatigue = None
        self._entry_fatigue_checked = False
        cfg = self.p.get("fatigue") or {}
        if not cfg.get("enabled", True):
            self.log("[疲劳] 疲劳检测没开 → 退出前不核对疲劳")
            return
        if not hasattr(self.game, "client_size"):   # 自检假窗口
            return
        self._entry_fatigue_checked = True
        value = self.fatigue_value()
        if value is None:
            value = getattr(self, "_last_fatigue_value", None)
            if value is not None:
                self.log(f"[疲劳] {where}读不到 → 用最近一次 {value} 当进本基线")
        self._entry_fatigue = value
        if value is None:
            self.log("[疲劳] 没记录到进本时的疲劳值 → 退出前无法核对")
        else:
            self.log(f"[疲劳] 进本基线 {value}"
                     f"（退出前要涨 > {self._fatigue_exit_gain()} 才允许退出）")

    def _wait_for_fatigue_before_exit(self) -> None:
        """退出副本前的保险：疲劳没涨够就不退，原地挂机到超时再退。"""
        if self._stopping():
            return
        if getattr(self, "_boss_dead_confirmed", False):
            self.log("[疲劳] 本轮 BOSS 已由疲劳差值确认打完 → 直接退出，不再拦")
            return
        entry = getattr(self, "_entry_fatigue", None)
        checked = bool(getattr(self, "_entry_fatigue_checked", False))
        need = self._fatigue_exit_gain()
        if entry is None:
            if not checked:
                self.log("[疲劳] 没有进本基线（不是自动进本）→ 按原流程退出")
                return
            self.log("[疲劳] 进本时没读到疲劳值 → 不能确认打完，"
                     "先不退出，原地挂机到超时")
        else:
            current = self.fatigue_value()
            if current is not None:
                gain = int(current) - int(entry)
                if gain > need:
                    self.log(f"[疲劳] 进本 {entry} → 现在 {current}，涨了 {gain}"
                             f" > {need} → 可以退出")
                    return
                self.log(f"[疲劳] 进本 {entry} → 现在 {current}，只涨了 {gain}"
                         f"（要求 > {need}）→ 先不退出，原地挂机到超时")
            else:
                self.log("[疲劳] 读不到当前疲劳 → 不能确认打完，"
                         "先不退出，原地挂机到超时")

        loop = self.p.get("loop") or {}
        try:
            wait_s = float(loop.get("fatigue_exit_wait", 0.0) or 0.0)
        except (TypeError, ValueError):
            wait_s = 0.0
        if wait_s <= 0:
            # 默认：按这一轮 BOSS 战还剩多少时间原地挂机（最少 10 秒）
            started = getattr(self, "_last_fight_started", None)
            limit = float(getattr(self, "_last_fight_limit", 0.0) or 0.0)
            if started is not None and limit > 0:
                wait_s = limit - (self.game.now() - started)
            else:
                try:
                    wait_s = float(loop.get("boss_seconds", 120.0) or 120.0)
                except (TypeError, ValueError):
                    wait_s = 120.0
        wait_s = max(10.0, min(1000.0, wait_s))
        self.log(f"[疲劳] 原地挂机 {wait_s:.0f}s（不移动 / 不退本），"
                 "到时间再退出")
        self.combat(wait_s, desc="疲劳不够·原地挂机", action=None)
        if self._stopping():
            return
        final = self.fatigue_value()
        if final is not None and entry is not None:
            gain = int(final) - int(entry)
            self.log(f"[疲劳] 挂机到超时：进本 {entry} → 现在 {final}，涨了 {gain}"
                     + ("（够了）" if gain > need else "（还不够，但按超时退出）"))

    def exit_dungeon(self) -> bool:
        """③ 退出：点「退出副本」→ 识别独立的「退出确认弹窗」→ 点「确认」。

        退出前先核对疲劳：当前疲劳 - 进本疲劳 > 60 才允许退；不够就原地挂机
        到超时再退，避免 BOSS 没打完就乱退出。
        """
        self._wait_for_fatigue_before_exit()
        exit_cfg = self.p.get("exit") or {}
        exit_pt = exit_cfg.get("exit_pt")
        confirm_pt = exit_cfg.get("confirm_pt")
        spec = self.exit_dialog_spec()
        timeout = float(exit_cfg.get("dialog_timeout", 10.0))
        attempts = max(1, int(exit_cfg.get("retry", 3) or 1))
        exit_wait = float(exit_cfg.get("exit_wait", 1.0))
        confirm_wait = float(exit_cfg.get("confirm_wait", 1.0))
        settle = float(exit_cfg.get("settle", 10.0))
        poll = max(0.2, float((self.p.get("detect") or {}).get("poll", 0.5)))

        if not exit_pt:
            self.log("没有标定「退出副本」按钮，跳过退出")
            return False
        if not confirm_pt:
            self.log("没有标定「确认」按钮，退出可能卡在弹窗上")
            return False

        for attempt in range(1, attempts + 1):
            if self._stopping():
                self.log("已请求停止 → 跳过退出副本（下一轮开始时再处理）")
                return False
            self.log(f"退出副本第 {attempt}/{attempts} 次：点「退出副本」")
            self.game.click_norm(exit_pt)
            self.game.sleep(exit_wait)
            if not spec.get("roi"):
                # 没框退出确认弹窗区域：直接盲点确认（兼容老标定）
                self.log("没标定「退出确认弹窗区域」→ 直接点「确认」（盲点）")
                self.game.click_norm(confirm_pt)
                self.release_focus()
                self.game.sleep(confirm_wait)
                self.game.sleep(settle)
                self._entry_fatigue = None
                self._entry_fatigue_checked = False
                return True
            if self.wait_anchor(spec, timeout, poll, "退出确认弹窗"):
                self.log("点「确认」→ 等退出加载")
                self.game.click_norm(confirm_pt)
                self.release_focus()
                self.game.sleep(confirm_wait)
                self.game.sleep(settle)
                self._entry_fatigue = None
                self._entry_fatigue_checked = False
                return True
            self.log(f"没识别到退出确认弹窗（等了 {timeout:.0f}s），再点一次「退出副本」")
        self.log(f"退出失败：{attempts} 次都没识别到退出确认弹窗")
        return False

    # -- 一轮 --
    def env_banner(self) -> str:
        """窗口/前台/最小化/尺寸 一行说明（排查“寻不到路”先看这行）。"""
        hwnd = int(getattr(self.game, "hwnd", 0) or 0)
        bits = [f"窗口 0x{hwnd:X}"]
        try:
            bits.append("前台" if int(win32gui.GetForegroundWindow() or 0) == hwnd
                        else f"后台（前台是 {self._foreground_desc() or '?'}）")
        except Exception:
            pass
        try:
            bits.append("已最小化=是" if win32gui.IsIconic(hwnd) else "最小化=否")
        except Exception:
            pass
        bits.append(f"客户区 {getattr(self.game, 'client_size', '?')}")
        cal = (self.p or {}).get("calib_client_size")
        if cal:
            bits.append(f"标定 {int(cal[0])}x{int(cal[1])}")
        try:
            bits.append(f"输入模式 {self.game.input_mode()}")
            bits.append(f"点击方式 {'后台' if not self.game.click_real() else '真实鼠标'}")
        except Exception:
            pass
        return " / ".join(bits)

    def run_round(self, seconds: Optional[float] = None) -> bool:
        """一轮：按疲劳决定【打怪点挂机】还是【打BOSS副本】。"""
        self._round_no += 1
        self._fail_reason = ""
        self._boss_dead_confirmed = False
        self.limit_reached_flag = False
        self._new_trace()
        self.log("=== 开始一轮 ===")
        self.log("[环境] " + self.env_banner())
        st = self.trace.start("本轮", 轮=self._round_no)             if self.trace is not None else None
        # 只有「前台模式 + 允许抢占」才需要一开始就切前台；
        # 混合模式只在真正点击时借一下鼠标，点完马上还回去。
        try:
            mode_name = self.game.input_mode()
        except Exception:
            mode_name = "hybrid"
        # 记下你现在用的窗口：点击时借了前台，打完/走到位就还给你
        pin = getattr(self.game, "pin_user_foreground", None)
        if callable(pin):
            try:
                pin()
            except Exception:
                pass
        if mode_name == "foreground" and getattr(self.game, "allow_grab", lambda: False)():
            self.log("前台模式：点击时用真实鼠标（点完会把前台还给你，"
                     "打怪/打BOSS的按键都走后台）")
        loop = self.p.get("loop") or {}
        if bool(loop.get("link_fatigue", True)):
            mode = self.resolve_mode()
        else:
            mode = "boss"
        if mode == "farm":
            self._mode = "farm"
            if not self.farm_round():
                if st is not None:
                    st.fail("打怪点挂机失败")
                result = self._failed("打怪点挂机失败")
                self._round_summary(False, "打怪点挂机失败")
                return result
            if st is not None:
                st.ok(模式="farm")
            self._round_summary(True, "")
            return True
        self._mode = "boss"
        ok = self.boss_round(seconds)
        if st is not None:
            (st.ok(模式="boss") if ok
             else st.fail(self._fail_reason or "BOSS 流程失败"))
        self._round_summary(ok, self._fail_reason)
        return ok

    def _round_summary(self, ok: bool, reason: str = "") -> None:
        trace = getattr(self, "trace", None)
        if trace is None:
            return
        try:
            trace.summary(bool(ok), "" if ok else str(reason or ""))
        except Exception:
            pass

    # ---- 分批打 BOSS（和跨图共用同一个闸门）----
    def batch_size(self) -> int:
        """同一时间最多几个窗口进副本（0 = 不限制）。"""
        try:
            return max(0, int((self.p.get("loop") or {})
                              .get("boss_batch_size", 2) or 0))
        except (TypeError, ValueError):
            return 2

    def batch_poll(self) -> float:
        """等名额时多久重试一次（秒）。"""
        try:
            return max(5.0, float((self.p.get("loop") or {})
                                  .get("boss_batch_poll", 20.0) or 20.0))
        except (TypeError, ValueError):
            return 20.0

    def batch_lease(self) -> float:
        try:
            return max(30.0, float((self.p.get("loop") or {})
                                   .get("boss_batch_lease", 900.0) or 900.0))
        except (TypeError, ValueError):
            return 900.0

    def batch_hwnd(self) -> int:
        try:
            return int(getattr(self.game, "hwnd", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def wait_boss_slot(self) -> bool:
        """等一个「进副本/BOSS」名额；等的时候在打怪点后台挂机。

        True = 拿到名额（调用方用完要 release）；False = 被停止/挂机失败。
        """
        limit = self.batch_size()
        if limit <= 0:
            self.log("[分批] boss_batch_size=0 → 不限制同时进副本的窗口数")
            return True
        poll = self.batch_poll()
        hwnd = self.batch_hwnd()
        lease = self.batch_lease()
        while not self._stopping():
            ok, why = boss_batch.acquire(hwnd, limit=limit, lease=lease)
            if ok:
                self.log(f"[分批] {why} → 可以进副本打BOSS"
                         f"（同批最多 {limit} 个窗口）")
                if self.trace is not None:
                    try:
                        self.trace.metric(分批名额=True, 说明=why)
                    except Exception:
                        pass
                self._waiting_at_farm = False
                return True
            self.log(f"[分批] {why} → 先在打怪点后台挂机，"
                     f"{poll:.0f}s 后再试（疲劳到了也先不打）")
            if self.trace is not None:
                try:
                    self.trace.metric(分批等待=True, 说明=why)
                except Exception:
                    pass
            # 没名额：先走回「打怪点」，在那儿后台挂机等（不然会停在副本入口）
            farm = self._farm()
            point = farm.get("farm_pt")
            if point and not getattr(self, "_waiting_at_farm", False):
                travel = float(farm.get("travel_wait", 30.0) or 30.0)
                self.log(f"[分批] 名额满 → 先走回打怪点挂机"
                         f"（等寻路最多 {min(travel, poll * 2):.0f}s）")
                if self._goto(point, min(travel, max(10.0, poll * 2.0)),
                              "打怪点(等名额)"):
                    self._waiting_at_farm = True
                    self.gap("到打怪点后缓冲")
                else:
                    self.log("[分批] 走回打怪点失败 → 就地后台挂机等")
            if point and getattr(self, "_waiting_at_farm", False):
                self.combat(poll, desc="等名额·打怪点挂机", action=None)
            else:
                # 没标打怪点 / 走不过去：就地后台挂机等（至少别停下不动）
                self.combat(poll, desc="等名额·原地挂机", action=None)
        return False

    def release_boss_slot(self) -> None:
        try:
            import boss_batch as _bb
            _bb.release(self.batch_hwnd())
        except Exception:
            pass

    def boss_round(self, seconds: Optional[float] = None) -> bool:
        """一次 BOSS 副本：进本 → BOSS 点 → 打怪 → 拾取 → 退出。

        勾了「引路宏」时，进本 + 跑到 BOSS 这段改播放录制的鼠标宏，
        不再依赖地图点位；宏跑完若没看到 BOSS 身形，可选择回退到地图点位。
        """
        # 分批：先拿名额，拿不到就在打怪点后台挂机等（不进本）
        if not self.wait_boss_slot():
            return self._failed("等分批名额时被停止", retryable=True)
        self._boss_slot_held = True
        try:
            return self._boss_round_inner(seconds)
        finally:
            self._boss_slot_held = False
            self.release_boss_slot()

    def _boss_round_inner(self, seconds: Optional[float] = None) -> bool:
        """boss_round 的主体（名额已经在外面拿到了）。"""
        if self.nav_macro_enabled():
            self.log("用引路宏导航（鼠标宏）：进本/跑向 BOSS 不再点地图")
            self._remember_entry_fatigue("引路宏进本前")
            if not self.play_nav_macro():
                self.log("引路宏中途失败：角色可能停在副本里，"
                         "下一轮开始前请先确认回到打怪点")
                return self._failed("引路宏回放失败")
            spec = self._anchor_of("boss_present")
            if (spec or {}).get("roi"):
                self.release_focus()
                self.log("引路宏跑完，等角色停下再识别 BOSS")
                if self.wait_anchor_still(
                        spec, 12.0, "BOSS 身形", need=3,
                        matcher=self.boss_body_visible,
                        still_seconds=float(
                            spec.get("still_seconds", 0.8) or 0.8)):
                    if not self.fight_until_finish():
                        return self._failed("BOSS 点打怪失败")
                elif self.nav_macro().get("fallback", False):
                    self.log("引路宏没识别到 BOSS 身形 → 回退到地图点位")
                    if not self.enter_dungeon():
                        return self._failed("进副本失败", retryable=True)
                    if not self.run_loops():
                        return self._failed("BOSS 点打怪失败")
                else:
                    # 宏跑完人已经在副本里：先兜底退出去，
                    # 否则下一轮又会从打怪点开始放宏，全程点错。
                    self.log("引路宏没到 BOSS → 先兜底退出副本，"
                             "避免下一轮卡在副本里（可勾「宏失败回退地图点位」）")
                    self.loot_before_exit()
                    if not self.exit_dungeon():
                        self.log("兜底退出副本也失败，下一轮可能需要手动处理")
                    self.gap("兜底退出后缓冲")
                    return self._failed("引路宏没到 BOSS（已尝试退出副本）")
            else:
                self.log("没框 BOSS 身形 → 引路宏跑完直接开打")
                if not self.fight_until_finish():
                    return self._failed("BOSS 点打怪失败")
        else:
            st_in = self.trace.start("进本") if self.trace is not None else None
            ok_in = self.enter_dungeon()
            if st_in is not None:
                (st_in.ok() if ok_in else st_in.fail("进本失败", 结果="没进本"))
            if not ok_in:
                return self._failed("进副本失败", retryable=True)
            if not self.run_loops():
                return self._failed("BOSS 点打怪失败")
        self.loot_before_exit()
        st_exit = self.trace.start("退出") if self.trace is not None else None
        ok_exit = self.exit_dungeon()
        if st_exit is not None:
            (st_exit.ok() if ok_exit else st_exit.fail("退出副本失败"))
        if not ok_exit:
            return self._failed("退出副本失败")
        self.gap("退出后缓冲")
        self.release_focus()
        self.restore_user_foreground()
        wh = self.p.get("warehouse") or {}
        if wh.get("enabled", True) and str(wh.get("after", "exit")) == "exit":
            st_wh = self.trace.start("仓库") if self.trace is not None else None
            ok_wh = self.deposit_to_warehouse()
            if st_wh is not None:
                (st_wh.ok() if ok_wh else st_wh.fail("放仓库失败"))
            if not ok_wh:
                return self._failed("放入仓库失败")
        return True

    def _failed(self, reason: str, retryable: bool = False) -> bool:
        self._fail_reason = str(reason)
        if retryable:
            self._fail_retryable = True
        self.log(f"本轮失败：{reason}")
        try:
            self.game.snapshot(f"fail_{reason}")
        except Exception:
            pass
        return False

    def test_points(self, points, desc: str = "标定点") -> bool:
        """按顺序点一遍标定点（真实鼠标），让用户看每个点是否合理。

        points 里每项：{label, pt, open_map, wait}。
        会在每点之间等 wait 秒，方便观察角色有没有走到正确位置。
        """
        pts = [x for x in (points or [])
               if isinstance(x, dict) and x.get("pt")]
        if not pts:
            self.log(f"=== [试运行] {desc}：没有可测的标定点 ===")
            return False
        total = len(pts)
        self._new_trace("试运行")
        self.log(f"=== [试运行] {desc}：共 {total} 个标定点，"
                 "用真实鼠标逐个点，注意看角色走位 ===")
        self.release_focus()
        self.restore_user_foreground()
        bad = 0
        for i, item in enumerate(pts, 1):
            if self._stopping():
                self.log("[试运行] 已停止")
                return False
            label = str(item.get("label") or f"标定点{i}")
            try:
                nx, ny = float(item["pt"][0]), float(item["pt"][1])
            except (TypeError, ValueError, IndexError, KeyError):
                self.log(f"[试运行] {i}/{total} {label}：点位格式不对，跳过")
                bad += 1
                continue
            try:
                wait = max(0.0, float(item.get("wait", 6.0) or 0.0))
            except (TypeError, ValueError):
                wait = 6.0
            open_map = bool(item.get("open_map", False))
            self.log(f"[试运行] {i}/{total} {label} → "
                     f"({nx:.3f}, {ny:.3f})"
                     + ("（先开地图）" if open_map else ""))
            st_p = (self.trace.start("试运行点", 序=f"{i}/{total}", 名称=label,
                                     点=(round(nx, 3), round(ny, 3)))
                    if self.trace is not None else None)
            if open_map:
                if not self.open_map():
                    self.log(f"[试运行] {i}/{total} {label}：地图没确认打开，跳过这次点击")
                    if st_p is not None:
                        st_p.fail("开图失败")
                    bad += 1
                    continue
            ok = self.game.click_norm((nx, ny))
            if open_map:
                self._map_assumed_open = False      # 点击发出去了，游戏会关图
            self.release_focus()
            if open_map:
                self.after_map_click()
            if not ok:
                bad += 1
                self.log(f"[试运行] {i}/{total} {label}：点击失败"
                         "（游戏窗口可能没到前台）")
                if st_p is not None:
                    st_p.fail("点击失败", **self.last_click_info)
                continue
            if wait > 0:
                self.log(f"[试运行] {i}/{total} {label}：已点击，"
                         f"等 {wait:.0f}s 看角色去哪")
                self.game.sleep(wait)
            if st_p is not None:
                st_p.ok(**self.last_click_info)
        self.log(f"=== [试运行] {desc} 结束：成功 {total - bad}/{total} ===")
        self._round_summary(bad == 0, f"{bad} 个点失败")
        return bad == 0

    def run(self, rounds: Optional[int] = None,
            seconds: Optional[float] = None) -> int:
        retry = self.p.get("retry") or {}
        total = int(rounds if rounds is not None else retry.get("rounds", 0))
        gap = float(retry.get("gap", 8.0))
        # 连续失败上限默认 8（以前 3，进本偶发失败会直接把程序停掉）
        max_fail = max(1, int(retry.get("max_fail", 8) or 8))
        done = 0
        self.log(f"开始循环：轮数={total or '无限'} 间隔={gap:.0f}s")
        while not self._stopping():
            if total and done >= total:
                break
            self._fail_retryable = False
            ok = self.run_round(seconds)
            done += 1
            if self.limit_reached_flag:
                # 副本次数用完了：直接结束本页循环，交给 UI 转跨图
                self.log("副本次数已用完 → 结束副本流程（准备转跨图打BOSS）")
                break
            if ok:
                self.stats["ok"] += 1
                self.stats["failed_streak"] = 0
                self.log(f"第 {done} 轮完成 ✓")
            else:
                self.stats["fail"] += 1
                if self._fail_retryable:
                    # 可重试的失败（进本超时/进度条没到/等名额被停止）：
                    # 不清零也不累加，下一轮重新寻路就好，不要因此停掉程序
                    self.log(f"这一轮失败可重试（{self._fail_reason or '偶发'}）"
                             f"→ 不算进“连续失败”（当前 {self.stats['failed_streak']}"
                             f"/{max_fail}）")
                else:
                    self.stats["failed_streak"] += 1
                    if self.stats["failed_streak"] >= max_fail:
                        self.log(f"连续失败 {self.stats['failed_streak']} 次"
                                 f"（上限 {max_fail}），已停止")
                        break
            if total and done >= total:
                break
            if self._sleep_with_stop(gap):
                break
        # 结束时归还「分批打BOSS」的名额（停止/出错都不能占着）
        self.release_boss_slot()
        self.log(f"结束：成功 {self.stats['ok']} 轮 / 失败 {self.stats['fail']} 轮")
        return self.stats["ok"]

    def _sleep_with_stop(self, seconds: float) -> bool:
        end = self.game.now() + max(0.0, seconds)
        while self.game.now() < end:
            if self._stopping():
                return True
            self.game.sleep(min(0.5, max(0.05, end - self.game.now())))
        return self._stopping()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def window_client_size(hwnd: int) -> tuple[int, int]:
    """窗口客户区尺寸 (w, h)；拿不到返回 (0, 0)。"""
    try:
        _l, _t, cw, ch = win32gui.GetClientRect(int(hwnd))
        return int(cw), int(ch)
    except Exception:
        return 0, 0


def arrange_windows(hwnds, cols: int = 2) -> int:
    """把几个游戏窗口排成不重叠的网格（保持 16:9 客户区）。

    多开窗口大面积重叠时，真实鼠标点击可能落到兄弟窗口上；
    自动排列之后目标点就不会被别的游戏窗口盖住。
    """
    wins = [int(h) for h in (hwnds or []) if h]
    if not wins:
        return 0
    try:
        mon = win32api.MonitorFromWindow(wins[0],
                                         win32con.MONITOR_DEFAULTTONEAREST)
        info = win32api.GetMonitorInfo(mon)
        wx, wy, wr, wb = info.get("Work") or info.get("Monitor")
    except Exception:
        wx = wy = 0
        wr = int(win32api.GetSystemMetrics(0))
        wb = int(win32api.GetSystemMetrics(1))
    n = len(wins)
    cols = max(1, min(int(cols or 2), n))
    rows = (n + cols - 1) // cols
    tile_w = max(200, (int(wr) - int(wx)) // cols)
    tile_h = max(150, (int(wb) - int(wy)) // rows)
    margin = 10
    cw = min(tile_w - margin * 2, int((tile_h - margin * 2) * 16 / 9))
    ch = int(cw * 9 / 16)
    if cw < 320 or ch < 180:
        cw, ch = 640, 360
    done = 0
    for i, hwnd in enumerate(wins):
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.15)
            wr_ = win32gui.GetWindowRect(hwnd)
            cr = win32gui.GetClientRect(hwnd)
            bw = (int(wr_[2]) - int(wr_[0])) - (int(cr[2]) - int(cr[0]))
            bh = (int(wr_[3]) - int(wr_[1])) - (int(cr[3]) - int(cr[1]))
            row, col = i // cols, i % cols
            x = int(wx) + col * tile_w + margin
            y = int(wy) + row * tile_h + margin
            win32gui.SetWindowPos(
                hwnd, 0, x, y, int(cw) + max(0, bw), int(ch) + max(0, bh),
                win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE,
            )
            done += 1
            time.sleep(0.12)
        except Exception:
            continue
    return done


DEFAULT_CLIENT_SIZE = (1280, 720)


def restore_window_size(hwnds, size=DEFAULT_CLIENT_SIZE) -> int:
    """把窗口客户区恢复成标定时的大小（默认 1280x720），位置不变。

    自动重排/缩放窗口会让游戏画面比例变化，标定点位/疲劳区域就对不上了；
    这个按钮用来把窗口恢复到能用的尺寸。
    """
    wins = [int(h) for h in (hwnds or []) if h]
    if not wins:
        return 0
    try:
        cw, ch = int(size[0]), int(size[1])
    except (TypeError, ValueError, IndexError):
        cw, ch = DEFAULT_CLIENT_SIZE
    done = 0
    for hwnd in wins:
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.15)
            wr = win32gui.GetWindowRect(hwnd)
            cr = win32gui.GetClientRect(hwnd)
            bw = (int(wr[2]) - int(wr[0])) - (int(cr[2]) - int(cr[0]))
            bh = (int(wr[3]) - int(wr[1])) - (int(cr[3]) - int(cr[1]))
            win32gui.SetWindowPos(
                hwnd, 0, int(wr[0]), int(wr[1]),
                int(cw) + max(0, bw), int(ch) + max(0, bh),
                win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE,
            )
            done += 1
            time.sleep(0.12)
        except Exception:
            continue
    return done


def list_windows(keyword: str = "") -> list[tuple[int, str]]:
    """列出候选游戏窗口。

    会排除：本程序自己的窗口（标题含“后台按键器”、或属于本进程）、
    没有标题的窗口、不可见窗口。
    """
    import os as _os

    my_pid = _os.getpid()
    found: list[tuple[int, str]] = []

    def cb(hwnd, _param):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return True
        if "后台按键器" in title:
            return True
        try:
            pid = wt.DWORD()
            _USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == my_pid:
                return True
        except Exception:
            pass
        if keyword and keyword.lower() not in title.lower():
            return True
        found.append((int(hwnd), title))
        return True

    win32gui.EnumWindows(cb, None)
    return found


def find_window(keyword: str) -> Optional[int]:
    wins = list_windows(keyword)
    if not wins:
        return None
    wins.sort(key=lambda item: len(item[1]))
    return wins[0][0]


def _prune_snapshots(folder: str, keep: int = SNAPSHOT_KEEP) -> None:
    """runs 目录只保留最近 keep 张 png。"""
    try:
        names = [n for n in os.listdir(folder) if n.lower().endswith(".png")]
        if len(names) <= keep:
            return
        paths = [os.path.join(folder, n) for n in names]
        paths.sort(key=lambda p: os.path.getmtime(p))
        for path in paths[:len(paths) - keep]:
            try:
                os.remove(path)
            except OSError:
                pass
    except Exception:
        pass


def snapshot_dir() -> str:
    folder = os.path.join(app._data_folder(), SNAPSHOT_DIR_NAME)
    os.makedirs(folder, exist_ok=True)
    # 每次取目录时顺手清一下（多开/重开也不会无限往回攒）
    _prune_snapshots(folder)
    return folder


def probe(hwnd: int, profile: dict, seconds: float = 0.0) -> int:
    game = WinGame(hwnd, profile, dry=True)
    runner = DungeonRunner(game, profile, verbose=True)
    if ((profile.get("farm") or {}).get("boss_hp") or {}).get("roi"):
        # 先拿当前画面当基准，这样下面能显示「图标相似度」
        runner.capture_boss_icon(samples=1, gap=0.0)
    cap = game.grab()
    if cap is None:
        print(f"后台截图失败：{game.last_error}")
        return 1
    print(f"后台截图正常：{cap[0]}x{cap[1]}")
    start = time.monotonic()
    try:
        while True:
            info = runner.probe()
            print(" ".join(f"{k}={v}" for k, v in info.items()) or "(还没标定判定区域)")
            if seconds and time.monotonic() - start >= seconds:
                break
            time.sleep(max(0.2, float((profile.get("detect") or {}).get("poll", 0.5))))
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="副本流程：地图1 进本 → 地图2 BOSS 点挂机 → 退出"
    )
    parser.add_argument("--list", action="store_true", help="列出窗口")
    parser.add_argument("--window", default="", help="窗口标题关键字")
    parser.add_argument("--hwnd", type=lambda v: int(v, 0), default=0)
    parser.add_argument("--profile", default="", help="标定文件路径")
    parser.add_argument("--run", action="store_true", help="开始跑")
    parser.add_argument("--probe", action="store_true", help="只看判定数值（不发按键）")
    parser.add_argument("--seconds", type=float, default=0.0,
                        help="--probe 时打印多少秒")
    parser.add_argument("--rounds", type=int, default=None, help="跑几轮")
    parser.add_argument("--farm-seconds", "--boss-seconds", dest="boss_seconds",
                        type=float, default=None,
                        help="覆盖 BOSS 战上限（秒，最大 1000；不是挂机时长）")
    parser.add_argument("--dry", action="store_true", help="模拟跑：不发真实按键")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    if args.list:
        wins = list_windows(args.window)
        if not wins:
            print("没有找到窗口")
            return 1
        for hwnd, title in wins:
            print(f"0x{hwnd:08X}  {title}")
        return 0

    hwnd = int(args.hwnd or 0)
    if not hwnd:
        keyword = args.window or ""
        if not keyword:
            print("请用 --window 指定窗口标题关键字，或 --hwnd 指定句柄")
            return 2
        hwnd = find_window(keyword) or 0
        if not hwnd:
            print(f"没有找到标题包含「{keyword}」的窗口")
            return 1
    if not win32gui.IsWindow(hwnd):
        print("窗口句柄无效")
        return 1

    path = args.profile or profile_path()
    profile = load_profile(path)
    print(f"窗口：0x{hwnd:X} {win32gui.GetWindowText(hwnd)}")
    print(f"标定文件：{path}")

    if args.probe:
        return probe(hwnd, profile, args.seconds)

    if args.run:
        game = WinGame(hwnd, profile, dry=args.dry, snapshot_dir=snapshot_dir())
        runner = DungeonRunner(game, profile, verbose=args.verbose)
        try:
            runner.run(args.rounds, args.boss_seconds)
        except KeyboardInterrupt:
            print("\n已中断")
            return 130
        return 0 if runner.stats["fail"] == 0 else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
