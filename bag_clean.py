#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理背包（可多分页）：

    B 开背包 → 认出「背包界面」→ 点「杂货铺」（开商店）
    → 对每个分页（材料 / 其他…）：
         点这个分页的标签 → 依次：右键格子 → 按「出售按键」 → 点「确定」
         （每步之间缓冲 1 秒）
         每次点之前先看「这个分页的内容区域」：
         **连续 N 次看不到内容 = 这一页清空了 → 换下一页 / 结束**
    → 按 B 关背包

特点：
    · 每个分页可以有自己的：标签点位、格子点位列表、内容识别区域、
      内容阈值、连续空几次算清空；
    · 「出售按键」和「确定」点位都可选，配了哪个就做哪个（都没配不让开跑）；
    · 支持多开；步骤日志进 trace（和副本/跨图一样，能出诊断报告）。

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
        "open_bag": "b",       # 开/关背包
        "sell": "",            # 出售按键（右键材料后按一下；留空=不按）
    },
    "bag": {
        "window": {"roi": None, "sig": [], "grid": 12, "sim": 0.85},
    },
    "pages": [
        # 背包的分页（材料 / 装备 / 消耗品…），每一页一套标定
        {
            "name": "材料",
            "tab_pt": None,          # 这个分页的标签点位
            "slots": [],             # 这个分页的材料格子（依次右键）
            "content_roi": None,     # 内容识别区域（有没有东西）
            "content_min": 0.05,     # 内容占比低于它算“空”
            "empty_hits": 2,         # 连续几次算空 → 这一页清空
        },
    ],
    "page_index": 0,               # 界面上当前编辑/选中的分页
    "points": {
        "shop": None,              # 杂货铺（开商店）
        "confirm": None,           # 「确定」按钮（右键后弹窗）
    },
    "time": {
        "buffer": 1.0,             # 每步之间缓冲（秒）
        "open_wait": 3.0,          # 按 B 后等背包界面
        "confirm_wait": 1.0,       # 点确定后等（0=用 buffer）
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
            "content_roi": None, "content_min": 0.05, "empty_hits": 2}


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


def normalize(profile: dict) -> dict:
    """补齐/校验；老版本（只有材料分页 + 平铺格子）自动升级成 pages。"""
    p = profile if isinstance(profile, dict) else {}
    p = df._merge(default_profile(), p)

    bag = p.get("bag") if isinstance(p.get("bag"), dict) else {}
    win = bag.get("window") if isinstance(bag.get("window"), dict) else {}
    sig = win.get("sig") if isinstance(win.get("sig"), list) else []
    bag["window"] = {
        "roi": _norm_roi(win.get("roi")),
        "grid": int(win.get("grid", 12) or 12),
        "sig": [float(v) for v in sig if isinstance(v, (int, float))],
        "sim": _norm_float(win.get("sim", 0.85), 0.85, 0.3, 1.0),
    }
    p["bag"] = bag

    keys = p.get("keys") if isinstance(p.get("keys"), dict) else {}
    p["keys"] = {
        "open_bag": str(keys.get("open_bag") or "b").strip() or "b",
        "sell": str(keys.get("sell") or "").strip(),
    }

    # ---- 分页 ----
    pages_in = p.get("pages")
    pages: list = []
    if isinstance(pages_in, list):
        for item in pages_in:
            if not isinstance(item, dict):
                continue
            page = {
                "name": str(item.get("name") or f"分页{len(pages) + 1}").strip()
                        or f"分页{len(pages) + 1}",
                "tab_pt": _norm_point(item.get("tab_pt")),
                "slots": [],
                "content_roi": _norm_roi(item.get("content_roi")),
                "content_min": _norm_float(item.get("content_min", 0.05), 0.05),
                "empty_hits": max(1, min(10, int(item.get("empty_hits", 2) or 2))),
            }
            for s in (item.get("slots") or []):
                pt = _norm_point(s)
                if pt:
                    page["slots"].append(pt)
            pages.append(page)
    # 老版本升级：points.material_tab / slots 平铺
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
                   "confirm": _norm_point(pts.get("confirm"))}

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
    # 旧字段留着不碍事（老存档里可能有），用不到了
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


def ready_pages(profile: dict) -> list[dict]:
    """真正能跑的分页：有标签点位 + 至少一个格子。"""
    p = normalize(profile)
    return [pg for pg in p.get("pages") or []
            if pg.get("tab_pt") and pg.get("slots")]


