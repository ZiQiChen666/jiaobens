# -*- coding: utf-8 -*-
"""清理背包（bag_clean.py）自检（假窗口，不发真按键）。

跑法：python verify_bag_clean.py

流程（用户定的）：
    先点杂货铺 → B 开背包 → 每个分页：点标签
    → 每个格子：和「空格子采样」比 → 有东西就 右键 → 确定 → 售出
    → 一整轮一个都没卖 → 这一页清空，停止 → 关背包
"""
import json
import os
import tempfile
import threading

import numpy as np

import bag_clean as bc

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f"  {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


P_TAB = (0.08, 0.12)
P_TAB2 = (0.16, 0.12)
P_SHOP = (0.90, 0.10)
P_OK = (0.50, 0.70)
P_SELL = (0.55, 0.80)
SLOTS = [(0.20, 0.30), (0.30, 0.30), (0.40, 0.30)]
SLOTS2 = [(0.20, 0.60), (0.30, 0.60)]
EMPTY_ROI = [0.08, 0.26, 0.10, 0.08]


def make_frame(colored_slots=True):
    """200x120 的假画面：空格子区域一片灰，有东西的格子画个彩块。"""
    arr = np.full((120, 200, 4), 40, np.uint8)
    arr[..., 3] = 255
    arr[10:22, 8:28] = [200, 200, 200, 255]      # 空格子采样区域（浅灰）
    if colored_slots:
        # 第 1 个格子位置画个彩块（对应 SLOTS[0] 附近）
        arr[30:42, 36:56] = [220, 60, 60, 255]
    return (200, 120, arr.tobytes())


class FakeGame:
    hwnd = 0x1234
    client_size = (1280, 720)
    prefix = ""

    def __init__(self, bag_open=False, b_eaten=0, right_ok=True,
                 frame=None):
        self.t = 0.0
        self.actions = []
        self.bag_open = bool(bag_open)
        self.b_eaten = int(b_eaten)
        self.right_ok = bool(right_ok)
        self.frame = frame

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, float(s))

    def alive(self):
        return True

    def minimized(self):
        return False

    def tap(self, name, hold=0.05):
        self.actions.append(("tap", str(name)))
        if str(name).lower() == "b":
            if self.b_eaten > 0:
                self.b_eaten -= 1
                return True
            self.bag_open = not self.bag_open
        return True

    def click_norm(self, point, keep_cursor=False, button="left"):
        pt = tuple(round(float(v), 3) for v in point)
        self.actions.append(("click", pt,
                             "right" if str(button).startswith("right") else "left"))
        if str(button).startswith("right") and not self.right_ok:
            return False
        return True

    def grab(self):
        return self.frame if self.frame is not None else make_frame()

    def snapshot(self, tag):
        self.actions.append(("snap", str(tag)))

    def ensure_foreground(self):
        return True

    def activate(self):
        return True

    def allow_grab(self):
        return True

    def input_mode(self):
        return "hybrid"

    def click_real(self):
        return True

    def prime_background_input(self, activate=False):
        pass

    def pin_user_foreground(self):
        pass

    def restore_user_foreground(self, quiet=False):
        pass

    def release_focus(self, quiet=False):
        pass


def _empty_spec(frame=None):
    import dungeon_flow as df
    fr = frame if frame is not None else make_frame()
    return {"roi": list(EMPTY_ROI), "grid": 12,
            "sig": df.signature(df.crop_norm(fr, EMPTY_ROI), 12),
            "sim": 0.90}


def make_profile(pages=None, **over):
    p = bc.default_profile()
    p["bag"]["window"] = {"roi": [0.05, 0.05, 0.3, 0.1], "grid": 12,
                          "sig": [1] * 144, "sim": 0.85}
    p["points"] = {"shop": list(P_SHOP), "confirm": list(P_OK),
                   "sell": list(P_SELL)}
    p["keys"] = {"open_bag": "b"}
    p["pages"] = pages if pages is not None else [{
        "name": "材料", "tab_pt": list(P_TAB),
        "slots": [list(s) for s in SLOTS],
        "empty": _empty_spec(), "empty_hits": 1,
    }]
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(p.get(k), dict):
            p[k].update(v)
        else:
            p[k] = v
    return p


