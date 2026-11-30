#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理背包（只做一件事）：

    B 开背包 → 认出「背包界面」→ 点「材料分页」→ 点「杂货铺」
    → 依次：右键一个材料格子 → 点「确定」→（每个步骤隔 1 秒）
    → 做完按 B 关背包

特点：
    · 全程走 PostMessage 按键 + 真实鼠标点击（点完把光标/前台还回去）；
    · 每步之间有「缓冲」秒（默认 1 秒），可调；
    · 支持多开：每个窗口一个 runner，各自跑；
    · 步骤日志进 trace（和副本/跨图一样，能出诊断报告）。

配置存：<APPDATA>\\CreatureCuriosKeyer\\bag_profile.json
"""

from __future__ import annotations

import json
import os
import threading
from typing import Optional

import dungeon_flow as df

PROFILE_NAME = "bag_profile.json"


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
DEFAULTS = {
    "name": "清理背包",
    "window_title": "CreatureCurios",
    "allow_grab": False,       # 不勾 = 纯后台发键（点击仍按 click_mode）
    "input_mode": "hybrid",
    "block_input": True,
    "click_mode": "real",
    "keys": {
        "open_bag": "b",       # 开/关背包的键
    },
    "bag": {
        # 背包界面识别区域：{"roi":[...], "grid":12, "sig":[...], "sim":0.85}
        "window": {"roi": None, "sig": [], "grid": 12, "sim": 0.85},
    },
    "points": {
        "material_tab": None,  # 材料分页
        "shop": None,          # 杂货铺（打开商店）
        "confirm": None,       # 「确定」按钮（右键材料后弹窗里的确定）
    },
    "slots": [],               # 材料格子点位：[[x,y], [x,y], ...] 依次右键
    "time": {
        "buffer": 1.0,         # 每个步骤之间缓冲（秒）
        "open_wait": 3.0,      # 按 B 后等背包界面出来（秒）
        "confirm_wait": 1.0,   # 点「确定」后等（秒），0 = 用 buffer
        "slot_repeat": 1,      # 每个材料格子右键几次
        "close_bag": True,     # 做完按 B 关背包
        "settle": 0.5,         # 关背包后缓冲
    },
    "detect": {
        "poll": 0.3,
        "sim": 0.85,
        "sim_loose": 0.60,
        "ink_min": 0.05,
        "settings_esc": False,
    },
}


def profile_path() -> str:
    return os.path.join(df.app._data_folder(), PROFILE_NAME)


def default_profile() -> dict:
    return json.loads(json.dumps(DEFAULTS))


def _norm_point(pt):
    try:
        if pt and len(pt) >= 2:
            return [round(float(pt[0]), 6), round(float(pt[1]), 6)]
    except (TypeError, ValueError):
        pass
    return None


def normalize(profile: dict) -> dict:
    """补齐/校验；点位统一成 [nx, ny]，格子列表去掉空项。"""
    p = profile if isinstance(profile, dict) else {}
    p = df._merge(default_profile(), p)

    bag = p.get("bag")
    if not isinstance(bag, dict):
        bag = {}
        p["bag"] = bag
    win = bag.get("window")
    if not isinstance(win, dict):
        win = {}
    roi = win.get("roi")
    try:
        roi = ([round(float(v), 6) for v in roi] if roi and len(roi) >= 4
               else None)
    except (TypeError, ValueError):
        roi = None
    sig = win.get("sig") if isinstance(win.get("sig"), list) else []
    bag["window"] = {
        "roi": roi,
        "grid": int(win.get("grid", 12) or 12),
        "sig": [float(v) for v in sig if isinstance(v, (int, float))],
        "sim": float(win.get("sim", 0.85) or 0.85),
    }

    pts = p.get("points")
    if not isinstance(pts, dict):
        pts = {}
    p["points"] = {k: _norm_point(pts.get(k))
                   for k in ("material_tab", "shop", "confirm")}

    slots = []
    for s in (p.get("slots") or []):
        pt = _norm_point(s)
        if pt:
            slots.append(pt)
    p["slots"] = slots

    tm = p.get("time")
    if not isinstance(tm, dict):
        tm = {}
    for key, default in (("buffer", 1.0), ("open_wait", 3.0),
                         ("confirm_wait", 1.0), ("settle", 0.5)):
        try:
            tm[key] = max(0.0, float(tm.get(key, default) or 0.0))
        except (TypeError, ValueError):
            tm[key] = default
    try:
        tm["slot_repeat"] = max(1, min(99, int(tm.get("slot_repeat", 1) or 1)))
    except (TypeError, ValueError):
        tm["slot_repeat"] = 1
    tm["close_bag"] = bool(tm.get("close_bag", True))
    p["time"] = tm

    p["keys"] = {k: str(v) for k, v in (p.get("keys") or {}).items()}
    if not str(p["keys"].get("open_bag") or "").strip():
        p["keys"]["open_bag"] = "b"
    p["click_mode"] = str(p.get("click_mode") or "real")
    p["input_mode"] = str(p.get("input_mode") or "hybrid")
    p["allow_grab"] = bool(p.get("allow_grab", False))
    p["block_input"] = bool(p.get("block_input", True))
    return p


def load_profile(path: Optional[str] = None) -> dict:
    path = path or profile_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return normalize(default_profile())
    except Exception as exc:  # pragma: no cover
        print(f"[警告] 读取清理背包标定失败：{type(exc).__name__}: {exc}")
        return normalize(default_profile())
    return normalize(data)


def save_profile(profile: dict, path: Optional[str] = None) -> str:
    path = path or profile_path()
    data = normalize(profile)
    try:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as exc:  # pragma: no cover
        print(f"[警告] 保存清理背包标定失败：{type(exc).__name__}: {exc}")
    return path


def missing_items(profile: dict) -> list[str]:
    """开跑前检查：缺什么直接列出来。"""
    p = normalize(profile)
    out: list[str] = []
    if not ((p.get("bag") or {}).get("window") or {}).get("roi"):
        out.append("背包界面识别区域")
    for key, name in (("material_tab", "材料分页"), ("shop", "杂货铺"),
                      ("confirm", "确定按钮")):
        if not (p.get("points") or {}).get(key):
            out.append(f"点位「{name}」")
    if not p.get("slots"):
        out.append("至少一个材料格子点位")
    return out


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------
class BagRunner(df.DungeonRunner):
    """一次清理背包。复用 DungeonRunner 的截图/锚点/点击/步骤日志。"""

    def __init__(self, game, profile: dict, log=None,
                 stop_event=None, verbose: bool = False):
        super().__init__(game, normalize(profile), log=log,
                         stop_event=(stop_event if stop_event is not None
                                     else threading.Event()),
                         verbose=verbose)
        self.log_tag = "[清背包]"

    def kind_name(self) -> str:
        return "清背包"

    # ---- 配置读取 ----
    def tm(self, key: str, default: float = 0.0) -> float:
        try:
            return float((self.p.get("time") or {}).get(key, default) or 0.0)
        except (TypeError, ValueError):
            return float(default)

    def bag_key(self) -> str:
        return str((self.p.get("keys") or {}).get("open_bag") or "b").strip() or "b"

    def point(self, key: str):
        return (self.p.get("points") or {}).get(key)

    def slots(self) -> list:
        return [s for s in (self.p.get("slots") or [])
                if isinstance(s, (list, tuple)) and len(s) >= 2]

    def bag_spec(self) -> dict:
        win = (self.p.get("bag") or {}).get("window") or {}
        return win if win.get("roi") else {}

    # ---- 小步骤 ----
    def _buffer(self, name: str = "缓冲") -> None:
        sec = self.tm("buffer", 1.0)
        if sec > 0:
            self.game.sleep(sec)

    def _bag_visible(self, frame=None) -> bool:
        spec = self.bag_spec()
        if not spec:
            return False
        fr = self.grab() if frame is None else frame
        return self.anchor_visible(spec, fr)

    def _open_bag(self) -> bool:
        """按 B 开背包；已经开着就不按（再按会关掉）。"""
        key = self.bag_key()
        st = (self.trace.start("开背包", 键=key)
              if self.trace is not None else None)
        if self._bag_visible():
            self.log("背包界面已经开着 → 不再按「" + key + "」")
            if st is not None:
                st.ok(已开着=True)
            return True
        if not self._ensure_foreground_strict():
            self.log(f"⚠ 按背包键前没抢到前台（现在前台是"
                     f"{self._foreground_desc() or '其它窗口'}），仍按一次试试")
        self.log(f"按「{key}」打开背包")
        self.game.tap(key)
        self._map_assumed_open = False       # 背包键不是开图键，别影响地图状态
        wait = max(0.5, self.tm("open_wait", 3.0))
        poll = max(0.15, float((self.p.get("detect") or {}).get("poll", 0.3)))
        if self.wait_anchor(self.bag_spec(), wait, poll, "背包界面"):
            if st is not None:
                st.ok(按了点=True)
            return True
        # 可能第一下被吃掉：再按一次
        self.log("没认出背包界面 → 再按一次「" + key + "」")
        self.game.tap(key)
        poll = max(0.15, float((self.p.get("detect") or {}).get("poll", 0.3)))
        if self.wait_anchor(self.bag_spec(), wait, poll, "背包界面"):
            if st is not None:
                st.ok(按了点=True, 重按=True)
            return True
        self.log("背包界面没认出来：先「框选」背包界面识别区域（框标题/固定的一小块）")
        if st is not None:
            st.fail("没认出背包界面")
        return False

    def _click(self, point, desc: str, button: str = "left") -> bool:
        if not point:
            self.log(f"「{desc}」没标定，跳过")
            return False
        self.log(f"点「{desc}」")
        ok = self.game.click_norm(point, button=button)
        if not ok:
            self.log(f"点「{desc}」失败：游戏窗口可能没到前台")
        self._buffer(desc)
        return ok

    # ---- 主流程 ----
    def run(self) -> bool:
        """清理一次背包（界面上的「开始/一键清理」就是调它）。"""
        self._new_trace("清理背包")
        st = (self.trace.start("清理背包") if self.trace is not None else None)
        ok = self._run_once(st)
        if st is not None:
            (st.ok() if ok else st.fail(self._fail_reason or "清理失败"))
        self._round_summary(ok, self._fail_reason)
        return ok

    def _run_once(self, st=None) -> bool:
        if self._stopping():
            self.log("已停止（还没开始）")
            self._fail_reason = "已停止"
            return False
        missing = missing_items(self.p)
        if missing:
            self.log("还缺这些标定，先补上再跑：")
            for item in missing:
                self.log("  · " + item)
            self._fail_reason = "缺标定：" + "、".join(missing)
            return False
        if not self.game.alive():
            self.log("游戏窗口不在（先绑定窗口）")
            self._fail_reason = "游戏窗口不在"
            return False

        self.log("=== 开始清理背包 ===")
        self.log("[环境] " + self.env_banner())
        if not self._open_bag():
            self._fail_reason = "没能打开背包"
            return False
        if self._stopping():
            self._fail_reason = "已停止"
            return False

        # ① 材料分页
        st_tab = (self.trace.start("材料分页") if self.trace is not None else None)
        if not self._click(self.point("material_tab"), "材料分页"):
            if st_tab is not None:
                st_tab.fail("点击失败")
            self._fail_reason = "点材料分页失败"
            return False
        if st_tab is not None:
            st_tab.ok()

        if self._stopping():
            self._fail_reason = "已停止"
            return False

        # ② 杂货铺
        st_shop = (self.trace.start("杂货铺") if self.trace is not None else None)
        if not self._click(self.point("shop"), "杂货铺"):
            if st_shop is not None:
                st_shop.fail("点击失败")
            self._fail_reason = "点杂货铺失败"
            return False
        if st_shop is not None:
            st_shop.ok()

        # ③ 依次右键材料 → 确定
        slots = self.slots()
        repeat = max(1, int((self.p.get("time") or {}).get("slot_repeat", 1) or 1))
        confirm_pt = self.point("confirm")
        confirm_wait = self.tm("confirm_wait", 1.0) or self.tm("buffer", 1.0)
        total = len(slots)
        sold = 0
        for idx, pt in enumerate(slots, 1):
            for rep in range(1, repeat + 1):
                if self._stopping():
                    self.log("已停止（清理背包）")
                    self._fail_reason = "已停止"
                    return False
                tag = f"第 {idx}/{total} 个材料" + (
                    f"（第 {rep}/{repeat} 次）" if repeat > 1 else "")
                st_slot = (self.trace.start("卖材料", 序=idx, 次数=rep)
                           if self.trace is not None else None)
                self.log(f"{tag}：右键 ({pt[0]:.3f}, {pt[1]:.3f})")
                ok = self.game.click_norm(pt, button="right")
                if not ok:
                    self.log(f"{tag}：右键失败（游戏窗口可能没到前台）")
                    if st_slot is not None:
                        st_slot.fail("右键失败", **self.last_click_info)
                    self._fail_reason = "右键材料失败"
                    return False
                self.game.sleep(max(0.0, self.tm("buffer", 1.0)))
                if confirm_pt:
                    self.log(f"{tag}：点「确定」")
                    ok = self.game.click_norm(confirm_pt)
                    if not ok:
                        self.log(f"{tag}：点「确定」失败")
                        if st_slot is not None:
                            st_slot.fail("点确定失败", **self.last_click_info)
                        self._fail_reason = "点确定失败"
                        return False
                    self.game.sleep(max(0.0, confirm_wait))
                else:
                    self.log(f"{tag}：没标「确定」按钮 → 右键后不点确定")
                if st_slot is not None:
                    st_slot.ok(右键="材料", 确定=bool(confirm_pt))
                sold += 1

        # ④ 关背包
        if bool((self.p.get("time") or {}).get("close_bag", True)):
            st_close = (self.trace.start("关背包") if self.trace is not None else None)
            self.log(f"按「{self.bag_key()}」关背包")
            self.game.tap(self.bag_key())
            self.game.sleep(max(0.0, self.tm("settle", 0.5)))
            if st_close is not None:
                st_close.ok()
        self.log(f"=== 清理完成：卖了 {sold} 次 ===")
        if st is not None:
            st.metric(材料数=total, 卖出次数=sold)
        return True
