#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动化合：流程执行器（锻造 → 宠物存取）

只负责「按标定好的点位/区域发点击和按键 + 识别」，不含界面。
界面在 automation_ui.py，配置存 <APPDATA>/CreatureCuriosKeyer/automation.json。

流程（第一批两步）：

  ① 锻造
     点「打开锻造页面」→ 等「锻造页面识别区域」认出来 → 点「打造分页」
     → 点「选择材料」→ 点「选择装备」→ 点「+号」N 次 → 点「打造」N 次

  ② 宠物存取（简单模式/一键开启只用这一步）
     按 S 打开宠物界面 → 等「宠物界面识别区域」认出来
     → 循环 N 次：点「一键放入」→ OCR 等「充能完毕」→ 点「一键取出」
     → 按 ESC 返回

所有等待都走 stop_event，F9 一按马上停。
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from typing import Callable, Optional

import numpy as np

import creature_curios_keyer as app
import flow_log
import dungeon_flow as df

try:
    import win32gui
except ImportError:  # pragma: no cover
    win32gui = None  # type: ignore


DEFAULTS = {
    "forge": {
        "window": {},          # 识别锻造页面：{"roi":[...], "grid":12, "sig":[...], "sim":0.85}
        "open_pt": [],         # 点一下打开锻造页面
        "tab_pt": [],          # 打造分页
        "mat_pt": [],          # 选择材料
        "equip_pt": [],        # 选择装备
        "plus_pt": [],         # + 号
        "craft_pt": [],        # 打造按钮
        "plus_times": 8,       # + 号点几次
        "craft_times": 8,      # 打造点几次
    },
    "pet": {
        "window": {},          # 识别宠物界面
        # 充能识别：图形对比（装备上的白色 +1 / +2）或 OCR 文字
        "charge": {
            "roi": [],
            "mode": "icon",       # icon=图形对比（推荐）/ ocr=读文字
            "sim": 0.85,          # 和「充能成功样本」像到多少算充好了
            "margin": 0.03,       # 还得比「未充能样本」更像至少这么多
            "grid": 12,
            "tol": 18.0,
            "charged": {"sigs": []},    # 充能成功样本（白 +1/+2）
            "uncharged": {"sigs": []},  # 未充能样本
        },
        # 取出方式：auto=识别到充能成功就取出 / timer=定时到点就取出
        "takeout_mode": "auto",
        "timer_seconds": 60.0,       # timer 模式：放入后等多少秒取出
        "charge_text": "充能完毕",   # OCR 模式下要读到的字
        "charged_samples": 5,        # 「采样本」一次采几张
        "sample_interval": 0.25,
        "in_pt": [],           # 一键放入
        "out_pt": [],          # 一键取出
        "rounds": 8,           # 往返几次
        "esc_times": 1,        # 结束时按几次 ESC
        "open_key": "s",       # 打开宠物界面的按键
        # 等充能的时候宠物界面要不要先关掉（开着就不能打怪的话就勾上）
        "close_while_charging": False,
        "esc_while_charging": 1,
    },
    # 充能原理是「挂机打死怪才会充能」，所以等充能的时候要一直打怪
    "farm": {
        "enabled": True,       # 等充能时保持挂机（平A）
        "attack_key": "a",
        "interval": 0.25,      # 两次平A之间的间隔
        "pickup_on_a": True,   # 每次平A后都按拾取
        "pickup_key": "space",
        "pickup_every": 8.0,   # 另外再定时拾取一次（0=不定时）
        "potion_keys": "q,w",  # 喝药键（逗号分隔，依次按）
        "potion_every": 6.0,
        "use_skills": True,
        "skill1": "1",
        "skill1_every": 12.0,
        "skill2": "2",
        "skill2_every": 6.0,
    },
    "time": {
        "open_timeout": 10.0,  # 点开锻造页面后，等识别到的超时
        "open_retry_after": 5.0,  # 前几次尝试只等这么久就重新点（第一下点击常被吃掉）
        "ui_wait": 1.0,        # 每步之间的缓冲
        "craft_gap": 0.6,      # 每次点「打造」之间的间隔
        "pet_timeout": 8.0,    # 按 S 后等宠物界面出现
        "charge_timeout": 30.0,
        "charge_poll": 0.5,
        "dry_wait": 5.0,       # 试跑时每轮「等充能」只看这么久（不真等）
        "round_gap": 0.4,      # 每轮放进/取出之间
        "step_gap": 2.0,       # ①②两步之间
        "retry": 3,
    },
    # 简单模式：只做「宠物充能取出」（不做 ① 锻造），配合一键开启/关闭
    "simple": {
        "enabled": False,      # 简单模式（跳过 ① 锻造）
        "forever": True,       # 一直循环充能，直到点「一键关闭」
    },
    "input": {
        "allow_grab": False,   # 不勾=纯后台，不抢鼠标
        "input_mode": "hybrid",
        "block_input": True,
        "switch_gap": 0.35,    # 切到别的窗口后先等这么久再动手
        "hold_gap": 0.15,      # 动完手压住这么久才让别的窗口接手
    },
}


def default_config() -> dict:
    return json.loads(json.dumps(DEFAULTS))


def merge_config(over: Optional[dict]) -> dict:
    """把用户存的配置叠到默认值上（缺的键用默认，多余的键保留）。"""
    base = default_config()
    if not isinstance(over, dict):
        return base
    for group, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(group), dict):
            base[group].update(value)
        else:
            base[group] = value
    return base