def make_runner(game, profile=None, trace_dir=None, empty=None):
    """empty: True/False/None 用来桩 slot_is_empty；None=用真实现。"""
    import flow_log
    if trace_dir:
        flow_log.trace_dir = lambda: trace_dir
    r = bc.BagRunner(game, profile or make_profile(), log=lambda _s: None)
    r.anchor_visible = lambda spec, frame=None: game.bag_open
    r.wait_anchor = lambda spec, timeout, poll, desc: game.bag_open
    if empty is not None:
        seq = {"i": 0}

        def _is_empty(page, slot):
            if isinstance(empty, list):
                v = empty[min(seq["i"], len(empty) - 1)]
            else:
                v = empty
            seq["i"] += 1
            return v
        r.slot_is_empty = _is_empty
    return r


# ---------------------------------------------------------------------------
# 1) 缺标定 / 归一化 / 老存档
# ---------------------------------------------------------------------------
miss = bc.missing_items(bc.default_profile())
check("空标定：列出缺的东西（含售出点位 / 空格子采样）",
      {"背包界面识别区域", "点位「杂货铺」", "点位「确定」", "点位「售出」",
       "「材料」的标签点位", "「材料」至少一个格子点位",
       "「材料」的空格子采样（框一个空格子）"} == set(miss), str(miss))
check("填完标定：不缺东西", bc.missing_items(make_profile()) == [],
      str(bc.missing_items(make_profile())))

_p = make_profile()
_p["pages"][0]["slots"] = [[0.2, 0.3], None, [1.5, -1], "x"]
_p["time"]["buffer"] = -5
_p["time"]["slot_repeat"] = 0
_p["time"]["max_rounds"] = 0
_p["keys"]["open_bag"] = "  "
_n = bc.normalize(_p)
check("归一化：格子只留合法点、负数秒变 0、次数/轮数下限 1、空按键回退 b",
      _n["pages"][0]["slots"] == [[0.2, 0.3], [1.5, -1.0]]
      and _n["time"]["buffer"] == 0.0
      and _n["time"]["slot_repeat"] == 1
      and _n["time"]["max_rounds"] == 1
      and _n["keys"]["open_bag"] == "b",
      str(_n["pages"][0]["slots"]) + str(_n["time"]))

_old = {"bag": {"window": {"roi": [0.1, 0.1, 0.2, 0.1], "sig": [1] * 144}},
        "points": {"material_tab": list(P_TAB), "shop": list(P_SHOP),
                   "confirm": list(P_OK)},
        "keys": {"open_bag": "b", "sell": "y"},
        "slots": [list(SLOTS[0]), list(SLOTS[1])]}
_up = bc.normalize(_old)
check("老存档自动升级：平铺格子 → 一个「材料」分页；旧的出售按键字段丢掉",
      len(_up["pages"]) == 1 and _up["pages"][0]["tab_pt"] == list(P_TAB)
      and _up["pages"][0]["slots"] == [list(SLOTS[0]), list(SLOTS[1])]
      and "sell" not in (_up.get("keys") or {}) and "slots" not in _up,
      str(_up["pages"]))

_tmpdir = tempfile.mkdtemp(prefix="cck_bag_")
_path = os.path.join(_tmpdir, "bag_profile.json")
bc.save_profile(make_profile(), _path)
_back = bc.load_profile(_path)
check("存档能读回来（分页/点位/空格子采样都在）",
      _back["pages"][0]["slots"] == [list(s) for s in SLOTS]
      and _back["points"]["sell"] == list(P_SELL)
      and bool(_back["pages"][0]["empty"]["sig"])
      and _back["time"]["buffer"] == 1.0, json.dumps(_back["time"]))

