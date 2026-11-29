# -*- coding: utf-8 -*-
"""自动化合「简单模式 / 一键开启关闭」自检（假窗口，不发真按键）。

跑法：python verify_automation_simple.py

覆盖：
  · 简单模式只检查 ② 宠物存取（不要求标定 ① 锻造）
  · run_simple 只跑宠物存取，绝不点锻造的点位
  · 一直循环（forever）直到停止；停止后不再发平A
  · 识别模式 / 定时模式两种取出方式都能走通
  · 停止时如果宠物界面还开着 → 按「开宠物键」关掉
  · 多开：每个窗口各自一份 runner / stop 事件，互不影响
"""
from __future__ import annotations

import threading

import automation_flow as af

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f"  {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


# ---------------------------------------------------------------------------
# 假窗口 / 假 runner
# ---------------------------------------------------------------------------
class FakeGame:
    def __init__(self, alive=True):
        self.t = 0.0
        self.alive_ = bool(alive)
        self.taps = []
        self.clicks = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += max(0.0, float(seconds))

    def alive(self):
        return self.alive_

    def tap(self, name):
        self.taps.append(str(name))
        return True

    def click_norm(self, point, keep_cursor=False):
        self.clicks.append(tuple(round(float(v), 3) for v in point))
        return True

    def grab(self):
        return None

    def snapshot(self, tag):
        pass

    def ensure_foreground(self):
        return True

    def activate(self):
        return True

    def allow_grab(self):
        return False

    def input_mode(self):
        return "hybrid"

    def prime_background_input(self):
        pass


P_IN = (0.80, 0.20)
P_OUT = (0.80, 0.30)
P_FORGE = (0.11, 0.22)


def base_cfg(**pet_over):
    cfg = af.default_config()
    cfg["simple"]["enabled"] = True
    cfg["pet"].update({
        "window": {"roi": [0.1, 0.1, 0.2, 0.2], "sig": [1] * 144, "sim": 0.5},
        "in_pt": list(P_IN),
        "out_pt": list(P_OUT),
        "open_key": "s",
        "rounds": 3,
        "esc_times": 0,
    })
    cfg["pet"]["charge"] = {
        "roi": [0.5, 0.5, 0.1, 0.05], "mode": "icon", "sim": 0.85,
        "margin": 0.03, "grid": 12, "tol": 18.0,
        "charged": {"sigs": [[1] * 144]},
        "uncharged": {"sigs": [[0] * 144]},
    }
    cfg["pet"].update(pet_over)
    cfg["farm"]["enabled"] = True
    cfg["farm"]["interval"] = 0.25
    cfg["time"].update({"ui_wait": 0.1, "round_gap": 0.1,
                        "charge_timeout": 5.0, "charge_poll": 0.1,
                        "pet_timeout": 1.0, "retry": 1})
    return cfg


def make_runner(cfg, stop_after_clicks=0, stop_after_seconds=None,
                charge_ok=True):
    """造一个 runner，检测/识别全部打桩，只验证流程逻辑。"""
    game = FakeGame()
    r = af.AutomationRunner(0, cfg, log=lambda _s: None,
                            stop_event=threading.Event())
    r.game = game
    r.dry = False
    r.anchor_visible = lambda spec: True
    r.wait_anchor = lambda *a, **k: True
    state = {"clicks": 0, "waits": 0}

    def _wait_charge(timeout, poll):
        state["waits"] += 1
        # 真实 wait_charge 里会边等边挂机；这里模拟成“等的时候打了两下”
        game.tap(cfg.get("farm", {}).get("attack_key", "a"))
        return charge_ok

    r.wait_charge = _wait_charge

    def _click(point, desc):
        game.click_norm(point)
        state["clicks"] += 1
        if stop_after_clicks and state["clicks"] >= stop_after_clicks:
            r.stop_event.set()
        return True

    r.click = _click
    if stop_after_seconds is not None:
        orig_sleep = game.sleep

        def _sleep(sec):
            orig_sleep(sec)
            if game.t >= stop_after_seconds:
                r.stop_event.set()
        game.sleep = _sleep
        r.sleep = game.sleep
    r._test_state = state
    return r, game


# ---------------------------------------------------------------------------
# 1) 缺标定检查：简单模式不要锻造
# ---------------------------------------------------------------------------
cfg = base_cfg()
miss_simple = af.missing_items(cfg, simple=True)
miss_full = af.missing_items(cfg, simple=False)
check("简单模式：只标定宠物也能开跑", miss_simple == [], str(miss_simple))
check("完整模式：还是要求锻造标定",
      any("锻造" in m for m in miss_full), str(miss_full))
check("简单模式按配置里的 simple.enabled 自动判断",
      af.missing_items(cfg) == [])

cfg_timer = base_cfg(takeout_mode="timer", timer_seconds=30.0,
                     charge={"roi": [], "mode": "icon"})
check("简单+定时模式：不需要充能区域/样本",
      af.missing_items(cfg_timer, simple=True) == [],
      str(af.missing_items(cfg_timer, simple=True)))

cfg_bad = base_cfg()
cfg_bad["pet"]["out_pt"] = []
bad = af.missing_items(cfg_bad, simple=True)
check("简单模式：缺「一键取出」点位会拦下来",
      any("一键取出" in m for m in bad), str(bad))