def _pet_missing(cfg: dict) -> list[str]:
    """② 宠物存取需要的标定（简单模式只要这些）。"""
    pet = cfg.get("pet") or {}
    missing = []
    if not (pet.get("window") or {}).get("roi"):
        missing.append("② 宠物界面识别区域")
    if str(pet.get("takeout_mode") or "auto").lower() == "timer":
        if float(pet.get("timer_seconds", 60.0) or 0.0) <= 0:
            missing.append("② 定时秒数（定时模式下要填大于 0）")
    else:
        charge = pet.get("charge") or {}
        if not charge.get("roi"):
            missing.append("② 充能识别区域")
        elif str(charge.get("mode") or "icon").lower() == "ocr":
            if not str(pet.get("charge_text") or "").strip():
                missing.append("② 充能文字（OCR 模式下要填）")
        else:
            if not ((charge.get("charged") or {}).get("sigs")):
                missing.append("② 充能成功样本（装备上的白 +1/+2）")
            if not ((charge.get("uncharged") or {}).get("sigs")):
                missing.append("② 未充能样本")
    for key, name in (("in_pt", "一键放入"), ("out_pt", "一键取出")):
        if not pet.get(key):
            missing.append(f"② 点位「{name}」")
    return missing


def missing_items(cfg: dict, simple: Optional[bool] = None) -> list[str]:
    """开跑前检查：缺什么直接列出来，别跑到一半才报错。

    simple=True（简单模式）只检查 ② 宠物存取，不要求标定 ① 锻造。
    simple=None 时看配置里的 simple.enabled。
    """
    cfg = merge_config(cfg)
    if simple is None:
        simple = bool((cfg.get("simple") or {}).get("enabled", False))
    missing: list[str] = []
    if not simple:
        forge = cfg.get("forge") or {}
        if not (forge.get("window") or {}).get("roi"):
            missing.append("① 锻造页面识别区域")
        for key, name in (
            ("open_pt", "打开锻造页面"),
            ("tab_pt", "打造分页"),
            ("mat_pt", "选择材料"),
            ("equip_pt", "选择装备"),
            ("plus_pt", "+号"),
            ("craft_pt", "打造按钮"),
        ):
            if not forge.get(key):
                missing.append(f"① 点位「{name}」")
    missing.extend(_pet_missing(cfg))
    return missing


# ---------------------------------------------------------------------------
# 多开时的「窗口切换闸门」
#
# 几个窗口共用同一个真实鼠标/前台时，A 窗口刚点完、B 窗口就抢前台，
# 那一下点击就会落到 B 上（串台）。所以「切前台 → 操作 → 松手」这一组动作
# 要串起来：换窗口后先等 switch_gap，操作完再压住 hold_gap 才放给别的窗口。
# ---------------------------------------------------------------------------
_GATE_LOCK = threading.RLock()
_GATE_STATE = {"hwnd": 0, "at": 0.0}


def switch_gate(game, cfg_input: dict):
    """包里执行的动作不会被别的窗口插进来（纯后台模式不需要，直接放过）。"""
    inbox = cfg_input if isinstance(cfg_input, dict) else {}

    @contextlib.contextmanager
    def _cm():
        try:
            need = game.allow_grab() and game.input_mode() != "background"
        except Exception:
            need = False
        if not need:
            yield
            return
        switch_gap = float(inbox.get("switch_gap", 0.35) or 0.0)
        hold_gap = float(inbox.get("hold_gap", 0.15) or 0.0)
        with _GATE_LOCK:
            hwnd = int(getattr(game, "hwnd", 0) or 0)
            if _GATE_STATE["hwnd"] != hwnd:
                # 换窗口：先把上一个窗口彻底放开，再切过来，别让两边叠在一起
                _GATE_STATE["hwnd"] = hwnd
                game.sleep(max(0.0, switch_gap) * 0.5)
            try:
                yield
            finally:
                _GATE_STATE["at"] = game.now()
                game.sleep(max(0.0, hold_gap))

    return _cm()


def anchor_metrics(frame, spec: dict):
    """算一个识别区域的 (相似度, 内容占比)；没模板时相似度 -1。"""
    spec = spec if isinstance(spec, dict) else {}
    roi = spec.get("roi")
    if not roi or frame is None:
        return -1.0, 0.0
    patch = df.crop_norm(frame, roi)
    if patch is None or patch.size == 0:
        return -1.0, 0.0
    ink = df.ink_ratio(patch)
    grid = int(spec.get("grid", 12) or 12)
    tol = float(spec.get("tol", 18.0) or 18.0)
    cur = df.signature(patch, grid)
    templates = [t for t in (spec.get("sigs") or []) if t]
    if spec.get("sig"):
        templates.insert(0, spec["sig"])
    if not templates:
        return -1.0, ink
    return max(df.similarity(t, cur, tol) for t in templates), ink


def anchor_pass(frame, spec: dict) -> tuple[bool, str]:
    """判定识别区域是不是和标定的时候一样，同时返回一句人话说明。

    和「副本流程」页一个规则：相似度 ≥ sim，或 ≥ sim_loose 且区域内确实有内容。
    """
    spec = spec if isinstance(spec, dict) else {}
    if not spec.get("roi"):
        return False, "没框区域"
    sim, ink = anchor_metrics(frame, spec)
    need = float(spec.get("sim", 0.85) or 0.85)
    loose = float(spec.get("sim_loose", 0.60) or 0.60)
    ink_min = float(spec.get("ink_min", 0.05) or 0.05)
    if sim < 0:
        return ink > 0.15, f"没有模板，只看内容 {ink:.2f}"
    ok = sim >= need or (sim >= loose and ink >= ink_min)
    return ok, (f"相似度 {sim:.2f}（需 ≥{need:.2f}，或 ≥{loose:.2f} 且"
                f"内容 ≥{ink_min:.2f}；当前内容 {ink:.2f}）")


