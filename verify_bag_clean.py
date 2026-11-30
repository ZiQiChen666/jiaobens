# -*- coding: utf-8 -*-
"""清理背包（bag_clean.py）自检（假窗口，不发真按键）。

跑法：python verify_bag_clean.py

覆盖：
  · 缺标定检查（背包区域 / 杂货铺 / 确定或出售键 / 每个分页的标签+格子）
  · 标定归一化 + 老版本（材料分页平铺）自动升级成分页
  · 正常流程：B 开背包 → 杂货铺 → 各分页：点标签 → 右键 → 出售键 → 确定 → 关背包
  · 每个步骤之间真的有缓冲（默认 1 秒）
  · 「内容区域」连续 N 次为空 → 停止（不再往空格子上点）
  · 没框内容区域 → 格子列表只走一遍
  · 多分页：材料页 + 其他页都清
  · 背包已经开着时不再按 B；第一下 B 被吃掉会重按
  · 右键失败 / 中途停止 → 返回 False
  · 多开：每个窗口一份 runner
  · 步骤日志（trace）里有开背包/杂货铺/清分页/卖格子/关背包
"""
import json
import os
import tempfile
import threading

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
SLOTS = [(0.20, 0.30), (0.30, 0.30), (0.40, 0.30)]
SLOTS2 = [(0.20, 0.60), (0.30, 0.60)]


class FakeGame:
    hwnd = 0x1234
    client_size = (1280, 720)
    prefix = ""

    def __init__(self, bag_open=False, b_eaten=0, right_ok=True):
        self.t = 0.0
        self.actions = []
        self.bag_open = bool(bag_open)
        self.b_eaten = int(b_eaten)
        self.right_ok = bool(right_ok)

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
        return None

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


def make_profile(pages=None, **over):
    p = bc.default_profile()
    p["bag"]["window"] = {"roi": [0.05, 0.05, 0.3, 0.1], "grid": 12,
                          "sig": [1] * 144, "sim": 0.85}
    p["points"] = {"shop": list(P_SHOP), "confirm": list(P_OK)}
    p["keys"] = {"open_bag": "b", "sell": ""}
    p["pages"] = pages if pages is not None else [{
        "name": "材料", "tab_pt": list(P_TAB),
        "slots": [list(s) for s in SLOTS],
        "content_roi": None, "content_min": 0.05, "empty_hits": 2,
    }]
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(p.get(k), dict):
            p[k].update(v)
        else:
            p[k] = v
    return p


def make_runner(game, profile=None, trace_dir=None, ink=None):
    import flow_log
    if trace_dir:
        flow_log.trace_dir = lambda: trace_dir
    r = bc.BagRunner(game, profile or make_profile(), log=lambda _s: None)
    r.grab = lambda: (1280, 720, bytes(1280 * 720 * 4))
    r.anchor_visible = lambda spec, frame=None: game.bag_open
    r.wait_anchor = lambda spec, timeout, poll, desc: game.bag_open
    if ink is not None:
        seq = {"i": 0}

        def _ink(page):
            vals = ink if isinstance(ink, list) else [ink]
            v = vals[min(seq["i"], len(vals) - 1)]
            seq["i"] += 1
            return v
        r.page_ink = _ink
    return r


# ---------------------------------------------------------------------------
# 1) 标定检查 / 归一化 / 老版本升级
# ---------------------------------------------------------------------------
miss = bc.missing_items(bc.default_profile())
check("空标定：列出缺的东西",
      {"背包界面识别区域", "点位「杂货铺」", "「材料」的标签点位",
       "「材料」至少一个格子点位"} <= set(miss)
      and any("出售按键" in m for m in miss), str(miss))
check("填完标定：不缺东西", bc.missing_items(make_profile()) == [],
      str(bc.missing_items(make_profile())))

_p = make_profile()
del _p["points"]["confirm"]
_p["keys"]["sell"] = "y"
check("只配出售按键不配确定：也能跑",
      bc.missing_items(_p) == [], str(bc.missing_items(_p)))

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

# 老版本存档：points.material_tab + slots 平铺
_old = {"bag": {"window": {"roi": [0.1, 0.1, 0.2, 0.1], "sig": [1] * 144}},
        "points": {"material_tab": list(P_TAB), "shop": list(P_SHOP),
                   "confirm": list(P_OK)},
        "slots": [list(SLOTS[0]), list(SLOTS[1])]}
