# -*- coding: utf-8 -*-
"""清理背包（bag_clean.py）自检（假窗口，不发真按键）。

跑法：python verify_bag_clean.py

覆盖：
  · 缺标定检查（背包区域 / 材料分页 / 杂货铺 / 确定 / 材料格子）
  · 标定归一化（点位、格子、负数/乱填的秒数）
  · 正常流程：B 开背包 → 材料分页 → 杂货铺 → 依次右键+确定 → 关背包
  · 每个步骤之间真的有缓冲（默认 1 秒）
  · 背包已经开着时不再按 B（再按会关掉）
  · 第一下 B 被吃掉会重按一次
  · 右键用的是右键（不是左键）
  · 右键失败 / 中途停止 → 返回 False，日志有原因
  · 多开：每个窗口一份 runner，互不影响
  · 步骤日志（trace）里有开背包/材料分页/杂货铺/卖材料/关背包
"""
import json
import os
import tempfile

import bag_clean as bc

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f"  {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


P_TAB = (0.10, 0.20)
P_SHOP = (0.90, 0.10)
P_OK = (0.50, 0.70)
SLOTS = [(0.20, 0.30), (0.30, 0.30), (0.40, 0.30)]


class FakeGame:
    """假窗口：按 B/点材料后背包“打开”，记录所有动作。"""

    hwnd = 0x1234
    client_size = (1280, 720)
    prefix = ""

    def __init__(self, bag_open=False, b_eaten=0, right_ok=True):
        self.t = 0.0
        self.actions = []
        self.bag_open = bool(bag_open)
        self.b_eaten = int(b_eaten)      # 前几次按 B 被吃掉
        self.right_ok = bool(right_ok)

    # 基本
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
        self.actions.append(("click", pt, "right" if str(button).startswith("right") else "left"))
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
        return bool(True)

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


def make_profile(**over):
    p = bc.default_profile()
    p["bag"]["window"] = {"roi": [0.05, 0.05, 0.3, 0.1], "grid": 12,
                          "sig": [1] * 144, "sim": 0.85}
    p["points"] = {"material_tab": list(P_TAB), "shop": list(P_SHOP),
                   "confirm": list(P_OK)}
    p["slots"] = [list(s) for s in SLOTS]
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(p.get(k), dict):
            p[k].update(v)
        else:
            p[k] = v
    return p


def make_runner(game, profile=None, trace_dir=None):
    import flow_log
    if trace_dir:
        orig = flow_log.trace_dir
        flow_log.trace_dir = lambda: trace_dir
    r = bc.BagRunner(game, profile or make_profile(), log=lambda _s: None)
    r.grab = lambda: (1280, 720, bytes(1280 * 720 * 4))
    r.anchor_visible = lambda spec, frame=None: game.bag_open
    r.wait_anchor = lambda spec, timeout, poll, desc: game.bag_open
    return r


# ---------------------------------------------------------------------------
# 1) 标定检查 / 归一化
# ---------------------------------------------------------------------------
check("空标定：列出缺的东西",
      set(bc.missing_items(bc.default_profile())) >=
      {"背包界面识别区域", "点位「材料分页」", "点位「杂货铺」",
       "点位「确定按钮」", "至少一个材料格子点位"},
      str(bc.missing_items(bc.default_profile())))
check("填完标定：不缺东西", bc.missing_items(make_profile()) == [],
      str(bc.missing_items(make_profile())))

_p = make_profile()
_p["slots"] = [[0.2, 0.3], None, [1.5, -1], "x"]
_p["time"]["buffer"] = -5
_p["time"]["slot_repeat"] = 0
_p["keys"]["open_bag"] = "  "
_n = bc.normalize(_p)
check("归一化：格子只留合法点，坐标不裁剪但保留 2 位以上精度",
      _n["slots"] == [[0.2, 0.3], [1.5, -1.0]], str(_n["slots"]))
check("归一化：负数秒数变 0、重复次数至少 1、空按键回退 b",
      _n["time"]["buffer"] == 0.0 and _n["time"]["slot_repeat"] == 1
      and _n["keys"]["open_bag"] == "b",
      f"{_n['time']} {_n['keys']}")

# 存档读写
_tmpdir = tempfile.mkdtemp(prefix="cck_bag_")
_path = os.path.join(_tmpdir, "bag_profile.json")
bc.save_profile(make_profile(), _path)
_back = bc.load_profile(_path)
check("存档能读回来（点位/格子/时间都在）",
      _back["points"]["shop"] == list(P_SHOP)
      and _back["slots"] == [list(s) for s in SLOTS]
      and _back["time"]["buffer"] == 1.0,
      json.dumps(_back["time"]))

