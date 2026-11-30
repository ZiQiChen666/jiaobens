#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理背包（多分页 + 空格子采样判空）：

    ① 先点「杂货铺」（打开商店）
    ② 再按 B 打开背包（认出「背包界面」）
    ③ 对每个分页（材料 / 其他…）：
         点这个分页的标签
         → 循环：
              · 对每个格子：先和「空格子采样」比一下
                    · 像空格子 → 跳过（不再右键）
                    · 有东西   → 右键 → 点「确定」→ 点「售出」
              · 这一轮一个都没卖出去 → 认为这一页清空了 → 停止
       （每个步骤之间缓冲 1 秒）
    ④ 按 B 关背包

「空格子采样」：在某个分页上框住**一个空格子**（格子内部），程序就拿它当
“空”的样板：每个格子点位都用同样大小的一块去比，像 → 空格子。
这样整页卖空后会自动停，不会对着空格子一直点。

支持多开；步骤日志进 trace（和副本/跨图一样，能出诊断报告）。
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
    "allow_grab": False,
    "input_mode": "hybrid",
    "block_input": True,
    "click_mode": "real",
    "keys": {
        "open_bag": "b",
    },
    "bag": {
        "window": {"roi": None, "sig": [], "grid": 12, "sim": 0.85},
    },
    "pages": [
        {
            "name": "材料",
            "tab_pt": None,          # 这个分页的标签点位
            "slots": [],             # 这个分页的格子（依次右键）
            # 空格子采样：框住一个空格子（格子内部），判“这个格子空不空”
            "empty": {"roi": None, "sig": [], "grid": 12, "sim": 0.90},
            "empty_hits": 1,         # 连续几轮“一个都没卖出去”算清空
        },
    ],
    "page_index": 0,
    "points": {
        "shop": None,              # 杂货铺（先点它再开背包）
        "confirm": None,           # 右键格子后弹窗里的「确定」
        "sell": None,              # 「售出」按钮
    },
    "time": {
        "buffer": 1.0,             # 每步之间缓冲（秒）
        "open_wait": 3.0,          # 按 B 后等背包界面
        "confirm_wait": 1.0,       # 点售出后等
        "page_wait": 1.0,          # 点分页标签后等
        "slot_repeat": 1,          # 每个格子右键几次
        "close_bag": True,
        "settle": 0.5,
        "max_rounds": 50,          # 一页最多来回多少轮（防死循环）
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


def default_page(name: str = "") -> dict:
    return {"name": name or "新材料页", "tab_pt": None, "slots": [],
            "empty": {"roi": None, "sig": [], "grid": 12, "sim": 0.90},
            "empty_hits": 1}


def default_profile() -> dict:
    return json.loads(json.dumps(DEFAULTS))


def _norm_point(pt):
    try:
        if pt and len(pt) >= 2:
            return [round(float(pt[0]), 6), round(float(pt[1]), 6)]
    except (TypeError, ValueError):
        pass
    return None


def _norm_roi(roi):
    try:
        if roi and len(roi) >= 4:
            return [round(float(v), 6) for v in roi[:4]]
    except (TypeError, ValueError):
        pass
    return None


def _norm_float(value, default: float, low: float = 0.0,
                high: float = 1.0) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return float(default)


def _norm_spec(spec: dict, sim_default: float = 0.9) -> dict:
    spec = spec if isinstance(spec, dict) else {}
    sig = spec.get("sig") if isinstance(spec.get("sig"), list) else []
    return {
        "roi": _norm_roi(spec.get("roi")),
        "grid": int(spec.get("grid", 12) or 12),
        "sig": [float(v) for v in sig if isinstance(v, (int, float))],
        "sim": _norm_float(spec.get("sim", sim_default), sim_default, 0.3, 1.0),
    }


def normalize(profile: dict) -> dict:
    """补齐/校验；老版本（材料分页 + 平铺格子 / 出售按键）自动升级。"""
    p = profile if isinstance(profile, dict) else {}
    p = df._merge(default_profile(), p)

    bag = p.get("bag") if isinstance(p.get("bag"), dict) else {}
    win = bag.get("window") if isinstance(bag.get("window"), dict) else {}
    bag["window"] = _norm_spec(win, 0.85)
    p["bag"] = bag

    keys = p.get("keys") if isinstance(p.get("keys"), dict) else {}
    p["keys"] = {"open_bag": str(keys.get("open_bag") or "b").strip() or "b"}

    pages_in = p.get("pages")
    pages: list = []
    if isinstance(pages_in, list):
        for item in pages_in:
            if not isinstance(item, dict):
                continue
            try:
                hits = int(item.get("empty_hits", 1))
            except (TypeError, ValueError):
                hits = 1
            page = {
                "name": str(item.get("name") or f"分页{len(pages) + 1}").strip()
                        or f"分页{len(pages) + 1}",
                "tab_pt": _norm_point(item.get("tab_pt")),
                "slots": [],
                "empty": _norm_spec(item.get("empty"), 0.90),
                "empty_hits": max(1, min(10, hits)),
            }
            for s in (item.get("slots") or []):
                pt = _norm_point(s)
                if pt:
                    page["slots"].append(pt)
            pages.append(page)
    # 老版本升级：points.material_tab / 平铺 slots
    old_tab = _norm_point((p.get("points") or {}).get("material_tab"))
    old_slots = []
    for s in (p.get("slots") or []):
        pt = _norm_point(s)
        if pt:
            old_slots.append(pt)
    usable = any(pg.get("tab_pt") or pg.get("slots") for pg in pages)
    if not usable and (old_tab or old_slots):
        page = default_page("材料")
        page["tab_pt"] = old_tab
        page["slots"] = old_slots
        pages = [page]
    p["pages"] = pages or [default_page("材料")]

    try:
        idx = int(p.get("page_index", 0) or 0)
    except (TypeError, ValueError):
        idx = 0
    p["page_index"] = max(0, min(idx, len(p["pages"]) - 1))

    pts = p.get("points") if isinstance(p.get("points"), dict) else {}
    p["points"] = {"shop": _norm_point(pts.get("shop")),
                   "confirm": _norm_point(pts.get("confirm")),
                   "sell": _norm_point(pts.get("sell"))}

    tm = p.get("time") if isinstance(p.get("time"), dict) else {}
    for key, default in (("buffer", 1.0), ("open_wait", 3.0),
                         ("confirm_wait", 1.0), ("page_wait", 1.0),
                         ("settle", 0.5)):
        tm[key] = _norm_float(tm.get(key, default), default, 0.0, 60.0)
    try:
        sr = int(tm.get("slot_repeat", 1))
    except (TypeError, ValueError):
        sr = 1
    tm["slot_repeat"] = max(1, min(99, sr))
    try:
        mr = int(tm.get("max_rounds", 50))
    except (TypeError, ValueError):
        mr = 50
    tm["max_rounds"] = max(1, min(999, mr))
    tm["close_bag"] = bool(tm.get("close_bag", True))
    p["time"] = tm

    p["click_mode"] = str(p.get("click_mode") or "real")
    p["input_mode"] = str(p.get("input_mode") or "hybrid")
    p["allow_grab"] = bool(p.get("allow_grab", False))
    p["block_input"] = bool(p.get("block_input", True))
    p.pop("slots", None)
    if isinstance(p.get("points"), dict):
        p["points"].pop("material_tab", None)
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


def page_ready(page: dict) -> bool:
    empty = (page or {}).get("empty") or {}
    return bool((page or {}).get("tab_pt")
                and (page or {}).get("slots")
                and empty.get("roi") and empty.get("sig"))


def missing_items(profile: dict) -> list[str]:
    """开跑前检查：缺什么直接列出来。"""
    p = normalize(profile)
    out: list[str] = []
    if not ((p.get("bag") or {}).get("window") or {}).get("roi"):
        out.append("背包界面识别区域")
    for key, name in (("shop", "杂货铺"), ("confirm", "确定"), ("sell", "售出")):
        if not (p.get("points") or {}).get(key):
            out.append(f"点位「{name}」")
    pages = p.get("pages") or []
    if not pages:
        out.append("至少一个分页")
    for i, pg in enumerate(pages, 1):
        name = pg.get("name") or f"分页{i}"
        if not pg.get("tab_pt"):
            out.append(f"「{name}」的标签点位")
        if not pg.get("slots"):
            out.append(f"「{name}」至少一个格子点位")
        empty = pg.get("empty") or {}
        if not (empty.get("roi") and empty.get("sig")):
            out.append(f"「{name}」的空格子采样（框一个空格子）")
    return out


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------
class BagRunner(df.DungeonRunner):
    """一次清理背包（所有分页）。复用 DungeonRunner 的截图/锚点/点击/步骤日志。"""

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

    def pages(self) -> list:
        return [pg for pg in (self.p.get("pages") or []) if isinstance(pg, dict)]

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

    def slot_is_empty(self, page: dict, slot) -> Optional[bool]:
        """这个格子现在像不像「空格子采样」。没标采样返回 None。"""
        empty = (page or {}).get("empty") or {}
        roi = empty.get("roi")
        sig = empty.get("sig") or []
        if not roi or not sig:
            return None
        rw, rh = float(roi[2]), float(roi[3])
        px = float(slot[0]) - rw / 2.0
        py = float(slot[1]) - rh / 2.0
        px = max(0.0, min(max(0.0, 1.0 - rw), px))
        py = max(0.0, min(max(0.0, 1.0 - rh), py))
        fr = self.grab()
        if fr is None:
            return None
        try:
            patch = df.crop_norm(fr, (px, py, rw, rh))
            if patch is None or patch.size == 0:
                return None
            cur = df.signature(patch, int(empty.get("grid", 12) or 12))
            sim = df.similarity(cur, sig, 18.0)
            return sim >= float(empty.get("sim", 0.90) or 0.90)
        except Exception:
            return None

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
        self.log("没认出背包界面 → 再按一次「" + key + "」")
        self.game.tap(key)
        if self.wait_anchor(self.bag_spec(), wait, poll, "背包界面"):
            if st is not None:
                st.ok(按了点=True, 重按=True)
            return True
        self.log("背包界面没认出来：先框「背包界面识别区域」（框标题/固定的一小块）")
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

    def _sell_one(self, slot, page_name: str, idx: int, total: int,
                  rep: int, repeat: int) -> bool:
        """右键格子 → 点「确定」→ 点「售出」。"""
        confirm_pt = self.point("confirm")
        sell_pt = self.point("sell")
        confirm_wait = self.tm("confirm_wait", 1.0) or self.tm("buffer", 1.0)
        tag = f"[{page_name}] 第 {idx}/{total} 个格子" + (
            f"（第 {rep}/{repeat} 次）" if repeat > 1 else "")
        st = (self.trace.start("卖格子", 分页=page_name, 序=idx, 次数=rep)
              if self.trace is not None else None)
        self.log(f"{tag}：右键 ({slot[0]:.3f}, {slot[1]:.3f})")
        if not self.game.click_norm(slot, button="right"):
            self.log(f"{tag}：右键失败（游戏窗口可能没到前台）")
            if st is not None:
                st.fail("右键失败", **self.last_click_info)
            self._fail_reason = "右键材料失败"
            return False
        self.game.sleep(max(0.0, self.tm("buffer", 1.0)))
        self.log(f"{tag}：点「确定」")
        if not self.game.click_norm(confirm_pt):
            self.log(f"{tag}：点「确定」失败")
            if st is not None:
                st.fail("点确定失败", **self.last_click_info)
            self._fail_reason = "点确定失败"
            return False
        self.game.sleep(max(0.0, self.tm("buffer", 1.0)))
        self.log(f"{tag}：点「售出」")
        if not self.game.click_norm(sell_pt):
            self.log(f"{tag}：点「售出」失败")
            if st is not None:
                st.fail("点售出失败", **self.last_click_info)
            self._fail_reason = "点售出失败"
            return False
        self.game.sleep(max(0.0, confirm_wait))
        if st is not None:
            st.ok()
        return True

    def _clean_page(self, page: dict) -> bool:
        """清一个分页：点标签 → 来回卖，直到一整轮一个都没卖出去。"""
        name = str(page.get("name") or "分页")
        tab = page.get("tab_pt")
        slots = [s for s in (page.get("slots") or [])
                 if isinstance(s, (list, tuple)) and len(s) >= 2]
        if not tab or not slots:
            self.log(f"[{name}] 没标标签点位或格子 → 跳过这一页")
            return True
        st = (self.trace.start("清分页", 分页=name, 格子数=len(slots))
              if self.trace is not None else None)

        if not self._click(tab, f"{name} 分页"):
            if st is not None:
                st.fail("点分页标签失败")
            self._fail_reason = f"点「{name}」分页失败"
            return False
        page_wait = self.tm("page_wait", 1.0)
        if page_wait > 0:
            self.game.sleep(page_wait)

        need_empty = max(1, int(page.get("empty_hits", 1) or 1))
        repeat = max(1, int((self.p.get("time") or {}).get("slot_repeat", 1) or 1))
        max_rounds = max(1, int((self.p.get("time") or {}).get("max_rounds", 50) or 50))
        sold = 0
        rounds = 0
        empty_rounds = 0
        while not self._stopping():
            rounds += 1
            if rounds > max_rounds:
                self.log(f"[{name}] 已经来回 {max_rounds} 轮还没清完 → 先停这一页"
                         "（可能空格子采样没框准，或者有卖不掉的东西）")
                break
            sold_this_round = 0
            for idx, slot in enumerate(slots, 1):
                if self._stopping():
                    break
                empty = self.slot_is_empty(page, slot)
                if empty is True:
                    self.log(f"[{name}] 第 {idx}/{len(slots)} 个格子像空格子 → 跳过")
                    continue
                for rep in range(1, repeat + 1):
                    if self._stopping():
                        break
                    if not self._sell_one(slot, name, idx, len(slots),
                                          rep, repeat):
                        if st is not None:
                            st.fail(self._fail_reason or "卖格子失败")
                        return False
                    sold += 1
                    sold_this_round += 1
            if sold_this_round <= 0:
                empty_rounds += 1
                self.log(f"[{name}] 这一轮一个都没卖出去"
                         f"（{empty_rounds}/{need_empty}）→ 内容看起来清空了")
                if empty_rounds >= need_empty:
                    self.log(f"[{name}] 连续 {need_empty} 轮没东西可卖 → "
                             "这一页清空，停")
                    break
            else:
                empty_rounds = 0
        if st is not None:
            if self._stopping():
                st.fail("已停止")
            else:
                st.ok(卖出次数=sold, 轮数=rounds)
        return not self._stopping()

    # ---- 主流程 ----
    def run(self) -> bool:
        """清理一次背包（界面上的「开始 / 一键清理」就是调它）。"""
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

        # ① 先打开杂货铺
        st_shop = (self.trace.start("杂货铺") if self.trace is not None else None)
        if not self._click(self.point("shop"), "杂货铺"):
            if st_shop is not None:
                st_shop.fail("点击失败")
            self._fail_reason = "点杂货铺失败"
            return False
        if st_shop is not None:
            st_shop.ok()

        # ② 再打开背包
        if not self._open_bag():
            self._fail_reason = "没能打开背包"
            return False
        if self._stopping():
            self._fail_reason = "已停止"
            return False

        # ③ 逐页清理
        pages = [pg for pg in self.pages() if page_ready(pg)]
        if not pages:
            self.log("没有能跑的分页（要标：标签点位 + 格子 + 空格子采样）")
            self._fail_reason = "没有能跑的分页"
            return False
        self.log(f"要清理 {len(pages)} 个分页："
                 + "、".join(str(pg.get("name")) for pg in pages))
        for page in pages:
            if self._stopping():
                self._fail_reason = "已停止"
                return False
            if not self._clean_page(page):
                return False

        # ④ 关背包
        if bool((self.p.get("time") or {}).get("close_bag", True)):
            st_close = (self.trace.start("关背包") if self.trace is not None else None)
            self.log(f"按「{self.bag_key()}」关背包")
            self.game.tap(self.bag_key())
            self.game.sleep(max(0.0, self.tm("settle", 0.5)))
            if st_close is not None:
                st_close.ok()
        self.log(f"=== 清理完成：{len(pages)} 个分页 ===")
        if st is not None:
            st.metric(分页数=len(pages))
        return True