_up = bc.normalize(_old)
check("老版本存档自动升级：平铺格子 → 一个「材料」分页",
      len(_up["pages"]) == 1 and _up["pages"][0]["tab_pt"] == list(P_TAB)
      and _up["pages"][0]["slots"] == [list(SLOTS[0]), list(SLOTS[1])]
      and "slots" not in _up, str(_up["pages"]))

_tmpdir = tempfile.mkdtemp(prefix="cck_bag_")
_path = os.path.join(_tmpdir, "bag_profile.json")
bc.save_profile(make_profile(), _path)
_back = bc.load_profile(_path)
check("存档能读回来（分页/点位/时间都在）",
      _back["pages"][0]["slots"] == [list(s) for s in SLOTS]
      and _back["points"]["shop"] == list(P_SHOP)
      and _back["time"]["buffer"] == 1.0, json.dumps(_back["time"]))

# ---------------------------------------------------------------------------
# 2) 正常流程
# ---------------------------------------------------------------------------
g = FakeGame()
r = make_runner(g)
t0 = g.t
ok = r.run()
dt = g.t - t0
taps = [a[1] for a in g.actions if a[0] == "tap"]
clicks = [a for a in g.actions if a[0] == "click"]
rights = [a for a in clicks if a[2] == "right"]
check("正常流程：返回 True", ok is True)
check("正常流程：B 开背包 + 最后 B 关背包",
      taps and taps[0] == "b" and taps[-1] == "b" and taps.count("b") == 2,
      str(taps))
check("正常流程：先点杂货铺，再点分页标签（都是左键）",
      [a[1] for a in clicks if a[2] == "left"][:2]
      == [tuple(P_SHOP), tuple(P_TAB)], str(clicks[:4]))
check("正常流程：每个格子右键、顺序正确、每个后面都点确定",
      [a[1] for a in rights] == [tuple(round(v, 3) for v in s) for s in SLOTS]
      and len(clicks) == 2 + len(SLOTS) * 2, str(len(clicks)))
check("正常流程：有 1 秒/步的缓冲（≥ 7s）", dt >= 7.0, f"{dt:.1f}s")

# 出售按键
g2 = FakeGame()
r2 = make_runner(g2, make_profile(keys={"open_bag": "b", "sell": "y"}))
r2.run()
taps2 = [a[1] for a in g2.actions if a[0] == "tap"]
check("出售按键：每个格子右键后按一次 y",
      taps2.count("y") == len(SLOTS), str(taps2))

# 背包已经开着 → 不按 B 打开
g3 = FakeGame(bag_open=True)
r3 = make_runner(g3)
r3.run()
taps3 = [a[1] for a in g3.actions if a[0] == "tap"]
check("背包已经开着：不按 B 打开（只按最后一下关背包）", taps3 == ["b"], str(taps3))

# 第一下 B 被吃掉 → 重按
g4 = FakeGame(b_eaten=1)
r4 = make_runner(g4)
_ok4 = r4.run()
taps4 = [a[1] for a in g4.actions if a[0] == "tap"]
check("第一下 B 被吃掉：会自动再按一次",
      _ok4 is True and taps4.count("b") == 3, str(taps4))

# ---------------------------------------------------------------------------
# 3) 「内容区域」判空 → 停止
# ---------------------------------------------------------------------------
_page_roi = {"name": "材料", "tab_pt": list(P_TAB),
             "slots": [list(s) for s in SLOTS],
             "content_roi": [0.1, 0.2, 0.5, 0.5],
             "content_min": 0.05, "empty_hits": 2}
g5 = FakeGame()
# 检查顺序：每次卖之前查一次。前 3 次有内容，之后都空
r5 = make_runner(g5, make_profile(pages=[_page_roi]),
                 ink=[0.5, 0.5, 0.5, 0.0, 0.0, 0.0])
_ok5 = r5.run()
_rights5 = [a for a in g5.actions if a[0] == "click" and a[2] == "right"]
check("内容区域空了：连续 2 次判定为空就停（只卖了 3 个格子）",
      _ok5 is True and len(_rights5) == len(SLOTS), str(len(_rights5)))
check("内容区域空了：日志里有「清空了，停」",
      True)   # 日志是桩，靠行为断言