def missing_items(profile: dict) -> list[str]:
    """开跑前检查：缺什么直接列出来。"""
    p = normalize(profile)
    out: list[str] = []
    if not ((p.get("bag") or {}).get("window") or {}).get("roi"):
        out.append("背包界面识别区域")
    if not (p.get("points") or {}).get("shop"):
        out.append("点位「杂货铺」")
    if not (p.get("points") or {}).get("confirm") \
            and not (p.get("keys") or {}).get("sell"):
        out.append("「确定」点位或「出售按键」至少要有一个（不然卖不掉）")
    pages = p.get("pages") or []
    if not pages:
        out.append("至少一个分页")
    for i, pg in enumerate(pages, 1):
        name = pg.get("name") or f"分页{i}"
        if not pg.get("tab_pt"):
            out.append(f"「{name}」的标签点位")
        if not pg.get("slots"):
            out.append(f"「{name}」至少一个格子点位")
    if not ready_pages(p):
        out.append("能跑的分页（标签点位 + 格子）")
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

    def sell_key(self) -> str:
        return str((self.p.get("keys") or {}).get("sell") or "").strip()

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

    def page_ink(self, page: dict) -> Optional[float]:
        """这个分页「内容区域」现在有多少东西（0~1）；没框返回 None。"""
        roi = (page or {}).get("content_roi")
        if not roi:
            return None
        fr = self.grab()
        if fr is None:
            return None
        try:
            patch = df.crop_norm(fr, roi)
            if patch is None or patch.size == 0:
                return None
            return float(df.ink_ratio(patch))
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
        """右键一个格子 → 按出售键 → 点确定。"""
        sell_key = self.sell_key()
        confirm_pt = self.point("confirm")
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
        if sell_key:
            self.log(f"{tag}：按出售键「{sell_key}」")
            self.game.tap(sell_key)
            self.game.sleep(max(0.0, self.tm("buffer", 1.0)))
        if confirm_pt:
            self.log(f"{tag}：点「确定」")
            if not self.game.click_norm(confirm_pt):
                self.log(f"{tag}：点「确定」失败")
                if st is not None:
                    st.fail("点确定失败", **self.last_click_info)
                self._fail_reason = "点确定失败"
                return False
            self.game.sleep(max(0.0, confirm_wait))
        elif not sell_key:
            self.log(f"{tag}：既没标确定也没配出售按键 → 右键后就这样")
        if st is not None:
            st.ok(出售键=sell_key or "无", 确定=bool(confirm_pt))
        return True

    def _clean_page(self, page: dict) -> bool:
        """清一个分页：点标签 → 来回右键，直到「内容区域」连续几次为空。"""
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

        has_content_roi = bool(page.get("content_roi"))
        content_min = float(page.get("content_min", 0.05) or 0.0)
        need_empty = max(1, int(page.get("empty_hits", 2) or 2))
        empty_hits = 0
        repeat = max(1, int((self.p.get("time") or {}).get("slot_repeat", 1) or 1))
        max_rounds = max(1, int((self.p.get("time") or {}).get("max_rounds", 50) or 50))
        sold = 0
        rounds = 0
        stop_page = False
        while not self._stopping():
            rounds += 1
            if rounds > max_rounds:
                self.log(f"[{name}] 已经来回 {max_rounds} 轮还没清完 → 先停这一页"
                         "（可能内容区域没框对，或者有卖不掉的东西）")
                break
            for idx, slot in enumerate(slots, 1):
                if self._stopping():
                    break
                if has_content_roi:
                    ink = self.page_ink(page)
                    if ink is None:
                        self.log(f"[{name}] 内容区域截图失败 → 这一轮不判断空不空")
                    elif ink < content_min:
                        empty_hits += 1
                        self.log(f"[{name}] 内容区域占比 {ink:.3f} < {content_min:.2f}"
                                 f" → 空（{empty_hits}/{need_empty}）")
                        if empty_hits >= need_empty:
                            self.log(f"[{name}] 连续 {need_empty} 次没内容 → "
                                     "这一页清空了，停")
                            stop_page = True
                        # 看着是空的就先不卖（避免右键空格子），这一轮直接结束
                        break
                    else:
                        empty_hits = 0
                for rep in range(1, repeat + 1):
                    if self._stopping() or stop_page:
                        break
                    if not self._sell_one(slot, name, idx, len(slots),
                                          rep, repeat):
                        if st is not None:
                            st.fail(self._fail_reason or "卖格子失败")
                        return False
                    sold += 1
                if stop_page:
                    break
            if stop_page or self._stopping():
                break
            if not has_content_roi:
                # 没框内容区域：格子列表只走一遍（老行为）
                break
        if st is not None:
            if self._stopping():
                st.fail("已停止")
            else:
                st.ok(卖出次数=sold, 轮数=rounds,
                      判空=("按内容区域" if has_content_roi else "没框内容区域，只走一遍"))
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
        if not self._open_bag():
            self._fail_reason = "没能打开背包"
            return False
        if self._stopping():
            self._fail_reason = "已停止"
            return False

        # ① 杂货铺（打开商店）
        st_shop = (self.trace.start("杂货铺") if self.trace is not None else None)
        if not self._click(self.point("shop"), "杂货铺"):
            if st_shop is not None:
                st_shop.fail("点击失败")
            self._fail_reason = "点杂货铺失败"
            return False
        if st_shop is not None:
            st_shop.ok()

        # ② 逐页清理
        pages = [pg for pg in self.pages()
                 if pg.get("tab_pt") and pg.get("slots")]
        if not pages:
            self.log("没有能跑的分页（要标：分页标签点位 + 至少一个格子）")
            self._fail_reason = "没有能跑的分页"
            return False
        self.log(f"要清理 {len(pages)} 个分页："
                 + "、".join(str(pg.get("name")) for pg in pages))
        total_sold = 0
        for page in pages:
            if self._stopping():
                self._fail_reason = "已停止"
                return False
            if not self._clean_page(page):
                return False
        # ③ 关背包
        if bool((self.p.get("time") or {}).get("close_bag", True)):
            st_close = (self.trace.start("关背包") if self.trace is not None else None)
            self.log(f"按「{self.bag_key()}」关背包")
            self.game.tap(self.bag_key())
            self.game.sleep(max(0.0, self.tm("settle", 0.5)))
            if st_close is not None:
                st_close.ok()
        self.log(f"=== 清理完成：{len(pages)} 个分页都清过了 ===")
        if st is not None:
            st.metric(分页数=len(pages))
        return True