# ---------------------------------------------------------------------------
# 2) 空格子采样：真的能分出空/不空
# ---------------------------------------------------------------------------
g0 = FakeGame()
r0 = make_runner(g0)
_empty = r0.slot_is_empty(make_profile()["pages"][0], SLOTS[0])   # 彩块
_filled = r0.slot_is_empty(make_profile()["pages"][0], (0.20, 0.60))  # 灰
check("空格子采样：有东西的格子 → 不空；空位 → 空",
      _empty is False and _filled is True,
      f"filled_slot={_empty} empty_slot={_filled}")

# ---------------------------------------------------------------------------
# 3) 正常流程（先杂货铺 → 再背包）
# ---------------------------------------------------------------------------
g = FakeGame()
r = make_runner(g, empty=[False, False, False,   # 第 1 轮：3 个都有东西
                          True, True, True])     # 第 2 轮：全空 → 停
t0 = g.t
ok = r.run()
dt = g.t - t0
taps = [a[1] for a in g.actions if a[0] == "tap"]
clicks = [a for a in g.actions if a[0] == "click"]
lefts = [a[1] for a in clicks if a[2] == "left"]
rights = [a[1] for a in clicks if a[2] == "right"]
check("正常流程：返回 True", ok is True)
check("顺序：先点杂货铺 → 再按 B 开背包",
      lefts and lefts[0] == tuple(P_SHOP)
      and taps and taps[0] == "b"
      and g.actions.index(("click", tuple(P_SHOP), "left"))
      < g.actions.index(("tap", "b")), str(g.actions[:4]))
check("正常流程：最后按 B 关背包",
      taps[-1] == "b" and taps.count("b") == 2, str(taps))
check("正常流程：点分页标签",
      tuple(P_TAB) in lefts, str(lefts[:6]))
check("正常流程：每个格子 右键 → 确定 → 售出",
      rights == [tuple(round(v, 3) for v in s) for s in SLOTS]
      and len(clicks) == 2 + len(SLOTS) * 3,
      f"clicks={len(clicks)} rights={rights}")
_seq = [a[1] for a in clicks]
check("正常流程：一个格子里的顺序是 右键格子 → 确定 → 售出",
      _seq[2:5] == [tuple(round(v, 3) for v in SLOTS[0]),
                    tuple(P_OK), tuple(P_SELL)], str(_seq[:6]))
check("正常流程：有 1 秒/步的缓冲（≥ 8s）", dt >= 8.0, f"{dt:.1f}s")

# 空格子跳过：第 1 个空 → 不右键它
g2 = FakeGame()
r2 = make_runner(g2, empty=[True, False, False, True, True, True])
r2.run()
_rights2 = [a[1] for a in g2.actions if a[0] == "click" and a[2] == "right"]
check("空格子不右键（直接跳过）",
      tuple(round(v, 3) for v in SLOTS[0]) not in _rights2
      and len(_rights2) == 2, str(_rights2))

# 一整轮没卖出 → 停止
g3 = FakeGame()
r3 = make_runner(g3, empty=True)
r3.run()
check("所有格子都空 → 一次右键都不点（这一页算清空）",
      not [a for a in g3.actions if a[0] == "click" and a[2] == "right"],
      str(g3.actions[:6]))

# empty_hits = 2：要连续两轮没卖才停
_p3 = make_profile()
_p3["pages"][0]["empty_hits"] = 2
g4 = FakeGame()
r4 = make_runner(g4, _p3, empty=[False, True, True, True, True, True])
r4.run()
_rights4 = [a for a in g4.actions if a[0] == "click" and a[2] == "right"]
check("连续 2 轮没卖出去才停（empty_hits=2）",
      len(_rights4) == 1, str(len(_rights4)))