def anchor_robust(frame, spec: dict, keep: float = 0.8):
    """忽略最不稳定的 (1-keep) 格子后的相似度。

    区域框得大、里面有人物/物品列表会动的时候，整体相似度总上不去；
    这个数用来看「大部分格子其实一样」，仅供诊断参考，不参与判定。
    """
    spec = spec if isinstance(spec, dict) else {}
    roi = spec.get("roi")
    if not roi or frame is None:
        return -1.0
    patch = df.crop_norm(frame, roi)
    if patch is None or patch.size == 0:
        return -1.0
    grid = int(spec.get("grid", 12) or 12)
    tol = float(spec.get("tol", 18.0) or 18.0)
    cur = df.signature(patch, grid)
    templates = [t for t in (spec.get("sigs") or []) if t]
    if spec.get("sig"):
        templates.insert(0, spec["sig"])
    if not templates or not cur:
        return -1.0
    best = 0.0
    for t in templates:
        if len(t) != len(cur):
            continue
        diff = np.abs(np.asarray(t, np.float32) - np.asarray(cur, np.float32))
        if diff.size == 0:
            continue
        n = max(1, int(round(diff.size * keep)))
        take = np.sort(diff)[:n]
        best = max(best, float(1.0 - (take > tol).mean()))
    return best