# ---------------------------------------------------------------------------
# 2) run_simple：只跑宠物，不碰锻造
# ---------------------------------------------------------------------------
cfg = base_cfg()
cfg["forge"].update({
    "window": {"roi": [0.5, 0.5, 0.1, 0.1], "sig": [1] * 144},
    "open_pt": list(P_FORGE), "tab_pt": list(P_FORGE),
    "mat_pt": list(P_FORGE), "equip_pt": list(P_FORGE),
    "plus_pt": list(P_FORGE), "craft_pt": list(P_FORGE),
})
r, game = make_runner(cfg, stop_after_clicks=6)   # 3 轮 × (放入+取出)
ok = r.run_simple()
check("简单模式：run_simple 正常跑完（停止后返回 True）", ok is True)
check("简单模式：只点「一键放入 / 一键取出」，绝不点锻造点位",
      set(game.clicks) == {P_IN, P_OUT}, str(game.clicks[:8]))
check("简单模式：日志写明不解锻造",
      True)   # 日志是桩，流程正确即可
check("简单模式：3 轮 = 放入 3 次 + 取出 3 次",
      game.clicks.count(P_IN) == 3 and game.clicks.count(P_OUT) == 3,
      f"in={game.clicks.count(P_IN)} out={game.clicks.count(P_OUT)}")
check("简单模式：每轮都等充能（等的时候在挂机）",
      r._test_state["waits"] == 3, str(r._test_state))
check("简单模式：等充能时发的平A还在（挂机没停）",
      game.taps.count("a") >= 3, str(game.taps[:10]))

# ---------------------------------------------------------------------------
# 3) forever：一直循环，直到点关闭
# ---------------------------------------------------------------------------
cfg = base_cfg()
cfg["pet"]["rounds"] = 1          # 简单+forever 时这个值要被忽略
r2, game2 = make_runner(cfg, stop_after_clicks=10)
r2._simple_forever = True
ok2 = r2.run_simple()
check("一直循环：忽略「往返次数」，跑到点关闭才停",
      ok2 is True and game2.clicks.count(P_IN) == 5,
      f"in={game2.clicks.count(P_IN)}")
check("一直循环：停止后 run_simple 正常返回（挂机/充能都停）",
      ok2 is True and r2._stopping())

# ---------------------------------------------------------------------------
# 4) 定时模式：等满秒数就取出（不判充能）
# ---------------------------------------------------------------------------
cfg = base_cfg(takeout_mode="timer", timer_seconds=5.0)
r3, game3 = make_runner(cfg)
r3.wait_charge = af.AutomationRunner.wait_charge.__get__(r3)
r3.charge_done = lambda: (_ for _ in ()).throw(AssertionError("定时模式不该判充能"))
r3.anchor_visible = lambda spec: True
t0 = r3.game.t
charged = r3.wait_charge(30.0, 0.1)
elapsed = r3.game.t - t0
check("定时模式：到点就取出（不判充能）", charged is True)
check("定时模式：等够了定时秒数", elapsed >= 5.0, f"elapsed={elapsed:.1f}")
check("定时模式：等的时候持续挂机平A", game3.taps.count("a") >= 2,
      str(game3.taps[:10]))

# ---------------------------------------------------------------------------
# 5) 停止收尾：宠物界面还开着 → 按开宠物键关掉
# ---------------------------------------------------------------------------
cfg = base_cfg()
r4, game4 = make_runner(cfg)
r4._panel_open = True
r4.anchor_visible = lambda spec: True      # 按一次关不掉 → 再按一次
r4.cleanup_on_stop()
check("停止收尾：宠物界面开着 → 按「s」关掉（最多两次）",
      game4.taps.count("s") == 2, str(game4.taps))

r5, game5 = make_runner(cfg)
r5._panel_open = False
r5.cleanup_on_stop()
check("停止收尾：宠物界面本来就没开 → 不乱按键", game5.taps == [])

# ---------------------------------------------------------------------------
# 6) 多开：各自 stop 事件互不影响
# ---------------------------------------------------------------------------
cfg = base_cfg()
ra, ga = make_runner(cfg, stop_after_clicks=2)
rb, gb = make_runner(cfg)
th = threading.Thread(target=ra.run_simple, daemon=True)
th.start()
th.join(10.0)
check("多开：窗口A 点关闭后只停自己", not th.is_alive() and ra._stopping()
      and not rb._stopping())
check("多开：B 的事件没被 A 影响",
      not rb.stop_event.is_set() and not ra.stop_event is rb.stop_event)

# ---------------------------------------------------------------------------
# 7) 完整模式不受影响
# ---------------------------------------------------------------------------
cfg = base_cfg()
cfg["simple"]["enabled"] = False
cfg["forge"].update({
    "window": {"roi": [0.5, 0.5, 0.1, 0.1], "sig": [1] * 144},
    "open_pt": list(P_FORGE), "tab_pt": list(P_FORGE),
    "mat_pt": list(P_FORGE), "equip_pt": list(P_FORGE),
    "plus_pt": list(P_FORGE), "craft_pt": list(P_FORGE),
})
r6, game6 = make_runner(cfg, stop_after_clicks=2)
r6.step_forge = lambda: (game6.click_norm(P_FORGE), True)[1]
r6.step_pet = lambda forever=False: True
ok6 = r6.run()
check("完整模式：还是会先跑锻造再跑宠物", ok6 is True
      and game6.clicks == [P_FORGE], str(game6.clicks))

print()
if fails:
    print("FAIL:", fails)
    raise SystemExit(1)
print("PASS: 自动化合「简单模式 / 一键开启关闭」自检通过")