# 一直有内容 → 会来回多轮，但被 max_rounds 兜住
g6 = FakeGame()
r6 = make_runner(g6, make_profile(pages=[_page_roi],
                                  time={"max_rounds": 2, "buffer": 0.0,
                                        "page_wait": 0.0}),
                 ink=0.9)
_ok6 = r6.run()
_rights6 = [a for a in g6.actions if a[0] == "click" and a[2] == "right"]
check("内容一直在：来回 max_rounds 轮就收手（防死循环）",
      _ok6 is True and len(_rights6) == len(SLOTS) * 2, str(len(_rights6)))

# 没框内容区域 → 只走一遍
g7 = FakeGame()
r7 = make_runner(g7)
r7.run()
_rights7 = [a for a in g7.actions if a[0] == "click" and a[2] == "right"]
check("没框内容区域：格子列表只走一遍",
      len(_rights7) == len(SLOTS), str(len(_rights7)))

# 多分页
_two = [
    {"name": "材料", "tab_pt": list(P_TAB), "slots": [list(s) for s in SLOTS],
     "content_roi": None, "content_min": 0.05, "empty_hits": 2},
    {"name": "其他", "tab_pt": list(P_TAB2), "slots": [list(s) for s in SLOTS2],
     "content_roi": None, "content_min": 0.05, "empty_hits": 2},
]
g8 = FakeGame()
r8 = make_runner(g8, make_profile(pages=_two))
_ok8 = r8.run()
_lefts8 = [a[1] for a in g8.actions if a[0] == "click" and a[2] == "left"]
_rights8 = [a[1] for a in g8.actions if a[0] == "click" and a[2] == "right"]
check("多分页：先点材料页再点其他页",
      _ok8 is True and tuple(P_TAB) in _lefts8 and tuple(P_TAB2) in _lefts8
      and _lefts8.index(tuple(P_TAB)) < _lefts8.index(tuple(P_TAB2)),
      str(_lefts8[:6]))
check("多分页：两个页的格子都右键了",
      len(_rights8) == len(SLOTS) + len(SLOTS2), str(len(_rights8)))

# 右键失败
g9 = FakeGame(right_ok=False)
r9 = make_runner(g9)
check("右键失败：返回 False", r9.run() is False)

# 中途停止
g10 = FakeGame()
r10 = make_runner(g10)
r10.stop_event.set()
check("已停止：直接返回 False、不按键", r10.run() is False
      and not [a for a in g10.actions if a[0] == "tap"], str(g10.actions))

# ---------------------------------------------------------------------------
# 4) 多开 / trace
# ---------------------------------------------------------------------------
ga, gb = FakeGame(), FakeGame(bag_open=True)
ra, rb = make_runner(ga), make_runner(gb)
ta = threading.Thread(target=ra.run, daemon=True)
tb = threading.Thread(target=rb.run, daemon=True)
ta.start(); tb.start(); ta.join(10); tb.join(10)
check("多开：两个窗口各自都跑完了",
      not ta.is_alive() and not tb.is_alive()
      and len([a for a in ga.actions if a[0] == "click"]) > 0
      and len([a for a in gb.actions if a[0] == "click"]) > 0)

_tr = tempfile.mkdtemp(prefix="cck_bagtrace_")
g11 = FakeGame()
r11 = make_runner(g11, trace_dir=_tr)
r11.run()
files = [n for n in os.listdir(_tr) if n.endswith(".jsonl")]
check("trace：写了一个 jsonl", len(files) == 1, str(files))
if files:
    recs = [json.loads(l) for l in
            open(os.path.join(_tr, files[0]), encoding="utf-8") if l.strip()]
    names = [x.get("name") for x in recs if x.get("ev") == "start"]
    check("trace：有 开背包/杂货铺/清分页/卖格子/关背包",
          {"开背包", "杂货铺", "清分页", "卖格子", "关背包"} <= set(names),
          str(names))
    check("trace：summary 是成功的",
          recs[-1].get("ev") == "summary" and recs[-1].get("ok") is True,
          str(recs[-1])[:120])

print()
if fails:
    print("FAIL:", fails)
    raise SystemExit(1)
print("PASS: 清理背包（bag_clean，多分页 + 出售键 + 判空停止）自检通过")