def diagnose(frame, cfg: dict) -> list[str]:
    """「看一眼当前判定」用：把每个识别区域现在是什么情况列出来。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    forge = (cfg.get("forge") or {}).get("window") or {}
    pet = (cfg.get("pet") or {}).get("window") or {}
    charge = (cfg.get("pet") or {}).get("charge") or {}
    lines = []
    for name, spec in (("锻造页面", forge), ("宠物界面", pet)):
        ok, detail = anchor_pass(frame, spec)
        lines.append(f"{name}：{'认出' if ok else '没认出'} —— {detail}")
        robust = anchor_robust(frame, spec)
        if robust >= 0 and not ok and robust > 0.9:
            lines.append(f"  → 区域里大部分格子其实一样（{robust:.2f}），"
                         "说明框得太大/里面有东西在动：只框一小块固定的就行")
    if charge.get("roi"):
        if str(charge.get("mode") or "icon").lower() == "ocr":
            lines.append("充能区域：OCR 模式（用「试读一次」看读到什么）")
        else:
            lines.append("充能区域："
                         + describe_metrics(charge_metrics(frame, charge), charge))
    else:
        lines.append("充能区域：还没框")
    return lines


def charge_metrics(frame, spec: dict):
    """算当前充能区域的相似度，返回 (成功, 未充能, 内容占比)。

    成功/未充能 任意一边没采过样本就返回 -1。
    """
    spec = spec if isinstance(spec, dict) else {}
    roi = spec.get("roi")
    if not roi or frame is None:
        return None
    patch = df.crop_norm(frame, roi)
    if patch is None or patch.size == 0:
        return None
    grid = int(spec.get("grid", 12) or 12)
    tol = float(spec.get("tol", 18.0) or 18.0)
    cur = df.signature(patch, grid)
    charged = [t for t in ((spec.get("charged") or {}).get("sigs") or []) if t]
    plain = [t for t in ((spec.get("uncharged") or {}).get("sigs") or []) if t]
    best_c = max([df.similarity(t, cur, tol) for t in charged], default=-1.0)
    best_u = max([df.similarity(t, cur, tol) for t in plain], default=-1.0)
    return best_c, best_u, df.ink_ratio(patch)


def charge_is_done(metrics, spec: dict) -> bool:
    """图形对比判定：比「成功样本」够像，而且比「未充能样本」更像。"""
    if not metrics:
        return False
    best_c, best_u, _ink = metrics
    if best_c < 0:
        return False
    spec = spec if isinstance(spec, dict) else {}
    sim = float(spec.get("sim", 0.85) or 0.85)
    margin = float(spec.get("margin", 0.03) or 0.0)
    if best_u < 0:
        return best_c >= sim
    return best_c >= sim and best_c >= best_u + margin


def describe_metrics(metrics, spec: dict) -> str:
    if not metrics:
        return "读不到充能区域"
    best_c, best_u, ink = metrics
    c = f"{best_c:.2f}" if best_c >= 0 else "无样本"
    u = f"{best_u:.2f}" if best_u >= 0 else "无样本"
    return (f"充能成功 {c} / 未充能 {u}（区域内容 {ink:.2f}）"
            + (" → 判定：充能成功" if charge_is_done(metrics, spec)
               else " → 判定：还没充好"))


class _AfkKeeper:
    """等充能的时候保持挂机：平A + 技能 + 拾取 + 喝药。

    充能的原理是「挂机打死怪才会充能」，所以在等「充能完毕」这段时间里
    不能干等，要一直发平A，否则永远充不完。
    """

    def __init__(self, game, cfg: dict, log):
        self.game = game
        cfg = cfg if isinstance(cfg, dict) else {}
        self.cfg = cfg
        self.log = log
        self.enabled = bool(cfg.get("enabled", True))
        self.attack_key = str(cfg.get("attack_key") or "a").strip() or "a"
        self.interval = max(0.05, float(cfg.get("interval", 0.25) or 0.25))
        self.pickup_on_a = bool(cfg.get("pickup_on_a", True))
        self.pickup_key = str(cfg.get("pickup_key") or "").strip()
        self.pickup_every = float(cfg.get("pickup_every", 8.0) or 0.0)
        self.potion_keys = [
            k.strip() for k in str(cfg.get("potion_keys") or "").split(",")
            if k.strip()
        ]
        self.potion_every = float(cfg.get("potion_every", 6.0) or 0.0)
        self.use_skills = bool(cfg.get("use_skills", True))
        self.skill1 = str(cfg.get("skill1") or "1").strip() or "1"
        self.skill1_every = float(cfg.get("skill1_every", 12.0) or 0.0)
        self.skill2 = str(cfg.get("skill2") or "2").strip() or "2"
        self.skill2_every = float(cfg.get("skill2_every", 6.0) or 0.0)
        self._warned = False
        self._t0 = 0.0
        self._next_pickup = 0.0
        self._next_potion = 0.0
        self._next_s1 = 0.0
        self._next_s2 = 0.0
        self._n_a = 0
        self._n_pickup = 0
        self._n_skill = 0
        self._n_potion = 0

    def describe(self) -> str:
        if not self.enabled:
            return "等充能期间不挂机（只等）"
        bits = [f"平A「{self.attack_key}」每 {self.interval:.2f}s"]
        if self.use_skills:
            bits.append(f"技能{self.skill1}/{self.skill2}")
        if self.pickup_on_a or self.pickup_every > 0:
            bits.append(f"拾取「{self.pickup_key or '-'}」")
        if self.potion_keys and self.potion_every > 0:
            bits.append(f"喝药「{','.join(self.potion_keys)}」每 {self.potion_every:.0f}s")
        return "等充能期间保持挂机：" + " · ".join(bits)

    def summary(self) -> str:
        if not self.enabled:
            return "挂机：未启用"
        elapse = max(0.001, self.game.now() - self._t0)
        return (f"挂机 {elapse:.0f}s：平A {self._n_a} 次 / 拾取 {self._n_pickup} 次 / "
                f"技能 {self._n_skill} 次 / 喝药 {self._n_potion} 次")

    def start(self) -> None:
        self._t0 = self.game.now()
        self._next_pickup = self.pickup_every
        self._next_potion = 0.0            # 开打先喝一次（和副本页一致）
        self._next_s1 = 0.0
        self._next_s2 = 0.0
        self._n_a = self._n_pickup = self._n_skill = self._n_potion = 0

    def tick(self, idle_sleep: float = 0.5) -> None:
        """跑一拍：发按键 + 睡一小会（等 stop 时立刻返回）。"""
        if not self.enabled:
            self.game.sleep(max(0.2, idle_sleep))
            return
        elapsed = self.game.now() - self._t0
        if not self.game.tap(self.attack_key) and not self._warned:
            self._warned = True
            self.log("后台平A发送失败：充能期间挂机没生效（窗口别最小化；"
                     "或勾「允许抢占鼠标键盘」让点击/按键走前台）")
        self._n_a += 1
        if self.pickup_on_a and self.pickup_key:
            self.game.tap(self.pickup_key)
            self._n_pickup += 1
        if (self.pickup_every > 0 and self.pickup_key
                and elapsed >= self._next_pickup):
            self.game.tap(self.pickup_key)
            self._n_pickup += 1
            self._next_pickup = elapsed + self.pickup_every
        if self.use_skills:
            if self.skill1_every > 0 and elapsed >= self._next_s1:
                self.game.tap(self.skill1)
                self._n_skill += 1
                self._next_s1 = elapsed + self.skill1_every
            if self.skill2_every > 0 and elapsed >= self._next_s2:
                self.game.tap(self.skill2)
                self._n_skill += 1
                self._next_s2 = elapsed + self.skill2_every
        if self.potion_keys and self.potion_every > 0 \
                and elapsed >= self._next_potion:
            for key in self.potion_keys:
                self.game.tap(key)
                self._n_potion += 1
            self._next_potion = elapsed + self.potion_every
        self.game.sleep(self.interval)


class AutomationRunner:
    """跑「锻造 → 宠物存取」这一套。"""

    def __init__(self, hwnd: int, cfg: dict,
                 log: Callable[[str], None] = print,
                 stop_event: Optional[threading.Event] = None,
                 dry: bool = False, prefix: str = ""):
        self.cfg = merge_config(cfg)
        self.log = log
        self.prefix = prefix
        self.stop_event = (
            stop_event if stop_event is not None else threading.Event()
        )
        self.dry = bool(dry)
        self.last_frame = None
        self._keep_logged = False
        self._panel_open = False       # 宠物界面现在是开着还是关着
        self.trace = None
        self._fail_reason = ""
        self._simple_mode = bool(
            (self.cfg.get("simple") or {}).get("enabled", False))
        self._simple_forever = bool(
            (self.cfg.get("simple") or {}).get("forever", True))
        self.game = df.WinGame(
            int(hwnd), self._win_profile(), log=log, dry=dry,
            stop_event=self.stop_event, prefix=prefix,
        )

    # ------------------------------------------------------------------
    # 基础
    # ------------------------------------------------------------------
    def _win_profile(self) -> dict:
        inp = self.cfg.get("input") or {}
        return {
            "allow_grab": bool(inp.get("allow_grab", False)),
            "input_mode": str(inp.get("input_mode", "hybrid") or "hybrid"),
            "block_input": bool(inp.get("block_input", True)),
            "prime_activate": True,
        }

    def group(self, name: str) -> dict:
        value = self.cfg.get(name)
        return value if isinstance(value, dict) else {}

    def num(self, group: str, key: str, default: float) -> float:
        try:
            return float(self.group(group).get(key, default))
        except (TypeError, ValueError):
            return float(default)

    def _stopping(self) -> bool:
        return self.stop_event.is_set()

    def sleep(self, seconds: float) -> None:
        self.game.sleep(seconds)

    def say(self, text: str) -> None:
        self.log(f"{self.prefix}{text}" if self.prefix else text)

    def _new_trace(self, title: str = "") -> None:
        try:
            hwnd = int(getattr(self.game, "hwnd", 0) or 0)
        except Exception:
            hwnd = 0
        if hwnd <= 0:
            self.trace = None
            return
        try:
            self.trace = flow_log.StepLog(
                "自动化", hwnd, log=lambda t: self.say(t), title=title)
        except Exception:
            self.trace = None

    def _summary(self, ok: bool, reason: str = "") -> None:
        if self.trace is None:
            return
        try:
            self.trace.summary(bool(ok), "" if ok else str(reason or ""))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 画面 / 识别
    # ------------------------------------------------------------------
    def grab(self):
        frame = self.game.grab()
        if frame is not None:
            self.last_frame = frame
        return frame

    def anchor_visible(self, spec: dict) -> bool:
        """和「副本流程」页一样的判定：相似度够 或 相似度放宽 + 区域内确实有内容。"""
        if not isinstance(spec, dict) or not spec.get("roi"):
            return False
        frame = self.last_frame or self.grab()
        if frame is None:
            return False
        return anchor_pass(frame, spec)[0]

    def wait_anchor(self, spec: dict, timeout: float, desc: str) -> bool:
        """等锚点出现：连续 2 帧命中才算（防止动画抖一下误判）。

        等不到时把「最像时的相似度」一并打出来，方便判断是画面没出来、
        还是识别区域/阈值定得太严。
        """
        if not isinstance(spec, dict) or not spec.get("roi"):
            self.say(f"没标「{desc}」的识别区域，跳过等待")
            return True
        start = self.game.now()
        hits = 0
        best_sim = -1.0
        best_ink = 0.0
        while not self._stopping():
            frame = self.grab()
            if frame is not None:
                ok = anchor_pass(frame, spec)[0]
                sim, ink = anchor_metrics(frame, spec)
                if sim > best_sim:
                    best_sim, best_ink = sim, ink
                if ok:
                    hits += 1
                    if hits >= 2:
                        self.say(f"识别到{desc}（{self.game.now() - start:.1f}s）")
                        return True
                else:
                    hits = 0
            if self.game.now() - start >= timeout:
                break
            self.sleep(0.3)
        if not self._stopping():
            need = float(spec.get("sim", 0.85) or 0.85)
            loose = float(spec.get("sim_loose", 0.60) or 0.60)
            if best_sim < 0:
                self.say(f"等{desc}超时（{timeout:.0f}s：这个区域没有模板可比，"
                         f"只看到内容占比 {best_ink:.2f}）")
            elif best_sim < need:
                self.say(f"等{desc}超时（{timeout:.0f}s：最像时才 {best_sim:.2f}，"
                         f"需要 {need:.2f}（或 {loose:.2f} 且区域内确实有东西），"
                         f"内容占比 {best_ink:.2f}）")
                if best_sim >= loose and best_ink < 0.05:
                    self.say("  → 框的区域可能太大/太空了，建议只框一小块固定的"
                             "文字或标题栏再重新标")
            else:
                self.say(f"等{desc}超时（{timeout:.0f}s：相似度到过 {best_sim:.2f}，"
                         f"但不稳定）")
        return False

    def ocr_text(self, roi_norm) -> str:
        """对归一化区域做一次 OCR，返回文字（失败返回空串）。"""
        if not roi_norm:
            return ""
        frame = self.last_frame or self.grab()
        if frame is None:
            return ""
        w, h, data = frame
        try:
            rect = app.roi_from_norm(tuple(float(v) for v in roi_norm), w, h)
            return (app.ocr_text_from_bgra(data, w, h, rect) or "").strip()
        except Exception as exc:
            self.say(f"OCR 异常：{type(exc).__name__}: {exc}")
            return ""

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def _ensure_foreground(self) -> None:
        """游戏不在前台就切过去，并等一小会（第一下点击/按键常被吃掉）。"""
        if self.dry:
            return
        if not self.game.allow_grab() or self.game.input_mode() == "background":
            return
        try:
            fg = int(win32gui.GetForegroundWindow() or 0) if win32gui else 0
        except Exception:
            fg = 0
        if fg == self.game.hwnd:
            return
        try:
            self.game.activate()
        except Exception:
            return
        self.sleep(max(0.0, float(self.group("input").get("switch_gap", 0.35)
                                 or 0.0)))

    def click(self, point, desc: str) -> bool:
        if not point:
            self.say(f"「{desc}」还没标点位，跳过")
            return False
        # 闸门里做：切窗口 → 点 → 压一会，避免两个窗口的点击串台
        with switch_gate(self.game, self.group("input")):
            self._ensure_foreground()
            ok = self.game.click_norm(point)
        if not ok and not self.dry:
            self.say(f"点「{desc}」失败：{getattr(self.game, 'last_error', '')}")
        return ok

    def press(self, key: str, desc: str, activate: bool = False) -> bool:
        """发一个按键。activate=True 时先把游戏窗口切到前台。

        Windows 上「第一次点击/按键」常常只用来激活窗口，游戏收不到；
        开界面类的键（如 S）勾了「允许抢占」时先 activate 一下最稳。
        """
        if activate:
            with switch_gate(self.game, self.group("input")):
                self._ensure_foreground()
                ok = self.game.tap(key)
        else:
            ok = self.game.tap(key)
        if not ok and not self.dry:
            self.say(f"按「{key}」（{desc}）失败："
                     f"{getattr(self.game, 'last_error', '')}")
        return ok

    def check_env(self) -> bool:
        if not self.game.alive():
            self.say("游戏窗口已经不在了，停止")
            return False
        return True

    # ------------------------------------------------------------------
    # ① 锻造
    # ------------------------------------------------------------------
    def step_forge(self) -> bool:
        forge = self.group("forge")
        self.say("=== ① 锻造 ===")
        st = (self.trace.start("锻造", 字号次数=forge.get("plus_times"),
                               打造次数=forge.get("craft_times"))
              if self.trace is not None else None)
        retry = max(1, int(self.num("time", "retry", 3)))
        timeout = self.num("time", "open_timeout", 10.0)
        ui_wait = self.num("time", "ui_wait", 1.0)
        craft_gap = self.num("time", "craft_gap", 0.6)

        opened = False
        if self.anchor_visible(forge.get("window")):
            self.say("锻造页面已经开着，不重复点（再点一下可能会关掉）")
            opened = True
        for attempt in range(1, retry + 1):
            if opened or self._stopping():
                break
            if not self.check_env():
                return False
            self.say(f"点「打开锻造页面」（第 {attempt}/{retry} 次）")
            self.click(forge.get("open_pt"), "打开锻造页面")
            self.sleep(ui_wait)
            # 前面的尝试不用等满：很多时候第一下点击被系统吃掉（只激活窗口），
            # 早点重新点一次比干等 10 秒强。
            wait = timeout if attempt >= retry else min(
                timeout, self.num("time", "open_retry_after", 5.0))
            if self.wait_anchor(forge.get("window"), wait, "锻造页面"):
                opened = True
                break
            self.sleep(0.5)
        if not opened:
            if st is not None:
                st.fail("锻造页面一直没认出来")
            self.say("锻造页面一直没认出来：点「看一眼当前判定」看看最像多少；"
                     "「锻造页面识别区域」建议只框一小块固定的（标题/边框），"
                     "别框会动的内容（角色、物品列表）")
            return False

        self.say("点「打造分页」")
        self.click(forge.get("tab_pt"), "打造分页")
        self.sleep(ui_wait)

        self.say("点「选择材料」")
        self.click(forge.get("mat_pt"), "选择材料")
        self.sleep(ui_wait)

        self.say("点「选择装备」")
        self.click(forge.get("equip_pt"), "选择装备")
        self.sleep(ui_wait)

        plus_times = max(0, int(forge.get("plus_times", 8) or 0))
        if plus_times:
            self.say(f"点「+号」{plus_times} 次")
        for i in range(plus_times):
            if self._stopping():
                return False
            self.click(forge.get("plus_pt"), f"+号 {i + 1}/{plus_times}")
            self.sleep(craft_gap)

        craft_times = max(0, int(forge.get("craft_times", 8) or 0))
        if craft_times:
            self.say(f"点「打造」{craft_times} 次")
        for i in range(craft_times):
            if self._stopping():
                return False
            self.click(forge.get("craft_pt"), f"打造 {i + 1}/{craft_times}")
            self.sleep(craft_gap)

        self.say("① 锻造完成")
        if st is not None:
            st.ok()
        return True

    # ------------------------------------------------------------------
    # ② 宠物存取
    # ------------------------------------------------------------------
    def charge_text_now(self) -> str:
        return self.ocr_text((self.group("pet").get("charge") or {}).get("roi"))

    def charge_spec(self) -> dict:
        return self.group("pet").get("charge") or {}

    def charge_ocr_mode(self) -> bool:
        return str(self.charge_spec().get("mode") or "icon").lower() == "ocr"

    def charge_metrics_now(self):
        """图形对比：拿当前这一帧算一次（成功/未充能/内容占比）。"""
        frame = self.last_frame or self.grab()
        if frame is None:
            return None
        return charge_metrics(frame, self.charge_spec())

    def charge_done(self) -> bool:
        pet = self.group("pet")
        if self.charge_ocr_mode():
            want = str(pet.get("charge_text") or "充能完毕").strip()
            text = self.charge_text_now()
            if not text:
                return False
            return bool(want) and want in "".join(text.split())
        metrics = self.charge_metrics_now()
        return charge_is_done(metrics, self.charge_spec())

    def charge_state_text(self) -> str:
        """给日志用的一句话（OCR 模式读字，图形模式报两个相似度）。"""
        if self.charge_ocr_mode():
            text = self.charge_text_now()
            return f"OCR「{text}」" if text else "OCR 没读到字"
        return describe_metrics(self.charge_metrics_now(), self.charge_spec())

    def takeout_mode(self) -> str:
        """取出方式：auto=识别到充能成功就取出 / timer=定时到了就取出。"""
        mode = str(self.group("pet").get("takeout_mode") or "auto").lower()
        return mode if mode in ("auto", "timer") else "auto"

    def wait_charge(self, timeout: float, poll: float) -> bool:
        """边挂机边等：识别模式等「充能成功」，定时模式等秒数到。

        两种模式都是边打怪边等（充能是打怪打出来的）：
          · auto  ：每拍判一次充能，识别到就返回 True；
          · timer ：固定等 timer_seconds 秒，到点直接返回 True。
        试跑（dry）不真等：打几秒怪、把判定依据打出来就继续。
        """
        st = (self.trace.start("等充能", 方式=self.takeout_mode(),
                               上限=round(timeout, 0))
              if self.trace is not None else None)
        keeper = _AfkKeeper(self.game, self.group("farm"), self.log)
        keeper.start()
        if keeper.enabled and not self._keep_logged:
            self._keep_logged = True
            self.say(keeper.describe())

        dry_wait = max(1.0, self.num("time", "dry_wait", 5.0))
        if self.takeout_mode() == "timer":
            ok_t = self._wait_timer(keeper, dry_wait, poll)
            if st is not None:
                (st.ok(方式="定时") if ok_t else st.fail("定时等待被中断"))
            return ok_t

        # ---------- 识别模式 ----------
        # 1) 等上一轮的「充能完毕」消失，最多 5 秒（试跑跳过，不耽误时间）
        if not self.dry:
            start = self.game.now()
            while not self._stopping() and self.game.now() - start < 5.0:
                keeper.tick(poll)
                if not self.charge_done():
                    break

        # 2) 等这一轮充好（这段时间一直打怪）
        start = self.game.now()
        last_log = 0.0
        while not self._stopping():
            keeper.tick(poll)
            if self.grab() is None:
                self.say("截图失败，充能识别跳过这一轮")
                return False
            elapse = self.game.now() - start
            if self.charge_done():
                self.say(f"识别到充能成功（{elapse:.1f}s）")
                if self.dry:
                    self.say("（试跑）做过一次判定：" + keeper.summary())
                if st is not None:
                    st.ok(方式="识别", 秒=round(elapse, 0))
                return True
            if self.dry and elapse >= dry_wait:
                self.say(f"（试跑）打怪 {elapse:.0f}s，当前判定："
                         + self.charge_state_text())
                self.say("（试跑）不真等充能，直接进下一步：" + keeper.summary())
                if st is not None:
                    st.ok(方式="识别（试跑）", 秒=round(elapse, 0))
                return True
            if elapse - last_log >= 5.0:
                last_log = elapse
                self.say(f"充能中…持续打怪（{elapse:.0f}s / {timeout:.0f}s）"
                         f" {self.charge_state_text()}")
            if elapse >= timeout:
                break
        if not self._stopping():
            self.say(f"等充能成功超时（{timeout:.0f}s）：{self.charge_state_text()}")
            if st is not None:
                st.fail(f"等充能超时（{timeout:.0f}s）")
        elif st is not None:
            st.fail("已停止")
        return False

    def _wait_timer(self, keeper, dry_wait: float, poll: float) -> bool:
        """定时模式：挂机打怪等固定秒数，到点就取出（不看充能图标）。"""
        total = max(0.0, self.num("pet", "timer_seconds", 60.0))
        limit = min(total, dry_wait) if self.dry else total
        self.say(f"定时模式：放入后挂机打怪 {limit:.0f} 秒"
                 + ("（试跑缩短）" if self.dry and limit < total else "")
                 + "，到点就取出")
        start = self.game.now()
        last_log = 0.0
        while not self._stopping():
            keeper.tick(poll)
            elapse = self.game.now() - start
            if elapse >= limit:
                self.say(f"定时到（{elapse:.0f}s）：取出"
                         + ("（" + keeper.summary() + "）"
                            if self.dry else ""))
                return True
            if elapse - last_log >= 5.0:
                last_log = elapse
                self.say(f"挂机中…还差 {max(0.0, limit - elapse):.0f}s 取出")
        return False

    def step_pet(self, forever: bool = False) -> bool:
        """宠物存取：放入 → 等充能（识别/定时）→ 取出。

        forever=True：一直循环，直到停止（简单模式/一键开启用）；
                      期间一直原地挂机（平A/技能/拾取/喝药）。
        """
        pet = self.group("pet")
        self.say("=== ② 宠物存取（存装备进宠物 → 充能 → 取出）==="
                 + ("　[简单模式：只做这一步]" if forever else ""))
        st = (self.trace.start("宠物存取", 取出方式=self.takeout_mode(),
                               一直循环=bool(forever))
              if self.trace is not None else None)
        ui_wait = self.num("time", "ui_wait", 1.0)
        pet_timeout = self.num("time", "pet_timeout", 8.0)
        charge_timeout = self.num("time", "charge_timeout", 30.0)
        poll = max(0.2, self.num("time", "charge_poll", 0.5))
        round_gap = self.num("time", "round_gap", 0.4)

        key = str(pet.get("open_key") or "s").strip() or "s"
        if not self.check_env():
            return False
        if self.anchor_visible(pet.get("window")):
            self.say("宠物界面已经开着，跳过按「" + key + "」（再按一下会关掉）")
            self._panel_open = True
        else:
            self.say(f"按「{key}」打开宠物界面"
                     + ("（先把游戏切到前台，开界面类的键后台容易收不到）"
                        if self.game.allow_grab()
                        and self.game.input_mode() != "background" else ""))
            self.press(key, "打开宠物界面", activate=True)
            self.sleep(ui_wait)
            if not self.wait_anchor(pet.get("window"), pet_timeout, "宠物界面"):
                if st is not None:
                    st.fail("宠物界面没认出来")
                self.say("宠物界面没认出来：先点「看一眼当前判定」看看相似度；"
                         "如果宠物面板其实开着、只是相似度不够，就重新框一小块固定的"
                         "（标题/按钮文字），别框会动的内容")
                return False
            self._panel_open = True

        rounds = max(0, int(pet.get("rounds", 8) or 0))
        if forever:
            rounds = 0                  # 0 = 一直循环
        close_while = bool(pet.get("close_while_charging", False))
        esc_while = max(1, int(pet.get("esc_while_charging", 1) or 1))
        if close_while:
            self.say("等充能时先按 ESC 关掉宠物界面（否则打不了怪），"
                     f"充能好了再按「{key}」重新打开取出")
        self.say("开始往返：一直循环（点「一键关闭」才停）" if forever
                 else f"开始往返 {rounds} 次（放入 → 等充能 → 取出）")
        i = 0
        while not self._stopping():
            i += 1
            if rounds and i > rounds:
                break
            self.say(f"—— 第 {i} 次"
                     + (f"/{rounds}" if rounds else "") + " ——")
            # 宠物界面可能自己关了（或上一轮没开）：不在了就重新打开
            if not close_while and not self.anchor_visible(pet.get("window")):
                self.say("宠物界面不在了 → 重新按「" + key + "」打开")
                self.press(key, "打开宠物界面", activate=True)
                self.sleep(ui_wait)
                self.wait_anchor(pet.get("window"), pet_timeout, "宠物界面")
                self._panel_open = True
            self.click(pet.get("in_pt"), "一键放入")
            self.sleep(round_gap)
            if close_while:
                for _ in range(esc_while):
                    self.press("esc", "关宠物界面")
                self._panel_open = False
                self.sleep(ui_wait)
            charged = self.wait_charge(charge_timeout, poll)
            if self._stopping():
                break
            if close_while:
                self.press(key, "重新打开宠物界面", activate=True)
                self.sleep(ui_wait)
                self.wait_anchor(pet.get("window"), pet_timeout, "宠物界面")
                self._panel_open = True
            if not charged:
                self.say(f"第 {i} 次没等到充能完毕，继续下一次")
            self.click(pet.get("out_pt"), "一键取出")
            self.sleep(round_gap)

        if st is not None:
            st.ok(轮次=i)
        if not forever:
            esc_times = max(0, int(pet.get("esc_times", 1) or 0))
            if esc_times:
                self.say(f"按 ESC {esc_times} 次返回")
            for _ in range(esc_times):
                if self._stopping():
                    return False
                self.press("esc", "返回")
                self.sleep(0.5)
                self._panel_open = False
            self.say("② 宠物存取完成")
            return True
        # 简单模式/一直循环：用户点「一键关闭」停 = 正常结束
        self.say("已停止（挂机 + 宠物充能都停了）")
        return True

    # ------------------------------------------------------------------
    # 总流程
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 总流程
    # ------------------------------------------------------------------
    def keeper_desc(self) -> str:
        keeper = _AfkKeeper(self.game, self.group("farm"), self.log)
        return keeper.describe()

    def cleanup_on_stop(self) -> None:
        """线程停下时收尾：宠物界面还开着就按「开宠物键」关掉。

        用 time.sleep（不用 self.sleep）：停止事件已经置位时 game.sleep 会
        立刻返回，按键和验证会抢在一起。
        """
        if self.dry or not self._panel_open:
            return
        pet = self.group("pet")
        key = str(pet.get("open_key") or "s").strip() or "s"
        try:
            self.say("停止：把宠物界面关掉（再按一次「" + key + "」）")
            self.press(key, "关闭宠物界面")
            time.sleep(0.6)
            if self.anchor_visible(pet.get("window")):
                self.press(key, "关闭宠物界面")
                time.sleep(0.4)
        except Exception:
            pass
        finally:
            self._panel_open = False

    def run_simple(self) -> bool:
        """简单模式：原地挂机 + 宠物充能取出（不做 ① 锻造）。"""
        self._new_trace("简单模式")
        missing = missing_items(self.cfg, simple=True)
        if missing:
            self.say("简单模式还缺这些标定，先补上再跑：")
            for item in missing:
                self.say("  · " + item)
            self._summary(False, "缺标定：" + "、".join(missing))
            return False
        if not self.game.alive():
            self.say("游戏窗口不在（先绑定窗口）")
            self._summary(False, "游戏窗口不在")
            return False
        pet = self.group("pet")
        takeout = self.takeout_mode()
        how = ("定时到点取出（每 %.0f 秒）"
               % self.num("pet", "timer_seconds", 60.0)
               if takeout == "timer" else "识别到充能成功就取出")
        self.say("=== 简单模式：原地挂机 + 宠物充能取出（不做锻造）===")
        self.say("取出方式：" + how
                 + "（在「② 宠物存取 → 取出方式」里改）")
        self.say(self.keeper_desc())
        if not bool(pet.get("close_while_charging", False)):
            self.say("提示：如果宠物面板挡着打不了怪，勾上"
                     "「等充能时先按 ESC 关掉宠物界面」")
        if self._simple_forever:
            self.say("一直循环，点「一键关闭」（或 F9）才停")
        else:
            self.say(f"按「往返次数」跑 {int(pet.get('rounds', 8) or 0)} 轮")
        started = self.game.now()
        ok = self.step_pet(forever=self._simple_forever)
        self.say(f"简单模式结束（{self.game.now() - started:.0f}s）")
        self._summary(bool(ok), "" if ok else "宠物充能流程失败")
        return ok

    def run(self) -> bool:
        if self._simple_mode:
            return self.run_simple()
        self._new_trace("完整流程")
        missing = missing_items(self.cfg)
        if missing:
            self.say("还缺这些标定，先补上再跑：")
            for item in missing:
                self.say("  · " + item)
            self._summary(False, "缺标定：" + "、".join(missing))
            return False
        if not self.game.alive():
            self.say("游戏窗口不在（先绑定窗口）")
            self._summary(False, "游戏窗口不在")
            return False
        self.say("开始自动化合：① 锻造 → ② 宠物存取"
                 + ("（试跑，不发按键）" if self.dry else ""))
        started = self.game.now()
        if not self.step_forge():
            self.say("① 锻造没跑完，停在这里")
            self._summary(False, "① 锻造失败")
            return False
        self.sleep(self.num("time", "step_gap", 2.0))
        if not self.step_pet():
            self.say("② 宠物存取没跑完")
            self._summary(False, "② 宠物存取失败")
            return False
        self.say(f"全部完成（{self.game.now() - started:.1f}s）")
        self._summary(True, "")
        return True
