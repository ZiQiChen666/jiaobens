#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨图打BOSS：图2 挂机打怪 → 去图1 打BOSS → 回图2 打怪点

和「副本流程」是两套独立的功能，配置单独存在：
    %APPDATA%\\CreatureCuriosKeyer\\cross_profile.json

一轮 = 在图2 选中的「打怪点」挂机 → 疲劳 < 下限 就走「去程路径」到图1
      → 点图1 的 BOSS 点 → 打 BOSS（判死/喝药/拾取同副本流程）
      → 走「回程路径」回图2 → 回到选中的打怪点 → 继续挂机。
"""

from __future__ import annotations

import json
import os
from typing import Optional

import boss_batch
import dungeon_flow as df

PROFILE_NAME = "cross_profile.json"


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def profile_path() -> str:
    return os.path.join(df.app._data_folder(), PROFILE_NAME)


def default_profile() -> dict:
    """一份「副本流程」兼容的配置 + 跨图专用的 cross 段。"""
    p = json.loads(json.dumps(df.DEFAULT_PROFILE))
    p["name"] = "跨图打BOSS"
    p["mount"]["enabled"] = True       # 和副本流程一样：每次寻路前检查骑乘
    p["allow_grab"] = True             # 用鼠标宏 → 必须允许借鼠标/前台
    p["input_mode"] = "hybrid"
    p["loop"]["until_fatigue_high"] = True   # 打BOSS直到疲劳>上限才回图2
    p["loop"]["max_boss_reps"] = 20          # 防止读不到疲劳/一直不涨时无限循环
    p["retry"] = {"rounds": 0, "gap": 5.0, "max_fail": 3}
    p["cross"] = {
        # 图2 上的打怪点（可以多个，界面上用下拉框切换）
        "farm_points": [
            {"name": "打怪点1", "pt": None, "travel_wait": 20.0},
        ],
        "farm_index": 0,
        # 图2 → 图1 的路径（按顺序执行）
        "go_steps": [],
        # 图1 → 图2 的路径（按顺序执行，跑完自动点选中的打怪点）
        "back_steps": [],
        "back_to_farm": True,
        # 每打完一轮 BOSS 放一次仓库（同副本流程：仓库图标 → 一键放入 → 2 次 ESC）
        "warehouse_each_boss": True,
        # 鼠标宏（推荐：录一段点击/按键，回放时用真实鼠标）
        "go_macro": {"events": [], "meta": {}, "speed": 1.0},
        "back_macro": {"events": [], "meta": {}, "speed": 1.0},
        "auto_enter": True,            # 到图1 后自动「进入副本」
        "auto_exit": True,             # 打完 BOSS 自动「退出副本」
        # 点完地图点位顺手把地图关掉。默认关：盲按 ESC 会把设置菜单打开；
        # 游戏会自动关图的就不需要这一下。
        "close_map_after_click": False,
        "close_key": "esc",            # 关地图用的键
        "map_key": "m",                # 开图键（和副本流程一致）
        # 映射方案：每个 = 一套「图2 小怪 + 图1 BOSS + 去/回程路径」的标定快照
        "mappings": [],
        "mapping_index": 0,
    }
    return p


def _norm_steps(steps) -> list:
    out = []
    for st in (steps or []):
        if not isinstance(st, dict):
            continue
        typ = str(st.get("type") or "").lower()
        try:
            wait = max(0.0, float(st.get("wait", 0.0) or 0.0))
        except (TypeError, ValueError):
            wait = 0.0
        if typ == "click":
            pt = st.get("pt")
            if not pt or len(pt) < 2:
                continue
            out.append({
                "type": "click",
                "pt": [round(float(pt[0]), 6), round(float(pt[1]), 6)],
                "wait": wait,
                "open_map": bool(st.get("open_map", True)),
                "close_map": bool(st.get("close_map", True)),
            })
        elif typ == "key":
            name = str(st.get("key") or "").strip()
            if not name:
                continue
            out.append({"type": "key", "key": name, "wait": wait})
        elif typ in ("enter", "exit"):
            out.append({"type": typ, "wait": wait})
    return out


MAPPING_SECTIONS = ("farm", "enter", "exit", "mount")
MAPPING_CROSS_KEYS = ("farm_points", "farm_index", "go_steps", "back_steps")
MAPPING_LOOP_KEYS = ("boss_seconds", "fatigue_delta_enabled",
                     "fatigue_delta_every", "fatigue_delta_kill")


def mapping_snapshot(p: dict) -> dict:
    """把「当前这套标定」拍个快照，存到一个映射里。

    包含：图2 小怪列表/当前项、图1 BOSS 点+身形+血量、去/回程路径、
    进本/退本点位与区域、骑乘标定、BOSS 时长/疲劳差值判死参数。
    """
    p = p or {}
    crop = p.get("cross") or {}
    snap = {key: json.loads(json.dumps(p.get(key) or {}))
            for key in MAPPING_SECTIONS}
    snap["cross"] = {
        key: json.loads(json.dumps(crop.get(key)))
        if key in ("farm_points", "go_steps", "back_steps")
        else crop.get(key, 0)
        for key in MAPPING_CROSS_KEYS
    }
    loop = p.get("loop") or {}
    snap["loop"] = {key: loop.get(key) for key in MAPPING_LOOP_KEYS}
    return snap


def apply_mapping(p: dict, snapshot: dict) -> dict:
    """把映射快照套回当前配置（切换映射时用）。"""
    p = p if isinstance(p, dict) else {}
    if not isinstance(snapshot, dict):
        return p
    for key in MAPPING_SECTIONS:
        if isinstance(snapshot.get(key), dict):
            p[key] = json.loads(json.dumps(snapshot[key]))
    crop = p.setdefault("cross", {})
    snap_cross = snapshot.get("cross") or {}
    for key in MAPPING_CROSS_KEYS:
        if key in snap_cross:
            crop[key] = json.loads(json.dumps(snap_cross[key]))
    loop = p.setdefault("loop", {})
    snap_loop = snapshot.get("loop") or {}
    for key in MAPPING_LOOP_KEYS:
        if key in snap_loop:
            loop[key] = snap_loop[key]
    return p


def normalize(profile: dict) -> dict:
    """补齐/校验 cross 段，并走一遍副本流程的归一化（阈值/判死参数）。"""
    p = profile if isinstance(profile, dict) else {}
    crop = p.setdefault("cross", {})
    if not isinstance(crop, dict):
        crop = {}
        p["cross"] = crop

    points = []
    for item in (crop.get("farm_points") or []):
        if not isinstance(item, dict):
            continue
        pt = item.get("pt")
        try:
            pt = ([round(float(pt[0]), 6), round(float(pt[1]), 6)]
                  if pt and len(pt) >= 2 else None)
        except (TypeError, ValueError):
            pt = None
        try:
            travel = max(1.0, float(item.get("travel_wait", 20.0) or 20.0))
        except (TypeError, ValueError):
            travel = 20.0
        points.append({
            "name": str(item.get("name") or f"打怪点{len(points) + 1}"),
            "pt": pt,
            "travel_wait": travel,
        })
    crop["farm_points"] = points or [
        {"name": "打怪点1", "pt": None, "travel_wait": 20.0}
    ]
    try:
        idx = int(crop.get("farm_index", 0) or 0)
    except (TypeError, ValueError):
        idx = 0
    crop["farm_index"] = max(0, min(idx, len(crop["farm_points"]) - 1))
    crop["go_steps"] = _norm_steps(crop.get("go_steps"))
    crop["back_steps"] = _norm_steps(crop.get("back_steps"))
    crop["back_to_farm"] = bool(crop.get("back_to_farm", True))
    for mk in ("go_macro", "back_macro"):
        raw = crop.get(mk) or {}
        if not isinstance(raw, dict):
            raw = {}
        events = []
        for ev in (raw.get("events") or []):
            if not isinstance(ev, dict):
                continue
            typ = str(ev.get("type") or "")
            try:
                t = max(0.0, float(ev.get("t", 0.0) or 0.0))
            except (TypeError, ValueError):
                t = 0.0
            if typ == "down" and str(ev.get("button", "left")) == "left":
                nx, ny = ev.get("nx"), ev.get("ny")
                if nx is None or ny is None:
                    continue
                events.append({"type": "down", "t": t,
                               "nx": float(nx), "ny": float(ny)})
            elif typ == "key_down":
                name = str(ev.get("name") or "").strip()
                if name:
                    events.append({"type": "key_down", "t": t, "name": name})
        try:
            speed = max(0.25, min(3.0, float(raw.get("speed", 1.0) or 1.0)))
        except (TypeError, ValueError):
            speed = 1.0
        crop[mk] = {"events": events,
                    "meta": raw.get("meta") if isinstance(raw.get("meta"), dict) else {},
                    "speed": speed}
    crop["warehouse_each_boss"] = bool(
        crop.get("warehouse_each_boss", True))
    crop["auto_enter"] = bool(crop.get("auto_enter", True))
    crop["auto_exit"] = bool(crop.get("auto_exit", True))
    # v3.27.10：默认不再“点完地图就按 ESC”（盲按 ESC 会打开设置菜单），
    # 旧标定强制关一次；界面里重新勾选会保留。
    det = p.setdefault("detect", {})
    if isinstance(det, dict) and int(det.get("close_map_safe_ver", 0) or 0) < 1:
        crop["close_map_after_click"] = False
        det["close_map_safe_ver"] = 1
    crop["close_map_after_click"] = bool(crop.get("close_map_after_click", False))
    crop["close_key"] = str(crop.get("close_key") or "esc").strip() or "esc"
    crop["map_key"] = str(crop.get("map_key") or "m").strip() or "m"
    # 映射方案：保留每个映射的快照（名字 + data）
    maps = []
    for item in (crop.get("mappings") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip() or f"映射{len(maps) + 1}"
        data = item.get("data")
        maps.append({"name": name,
                     "data": data if isinstance(data, dict) else {}})
    crop["mappings"] = maps
    try:
        mi = int(crop.get("mapping_index", 0) or 0)
    except (TypeError, ValueError):
        mi = 0
    crop["mapping_index"] = (max(0, min(mi, len(maps) - 1))
                             if maps else 0)
    return df._normalize_profile(p)


def _inherit_from_dungeon(p: dict) -> dict:
    """骑乘/疲劳没在这页标过时，沿用「副本流程」那份标定（省得再标一遍）。"""
    try:
        dun = df.load_profile()
    except Exception:
        return p
    if not isinstance(dun, dict):
        return p
    mount = p.get("mount") or {}
    dun_mount = dun.get("mount") or {}
    if not (mount.get("text_roi")
            or (mount.get("dialog") or {}).get("roi")
            or mount.get("mount_pt")):
        if (dun_mount.get("text_roi")
                or (dun_mount.get("dialog") or {}).get("roi")
                or dun_mount.get("mount_pt")):
            merged = json.loads(json.dumps(dun_mount))
            merged["enabled"] = bool(mount.get("enabled", True))
            p["mount"] = merged
    fatigue = p.get("fatigue") or {}
    dun_fat = dun.get("fatigue") or {}
    if not fatigue.get("roi") and dun_fat.get("roi"):
        fatigue["roi"] = dun_fat.get("roi")
    if not fatigue.get("pt") and dun_fat.get("pt"):
        fatigue["pt"] = dun_fat["pt"]
    p["fatigue"] = fatigue
    # 仓库点位没在这页标 → 沿用副本流程的（仓库图标 / 一键放入 / ESC 次数）
    wh = p.get("warehouse") or {}
    dun_wh = dun.get("warehouse") or {}
    if not (wh.get("icon_pt") and wh.get("deposit_pt")) \
            and dun_wh.get("icon_pt") and dun_wh.get("deposit_pt"):
        p["warehouse"] = json.loads(json.dumps(dun_wh))
    return p


def load_profile(path: Optional[str] = None) -> dict:
    path = path or profile_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return normalize(_inherit_from_dungeon(default_profile()))
    except Exception as exc:  # pragma: no cover
        print(f"[警告] 读取跨图标定失败：{type(exc).__name__}: {exc}")
        return normalize(_inherit_from_dungeon(default_profile()))
    return normalize(_inherit_from_dungeon(df._merge(default_profile(), data)))


def save_profile(profile: dict, path: Optional[str] = None) -> str:
    path = path or profile_path()
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(profile, fh, ensure_ascii=False, indent=2)
    return path


def missing_items(profile: dict) -> list[str]:
    """开跑前检查：缺什么直接告诉用户。"""
    p = profile or {}
    farm = p.get("farm") or {}
    crop = p.get("cross") or {}
    miss = []
    points = [x for x in (crop.get("farm_points") or [])
              if isinstance(x, dict) and x.get("pt")]
    if not points:
        miss.append("① 图2 打怪点（至少标一个）")
    def _has_events(mk: str) -> bool:
        cfg = crop.get(mk) or {}
        return bool([e for e in (cfg.get("events") or [])
                     if isinstance(e, dict)])
    if not crop.get("go_steps") and not _has_events("go_macro"):
        miss.append("② 去程路径（图2 → 图1）：录鼠标宏 或 加步骤")
    if not farm.get("boss_pt"):
        miss.append("④ 图1 的 BOSS 点")
    steps = list(crop.get("go_steps") or []) + list(crop.get("back_steps") or [])
    need_enter = bool(crop.get("auto_enter", True)) or         any(s.get("type") == "enter" for s in steps)
    need_exit = bool(crop.get("auto_exit", True)) or         any(s.get("type") == "exit" for s in steps)
    enter = p.get("enter") or {}
    exit_cfg = p.get("exit") or {}
    if need_enter:
        if not enter.get("dungeon_pt"):
            miss.append("③ 图1 副本入口点")
        if not enter.get("confirm_pt"):
            miss.append("③ 进本弹窗「进入游戏」按钮")
    if need_exit:
        if not exit_cfg.get("exit_pt"):
            miss.append("③「退出副本」按钮")
        if not exit_cfg.get("confirm_pt"):
            miss.append("③「确认」按钮")
    if not crop.get("back_steps") and not _has_events("back_macro"):
        miss.append("⑤ 回程路径（图1 → 图2）：录鼠标宏 或 加步骤")
    fatigue = p.get("fatigue") or {}
    if fatigue.get("enabled", True):
        has_roi = bool(fatigue.get("roi"))
        if not has_roi:
            try:
                has_roi = bool(df.app.load_fatigue_roi_norm())
            except Exception:
                has_roi = False
        if not has_roi:
            miss.append("⑥ 疲劳提示区域（框一下，或者主界面框过）")
        if not fatigue.get("pt"):
            miss.append("⑥ 疲劳图标位置（点一下那个图标）")
    return miss


# ---------------------------------------------------------------------------
# 流程
# ---------------------------------------------------------------------------

class CrossRunner(df.DungeonRunner):
    """图2 挂机 → 图1 打BOSS → 回图2 打怪点。其余能力全部复用副本流程。"""

    def __init__(self, game, profile: dict, log=None,
                 stop_event=None, verbose: bool = False):
        super().__init__(game, profile, log=log,
                         stop_event=stop_event, verbose=verbose)
        self.log_tag = "[跨图]"
        self._at_farm = False

    # ---- 小工具 ----
    def cross(self) -> dict:
        return self.p.get("cross") or {}

    def map_key(self) -> str:
        return str(self.cross().get("map_key") or "m")

    def farm_points(self) -> list:
        return [x for x in (self.cross().get("farm_points") or [])
                if isinstance(x, dict)]

    def current_farm_point(self) -> Optional[dict]:
        points = self.farm_points()
        if not points:
            return None
        try:
            idx = int(self.cross().get("farm_index", 0) or 0)
        except (TypeError, ValueError):
            idx = 0
        return points[max(0, min(idx, len(points) - 1))]

    def kind_name(self) -> str:
        return "跨图"

    def open_map_key(self) -> str:
        """跨图用自己的开图键（cross.map_key）。"""
        return self.map_key()

    # 开地图 / 确认地图开着 全部走 DungeonRunner.open_map（共用地图样本），
    # 不再在这里复制一份旧逻辑（以前两份逻辑已经跑偏了）。

    def close_map(self, force: bool = False, reference=None) -> None:
        """点完点位把地图关掉（默认关：这个游戏点完会自己关图）。

        只有你手动勾了「点完地图点位就关地图」才会执行。判断很保守：
        点完等 1.2 秒再看画面和「开图时那一帧」是不是**几乎没变**；
        变了（≥0.10，游戏开始走路/关图了）就一下都不按——
        以前 0.4 秒就去比，地图还没来得及关，结果白按 ESC 把设置菜单打开。
        """
        crop = self.cross()
        if not force and not bool(crop.get("close_map_after_click", False)):
            self.log("不关地图（配置关闭：点完游戏自己会关，不按 ESC 避免打开设置）")
            return
        ref = reference if reference is not None else self._last_map_frame
        if ref is not None:
            self.game.sleep(1.2)
            fr = self.grab()
            if fr is not None:
                diff = self.frame_diff(ref, fr)
                if diff >= 0.10:
                    self.log(f"关地图：点完画面差异 {diff:.2f}（已经关图/开始走了）"
                             "→ 不按 ESC")
                    self._map_assumed_open = False
                    return
                self.log(f"关地图：画面和开图时几乎一样（差异 {diff:.2f}）→ 按 ESC")
        key = str(crop.get("close_key") or "esc")
        self.game.tap(key)
        self.game.sleep(0.35)
        self._map_assumed_open = False
        self.log_gray_probe("关地图ESC后")
        self.clear_settings_overlay("关地图后")

    def after_map_click(self, reference=None) -> None:
        self.close_map(reference=reference)

    # ---- 路径 ----
    def run_steps(self, steps, desc: str) -> bool:
        """按顺序执行路径：点击（可先开地图）或按键，每步后面等 wait 秒。"""
        steps = [s for s in (steps or []) if isinstance(s, dict)]
        if not steps:
            self.log(f"{desc}：没配路径，直接往下走")
            return True
        total = len(steps)
        for i, st in enumerate(steps, 1):
            if self._stopping():
                return False
            typ = str(st.get("type") or "")
            try:
                wait = max(0.0, float(st.get("wait", 0.0) or 0.0))
            except (TypeError, ValueError):
                wait = 0.0
            sst = (self.trace.start("跨图步骤", 路径=desc, 序=f"{i}/{total}",
                                    类型=typ, 等待=round(wait, 1))
                   if self.trace is not None else None)
            if typ == "click":
                pt = st.get("pt")
                if not pt:
                    self.log(f"{desc} 第 {i}/{total} 步：没点位，跳过")
                    continue
                self.log(f"{desc} 第 {i}/{total} 步：点地图点 "
                         f"({float(pt[0]):.3f}, {float(pt[1]):.3f}) → 等 {wait:.0f}s")
                open_map = bool(st.get("open_map", True))
                # 整段「切前台 → 开地图 → 点地图」拿住输入锁：多开时别的窗口
                # 不能在这中间把前台/光标抢走，避免地图开了但点没落到本窗口。
                with df._INPUT_LOCK:
                    map_ref = None
                    if open_map:
                        if not self.open_map():
                            self.log(f"{desc} 第 {i} 步：开地图失败（没抢到前台）"
                                     " → 这次不点，避免走偏")
                            if sst is not None:
                                sst.fail("开图失败（没抢到前台）")
                            return False
                        map_ref = self._last_map_frame
                    if not self._click_map_point(pt, map_ref):
                        self.log(f"{desc} 第 {i} 步：点击失败")
                        if sst is not None:
                            sst.fail("点击失败", **self.last_click_info)
                        return False
                    self.release_focus()
                    if open_map and bool(st.get("close_map", True)):
                        self.close_map(reference=map_ref)
            elif typ == "key":
                key = str(st.get("key") or "").strip()
                if not key:
                    self.log(f"{desc} 第 {i}/{total} 步：没填按键，跳过")
                    continue
                self.log(f"{desc} 第 {i}/{total} 步：按「{key}」→ 等 {wait:.1f}s")
                self.game.tap(key)
            elif typ == "enter":
                self.log(f"{desc} 第 {i}/{total} 步：进入副本")
                if not self.enter_dungeon():
                    self.log(f"{desc} 第 {i} 步：进入副本失败")
                    if sst is not None:
                        sst.fail("进入副本失败")
                    return False
            elif typ == "exit":
                self.log(f"{desc} 第 {i}/{total} 步：退出副本")
                if not self.exit_dungeon():
                    self.log(f"{desc} 第 {i} 步：退出副本失败")
                    if sst is not None:
                        sst.fail("退出副本失败")
                    return False
            else:
                if sst is not None:
                    sst.fail("未知步骤类型，跳过")
                continue
            if wait > 0:
                self.game.sleep(wait)
            if sst is not None:
                sst.ok()
        return True

    # ---- 鼠标宏（去程 / 回程）----
    def macro_config(self, kind: str) -> dict:
        key = "back_macro" if str(kind) == "back" else "go_macro"
        cfg = self.cross().get(key) or {}
        return cfg if isinstance(cfg, dict) else {}

    def has_macro(self, kind: str) -> bool:
        return any(isinstance(e, dict)
                   for e in (self.macro_config(kind).get("events") or []))

    def play_macro(self, kind: str) -> bool:
        """回放去程/回程鼠标宏。

        这里**强制用真实鼠标**（借前台 + 移动光标点击，点完还原），
        不走后台 PostMessage —— 和「副本流程」的引路宏一个思路。
        """
        cfg = self.macro_config(kind)
        events = [e for e in (cfg.get("events") or []) if isinstance(e, dict)]
        desc = "回程宏" if str(kind) == "back" else "去程宏"
        if not events:
            self.log(f"{desc}是空的")
            return False
        try:
            speed = max(0.25, min(3.0, float(cfg.get("speed", 1.0) or 1.0)))
        except (TypeError, ValueError):
            speed = 1.0
        clicks = sum(1 for e in events if e.get("type") == "down")
        keys = sum(1 for e in events if e.get("type") == "key_down")
        self.log(f"—— {desc}：{len(events)} 个动作"
                 f"（{clicks} 次点击 / {keys} 个按键，速度 {speed * 100:.0f}%，"
                 "真实鼠标）——")
        st_m = (self.trace.start(desc, 动作=len(events), 点击=clicks,
                                 按键=keys, 速度=round(speed, 2))
                if self.trace is not None else None)
        prev_force = getattr(self.game, "force_grab", False)
        try:
            self.game.force_grab = True
        except Exception:
            pass
        try:
            start = self.game.now()
            last_t = 0.0
            try:
                base_t = min(float(e.get("t", 0.0) or 0.0) for e in events)
            except (TypeError, ValueError):
                base_t = 0.0
            for ev in events:
                if self._stopping():
                    return False
                try:
                    target = max(0.0, (float(ev.get("t", 0.0) or 0.0) - base_t)
                                 / speed)
                except (TypeError, ValueError):
                    target = last_t
                wait = target - (self.game.now() - start)
                if wait > 0:
                    self.game.sleep(wait)
                last_t = max(last_t, target)
                typ = str(ev.get("type") or "")
                if typ == "down":
                    nx, ny = ev.get("nx"), ev.get("ny")
                    if nx is None or ny is None:
                        continue
                    if not self.game.click_norm((float(nx), float(ny))):
                        self.log(f"{desc}点击失败，停止回放")
                        return False
                elif typ == "key_down":
                    name = str(ev.get("name") or "").strip()
                    if name:
                        self.game.tap(name)
        finally:
            try:
                self.game.force_grab = bool(prev_force)
            except Exception:
                pass
        self.gap(f"{desc}结束后缓冲")
        self.release_focus()
        self.restore_user_foreground()
        self.log(f"{desc}回放完成")
        if st_m is not None:
            st_m.ok()
        return True

    def run_forward_path(self) -> bool:
        # 标定点优先：只要配了路径步骤，就走标定点（真实鼠标），
        # 不再让旧的鼠标宏录制默默把标定点覆盖掉（这是“标定点不生效/不准”的一个原因）。
        steps = self.cross().get("go_steps") or []
        if steps:
            if self.has_macro("go"):
                self.log("去程：已配置标定点 → 优先用标定点（忽略鼠标宏录制）")
            return self.run_steps(steps, "去程")
        if self.has_macro("go"):
            self.log("去程：没有标定点 → 用鼠标宏回放")
            return self.play_macro("go")
        return self.run_steps([], "去程")

    def run_back_path(self) -> bool:
        steps = self.cross().get("back_steps") or []
        if steps:
            if self.has_macro("back"):
                self.log("回程：已配置标定点 → 优先用标定点（忽略鼠标宏录制）")
            return self.run_steps(steps, "回程")
        if self.has_macro("back"):
            self.log("回程：没有标定点 → 用鼠标宏回放")
            return self.play_macro("back")
        return self.run_steps([], "回程")

    # ---- ① 图2 挂机 ----
    # ---- 分批打 BOSS：名额 ----
    def _batch_size(self) -> int:
        try:
            return max(0, int((self.p.get("loop") or {})
                              .get("boss_batch_size", 2) or 0))
        except (TypeError, ValueError):
            return 2

    def _batch_lease(self) -> float:
        try:
            return max(30.0, float((self.p.get("loop") or {})
                                   .get("boss_batch_lease", 900.0) or 900.0))
        except (TypeError, ValueError):
            return 900.0

    def _batch_poll(self) -> float:
        try:
            return max(5.0, float((self.p.get("loop") or {})
                                  .get("boss_batch_poll", 20.0) or 20.0))
        except (TypeError, ValueError):
            return 20.0

    def _hwnd(self) -> int:
        try:
            return int(getattr(self.game, "hwnd", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def wait_boss_slot(self) -> bool:
        """等一个「进副本/BOSS」名额；等的时候在打怪点后台挂机。

        返回值：
          True  = 拿到名额（可以进本打 BOSS），并且已经释放/还没占用；
          False = 被停止 / 挂机失败。
        拿到名额后由调用方在 finally 里 release。
        """
        limit = self._batch_size()
        if limit <= 0:
            self.log("[分批] boss_batch_size=0 → 不限制同时打BOSS的窗口数")
            return True
        poll = self._batch_poll()
        hwnd = self._hwnd()
        lease = self._batch_lease()
        while not self._stopping():
            # 名额上限/租约都用**当前这份配置**，不依赖全局读盘
            ok, why = boss_batch.acquire(hwnd, limit=limit, lease=lease)
            if ok:
                self.log(f"[分批] {why} → 可以进本打BOSS"
                         f"（同批最多 {limit} 个窗口）")
                if hasattr(self, "trace") and self.trace is not None:
                    try:
                        self.trace.metric(分批名额=True, 说明=why)
                    except Exception:
                        pass
                return True
            self.log(f"[分批] {why} → 先在打怪点后台挂机，"
                     f"{poll:.0f}s 后再试（疲劳到了也先不打）")
            if hasattr(self, "trace") and self.trace is not None:
                try:
                    self.trace.metric(分批等待=True, 说明=why)
                except Exception:
                    pass
            point = self.current_farm_point() or {}
            name = str(point.get("name") or "打怪点")
            self.combat(poll, desc=f"等名额·{name}挂机", action=None)
        return False

    def release_boss_slot(self) -> None:
        boss_batch.release(self._hwnd())

    def farm_loop(self, already_there: bool = False) -> bool:
        point = self.current_farm_point()
        if not point or not point.get("pt"):
            self.log("没标「图2 打怪点」→ 没法挂机")
            return False
        name = str(point.get("name") or "打怪点")
        travel = float(point.get("travel_wait", 20.0) or 20.0)
        loop = self.p.get("loop") or {}
        every = max(10.0, float(loop.get("fatigue_every", 90.0) or 90.0))
        if already_there:
            self.log(f"—— 图2 挂机：已经在「{name}」（每 {every:.0f}s 查疲劳）——")
        else:
            self.log(f"—— 图2 挂机：去「{name}」（等寻路 {travel:.0f}s，"
                     f"每 {every:.0f}s 查疲劳）——")
            if not self._goto(point.get("pt"), travel, f"打怪点「{name}」"):
                return False
            self.gap("到打怪点后缓冲")
        self.release_focus()
        self.restore_user_foreground()
        self.log("图2 挂机：A/技能/拾取全部后台 PostMessage 发送"
                 "（窗口不用在前台，鼠标也不用在游戏里）")
        low, high = self.fatigue_limits()
        while not self._stopping():
            self.combat(every, desc=f"图2挂机（{name}）", action="farm")
            if self._stopping():
                return True
            if self._switch_to == "boss":
                self._switch_to = None
                self.log(f"疲劳 < 下限 {low} → 准备去图1打BOSS")
                return True
        return True

    # ---- ②③ 去图1 打BOSS + ④ 回图2 ----
    def trip_to_boss(self) -> bool:
        crop = self.cross()
        loop = self.p.get("loop") or {}
        go_steps = list(crop.get("go_steps") or [])
        back_steps = list(crop.get("back_steps") or [])
        has_enter = any(str(s.get("type")) == "enter"
                        for s in go_steps + back_steps)
        has_exit = any(str(s.get("type")) == "exit"
                       for s in go_steps + back_steps)
        # 分批：先拿名额，拿不到就在打怪点后台挂机等（不去图1）
        if not self.wait_boss_slot():
            return False
        self.log("=== 图2 → 图1：走「去程路径」===")
        self.ensure_mount()
        if not self.run_forward_path():
            return self._failed("去程失败")
        if bool(crop.get("auto_enter", True)) and not has_enter:
            self.log("=== 到图1：自动进入副本 ===")
            if not self.enter_dungeon():
                return self._failed("进入副本失败")
        self.log("=== 进本后：去打 BOSS ===")
        # 打 BOSS 直到疲劳 > 上限才回挂机点；否则打完一只就回会
        # “没到上限就去打小怪”。（可用 until_fatigue_high 关掉，恢复旧行为）
        until_high = bool(loop.get("until_fatigue_high", True))
        try:
            max_reps = max(1, int(loop.get("max_boss_reps", 20) or 20))
        except (TypeError, ValueError):
            max_reps = 20
        enter_cfg = self.p.get("enter") or {}
        can_enter = bool(enter_cfg.get("dungeon_pt")
                         and enter_cfg.get("confirm_pt"))
        can_exit_in_loop = (bool(crop.get("auto_exit", True))
                            and not has_exit)
        can_reenter = (can_enter and can_exit_in_loop
                       and (bool(crop.get("auto_enter", True))
                            or has_enter))
        _low, high = self.fatigue_limits()
        reps = 0
        while not self._stopping():
            reps += 1
            if not self.run_loops():
                return self._failed("图1 打BOSS失败")
            self.loot_before_exit()
            if bool(crop.get("auto_exit", True)) and not has_exit:
                self.log("=== 打完：自动退出副本 ===")
                if not self.exit_dungeon():
                    return self._failed("退出副本失败")
                # 每打完一轮 BOSS 放一次仓库（同副本流程：一键放入 + 2次ESC）
                if bool(crop.get("warehouse_each_boss", True)):
                    if not self.deposit_to_warehouse():
                        return self._failed("放入仓库失败")
            if not (until_high and can_reenter and reps < max_reps):
                break
            current = self.fatigue_value()
            if current is None:
                self.log("疲劳读不到 → 先回打怪点（避免一直重复打BOSS）")
                break
            if current > high:
                self.log(f"疲劳 {current} > 上限 {high} → 回图2 打怪点")
                break
            self.log(f"疲劳 {current} 还没到上限 {high} → 继续打BOSS"
                     f"（第 {reps + 1}/{max_reps} 次）")
            self.gap("继续打BOSS前缓冲")
            if not self.enter_dungeon():
                return self._failed("继续打BOSS：重新进入副本失败")
        if until_high and can_reenter and reps >= max_reps:
            self.log(f"已连打 {reps} 次还没到疲劳上限 → 先回打怪点")
        self.log("=== 图1 → 图2：走「回程路径」===")
        self.ensure_mount()
        if not self.run_back_path():
            return self._failed("回程失败")
        # 退出副本写在回程步骤里时，回程跑完（已退出副本）再放一次仓库
        if has_exit and bool(crop.get("warehouse_each_boss", True)):
            if not self.deposit_to_warehouse():
                return self._failed("放入仓库失败")
        if bool(crop.get("back_to_farm", True)):
            point = self.current_farm_point()
            if point and point.get("pt"):
                name = str(point.get("name") or "打怪点")
                travel = float(point.get("travel_wait", 20.0) or 20.0)
                self.log(f"回到打怪点「{name}」（等寻路 {travel:.0f}s）")
                if not self._goto(point.get("pt"), travel,
                                  f"打怪点「{name}」"):
                    return self._failed("回打怪点失败")
                self.gap("到打怪点后缓冲")
                self._at_farm = True
        return True

    # ---- 试跑路径（只走路径，不打怪）----
    def test_path(self, which: str = "go") -> bool:
        crop = self.cross()
        which = "back" if str(which) == "back" else "go"
        if which == "go":
            self.log("=== 试跑去程（图2 → 图1）===")
            steps = crop.get("go_steps") or []
            self.ensure_mount()
            if not self.run_forward_path():
                return self._failed("试跑去程失败")
            has_enter = any(str(s.get("type")) == "enter" for s in steps)
            if bool(crop.get("auto_enter", True)) and not has_enter:
                self.log("=== 自动进入副本 ===")
                if not self.enter_dungeon():
                    return self._failed("试跑：进入副本失败")
            self.log("试跑去程完成（走到图1、进本完成，不自动打怪）")
            return True
        self.log("=== 试跑回程（图1 → 图2）===")
        steps = crop.get("back_steps") or []
        has_exit = any(str(s.get("type")) == "exit" for s in steps)
        if bool(crop.get("auto_exit", True)) and not has_exit:
            self.log("=== 自动退出副本 ===")
            if not self.exit_dungeon():
                return self._failed("试跑：退出副本失败")
        self.ensure_mount()
        if not self.run_back_path():
            return self._failed("试跑回程失败")
        if bool(crop.get("back_to_farm", True)):
            point = self.current_farm_point()
            if point and point.get("pt"):
                name = str(point.get("name") or "打怪点")
                travel = float(point.get("travel_wait", 20.0) or 20.0)
                self.log(f"回到打怪点「{name}」（等寻路 {travel:.0f}s）")
                if not self._goto(point.get("pt"), travel, f"打怪点「{name}」"):
                    return self._failed("试跑：回打怪点失败")
                self.gap("到打怪点后缓冲")
        self.log("试跑回程完成（回到图2 打怪点）")
        return True

    # ---- 试运行标定点 ----
    def path_test_points(self, kind: str = "go") -> list:
        """把去程/回程路径里的「点击」点整理成可试运行的列表。"""
        key = "back_steps" if str(kind) == "back" else "go_steps"
        steps = [s for s in (self.cross().get(key) or [])
                 if isinstance(s, dict)]
        out = []
        for i, st in enumerate(steps, 1):
            if str(st.get("type")) != "click" or not st.get("pt"):
                continue
            pt = st.get("pt")
            try:
                wait = max(0.0, float(st.get("wait", 8.0) or 0.0))
            except (TypeError, ValueError):
                wait = 8.0
            out.append({
                "label": f"第 {i} 步点击",
                "pt": pt,
                "open_map": bool(st.get("open_map", True)),
                "wait": wait,
            })
        return out

    def test_path_points(self, kind: str = "go") -> bool:
        """试运行路径里的标定点：逐个点击，方便看每个点对不对。"""
        kind = "back" if str(kind) == "back" else "go"
        desc = "回程路径标定点" if kind == "back" else "去程路径标定点"
        pts = self.path_test_points(kind)
        if not pts:
            self.log(f"{desc}：没有「点击」点（只有按键/进本/退本），没法试运行")
            return False
        return self.test_points(pts, desc)

    # ---- 一轮 ----
    def run_round(self, seconds: Optional[float] = None) -> bool:  # noqa: D401
        self._round_no += 1
        self._fail_reason = ""
        self._new_trace()
        self.log("=== 开始一轮：图2挂机 → 图1打BOSS → 回图2 ===")
        self.log("[环境] " + self.env_banner())
        pin = getattr(self.game, "pin_user_foreground", None)
        if callable(pin):
            try:
                pin()
            except Exception:
                pass
        if not self.farm_loop(already_there=self._at_farm):
            self._round_summary(False, "图2挂机失败")
            return self._failed("图2挂机失败")
        self._at_farm = False
        if self._stopping():
            self._round_summary(False, "已停止")
            return True
        try:
            if not self.trip_to_boss():
                self._round_summary(False, self._fail_reason or "去图1打BOSS失败")
                return self._failed("去图1打BOSS失败")
        finally:
            # 不管成功失败都要归还名额，否则其它窗口永远排不上
            self.release_boss_slot()
        self._round_summary(True, "")
        return True