# 一直有内容 → max_rounds 兜住
g5 = FakeGame()
r5 = make_runner(g5, make_profile(time={"max_rounds": 2, "buffer": 0.0,
                                        "page_wait": 0.0,
                                        "confirm_wait": 0.0}),
                 empty=False)
r5.run()
_rights5 = [a for a in g5.actions if a[0] == "click" and a[2] == "right"]
check("内容一直在：来回 max_rounds 轮就收手（防死循环）",
      len(_rights5) == len(SLOTS) * 2, str(len(_rights5)))

# 多分页
_two = [
    {"name": "材料", "tab_pt": list(P_TAB), "slots": [list(s) for s in SLOTS],
     "empty": _empty_spec(), "empty_hits": 1},
    {"name": "其他", "tab_pt": list(P_TAB2), "slots": [list(s) for s in SLOTS2],
     "empty": _empty_spec(), "empty_hits": 1},
]
g6 = FakeGame()
r6 = make_runner(g6, make_profile(pages=_two),
                 empty=[False, False, False, True, True, True,
                        False, False, True, True])
_ok6 = r6.run()
_lefts6 = [a[1] for a in g6.actions if a[0] == "click" and a[2] == "left"]
_rights6 = [a[1] for a in g6.actions if a[0] == "click" and a[2] == "right"]
check("多分页：先点材料页再点其他页",
      _ok6 is True and tuple(P_TAB) in _lefts6 and tuple(P_TAB2) in _lefts6
      and _lefts6.index(tuple(P_TAB)) < _lefts6.index(tuple(P_TAB2)),
      str(_lefts6[:8]))
check("多分页：两页的格子都右键了（材料 3 + 其他 2）",
      len(_rights6) == len(SLOTS) + len(SLOTS2), str(len(_rights6)))

# 右键失败 / 停止
g7 = FakeGame(right_ok=False)
check("右键失败：返回 False", make_runner(g7).run() is False)
g8 = FakeGame()
r8 = make_runner(g8)
r8.stop_event.set()
check("已停止：直接返回 False、不按键", r8.run() is False
      and not [a for a in g8.actions if a[0] == "tap"], str(g8.actions))

# ---------------------------------------------------------------------------
# 4) 多开 / trace
# ---------------------------------------------------------------------------
ga, gb = FakeGame(), FakeGame(bag_open=True)
ra = make_runner(ga, empty=[False, True, True])
rb = make_runner(gb, empty=[False, True, True])
ta = threading.Thread(target=ra.run, daemon=True)
tb = threading.Thread(target=rb.run, daemon=True)
ta.start(); tb.start(); ta.join(10); tb.join(10)
check("多开：两个窗口各自都跑完了",
      not ta.is_alive() and not tb.is_alive()
      and len([a for a in ga.actions if a[0] == "click"]) > 0
      and len([a for a in gb.actions if a[0] == "click"]) > 0)

_tr = tempfile.mkdtemp(prefix="cck_bagtrace_")
g9 = FakeGame()
r9 = make_runner(g9, trace_dir=_tr, empty=[False, True, True])
r9.run()
files = [n for n in os.listdir(_tr) if n.endswith(".jsonl")]
check("trace：写了一个 jsonl", len(files) == 1, str(files))
if files:
    recs = [json.loads(l) for l in
            open(os.path.join(_tr, files[0]), encoding="utf-8") if l.strip()]
    names = [x.get("name") for x in recs if x.get("ev") == "start"]
    check("trace：有 杂货铺/开背包/清分页/卖格子/关背包",
          {"杂货铺", "开背包", "清分页", "卖格子", "关背包"} <= set(names),
          str(names))
    check("trace：summary 是成功的",
          recs[-1].get("ev") == "summary" and recs[-1].get("ok") is True,
          str(recs[-1])[:120])

print()
if fails:
    print("FAIL:", fails)
    raise SystemExit(1)
print("PASS: 清理背包（先杂货铺→背包→分页→右键/确定/售出，空格子采样判空）自检通过")