# ---------------------------------------------------------------------------
# 2) 正常流程
# ---------------------------------------------------------------------------
g = FakeGame()
r = make_runner(g)
t0 = g.t
ok = r.run()
dt = g.t - t0
clicks = [a for a in g.actions if a[0] == "click"]
rights = [a for a in clicks if a[2] == "right"]
lefts = [a for a in clicks if a[2] == "left"]
taps = [a[1] for a in g.actions if a[0] == "tap"]
check("正常流程：返回 True", ok is True)
check("正常流程：按了 B 开背包、最后又按 B 关背包",
      taps[0] == "b" and taps[-1] == "b" and taps.count("b") == 2, str(taps))
check("正常流程：材料分页 / 杂货铺 / 确定 都是左键",
      all(a[2] == "left" for a in lefts)
      and [a[1] for a in clicks if a[2] == "left"][:2]
      == [tuple(P_TAB), tuple(P_SHOP)], str(clicks))
check("正常流程：每个材料格子是右键、顺序正确",
      [a[1] for a in rights] == [tuple(round(v, 3) for v in s) for s in SLOTS],
      str(rights))
check("正常流程：每个材料后面都点了「确定」",
      len(clicks) == 2 + len(SLOTS) * 2, str(len(clicks)))
check("正常流程：总耗时有 1 秒/步的缓冲（≥ 5s）", dt >= 5.0, f"{dt:.1f}s")

# 背包已经开着 → 不再按 B
g2 = FakeGame(bag_open=True)
r2 = make_runner(g2)
r2.run()
taps2 = [a[1] for a in g2.actions if a[0] == "tap"]
check("背包已经开着：不按 B 打开（只按最后一下关背包）",
      taps2 == ["b"], str(taps2))

# 第一下 B 被吃掉 → 重按
g3 = FakeGame(b_eaten=1)
r3 = make_runner(g3)
_ok3 = r3.run()
taps3 = [a[1] for a in g3.actions if a[0] == "tap"]
check("第一下 B 被吃掉：会自动再按一次",
      _ok3 is True and taps3.count("b") == 3, str(taps3))

# 右键失败 → 返回 False
g4 = FakeGame(right_ok=False)
r4 = make_runner(g4)
_ok4 = r4.run()
check("右键失败：返回 False，且没继续点确定",
      _ok4 is False
      and not [a for a in g4.actions if a[0] == "click" and a[2] == "left"
               and a[1] == tuple(P_OK)], str(g4.actions[-6:]))

# 中途停止
import threading
g5 = FakeGame()
r5 = make_runner(g5)
r5.stop_event.set()
_ok5 = r5.run()
check("已停止：直接返回 False、不按键", _ok5 is False
      and not [a for a in g5.actions if a[0] == "tap"], str(g5.actions))

# 重复次数
g6 = FakeGame()
r6 = make_runner(g6, make_profile(time={"slot_repeat": 2, "buffer": 0.1}))
_ok6 = r6.run()
_rights6 = [a for a in g6.actions if a[0] == "click" and a[2] == "right"]
check("每个格子右键 2 次：右键次数 = 格子数 × 2",
      _ok6 is True and len(_rights6) == len(SLOTS) * 2, str(len(_rights6)))

# 多开：两份 runner 各跑各的
ga, gb = FakeGame(), FakeGame(bag_open=True)
ra, rb = make_runner(ga), make_runner(gb)
ta = threading.Thread(target=ra.run, daemon=True)
tb = threading.Thread(target=rb.run, daemon=True)
ta.start(); tb.start(); ta.join(10); tb.join(10)
check("多开：两个窗口各自都跑完了",
      not ta.is_alive() and not tb.is_alive()
      and len([a for a in ga.actions if a[0] == "click"]) > 0
      and len([a for a in gb.actions if a[0] == "click"]) > 0)

# ---------------------------------------------------------------------------
# 3) 步骤日志（trace）
# ---------------------------------------------------------------------------
_tr = tempfile.mkdtemp(prefix="cck_bagtrace_")
g7 = FakeGame()
r7 = make_runner(g7, trace_dir=_tr)
r7.run()
import flow_log as _fl
files = [n for n in os.listdir(_tr) if n.endswith(".jsonl")]
check("trace：写了一个 jsonl", len(files) == 1, str(files))
if files:
    recs = [json.loads(l) for l in
            open(os.path.join(_tr, files[0]), encoding="utf-8")
            if l.strip()]
    names = [r.get("name") for r in recs if r.get("ev") == "start"]
    check("trace：有 开背包/材料分页/杂货铺/卖材料/关背包",
          {"开背包", "材料分页", "杂货铺", "卖材料", "关背包"} <= set(names),
          str(names))
    check("trace：summary 是成功的",
          recs[-1].get("ev") == "summary" and recs[-1].get("ok") is True,
          str(recs[-1])[:120])

print()
if fails:
    print("FAIL:", fails)
    raise SystemExit(1)
print("PASS: 清理背包（bag_clean）自检通过")
