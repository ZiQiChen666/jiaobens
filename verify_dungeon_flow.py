# -*- coding: utf-8 -*-
"""验证副本引擎 v3.13：

    点副本入口 → 盯「进入弹窗」(3s 没识别到就先盲点) → 进度条≥90% 才算进本
    → 开地图点 BOSS 点 → 识别「BOSS 身形」→ 打怪（每次平A都拾取）
    → BOSS 血条连续几次不见 = 打完 → 拾取 3 次 → 退出副本 → 缓冲

跑法：python verify_dungeon_flow.py
"""
import sys
import threading

import numpy as np

import dungeon_flow as df

# 测试里用的都是假窗口（合成画面），真跑 ONNX 没意义还慢：
# 统一给个便宜的桩，个别用例会自己再覆盖。
_REAL_HP_OCR_ = df.app.ocr_hp_from_bgra
_REAL_FAT_OCR_ = df.app.ocr_fatigue_from_bgra
df.app.ocr_hp_from_bgra = lambda data, w, h, roi: (2000, 3000, "2000/3000")
df.app.ocr_fatigue_from_bgra = lambda data, w, h, roi: (None, None, "未识别到疲劳")

W, H = 200, 120
PT_DUNGEON = (0.30, 0.55)   # 副本入口（地图1）
PT_CONFIRM = (0.50, 0.55)   # 弹窗「进入游戏」
PT_BOSS = (0.70, 0.40)      # 副本内 BOSS 点
PT_EXIT = (0.94, 0.05)
PT_EXIT_OK = (0.55, 0.68)

ROI_ENTER = [0.32, 0.20, 0.36, 0.16]     # 进入弹窗：x 64..136, y 24..43
ROI_EXIT = [0.32, 0.60, 0.36, 0.16]      # 退出弹窗：x 64..136, y 72..91
ROI_PROGRESS = [0.30, 0.50, 0.40, 0.08]  # 进度条：x 60..140, y 60..69
ROI_BOSS_BODY = [0.04, 0.30, 0.26, 0.30]  # BOSS 身形：x 8..60, y 36..72
ROI_BOSS_HP = [0.60, 0.06, 0.34, 0.06]   # BOSS 血条：x 120..188, y 7..14


def make_frame(enter_dialog=False, exit_dialog=False, progress=None,
               boss_body=False, boss_hp=False, boss_body_alt=False):
    arr = np.full((H, W, 4), 40, np.uint8)
    arr[..., 3] = 255
    if enter_dialog:
        arr[26:41, 70:130] = [60, 120, 220, 255]
    if exit_dialog:
        arr[74:89, 70:130] = [220, 90, 60, 255]
    if progress:
        filled = int(round(80 * float(progress)))
        if filled > 0:
            arr[61:69, 60:60 + filled] = [70, 230, 120, 255]
    if boss_body:
        arr[36:72, 8:60] = [180, 90, 200, 255]
    if boss_body_alt:      # 另一个角度/动作的 BOSS（第 2 张样本）
        arr[36:72, 8:60] = [200, 120, 60, 255]
        arr[40:50, 20:40] = [120, 200, 90, 255]
    if boss_hp:
        arr[7:14, 120:188] = [230, 60, 60, 255]
    return (W, H, arr.tobytes())


class FakeGame:
    def __init__(self, enter_appears=True, fill_time=2.0, fill_max=1.0,
                 body_appears=True, hp_dead_after_a=8,
                 exit_appears=True, frames_move_first=0):
        self.t = 0.0
        self.actions = []
        self.enter_appears = enter_appears
        self.fill_time = float(fill_time)
        self.fill_max = float(fill_max)
        self.body_appears = body_appears
        self.hp_dead_after_a = int(hp_dead_after_a)
        self.exit_appears = exit_appears
        self.state = {"enter": False, "exit": False, "body": False}
        self.load_start = None
        self.a_count = 0
        self.pickup_count = 0
        self.confirm_count = 0
        self.frames_move_first = int(frames_move_first)
        self.grab_count = 0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += max(0.0, float(seconds))

    def progress_value(self):
        if self.load_start is None:
            return 0.0
        if self.fill_time <= 0:
            return self.fill_max
        return min(self.fill_max, (self.t - self.load_start) / self.fill_time)

    def hp_alive(self):
        return self.a_count < self.hp_dead_after_a

    def grab(self):
        self.grab_count += 1
        if self.frames_move_first and self.grab_count <= self.frames_move_first:
            # 前几帧模拟“人在走”：画面明显不同
            return make_frame(progress=None, boss_body=(self.grab_count % 2 == 0))
        return make_frame(
            enter_dialog=self.state["enter"],
            exit_dialog=self.state["exit"],
            progress=self.progress_value(),
            boss_body=self.state["body"],
            boss_hp=self.state["body"] and self.hp_alive(),
        )

    def snapshot(self, tag):
        self.actions.append(("snap", tag))

    def click_norm(self, point):
        pt = tuple(round(float(v), 3) for v in point)
        self.actions.append(("click", pt))
        if pt == PT_DUNGEON and self.enter_appears:
            self.state["enter"] = True
        elif pt == PT_CONFIRM:
            self.state["enter"] = False
            self.confirm_count += 1
            if self.load_start is None:
                self.load_start = self.t
        elif pt == PT_BOSS and self.body_appears:
            self.state["body"] = True
        elif pt == PT_EXIT and self.exit_appears:
            self.state["exit"] = True
        elif pt == PT_EXIT_OK:
            self.state["exit"] = False
        return True

    def tap(self, name):
        self.actions.append(("tap", name))
        if name == "a":
            self.a_count += 1
        elif name == "space":
            self.pickup_count += 1
        return True


def build_profile(**over):
    enter_sig = df.signature(df.crop_norm(make_frame(enter_dialog=True), ROI_ENTER), 12)
    exit_sig = df.signature(df.crop_norm(make_frame(exit_dialog=True), ROI_EXIT), 12)
    body_sig = df.signature(df.crop_norm(make_frame(boss_body=True), ROI_BOSS_BODY), 12)
    p = df._merge(df.DEFAULT_PROFILE, {
        "action_gap": 1.0,
        "keys": {"open_map": "m", "pickup": "space"},
        "mount": {"enabled": False},
        "enter": {
            "dungeon_pt": list(PT_DUNGEON),
            "travel_wait": 1.0,
            "dialog": {"roi": ROI_ENTER, "sig": enter_sig, "grid": 12, "sim": 0.90},
            "confirm_pt": list(PT_CONFIRM),
            "dialog_timeout": 8.0,
            "blind_confirm_after": 1.0,
            "load_wait": 10.0,
            "retry": 2,
            "progress": {"roi": ROI_PROGRESS, "min_fill": 0.90,
                         "samples": 2, "interval": 0.1},
        },
        "farm": {
            "boss_pt": list(PT_BOSS),
            "travel_wait": 1.0,
            "seconds": 60.0,
            "interval_ms": 100,
            "use_skills": True,
            "skill1_every": 12.0,
            "skill2_every": 6.0,
            "hp_roi": [0.02, 0.02, 0.10, 0.04],
            "hp_threshold": 1600,
            "hp_check_every": 2.0,
            "potion_keys": ["q", "w"],
            "potion_every": 6.0,
            "pickup_every": 8.0,
            "pickup_on_a": True,
            "pickup_times": 3,
            "boss_retry": 2,
            "boss_present": {"roi": ROI_BOSS_BODY, "sig": body_sig,
                             "grid": 12, "sim": 0.88},
            "boss_hp": {"roi": ROI_BOSS_HP, "mode": "bright",
                        "min_fill": 0.15, "miss": 2},
        },
        "exit": {
            "exit_pt": list(PT_EXIT),
            "confirm_pt": list(PT_EXIT_OK),
            "dialog": {"roi": ROI_EXIT, "sig": exit_sig, "grid": 12, "sim": 0.90},
            "dialog_timeout": 3.0,
            "retry": 2,
            "exit_wait": 0.5,
            "confirm_wait": 0.5,
            "settle": 2.0,
        },
        "fatigue": {"enabled": False, "threshold": 800,
                    "pt": [0.10, 0.90], "roi": [0.4, 0.05, 0.2, 0.05]},
        "loop": {"boss_seconds": 60.0, "fatigue_every": 0,
                 "default_action": "boss"},
        "detect": {"poll": 0.3, "click_retry": False},
        "retry": {"rounds": 1, "gap": 1.0, "max_fail": 2},
    })
    return df._merge(p, over)


fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def clicks_near(actions, pt, radius=0.05):
    """地图点微调后，点击会落在标记点周围；用半径判断而不是精确相等。"""
    return [a[1] for a in actions if a[0] == "click"
            and abs(a[1][0] - pt[0]) <= radius
            and abs(a[1][1] - pt[1]) <= radius]


# ---- 1) 弹窗立刻识别 → 立刻进本 --------------------------------------
game = FakeGame(fill_time=2.0)
logs = []
r = df.DungeonRunner(game, build_profile(), log=logs.append)
ok = r.enter_dungeon()
check("弹窗识别到 → 进本成功", ok is True)
check("进本很快（没傻等）", game.t < 12.0, f"t={game.t:.1f}")
check("日志有进度条百分比", any("进度条" in l for l in logs), str(logs[-5:]))
check("动作之间有缓冲", any("缓冲" in l for l in logs), str(logs[-5:]))
check("不再有“打怪点”这一步",
      not any("打怪点" in l for l in logs), str([l for l in logs if "打怪点" in l][:3]))

# ---- 2) 弹窗识别不到 → 1s 后盲点确认 → 进度条验证 ---------------------
p2 = build_profile()
p2["enter"]["dialog"] = {"roi": ROI_ENTER, "sig": [9.0] * 144, "grid": 12, "sim": 0.99}
p2["enter"]["blind_confirm_after"] = 1.0
game2 = FakeGame(fill_time=2.0)
logs2 = []
r2 = df.DungeonRunner(game2, p2, log=logs2.append)
ok2 = r2.enter_dungeon()
check("识别不到弹窗也会早点盲点（不阻塞 24s）", ok2 is True and game2.t < 12.0,
      f"ok={ok2} t={game2.t:.1f}")
check("日志说明是“先盲点一次”", any("先盲点一次" in l for l in logs2), str(logs2[-5:]))
check("盲点后进度条验证通过", any("进度条" in l and "≥" in l for l in logs2),
      str(logs2[-4:]))

# ---- 3) 进度条不满 90% → 判没进副本 → 重新寻路 ------------------------
game3 = FakeGame(fill_time=100.0, fill_max=0.5)
logs3 = []
r3 = df.DungeonRunner(game3, build_profile(enter={"retry": 2, "load_wait": 4.0}),
                      log=logs3.append)
ok3 = r3.enter_dungeon()
check("进度条只有一半 → 不算进本", ok3 is False)
check("进度条不到 → 重新寻路（副本入口 2 次）",
      len(clicks_near(game3.actions, PT_DUNGEON)) == 2,
      str(clicks_near(game3.actions, PT_DUNGEON)))

# ---- 4) BOSS 身形：没识别到就重新寻路 --------------------------------
game4 = FakeGame(body_appears=False)
logs4 = []
r4 = df.DungeonRunner(game4, build_profile(), log=logs4.append)
ok4 = r4.goto_boss_point()
check("没识别到 BOSS 身形 → 重新寻路（BOSS 点 2 次）",
      len(clicks_near(game4.actions, PT_BOSS)) == 2,
      str(clicks_near(game4.actions, PT_BOSS)))
check("始终没身形 → 判定失败", ok4 is False)
check("日志写“BOSS 身形”", any("BOSS 身形" in l for l in logs4), str(logs4[-4:]))

game5 = FakeGame()
r5 = df.DungeonRunner(game5, build_profile(), log=lambda _s: None)
check("识别到 BOSS 身形 → 可以打", r5.goto_boss_point() is True)

# ---- 5) 血条消失不再判死（只认疲劳差值）；每次平A都拾取 --------------
p6 = build_profile()
p6["loop"] = dict(p6["loop"], boss_seconds=3.0,
                  fatigue_delta_enabled=False)
game6 = FakeGame(hp_dead_after_a=8)
game6.state["body"] = True      # 血条/图标消失也不应该提前退出
logs6 = []
r6 = df.DungeonRunner(game6, p6, log=logs6.append)
r6.hp_now = lambda: 5000
ok6 = r6.fight_until_finish()
check("血条消失不再判死：打满上限才停", ok6 is True and game6.t >= 3.0,
      f"t={game6.t:.1f} logs={logs6[-2:]}")
check("不再用血量图标判死（日志是打怪到上限）",
      any("打怪到上限" in l for l in logs6)
      and not any("判定打完" in l for l in logs6), str(logs6[-3:]))
check("每次平A都拾取", game6.pickup_count >= game6.a_count - 1,
      f"a={game6.a_count} pickup={game6.pickup_count}")

# ---- 5b) 地图提示「该位置无法到达」→ 换附近点重点，不站在原地 ----


class UnreachableGame(FakeGame):
    """点地图后画面不动 + OCR 读到「该位置无法到达」（复刻 21:23 现场）。

    只让第 3 次微调点生效（前两次都走不过去）。
    """

    def __init__(self, ok_index=3, unreachable=True):
        super().__init__()
        self.ok_index = int(ok_index)
        self.unreachable = bool(unreachable)
        self.click_count = 0

    def click_norm(self, point):
        pt = tuple(round(float(v), 3) for v in point)
        # 微调点离 PT_BOSS 不到 0.03 都算“点 BOSS 点”
        if (abs(pt[0] - PT_BOSS[0]) <= 0.03
                and abs(pt[1] - PT_BOSS[1]) <= 0.03):
            self.click_count += 1
            if self.click_count < self.ok_index:
                return True          # 点出去了，但角色走不过去
            self.state["body"] = True
            return True
        return super().click_norm(point)


# 诊断现在走 ocr_map_text（只读地图面板区域，不再整屏）
_real_full = df.DungeonRunner.ocr_map_text


def _fake_full(self, frame=None):
    return "该位置无法到达 2星痕旧梦 赤砂荒原" if self.game.unreachable else ""


df.DungeonRunner.ocr_map_text = _fake_full
try:
    p_un = build_profile()
    p_un["farm"]["travel_wait"] = 1.0
    g_un = UnreachableGame(ok_index=3)
    logs_un = []
    r_un = df.DungeonRunner(g_un, p_un, log=logs_un.append)
    ok_un = r_un._goto(PT_BOSS, 1.0, "BOSS 点")
    check("地图提示「该位置无法到达」→ 自动换附近点重点（点到第 3 次才走）",
          ok_un is True and g_un.click_count == 3, str(g_un.click_count))
    check("日志写清「该位置无法到达 → 换附近点重点」",
          any("无法到达" in l for l in logs_un),
          str([l for l in logs_un if "无法到达" in l][:2]))
    check("重点时会打微调日志",
          any("微调重点" in l for l in logs_un),
          str([l for l in logs_un if "微调" in l][:2]))

    # 只是画面没变（OCR 没认出无法到达）→ 不原地乱点，交给外层重试
    g_un2 = UnreachableGame(ok_index=99, unreachable=False)
    logs_un2 = []
    r_un2 = df.DungeonRunner(g_un2, p_un, log=logs_un2.append)
    r_un2._goto(PT_BOSS, 1.0, "BOSS 点")
    check("只是画面没变（无硬证据）→ 不重试点，直接返回",
          g_un2.click_count == 1, str(g_un2.click_count))
finally:
    df.DungeonRunner.ocr_map_text = _real_full

# ---- 5g) OCR 只读框选区域，不整屏（省 CPU/内存）--------------------
def _ocr_probe(profile):
    """跑一次 ocr_map_text，返回实际传给 OCR 的像素 rect。"""
    got = {}

    def _fake_ocr(data, w, h, rect):
        got["rect"] = tuple(int(v) for v in rect)
        got["size"] = (int(w), int(h))
        return "当前位置 传送门"

    _orig = df.app.ocr_text_from_bgra
    df.app.ocr_text_from_bgra = _fake_ocr
    try:
        g = FakeGame()
        r = df.DungeonRunner(g, profile, log=lambda _s: None)
        r.ocr_map_text()
    finally:
        df.app.ocr_text_from_bgra = _orig
    return got


_p_roi = build_profile()
_p_roi["enter"]["dungeon_pt"] = list(PT_DUNGEON)
_p_roi["farm"]["boss_pt"] = list(PT_BOSS)
_probe = _ocr_probe(_p_roi)
_rect = _probe.get("rect")
_size = _probe.get("size") or (W, H)
_full_area = _size[0] * _size[1]
_roi_area = (_rect[2] * _rect[3]) if _rect else 0
check("地图 OCR 只读面板区域（不再整屏）",
      bool(_rect) and _roi_area < _full_area,
      f"rect={_rect} size={_size}")
check(f"地图 OCR 区域面积 < 50% 屏（实测 {_roi_area / _full_area * 100:.0f}%）",
      bool(_rect) and _roi_area < _full_area * 0.5,
      f"{_roi_area / _full_area * 100:.0f}%")
check("地图面板区域覆盖「当前位置/传送门」那一片（x 0.4~0.8 / y 0.1~0.5）",
      bool(_rect) and _rect[0] <= _size[0] * 0.45
      and _rect[0] + _rect[2] >= _size[0] * 0.75
      and _rect[1] <= _size[1] * 0.15
      and _rect[1] + _rect[3] >= _size[1] * 0.45,
      f"rect={_rect}")

# 设置菜单兜底也不能整屏：只读疲劳/弹窗/血量这些已框选区域
_p_cfg = build_profile()
_p_cfg["fatigue"] = {"enabled": True, "pt": [0.1, 0.9],
                     "roi": [0.876281, 0.927083, 0.116398, 0.058594]}
_p_cfg["enter"]["dialog"] = {"roi": ROI_ENTER}
_p_cfg["exit"]["dialog"] = {"roi": ROI_EXIT}
_p_cfg["farm"]["hp_roi"] = [0.02, 0.02, 0.10, 0.04]
_rects_seen = []


def _fake_ocr2(data, w, h, rect):
    _rects_seen.append(tuple(int(v) for v in rect))
    return "设置"


_orig2 = df.app.ocr_text_from_bgra
df.app.ocr_text_from_bgra = _fake_ocr2
try:
    _g2 = FakeGame()
    _g2.client_size = (W, H)
    _r2 = df.DungeonRunner(_g2, _p_cfg, log=lambda _s: None)
    _r2.settings_text_evidence()
finally:
    df.app.ocr_text_from_bgra = _orig2
_big = [r for r in _rects_seen if r[2] >= W and r[3] >= H]
check("设置菜单兜底也不整屏 OCR（只读已框选区域）",
      bool(_rects_seen) and not _big,
      f"rects={_rects_seen}")

# ---- 5h) 副本流程也分批：名额满 → 在打怪点后台挂机（不进本）----------
import boss_batch

_p_batch = build_profile()
_p_batch["loop"] = dict(_p_batch["loop"], boss_batch_size=2,
                        boss_batch_poll=5.0, boss_batch_lease=900.0)
boss_batch.release_all()
try:
    # ① 名额满（2 个），第 3 个窗口拿不到 → 只在原地挂机，不进本
    boss_batch.acquire(0xA1, limit=2)
    boss_batch.acquire(0xA2, limit=2)
    g_bw = FakeGame()
    logs_bw = []
    r_bw = df.DungeonRunner(g_bw, _p_batch, log=logs_bw.append)
    r_bw.game.hwnd = 0xA3
    _farm_calls = {"n": 0}

    def _fake_combat(sec, **_kw):
        _farm_calls["n"] += 1
        if _farm_calls["n"] >= 2:
            r_bw.stopped = True
    r_bw.combat = _fake_combat
    _got = r_bw.wait_boss_slot()
    check("副本流程分批：名额满 → 拿不到名额（先在原地/打怪点挂机）",
          _got is False and _farm_calls["n"] >= 2,
          f"got={_got} combat={_farm_calls['n']}")
    check("副本流程分批：日志写明「先在打怪点后台挂机」",
          any("先在打怪点后台挂机" in l for l in logs_bw),
          str([l for l in logs_bw if "分批" in l][:2]))

    # ② 名额空出来 → 拿到名额
    boss_batch.release(0xA1)
    g_ok = FakeGame()
    r_ok = df.DungeonRunner(g_ok, _p_batch, log=lambda _s: None)
    r_ok.game.hwnd = 0xA3
    _ok_slot = r_ok.wait_boss_slot()
    check("副本流程分批：名额空出来 → 拿到名额可以进本",
          _ok_slot is True, str(_ok_slot))
    r_ok.release_boss_slot()
    check("副本流程分批：release 后名额被释放（不会一直占着）",
          boss_batch.active_count() == 1, str(boss_batch.active_count()))

    # ③ boss_round 抛异常也要归还名额（用假 game 让它提前失败）
    boss_batch.release_all()
    g_ex = FakeGame()
    r_ex = df.DungeonRunner(g_ex, _p_batch, log=lambda _s: None)
    r_ex.game.hwnd = 0xA4

    def _boom(self, seconds=None):
        raise RuntimeError("模拟崩溃")
    _real_inner = df.DungeonRunner._boss_round_inner
    df.DungeonRunner._boss_round_inner = _boom
    try:
        try:
            r_ex.boss_round()
        except RuntimeError:
            pass
    finally:
        df.DungeonRunner._boss_round_inner = _real_inner
    check("副本流程分批：boss_round 崩溃也会归还名额",
          boss_batch.active_count() == 0, str(boss_batch.active_count()))

    # ④ 0 = 不限制
    _p_free = build_profile()
    _p_free["loop"] = dict(_p_free["loop"], boss_batch_size=0)
    boss_batch.release_all()
    g_fr = FakeGame()
    r_fr = df.DungeonRunner(g_fr, _p_free, log=lambda _s: None)
    check("副本流程分批：填 0 = 不限制（直接进本）",
          r_fr.wait_boss_slot() is True, "")
finally:
    boss_batch.release_all()

# ---- 5i) 副本次数：游戏显示「已参与/总次数」+ 红字 ---------------
def _limit_runner(text, red=0.0, roi=[0.8, 0.1, 0.15, 0.06], extra=None):
    p = build_profile()
    p["enter"]["limit_roi"] = list(roi)
    if extra:
        p["enter"].update(extra)
    g = FakeGame()
    r = df.DungeonRunner(g, p, log=lambda _s: None)
    # 直接喂 OCR 文字 + 红字占比（不跑真 OCR）
    r.limit_stats = lambda: {"text": text, "red": float(red), "stroke": 30}
    return r


for _txt, _red, _want, _name in (
    ("今日参与次数：0/50", 0.0, False, "0/50（已用0，还剩50）→ 能进"),
    ("今日参与次数：49/50", 0.0, False, "49/50（还剩1）→ 能进"),
    ("今日参与次数：50/50", 0.0, True, "★ 50/50（剩0）→ 不能进"),
    ("今日参与次数：50/50", 35.0, True, "★ 50/50 + 红字35% → 不能进"),
    ("", 40.0, True, "没读到字但标红 → 不能进"),
    ("", 5.0, False, "没读到字也不红 → 当作能进"),
    ("明月", 40.0, True, "认不出次数但标红 → 不能进"),
    ("明月", 5.0, False, "认不出次数也不红 → 当作能进"),
    ("剩余 0 次", 0.0, True, "「剩余 0 次」→ 不能进"),
    ("剩余 3 次", 0.0, False, "「剩余 3 次」→ 能进"),
    ("今日次数已达上限", 0.0, True, "关键字「已达上限」→ 不能进"),
):
    _r = _limit_runner(_txt, _red)
    check(f"副本次数：{_name}", _r.limit_reached() is _want,
          f"text={_txt!r} red={_red}")

# 老存档没 limit_red_ratio 也有默认 25%
_r_old = _limit_runner("", 40.0, extra={"limit_red_ratio": None})
check("副本次数：limit_red_ratio 缺省时默认 25%（红字 40% 仍能判出）",
      _r_old.limit_reached() is True, "")

# 阈值可调：把阈值提到 50% 后，35% 的红字就不算“用完”
_r_th = _limit_runner("今日参与次数：50/50", 35.0,
                      extra={"limit_red_ratio": 90.0})
check("副本次数：红字阈值可调（50/50 数字仍然判出用完）",
      _r_th.limit_reached() is True, "")

# 没框 limit_roi → 永远不判定用完
_p_nolimit = build_profile()
_p_nolimit["enter"]["limit_roi"] = None
_r_nolimit = df.DungeonRunner(FakeGame(), _p_nolimit, log=lambda _s: None)
check("副本次数：没框区域 → 不检测（永远算能进）",
      _r_nolimit.limit_reached() is False, "")

# 次数用完 → enter_dungeon 直接失败，并置标记
_p_lim2 = build_profile()
_p_lim2["enter"]["limit_roi"] = [0.8, 0.1, 0.15, 0.06]
_g_lim = FakeGame()
_r_lim = df.DungeonRunner(_g_lim, _p_lim2, log=lambda _s: None)
_r_lim.limit_stats = lambda: {"text": "今日参与次数：50/50",
                              "red": 35.4, "stroke": 1024}
_ok_lim = _r_lim.enter_dungeon()
check("副本次数 50/50：不进本（enter_dungeon 返回 False）",
      _ok_lim is False, str(_ok_lim))
check("副本次数 50/50：置 limit_reached_flag（UI 据此转跨图）",
      _r_lim.limit_reached_flag is True, str(_r_lim.limit_reached_flag))

# 0/50 → 照常进本（不能误拦）
_p_lim3 = build_profile()
_p_lim3["enter"]["limit_roi"] = [0.8, 0.1, 0.15, 0.06]
_g_lim3 = FakeGame()
_r_lim3 = df.DungeonRunner(_g_lim3, _p_lim3, log=lambda _s: None)
_r_lim3.limit_stats = lambda: {"text": "今日参与次数：0/50",
                               "red": 0.0, "stroke": 40}
check("副本次数 0/50：照常进本（不会误拦）",
      _r_lim3.enter_dungeon() is True
      and _r_lim3.limit_reached_flag is False,
      f"flag={_r_lim3.limit_reached_flag}")

# ---- 5j) 连续失败：进本失败算“可重试”，不会把程序停掉 ------------
_p_retry = build_profile()
_p_retry["retry"] = {"rounds": 0, "gap": 0.0, "max_fail": 2}
_g_r = FakeGame()
_logs_r = []
_r_r = df.DungeonRunner(_g_r, _p_retry, log=_logs_r.append)
# 直接模拟「每轮都因进本失败（可重试）而失败」
_r_r.run_round = lambda seconds=None: _r_r._failed("进副本失败", retryable=True)
_r_r.run(rounds=6)
check("连续失败：进本失败属“可重试” → 不会 2 次就停掉整个程序",
      not any("连续失败" in l and "已停止" in l for l in _logs_r),
      str([l for l in _logs_r if "停止" in l][:2]))
check("连续失败：可重试时会写明「这一轮失败可重试」",
      any("可重试" in l for l in _logs_r),
      str([l for l in _logs_r if "重试" in l][:2]))

# ---- 5k) 等名额时必须先走回打怪点（不能停在原地）------------------
import boss_batch
boss_batch.release_all()
_p_wait = build_profile()
_p_wait["loop"] = dict(_p_wait["loop"], boss_batch_size=1,
                       boss_batch_poll=5.0, boss_batch_lease=900.0)
_p_wait["farm"] = dict(_p_wait["farm"], farm_pt=[0.5, 0.6], travel_wait=10.0)
boss_batch.acquire(0xB1, limit=1)
try:
    _g_w = FakeGame()
    _r_w = df.DungeonRunner(_g_w, _p_wait, log=lambda _s: None)
    _r_w.game.hwnd = 0xB2
    _goto_calls = []
    _combat_calls = []

    def _fake_goto(point, wait, desc, **kw):
        _goto_calls.append(desc)
        if len(_combat_calls) >= 1:      # 走到打怪点挂一轮后就停
            _r_w.stopped = True
        return True

    def _fake_combat(sec, **kw):
        _combat_calls.append(kw.get("desc"))
        if len(_combat_calls) >= 2:
            _r_w.stopped = True
    _r_w._goto = _fake_goto
    _r_w.combat = _fake_combat
    _got_w = _r_w.wait_boss_slot()
    check("等名额：先走回打怪点（不会停在原地）",
          any("打怪点" in str(d) for d in _goto_calls),
          f"goto={_goto_calls}")
    check("等名额：走回之后再在打怪点挂机",
          any("打怪点" in str(d) for d in _combat_calls),
          f"combat={_combat_calls}")
finally:
    boss_batch.release_all()

# ---- 6) 没框血条 → 按时间上限停 --------------------------------------
p7 = build_profile()
p7["farm"]["boss_hp"] = {"roi": None, "min_fill": 0.15, "miss": 3}
p7["farm"]["boss_present"] = {"roi": None}   # 血条/身形都没框 → 只能按时间停
p7["loop"] = dict(p7["loop"], boss_seconds=3.0)
game7 = FakeGame()
logs7 = []
r7 = df.DungeonRunner(game7, p7, log=logs7.append)
r7.hp_now = lambda: 5000
r7.fight_until_finish()
check("没框血条 → 按时间停（3s）", 3.0 <= game7.t <= 6.0, f"t={game7.t:.1f}")

# ---- 7) 一整轮：点序 + 打完拾取 3 次 + 退出 --------------------------
game8 = FakeGame(fill_time=2.0, hp_dead_after_a=6)
logs8 = []
r8 = df.DungeonRunner(game8, build_profile(), log=logs8.append)
r8.hp_now = lambda: 5000
ok8 = r8.run_round()
clicks8 = [a[1] for a in game8.actions if a[0] == "click"]
check("一轮跑完成功", ok8 is True)
check("点序：副本入口→进入→BOSS点→退出→确认",
      clicks8.index(PT_DUNGEON) < clicks8.index(PT_CONFIRM)
      < clicks8.index(PT_BOSS) < clicks8.index(PT_EXIT)
      < clicks8.index(PT_EXIT_OK), str(clicks8))
check("打完又拾取了 3 次",
      game8.pickup_count >= game8.a_count + 3 - 1, str(game8.pickup_count))
check("有“打完再拾取”日志", any("打完再拾取" in l for l in logs8), str(logs8[-4:]))

# ---- 7b) 识别优化：旧标定的严格阈值会被自动放宽 --------------------
_old_profile = df._merge(df.DEFAULT_PROFILE, {
    "enter": {"dialog": {"roi": [0.1, 0.1, 0.2, 0.1], "sig": [1.0] * 144,
                         "grid": 12, "sim": 0.90}},
    "farm": {"boss_present": {"roi": [0.2, 0.2, 0.2, 0.2], "sig": [1.0] * 144,
                              "grid": 12, "sim": 0.90}},
})
_norm = df._normalize_profile(_old_profile)
check("旧标定的弹窗阈值被放宽到 0.80",
      abs(float(_norm["enter"]["dialog"]["sim"]) - 0.80) < 1e-6,
      str(_norm["enter"]["dialog"]["sim"]))
check("弹窗补上了宽松阈值/占比阈值",
      "sim_loose" in _norm["enter"]["dialog"]
      and "ink_min" in _norm["enter"]["dialog"])
check("BOSS 身形补上滑动搜索参数",
      float(_norm["farm"]["boss_present"].get("search", 1.0)) >= 1.6
      and float(_norm["farm"]["boss_present"].get("tol", 18)) >= 30)

# BOSS 身形：小范围晃动/带特效也能命中；没 BOSS 不误判
_body_spec = {"roi": ROI_BOSS_BODY, "grid": 12,
              "sig": df.signature(df.crop_norm(make_frame(boss_body=True), ROI_BOSS_BODY), 12),
              "sim": 0.60, "search": 1.6, "tol": 30.0}


class _G:
    def __init__(self, frame):
        self.frame = frame
    def grab(self):
        return self.frame
    def now(self):
        return 0.0


_r = df.DungeonRunner(_G(make_frame(boss_body=True)), build_profile(), log=lambda _s: None)
check("BOSS 身形：原位能命中", _r.anchor_visible(_body_spec, make_frame(boss_body=True)))
_r.game = _G(make_frame())
check("BOSS 身形：没 BOSS 不误判",
      not _r.anchor_visible(_body_spec, make_frame()))

# ---- 7c) 边跑边看：弹窗/身形在“路上”出现也要立刻命中 ----------------
# (a) 弹窗在寻路的第 2 秒就出现 → 不应该等满 travel_wait(10s)
p_edge = build_profile(enter={"travel_wait": 10.0, "dialog_timeout": 10.0})
game_edge = FakeGame(fill_time=1.0)
logs_edge = []
r_edge = df.DungeonRunner(game_edge, p_edge, log=logs_edge.append)
ok_edge = r_edge.enter_dungeon()
check("弹窗在路上出现 → 立刻进本（不等满寻路 10s）",
      ok_edge is True and game_edge.t < 12.0, f"t={game_edge.t:.1f}")

# (b) BOSS 身形在路上出现 → 立刻开打（不等满 travel_wait 10s）
p_boss = build_profile(farm={"travel_wait": 10.0})
game_boss = FakeGame()
logs_boss = []
r_boss = df.DungeonRunner(game_boss, p_boss, log=logs_boss.append)
ok_boss = r_boss.goto_boss_point()
check("BOSS 身形在路上出现 → 立刻确认",
      ok_boss is True and game_boss.t < 5.0, f"t={game_boss.t:.1f}")
check("寻路日志改成“边走边看”",
      any("边走边看" in l for l in logs_boss), str(logs_boss[:3]))

# ---- 7d) 多张样本：任一张像就算命中 --------------------------------
p_multi = build_profile()
_spec = p_multi["farm"]["boss_present"]
_spec["sigs"] = [
    _spec["sig"],
    df.signature(df.crop_norm(make_frame(boss_body_alt=True), ROI_BOSS_BODY), 12),
]
game_m = FakeGame()
r_m = df.DungeonRunner(game_m, p_multi, log=lambda _s: None)


class _G2:
    def __init__(self, frame):
        self.frame = frame
    def grab(self):
        return self.frame
    def now(self):
        return 0.0


ALT_FRAME = make_frame(boss_body=False, boss_body_alt=True)
_sim, _ink = r_m.anchor_metrics(_spec, ALT_FRAME)
check("多张样本：第 2 张样本也能命中", _sim >= 0.60, f"相似度 {_sim:.2f}")

# ---- 7e) 走路时不动识别，停下才识别 --------------------------------
p_still = build_profile()
p_still["farm"]["boss_present"]["still_seconds"] = 0.4
p_still["farm"]["boss_present"]["still_timeout"] = 3.0
game_still = FakeGame(frames_move_first=6)   # 前 6 帧画面在动
logs_still = []
r_still = df.DungeonRunner(game_still, p_still, log=logs_still.append)
game_still.state["body"] = False
ok_still = r_still.wait_scene_still(0.4, 3.0, 0.015)
check("画面在动时会一直等", any("画面已静止" in l for l in logs_still)
      or any("还在动" in l for l in logs_still), str(logs_still[-3:]))

# ---- 7f) 挂机 ↔ 打BOSS 联动（按疲劳滞回切换）------------------------
p_link = build_profile()
p_link["loop"] = dict(p_link["loop"], link_fatigue=True,
                      fatigue_every=0.5, default_action="farm")
p_link["fatigue"] = {"enabled": True, "threshold": 600,
                     "pt": [0.1, 0.9], "roi": [0.4, 0.05, 0.2, 0.05]}
p_link["farm"]["farm_pt"] = [0.20, 0.30]
_seq = {"values": [800, 800, -700, -700, 700, 700, -700, -700], "i": 0}


def _next_fatigue(**_kw):
    vals = _seq["values"]
    v = vals[min(_seq["i"], len(vals) - 1)]
    _seq["i"] += 1
    return v, 1000, ""


game_link = FakeGame(fill_time=1.0, hp_dead_after_a=5)
logs_link = []
r_link = df.DungeonRunner(game_link, p_link, log=logs_link.append)
r_link.hp_now = lambda: 5000
r_link.fatigue_check = _next_fatigue

# 第 1 轮：疲劳 800 > +600 → 应该去「打怪点」挂机
ok_farm = r_link.run_round()
clicks_link = [a[1] for a in game_link.actions if a[0] == "click"]
check("疲劳 >+600 → 去打了打怪点", (0.20, 0.30) in clicks_link, str(clicks_link[:4]))
check("挂机中疲劳降到 -阈值 → 自动切去打BOSS",
      r_link._mode == "boss", str(r_link._mode))
check("挂机没去副本入口", PT_DUNGEON not in clicks_link)

# 第 2 轮：疲劳 -700 < -600 → 应该切去打 BOSS
_seq["i"] = 2
game_link.actions.clear()
ok_boss = r_link.run_round()
clicks2 = [a[1] for a in game_link.actions if a[0] == "click"]
check("疲劳 < -600 → 切去打 BOSS", r_link._mode == "boss", str(r_link._mode))
check("切过去后真的进副本了", PT_DUNGEON in clicks2, str(clicks2[:5]))
check("日志有“切到打BOSS”", any("切到打BOSS" in l for l in logs_link),
      str([l for l in logs_link if "切到" in l][-2:]))

# 第 3 轮：疲劳 700 > +600 → 切回挂机
_seq["i"] = 4
game_link.actions.clear()
r_link.run_round()
clicks3 = [a[1] for a in game_link.actions if a[0] == "click"]
check("疲劳 >+600 → 切回打怪点", (0.20, 0.30) in clicks3, str(clicks3[:4]))

# 关闭联动 → 永远走 BOSS
p_nolink = build_profile()
p_nolink["loop"] = dict(p_nolink["loop"], link_fatigue=False)
g_nolink = FakeGame(fill_time=1.0, hp_dead_after_a=5)
r_nolink = df.DungeonRunner(g_nolink, p_nolink, log=lambda _s: None)
r_nolink.hp_now = lambda: 5000
r_nolink.fatigue_check = lambda **_kw: (900, 1000, "")
r_nolink.run_round()
check("关掉联动 → 直接走 BOSS 流程",
      PT_DUNGEON in [a[1] for a in g_nolink.actions if a[0] == "click"])

# ---- 7g) 自动喝药：低于阈值按 Q/W/E，每 6 秒一次，血够了就停 -------
p_pot = build_profile()
p_pot["farm"]["potion_keys"] = ["q", "w", "e"]
p_pot["farm"]["potion_every"] = 6.0
p_pot["farm"]["hp_threshold"] = 1600
p_pot["loop"] = dict(p_pot["loop"], boss_seconds=20.0)
g_pot = FakeGame(hp_dead_after_a=100000)   # 让战斗持续满 20 秒
g_pot.state["body"] = True                  # 站在 BOSS 面前（血条在）
logs_pot = []
r_pot = df.DungeonRunner(g_pot, p_pot, log=logs_pot.append)
r_pot.hp_now = lambda: 900          # 一直低于阈值
r_pot.fight_until_finish()
taps_pot = [a[1] for a in g_pot.actions if a[0] == "tap"]
check("血量低于阈值 → 按 Q/W/E", all(k in taps_pot for k in "qwe"),
      str(taps_pot[:12]))
_med = [t for t in taps_pot if t in ("q", "w", "e")]
check("Q/W/E 是依次按的（q,w,e,q,w,e…）",
      _med[:6] == ["q", "w", "e", "q", "w", "e"], str(_med[:8]))
q_times = taps_pot.count("q")
check("20 秒内大概按了 3 次 Q（6 秒一次）", 2 <= q_times <= 4, f"Q×{q_times}")
check("日志写了「喝药…每 6s 一次」",
      any("喝药" in l and "6s" in l for l in logs_pot),
      str([l for l in logs_pot if "喝药" in l][:2]))

g_pot2 = FakeGame(hp_dead_after_a=100000)
g_pot2.state["body"] = True
r_pot2 = df.DungeonRunner(g_pot2, p_pot, log=lambda _s: None)
r_pot2.hp_now = lambda: 9000        # 血量充足
r_pot2.fight_until_finish()
check("血量充足 → 不喝药",
      not any(a[1] in ("q", "w", "e") for a in g_pot2.actions if a[0] == "tap"))

# 血从低回到阈值以上 → 停止喝药
p_rec = build_profile()
p_rec["farm"].update({"potion_keys": ["q", "w", "e"], "potion_every": 6.0,
                      "hp_threshold": 1600, "hp_check_every": 2.0})
g_rec = FakeGame()
r_rec = df.DungeonRunner(g_rec, p_rec, log=lambda _s: None)
_hp_seq = [900] * 5 + [5000] * 20
_hp_i = {"i": 0}


def _hp_next():
    v = _hp_seq[min(_hp_i["i"], len(_hp_seq) - 1)]
    _hp_i["i"] += 1
    return v


r_rec.hp_now = _hp_next
r_rec.combat(14.0, desc="喝药验证")
_med2 = [a[1] for a in g_rec.actions if a[0] == "tap" and a[1] in ("q", "w", "e")]
check("血量回到阈值以上 → 不再喝药（只在低血时按了 2 轮）",
      len(_med2) == 6, str(_med2))

# ---- 7h) 一键放入仓库：两个点位 + ESC 两次 + 0.5s 缓冲 ---------------
p_wh = build_profile()
p_wh["warehouse"] = {"enabled": True, "icon_pt": [0.92, 0.08],
                     "deposit_pt": [0.60, 0.30], "gap": 0.5,
                     "open_wait": 1.0, "esc_times": 2, "after": "exit"}
g_wh = FakeGame(fill_time=1.0, hp_dead_after_a=5)
logs_wh = []
r_wh = df.DungeonRunner(g_wh, p_wh, log=logs_wh.append)
r_wh.hp_now = lambda: 5000
ok_wh = r_wh.run_round()
clicks_wh = [a[1] for a in g_wh.actions if a[0] == "click"]
taps_wh = [a[1] for a in g_wh.actions if a[0] == "tap"]
check("一轮成功（含放仓库）", ok_wh is True)
check("点过仓库图标", (0.92, 0.08) in clicks_wh, str(clicks_wh))
check("点过一键放入", (0.60, 0.30) in clicks_wh, str(clicks_wh))
check("点仓库图标在一键放入之前",
      clicks_wh.index((0.92, 0.08)) < clicks_wh.index((0.60, 0.30)))
check("ESC 正好按 2 下", taps_wh.count("esc") == 2, str(taps_wh.count("esc")))
check("日志有“一键放入仓库”", any("一键放入仓库" in l for l in logs_wh),
      str(logs_wh[-4:]))

# 关掉仓库 → 不点仓库
p_wh_off = build_profile()
p_wh_off["warehouse"] = {"enabled": False, "icon_pt": [0.92, 0.08],
                         "deposit_pt": [0.60, 0.30]}
g_wh_off = FakeGame(fill_time=1.0, hp_dead_after_a=5)
g_wh2 = g_wh_off
r_wh2 = df.DungeonRunner(g_wh_off, p_wh_off, log=lambda _s: None)
r_wh2.hp_now = lambda: 5000
r_wh2.run_round()
check("关掉仓库 → 不点仓库图标",
      (0.92, 0.08) not in [a[1] for a in g_wh2.actions if a[0] == "click"])

# ---- 7i) 后台按键：prime + 焦点子窗口；不允许抢占时不切前台 ---------
p_bg = build_profile()
p_bg["allow_grab"] = False
g_bg = FakeGame()
r_bg = df.DungeonRunner(g_bg, p_bg, log=lambda _s: None)
win = df.WinGame.__new__(df.WinGame)          # 只测参数判断，不真的开窗口
win.profile = {"allow_grab": False, "input_mode": "hybrid"}
check("allow_grab=False 时不抢占", win.allow_grab() is False)
win.profile = {"allow_grab": True, "input_mode": "hybrid"}
check("allow_grab=True 时允许抢占", win.allow_grab() is True)
check("默认配置里 allow_grab=False",
      df.DEFAULT_PROFILE.get("allow_grab") is False)

# 连续挂机：每 fatigue_every 查疲劳，< -阈值 就结束（不再按“段”停）
p_farm = build_profile()
p_farm["loop"] = dict(p_farm["loop"], link_fatigue=True, fatigue_every=10.0,
                      default_action="farm")
p_farm["fatigue"] = {"enabled": True, "threshold": 600,
                     "pt": [0.1, 0.9], "roi": [0.4, 0.05, 0.2, 0.05]}
p_farm["farm"]["farm_pt"] = [0.20, 0.30]
p_farm["farm"]["hp_threshold"] = 0
_seq2 = {"vals": [500, 200, -700], "i": 0}


def _fat(**_kw):
    v = _seq2["vals"][min(_seq2["i"], 2)]
    _seq2["i"] += 1
    return v, 1000, ""


g_farm = FakeGame()
logs_farm = []
r_farm = df.DungeonRunner(g_farm, p_farm, log=logs_farm.append)
r_farm.hp_now = lambda: 5000
r_farm.fatigue_check = _fat
r_farm._mode = "farm"
ok_farm = r_farm.farm_round()
check("挂机一直打，直到疲劳 < -阈值", ok_farm is True)
check("挂机结束时会打印“结束挂机”",
      any("结束挂机" in l for l in logs_farm), str(logs_farm[-4:]))
check("挂机期间一直在按 A（连续挂机）", 
      [a[1] for a in g_farm.actions if a[0] == "tap"].count("a") > 20,
      str([a[1] for a in g_farm.actions if a[0] == "tap"].count("a")))

# ---- 7i2) 血条判死：按开打基准自适应 + 身形兜底 ---------------------
g_hp = FakeGame()
g_hp.state["body"] = True
r_hp = df.DungeonRunner(g_hp, build_profile(), log=lambda _s: None)
base = r_hp.boss_hp_ratio()
check("血条基准能读到（活着时亮度高）", base is not None and base > 0.5,
      f"base={base}")
g_hp.a_count = 999
check("血条基准对比：血条没了 → 判死",
      r_hp.boss_hp_visible() is False,
      f"ratio={getattr(r_hp, '_last_hp_ratio', None)} "
      f"need={getattr(r_hp, '_last_hp_need', None)}")

# ---- 7i3) 血条判死三种 mode 都能跑（bar / bright / ink） -------------
for _mode in ("bar", "bright", "ink"):
    g_m = FakeGame()
    g_m.state["body"] = True
    p_m = build_profile()
    hp_spec = dict(p_m["farm"]["boss_hp"], mode=_mode)
    if _mode == "ink":
        # ink 模式靠「外圈当背景」拿参考色，ROI 要留一圈背景
        hp_spec["roi"] = [0.55, 0.02, 0.42, 0.14]
    p_m["farm"]["boss_hp"] = hp_spec
    r_m = df.DungeonRunner(g_m, p_m, log=lambda _s: None)
    alive = r_m.boss_hp_visible()
    g_m.a_count = 10 ** 9        # 血条消失
    dead = r_m.boss_hp_visible()
    check(f"血条判死 mode={_mode}：活着=True / 没了=False",
          alive is True and dead is False, f"alive={alive} dead={dead}")

# ---- 7i4) 默认判死：盯「图标/血条」还在不在（不靠颜色） -------------
check("默认判死方式 = OCR 读血量（主程序同款）",
      df.DEFAULT_PROFILE["farm"]["boss_hp"].get("mode") == "ocr",
      str(df.DEFAULT_PROFILE["farm"]["boss_hp"]))
_p_old = {"farm": {"boss_hp": {"roi": [0.6, 0.06, 0.34, 0.06],
                              "mode": "bar", "min_bar": 0.1, "miss": 3}}}
_p_new = df._normalize_profile(_p_old)
check("旧标定 mode=bar → 回退成 ocr",
      _p_new["farm"]["boss_hp"]["mode"] == "ocr",
      str(_p_new["farm"]["boss_hp"]))
_p_icon = {"farm": {"boss_hp": {"roi": [0.6, 0.06, 0.34, 0.06],
                               "mode": "icon", "use_icon": True}}}
check("写 use_icon=true 才保留 icon 模式",
      df._normalize_profile(_p_icon)["farm"]["boss_hp"]["mode"] == "icon")
check("只写 mode=icon（没 use_icon）也回退 ocr",
      df._normalize_profile(
          {"farm": {"boss_hp": {"roi": [0, 0, 1, 1], "mode": "icon"}}}
      )["farm"]["boss_hp"]["mode"] == "ocr")

p_icon4 = build_profile()
p_icon4["farm"]["boss_hp"] = dict(p_icon4["farm"]["boss_hp"],
                                 mode="icon", use_icon=True)
g_icon = FakeGame()
g_icon.state["body"] = True
r_icon = df.DungeonRunner(g_icon, p_icon4, log=lambda _s: None)
sigs_icon = r_icon.capture_boss_icon(samples=2, gap=0.0)
check("开打时拍到了图标基准", len(sigs_icon) >= 1, str(len(sigs_icon)))
check("图标还在 → 没死", r_icon.boss_hp_visible() is True)
g_icon.a_count = 10 ** 9      # BOSS 死了，图标/血条消失
dead_icon = r_icon.boss_hp_visible()
check("图标没了 → 判死", dead_icon is False,
      f"相似度={getattr(r_icon, '_last_hp_ratio', None)}")

# 打一局：图标消失也不再判死，必须打满上限（判死只看疲劳差值）
g_fs = FakeGame(hp_dead_after_a=6)
g_fs.state["body"] = True
p_fs = build_profile()
p_fs["loop"] = dict(p_fs["loop"], boss_seconds=3.0,
                    fatigue_delta_enabled=False)
logs_fs = []
r_fs = df.DungeonRunner(g_fs, p_fs, log=logs_fs.append)
r_fs.hp_now = lambda: 5000
_t0 = g_fs.t
r_fs.fight_until_finish()
check("图标消失不再判死：打满上限才停",
      g_fs.t - _t0 >= 3.0, f"{g_fs.t - _t0:.1f}s")
check("日志写的是打怪到上限，不是判定打完",
      any("打怪到上限" in l for l in logs_fs)
      and not any("判定打完" in l for l in logs_fs), str(logs_fs[-3:]))

# ---- 7i5) 真实数据的坑：打斗中形状在变，不能因此判死 -----------------
class IconGame(FakeGame):
    """复刻 23:53 那次的现场（参数取自程序自己存的 base/miss/dead 截图）：

    · 开打：一片暖色 224,207,177（同色 98%）；
    · 打斗中 1 秒后：颜色还在，但形状被特效/掉血改掉（同色 64% / 相似 69%）；
    · 真死：整块变成冷色 163,178,185（同色 2%）。
    """

    def __init__(self, mode="alive"):
        super().__init__()
        self.mode = mode

    def grab(self):
        arr = np.full((H, W, 4), 40, np.uint8)
        arr[..., 3] = 255
        y0, y1, x0, x1 = 7, 14, 120, 188
        if self.mode == "alive":
            arr[y0:y1, x0:x1] = [224, 207, 177, 255]
        elif self.mode == "fight":
            arr[y0:y1, x0:x1] = [224, 207, 177, 255]
            arr[y0:y1, x0:x0 + 20] = [60, 70, 90, 255]
            arr[y0 + 2:y0 + 5, x0 + 24:x1 - 4] = [190, 175, 150, 255]
        else:                      # dead
            arr[y0:y1, x0:x1] = [163, 178, 185, 255]
        return (W, H, arr.tobytes())


p_ic5 = build_profile()
p_ic5["farm"]["boss_hp"] = dict(p_ic5["farm"]["boss_hp"],
                               mode="icon", use_icon=True)
g_ic = IconGame("alive")
logs_ic = []
r_ic = df.DungeonRunner(g_ic, p_ic5, log=logs_ic.append)
r_ic.capture_boss_icon(samples=2, gap=0.0)
check("图标基准：主色记下来了", r_ic._boss_icon_color is not None)
check("开打时判活着", r_ic.boss_hp_visible() is True)
g_ic.mode = "fight"
logs_ic.clear()
check("打斗中形状变了也算活着（不误判）",
      r_ic.boss_hp_visible() is True, str(logs_ic))
g_ic.mode = "dead"
logs_ic.clear()
check("真死了才判死", r_ic.boss_hp_visible() is False, str(logs_ic))
check("判死日志写清同色/相似两个数",
      any("同色" in l and "相似" in l for l in logs_ic), str(logs_ic))

# ---- 7i6) OCR 判死（主程序 BossWatcher 同款）------------------------
p_ocr = build_profile()
p_ocr["farm"]["boss_hp"] = {"roi": ROI_BOSS_HP, "mode": "ocr", "kill_hp": 0,
                            "miss": 2, "ocr_every": 0.5, "grace": 0.0}
p_ocr["loop"] = dict(p_ocr["loop"], boss_seconds=3.0,
                     fatigue_delta_enabled=False)
_texts = {"i": 0,
          "seq": (["冰牙鲨 18000/18000 10"] * 4
                  + ["冰牙鲨 16000/18000"] * 2
                  + [""] * 8)}
_real_ocr = df.app.ocr_text_from_bgra


def _fake_ocr(data, w, h, rect):
    i = min(_texts["i"], len(_texts["seq"]) - 1)
    _texts["i"] += 1
    return _texts["seq"][i]


df.app.ocr_text_from_bgra = _fake_ocr
try:
    g_ocr = FakeGame(hp_dead_after_a=10 ** 9)
    g_ocr.state["body"] = True
    logs_ocr = []
    r_ocr = df.DungeonRunner(g_ocr, p_ocr, log=logs_ocr.append)
    # 这个用例要手动喂 OCR 结果：关掉后台线程，走同步路径
    r_ocr.start_ocr_worker = lambda jobs: None
    r_ocr.stop_ocr_worker = lambda: None
    r_ocr.hp_now = lambda: 5000
    _t_ocr = g_ocr.t
    r_ocr.fight_until_finish()
    check("BOSS 战不再启动 BOSS 血量 OCR（判死只认疲劳）",
          not any("OCR 已生效" in l for l in logs_ocr),
          str(logs_ocr[:4]))
    check("BOSS 战不再因血量 OCR 提前结束：打满上限",
          g_ocr.t - _t_ocr >= 3.0, f"{g_ocr.t - _t_ocr:.1f}s")
    check("BOSS 战日志写打怪到上限，不是判定打完",
          any("打怪到上限" in l for l in logs_ocr)
          and not any("判定打完" in l for l in logs_ocr), str(logs_ocr[-3:]))
    _texts["i"] = 0
    _texts["seq"] = ["冰牙鲨 0/18000 10"]
    r_ocr._hp_seen = False
    r_ocr._hp_ocr_at = -1.0
    check("（单独方法）OCR 读到 0 血 → boss_hp_visible=False",
          r_ocr.boss_hp_visible() is False)
finally:
    df.app.ocr_text_from_bgra = _real_ocr

# ---- 7j) 引路宏：回放录制的点击/按键 -------------------------------
p_nav = build_profile()
p_nav["nav_macro"] = {
    "enabled": True,
    "fallback": False,
    "speed": 2.0,
    "events": [
        {"type": "key_down", "t": 0.0, "name": "m"},
        {"type": "down", "t": 0.2, "button": "left",
         "nx": PT_DUNGEON[0], "ny": PT_DUNGEON[1]},
        {"type": "key_down", "t": 0.2, "name": "esc"},
    ],
}
g_nav = FakeGame()
r_nav = df.DungeonRunner(g_nav, p_nav, log=lambda _s: None)
check("引路宏已启用", r_nav.nav_macro_enabled() is True)
check("引路宏回放成功", r_nav.play_nav_macro() is True)
check("引路宏按了开图键和 Esc",
      [a[1] for a in g_nav.actions if a[0] == "tap"][:2] == ["m", "esc"],
      str(g_nav.actions[:4]))
check("引路宏点到了地图点",
      len(clicks_near(g_nav.actions, PT_DUNGEON, 0.02)) == 1,
      str(g_nav.actions[:4]))

# ---- 7k) 引路宏没到 BOSS 且不回退 → 先兜底退本 --------------------
p_navfail = build_profile()
p_navfail["nav_macro"] = {
    "enabled": True,
    "fallback": False,
    "speed": 1.0,
    "events": [{"type": "key_down", "t": 0.0, "name": "m"}],
}
g_navfail = FakeGame(body_appears=False)
logs_navfail = []
r_navfail = df.DungeonRunner(g_navfail, p_navfail, log=logs_navfail.append)
r_navfail.hp_now = lambda: 5000
ok_navfail = r_navfail.boss_round()
clicks_navfail = [a[1] for a in g_navfail.actions if a[0] == "click"]
check("引路宏没到 BOSS → 本轮算失败", ok_navfail is False)
check("引路宏没到 BOSS → 兜底点了「退出副本」",
      PT_EXIT in clicks_navfail, str(clicks_navfail))
check("兜底退本也点了「确认」", PT_EXIT_OK in clicks_navfail, str(clicks_navfail))
check("日志写清了为什么要兜底退本",
      any("兜底退出副本" in l for l in logs_navfail),
      str([l for l in logs_navfail if "兜底" in l][-2:]))

# ---- 7l) BOSS 战里不再因为“疲劳 > 上限”提前退出 ----------
# 以前疲劳 318 > 上限 299 会在开打 2 秒就“收尾”，BOSS 根本没打；
# 现在必须打到血条消失 / 疲劳差值判死 / BOSS 上限时间。
p_mid = build_profile()
p_mid["loop"] = dict(p_mid["loop"], boss_seconds=5.0, fatigue_every=1.0,
                     link_fatigue=True, fatigue_delta_enabled=False)
p_mid["fatigue"] = {"enabled": True, "threshold": 600,
                    "pt": [0.1, 0.9], "roi": [0.4, 0.05, 0.2, 0.05]}
g_mid = FakeGame(hp_dead_after_a=10 ** 9)
g_mid.state["body"] = True      # 血条一直在，只能靠时间上限结束
logs_mid = []
r_mid = df.DungeonRunner(g_mid, p_mid, log=logs_mid.append)
r_mid.hp_now = lambda: 5000
r_mid.fatigue_check = lambda **_kw: (700, 1000, "")
t0 = g_mid.t
r_mid.fight_until_finish()
check("BOSS 战里疲劳 > 上限不再提前退出（打满上限才结束）",
      g_mid.t - t0 >= 5.0, f"{g_mid.t - t0:.1f}s")
check("日志写“打怪到上限”，不再出现“疲劳到上限/收尾”",
      any("打怪到上限" in l for l in logs_mid)
      and not any("收尾" in l for l in logs_mid),
      str(logs_mid[-3:]))

# 关掉差值判死后，BOSS 战里完全不查疲劳（不会再出现开打 2 秒就退）
p_mid2 = build_profile()
p_mid2["loop"] = dict(p_mid2["loop"], boss_seconds=2.0, fatigue_every=0.5,
                      link_fatigue=True, fatigue_delta_enabled=False)
p_mid2["fatigue"] = {"enabled": True, "threshold": 600,
                     "pt": [0.1, 0.9], "roi": [0.4, 0.05, 0.2, 0.05]}
g_mid2 = FakeGame(hp_dead_after_a=10 ** 9)
g_mid2.state["body"] = True
calls = {"n": 0}
logs_mid2 = []
r_mid2 = df.DungeonRunner(g_mid2, p_mid2, log=logs_mid2.append)
r_mid2.hp_now = lambda: 5000


def _fat_count(**_kw):
    calls["n"] += 1
    return 700, 1000, ""


r_mid2.fatigue_check = _fat_count
r_mid2.fight_until_finish()
check("关掉差值判死 → BOSS 战里不查疲劳（不会刚开打就退出）",
      calls["n"] == 0, f"查了 {calls['n']} 次")

# ---- 8) 配置检查 ----------------------------------------------------
check("配置里有 BOSS 身形 / BOSS 血条",
      "boss_present" in df.DEFAULT_PROFILE["farm"]
      and "boss_hp" in df.DEFAULT_PROFILE["farm"])
check("弹窗盲点阈值在配置里",
      "blind_confirm_after" in df.DEFAULT_PROFILE["enter"])
check("喝药默认按 Q/W/E",
      df.DEFAULT_PROFILE["farm"]["potion_keys"] == ["q", "w", "e"])
check("仓库配置在默认里",
      all(k in df.DEFAULT_PROFILE["warehouse"]
          for k in ("enabled", "icon_pt", "deposit_pt", "gap", "esc_times"))
      and df.DEFAULT_PROFILE["warehouse"]["esc_times"] == 2)
check("联动配置在默认里",
      df.DEFAULT_PROFILE["loop"].get("link_fatigue") is True
      and "farm_seconds" not in df.DEFAULT_PROFILE["loop"]
      and 5.0 <= df.DEFAULT_PROFILE["loop"]["boss_seconds"] <= 1000.0)
check("旧键已清掉（max_switch / finish）",
      "max_switch" not in df.DEFAULT_PROFILE["loop"]
      and "finish" not in df.DEFAULT_PROFILE["farm"])
check("打完 BOSS 的补拾取次数写进默认配置",
      df.DEFAULT_PROFILE["farm"].get("pickup_times") == 3)
check("疲劳上下限默认 -600 / +600",
      df.DEFAULT_PROFILE["fatigue"].get("low") == -600
      and df.DEFAULT_PROFILE["fatigue"].get("high") == 600)

# ---- 疲劳下限/上限可以分开设，互不影响 ----
p_lim = build_profile()
p_lim["fatigue"] = {"enabled": True, "low": -500, "high": 900,
                    "pt": [0.1, 0.9], "roi": [0.4, 0.05, 0.2, 0.05]}
r_lim = df.DungeonRunner(FakeGame(), p_lim, log=lambda _s: None)
check("疲劳 < 下限(-500) → 去打BOSS",
      r_lim.action_for_fatigue(-501) == "boss", r_lim.action_for_fatigue(-501))
check("疲劳在上下限之间 → 保持默认",
      r_lim.action_for_fatigue(800) == "boss"
      and r_lim.action_for_fatigue(0) == "boss")
check("疲劳 > 上限(900) → 回打怪点",
      r_lim.action_for_fatigue(901) == "farm", r_lim.action_for_fatigue(901))
check("上下限读得回来（-500 / 900）", r_lim.fatigue_limits() == (-500, 900),
      str(r_lim.fatigue_limits()))
# 旧标定只有 threshold 时按 ±threshold 折算
p_old = {"fatigue": {"enabled": True, "threshold": 700}}
check("旧标定 threshold=700 → 折算成 -700 / +700",
      df._normalize_profile(p_old)["fatigue"]["low"] == -700
      and df._normalize_profile(p_old)["fatigue"]["high"] == 700,
      str(df._normalize_profile(p_old)["fatigue"]))

# 旧存档只有 threshold：加载时要折成 low/high（别被默认 -600/600 盖掉）
import json as _json
import os as _os
import tempfile as _tempfile

_tmp_fat = _os.path.join(_tempfile.gettempdir(), "dungeon_legacy_fatigue.json")
with open(_tmp_fat, "w", encoding="utf-8") as _fh:
    _json.dump({"fatigue": {"enabled": True, "threshold": 791}}, _fh)
_p_legacy = df.load_profile(_tmp_fat)
check("旧存档 threshold=791 → 加载成 -791 / +791",
      _p_legacy["fatigue"].get("low") == -791
      and _p_legacy["fatigue"].get("high") == 791,
      str(_p_legacy["fatigue"]))
try:
    _os.remove(_tmp_fat)
except OSError:
    pass

# ---- 疲劳滞回：在打怪就一直打到 < 下限；在打BOSS就打到 > 上限 ----
def _run_combat(vals, action):
    p_h = build_profile()
    p_h["fatigue"] = {"enabled": True, "low": -800, "high": 800,
                      "pt": [0.1, 0.9], "roi": [0.4, 0.05, 0.2, 0.05]}
    p_h["loop"] = dict(p_h["loop"], fatigue_every=1.0)
    g_h = FakeGame()
    logs_h = []
    r_h = df.DungeonRunner(g_h, p_h, log=logs_h.append)
    seq_h = {"i": 0}

    def _fc(**_kw):
        v = vals[min(seq_h["i"], len(vals) - 1)]
        seq_h["i"] += 1
        return v, 1000, ""

    r_h.fatigue_check = _fc
    r_h._switch_to = None
    r_h.combat(3.0, desc="打怪点挂机", action=action)
    return r_h, logs_h


r_h1, _ = _run_combat([700, 700, 700], "farm")
check("打怪中疲劳 700（没跌破下限 -800）→ 继续打怪，不切BOSS",
      r_h1._switch_to is None, str(r_h1._switch_to))
r_h2, _ = _run_combat([-900, -900], "farm")
check("打怪中疲劳 -900 < 下限 -800 → 切去打BOSS",
      r_h2._switch_to == "boss", str(r_h2._switch_to))
r_h3, _ = _run_combat([700, 700], "boss")
check("打BOSS中疲劳 700（没超过上限 800）→ 继续打，不收尾",
      r_h3._switch_to is None, str(r_h3._switch_to))
r_h4, _ = _run_combat([900, 900], "boss")
check("打BOSS中疲劳 900 > 上限 800 → 切回打怪",
      r_h4._switch_to == "farm", str(r_h4._switch_to))

# ---- 点击时屏蔽外部鼠标键盘 ----
import inspect as _inspect

check("默认开启「点击时屏蔽输入」", df.DEFAULT_PROFILE.get("block_input") is True)
check("block_user_input(False) 可安全调用（不会卡住输入）",
      df.block_user_input(False) in (True, False))
_grab_src = _inspect.getsource(df.WinGame._grab_click)
check("真实点击前后有屏蔽/恢复输入",
      "block_user_input(True)" in _grab_src
      and "block_user_input(False)" in _grab_src)

# ---- 定时喝药（不管血量，每 N 秒按一次 Q/W/E）----
p_tim = build_profile()
p_tim["farm"].update({"hp_threshold": 0, "potion_every": 0.0,
                      "potion_keys": ["q", "w", "e"],
                      "potion_timer_enabled": True,
                      "potion_timer_every": 10.0})
g_tim = FakeGame()
logs_tim = []
r_tim = df.DungeonRunner(g_tim, p_tim, log=logs_tim.append)
r_tim.hp_now = lambda: None
r_tim.combat(25.0, desc="定时喝药验证")
_med3 = [a[1] for a in g_tim.actions if a[0] == "tap" and a[1] in ("q", "w", "e")]
check("定时喝药 25s → 3 轮 Q/W/E（9 次）", len(_med3) == 9, str(len(_med3)))
check("定时喝药日志", any("定时喝药" in l for l in logs_tim), str(logs_tim[:3]))

# ---- 疲劳：点住不放 + 轮询 + 读不到就重试 ---------------------------
class HoldGame(FakeGame):
    def __init__(self):
        super().__init__()
        self.clicks = []
        self.holds = 0
        self.ready_at = 0.0

    def click_norm(self, point, keep_cursor=False):
        self.clicks.append((tuple(round(float(v), 3) for v in point),
                            bool(keep_cursor)))
        return True

    def release_hold(self):
        self.holds += 1


_real_fat_ocr = df.app.ocr_fatigue_from_bgra


def _make_fat_ocr(game):
    def _ocr(data, w, h, rect):
        if game.t >= game.ready_at:
            return 900, 1000, ""
        return None, None, "还没弹出来"
    return _ocr


p_fat = build_profile()
p_fat["fatigue"] = {"enabled": True, "low": -600, "high": 600,
                    "pt": [0.1, 0.9], "roi": [0.4, 0.05, 0.2, 0.05],
                    "hold_seconds": 3.0, "poll": 0.3, "retry": 2}

g_fat = HoldGame()
g_fat.ready_at = 1.2          # 提示框 1.2 秒后才弹出来
df.app.ocr_fatigue_from_bgra = _make_fat_ocr(g_fat)
try:
    r_fat = df.DungeonRunner(g_fat, p_fat, log=lambda _s: None)
    got_fat = r_fat.fatigue_check()
finally:
    df.app.ocr_fatigue_from_bgra = _real_fat_ocr
check("疲劳：点完光标留在图标上（keep_cursor）",
      bool(g_fat.clicks) and g_fat.clicks[0][1] is True, str(g_fat.clicks[:2]))
check("疲劳：提示框 1.2s 才出来也能读到", got_fat[0] == 900, str(got_fat))
check("疲劳：读完松开光标/前台", g_fat.holds == 1, str(g_fat.holds))
check("疲劳：读到就提前结束（没死等 3s）", g_fat.t < 2.6, f"{g_fat.t:.1f}s")

g_fat2 = HoldGame()
g_fat2.ready_at = 999         # 永远读不到
df.app.ocr_fatigue_from_bgra = _make_fat_ocr(g_fat2)
try:
    r_fat2 = df.DungeonRunner(g_fat2, p_fat, log=lambda _s: None)
    got_fat2 = r_fat2.fatigue_check()
finally:
    df.app.ocr_fatigue_from_bgra = _real_fat_ocr
check("疲劳：读不到会再点（共 2 次）", len(g_fat2.clicks) == 2,
      str(len(g_fat2.clicks)))
check("疲劳：每次点完都松开（2 次）", g_fat2.holds == 2, str(g_fat2.holds))
check("疲劳：最终返回读不到", got_fat2[0] is None, str(got_fat2))
check("疲劳：每次按住 hold_seconds（≥6s）", g_fat2.t >= 6.0, f"{g_fat2.t:.1f}s")

# ---- 退出副本前核对疲劳：没涨够 >60 → 原地挂机到超时，不能乱退 ----
p_exit = build_profile()
p_exit["loop"] = dict(p_exit["loop"], boss_seconds=5.0,
                      fatigue_exit_gain=60, fatigue_exit_wait=0.0)
p_exit["fatigue"] = {"enabled": True, "pt": [0.1, 0.9],
                     "roi": [0.4, 0.05, 0.2, 0.05]}
g_exit = FakeGame()
logs_exit = []
r_exit = df.DungeonRunner(g_exit, p_exit, log=logs_exit.append)
_waits = []
r_exit.combat = lambda seconds, **_kw: _waits.append(float(seconds))
r_exit._entry_fatigue = -500
r_exit.fatigue_value = lambda: -430      # 涨 70 > 60
r_exit._wait_for_fatigue_before_exit()
check("退出前疲劳涨 70 > 60 → 直接允许退出（不原地挂机）",
      not _waits and any("涨了 70" in l for l in logs_exit), str(logs_exit[-2:]))

r_exit._entry_fatigue = -500
r_exit.fatigue_value = lambda: -470      # 涨 30，不够
r_exit._wait_for_fatigue_before_exit()
check("退出前只涨 30 → 先不退出，原地挂机到超时",
      len(_waits) == 1 and any("只涨了 30" in l for l in logs_exit),
      f"waits={_waits} logs={logs_exit[-3:]}")
check("原地挂机时长用 boss_seconds（最少 10s）",
      _waits and _waits[-1] == 10.0, str(_waits))

r_exit._entry_fatigue = -500
r_exit.fatigue_value = lambda: None      # 读不到
r_exit._wait_for_fatigue_before_exit()
check("退出前读不到疲劳 → 也不退，原地挂机到超时",
      len(_waits) == 2 and any("读不到当前疲劳" in l for l in logs_exit),
      str(logs_exit[-3:]))

# 进本时就没读到基线（但确实是自动进本）→ 也不能直接退
r_exit._entry_fatigue = None
r_exit._entry_fatigue_checked = True
r_exit.fatigue_value = lambda: None
r_exit._wait_for_fatigue_before_exit()
check("进本时没读到疲劳 → 也不退，原地挂机到超时",
      len(_waits) == 3 and any("进本时没读到疲劳" in l for l in logs_exit),
      str(logs_exit[-3:]))

# 不是自动进本（试跑/手动退出）→ 不拦
r_exit._entry_fatigue = None
r_exit._entry_fatigue_checked = False
r_exit._wait_for_fatigue_before_exit()
check("不是自动进本（没有基线）→ 不拦退出",
      len(_waits) == 3, str(logs_exit[-2:]))

# 疲劳差值已确认打完 → 退出前不再拦（不用再原地挂机）
r_exit._entry_fatigue = -500
r_exit._boss_dead_confirmed = True
r_exit.fatigue_value = lambda: -470      # 只涨 30，正常应该被拦
_waits_before = len(_waits)
r_exit._wait_for_fatigue_before_exit()
check("疲劳差值已确认打完 → 退出前不再拦（直接退）",
      len(_waits) == _waits_before
      and any("已由疲劳差值确认打完" in l for l in logs_exit),
      str(logs_exit[-2:]))
r_exit._boss_dead_confirmed = False

# 点“退出副本”时已经请求停止 → 不再刷“退出失败”
p_stop = build_profile()
g_stop = FakeGame()
logs_stop = []
r_stop = df.DungeonRunner(g_stop, p_stop, log=logs_stop.append)
r_stop.stopped = True
_stop_ok = r_stop.exit_dungeon()
check("已请求停止时退出 → 返回 False 且不刷“退出失败”",
      _stop_ok is False
      and any("已请求停止" in l for l in logs_stop)
      and not any("退出失败" in l for l in logs_stop),
      str(logs_stop[-2:]))

# ---- hp_now：现拍 + OCR 串行 ----------------------------------------
g_fresh = FakeGame()
r_fresh = df.DungeonRunner(g_fresh, build_profile(), log=lambda _s: None)
_grabs = {"n": 0}
_real_grab = r_fresh.grab


def _count_grab():
    _grabs["n"] += 1
    return _real_grab()


r_fresh.grab = _count_grab
r_fresh._last_frame = (2, 2, bytes(16))
_real_hp = df.app.ocr_hp_from_bgra
df.app.ocr_hp_from_bgra = lambda data, w, h, rect: (100, 200, "")
try:
    check("hp_now 现拍一张（不用进本前的旧帧）",
          r_fresh.hp_now() == 100 and _grabs["n"] == 1, f"grab={_grabs['n']}")
finally:
    df.app.ocr_hp_from_bgra = _real_hp

# ---- hp_now：ocr_hp_from_bgra 要的是「归一化」区域（以前传像素 rect → 永远读不到）
_rec_roi = {"roi": None}
_real_hp_ocr3 = df.app.ocr_hp_from_bgra


def _fake_hp_ocr(data, w, h, roi_norm):
    _rec_roi["roi"] = tuple(roi_norm)
    return 900, 1800, "900/1800"


df.app.ocr_hp_from_bgra = _fake_hp_ocr
try:
    g_hp = FakeGame()
    p_hp = build_profile()
    p_hp["farm"]["hp_roi"] = [0.10, 0.12, 0.14, 0.07]
    r_hp = df.DungeonRunner(g_hp, p_hp, log=lambda _s: None)
    got_hp = r_hp.hp_now()
finally:
    df.app.ocr_hp_from_bgra = _real_hp_ocr3
check("hp_now 把「归一化区域」传给 OCR（不是像素 rect）",
      got_hp == 900 and _rec_roi["roi"] == (0.10, 0.12, 0.14, 0.07),
      str(_rec_roi["roi"]))

# ---- 读疲劳的时候继续平A（不能站着发呆）----
g_fatk = HoldGame()
g_fatk.ready_at = 1.2
df.app.ocr_fatigue_from_bgra = _make_fat_ocr(g_fatk)
try:
    r_fatk = df.DungeonRunner(g_fatk, p_fat, log=lambda _s: None)
    r_fatk.fatigue_check(keep_attacking=True)
finally:
    df.app.ocr_fatigue_from_bgra = _real_fat_ocr
_fat_taps = [a[1] for a in g_fatk.actions if a[0] == "tap"]
check("读疲劳期间还在平A（发了 a）", _fat_taps.count("a") >= 2, str(_fat_taps))
check("读疲劳期间也在拾取", "space" in _fat_taps, str(_fat_taps))

# ---- 进本超时 → 关界面 + 回地图重新点（修"走歪"）----
p_rec = build_profile()
p_rec["enter"].update({"travel_wait": 1.0, "dialog_timeout": 1.0,
                       "blind_confirm_after": 10.0, "retry": 2,
                       "recover_esc": 1})
p_rec["farm"]["travel_wait"] = 1.0
p_rec["farm"]["boss_retry"] = 2
g_rec = FakeGame(enter_appears=False)
logs_rec = []
r_rec = df.DungeonRunner(g_rec, p_rec, log=logs_rec.append)
ok_rec = r_rec.enter_dungeon()
_clicks_rec = [a[1] for a in g_rec.actions if a[0] == "click"]
_esc_rec = [a for a in g_rec.actions if a == ("tap", "esc")]
check("进本超时 → 这一轮算失败", ok_rec is False)
check("进本超时 → 回地图重点了 2 次副本入口",
      len(clicks_near(g_rec.actions, PT_DUNGEON)) == 2,
      str(clicks_near(g_rec.actions, PT_DUNGEON)))
check("进本超时 → 先按 ESC 收掉旧界面（防点歪）", len(_esc_rec) >= 2,
      str(len(_esc_rec)))
check("日志说明白了「回地图重新点」",
      any("回地图重新点副本入口" in l for l in logs_rec), str(logs_rec[-3:]))

g_rec2 = FakeGame(body_appears=False)
r_rec2 = df.DungeonRunner(g_rec2, p_rec, log=lambda _s: None)
ok_rec2 = r_rec2.goto_boss_point()
check("BOSS 点没看到 BOSS → 回地图重点（2 次）",
      ok_rec2 is False
      and len(clicks_near(g_rec2.actions, PT_BOSS)) == 2,
      str(clicks_near(g_rec2.actions, PT_BOSS)))
check("BOSS 点走歪也会 ESC 收界面",
      [a for a in g_rec2.actions if a == ("tap", "esc")].__len__() >= 2,
      str([a for a in g_rec2.actions if a == ("tap", "esc")]))

# ---- 疲劳默认 90 秒（1 分半）；旧标定 60/64/66 自动升级 ----
check("疲劳间隔默认 90 秒（1 分半）",
      df.DEFAULT_PROFILE["loop"]["fatigue_every"] == 90.0,
      str(df.DEFAULT_PROFILE["loop"]["fatigue_every"]))
for _old in (60.0, 64.0, 66.0):
    _p = df._normalize_profile({"loop": {"fatigue_every": _old}})
    check(f"旧标定 {_old:.0f}s → 升级成 90s",
          _p["loop"]["fatigue_every"] == 90.0, str(_p["loop"]))

# ---- BOSS 分身功能已移除：旧配置里 boss_count=3 也只打 1 只 ----
p_old = build_profile()
p_old["loop"] = dict(p_old["loop"], boss_count=3, boss_seconds=10.0)
g_old = FakeGame(fill_time=1.0, hp_dead_after_a=8)
logs_old = []
r_old = df.DungeonRunner(g_old, p_old, log=logs_old.append)
r_old.hp_now = lambda: 5000
ok_old = r_old.boss_round()
check("旧配置 boss_count=3 已失效：BOSS 点只去 1 次",
      ok_old is True and len(clicks_near(g_old.actions, PT_BOSS)) == 1,
      str(clicks_near(g_old.actions, PT_BOSS)))
check("不再有「BOSS 分身」日志",
      not any("分身" in l for l in logs_old),
      str([l for l in logs_old if "分身" in l][:3]))

p_single = build_profile()
p_single["loop"] = dict(p_single["loop"], boss_seconds=10.0)
g_single = FakeGame(fill_time=1.0, hp_dead_after_a=8)
r_single = df.DungeonRunner(g_single, p_single, log=lambda _s: None)
r_single.hp_now = lambda: 5000
r_single.boss_round()
check("普通 BOSS：BOSS 点只去 1 次",
      len(clicks_near(g_single.actions, PT_BOSS)) == 1,
      str(clicks_near(g_single.actions, PT_BOSS)))

# ---- BOSS 死亡备选：相邻两次疲劳差值 > 50 → 判定打完（只在 BOSS 点）----
p_delta = build_profile()
p_delta["loop"] = dict(
    p_delta["loop"], boss_seconds=120.0, link_fatigue=False,
    fatigue_delta_enabled=True, fatigue_delta_every=15.0,
    fatigue_delta_kill=50)
p_delta["farm"] = dict(p_delta["farm"], boss_hp={"roi": None, "mode": "ocr"})
p_delta["fatigue"] = {"enabled": True, "pt": [0.10, 0.90],
                      "roi": [0.40, 0.05, 0.20, 0.05],
                      "hold_seconds": 0.5, "poll": 0.3, "retry": 1}
g_delta = FakeGame()
logs_delta = []
r_delta = df.DungeonRunner(g_delta, p_delta, log=logs_delta.append)
_seq_delta = iter([(-400, 1000, ""), (-500, 1000, "")])
_delta_calls = {"n": 0}


def _fake_fatigue(keep_attacking=False):
    _delta_calls["n"] += 1
    return next(_seq_delta, (None, None, "没了"))


r_delta.fatigue_check = _fake_fatigue
ok_delta = r_delta.fight_until_finish()
check("BOSS 备选：疲劳 -400 → -500，差值 100 > 50 → 判定打完",
      ok_delta is True
      and any("差值 100 > 50" in l for l in logs_delta),
      str(logs_delta[-4:]))
check("疲劳判死：开打先记基线，15s 第二次就判死（只查 2 次）",
      _delta_calls["n"] == 2
      and any("开打基线 -400" in l for l in logs_delta),
      f"calls={_delta_calls['n']} logs={logs_delta[:4]}")
check("疲劳判死：约 15 秒就结束，不用打满 120 秒",
      14.0 <= g_delta.t <= 21.0, f"{g_delta.t:.1f}s")

# ---- 多开喝药：血量一直读不到 → 兜底按固定间隔喝 ----
p_fb = build_profile()
p_fb["farm"].update({"potion_keys": ["q", "w", "e"], "potion_every": 6.0,
                     "hp_threshold": 1600, "hp_check_every": 2.0})
g_fb = FakeGame()
logs_fb = []
r_fb = df.DungeonRunner(g_fb, p_fb, log=logs_fb.append)
r_fb.hp_now = lambda: None          # 模拟"多开抢不到 OCR"
r_fb.combat(20.0, desc="喝药兜底")
_med_fb = [a[1] for a in g_fb.actions if a[0] == "tap" and a[1] in ("q", "w", "e")]
check("血量读不到 → 不盲喝药（不能按固定间隔一直喝）",
      len(_med_fb) == 0, str(_med_fb[:9]))
check("日志说明读不到血就不喝",
      any("不喝药" in l for l in logs_fb),
      str([l for l in logs_fb if "喝药" in l][:3]))

# ---- 画面不动了才识别（走路的帧不算）----
g_mv = FakeGame(frames_move_first=8)
g_mv.state["body"] = True          # 停下后能看到 BOSS 身形
r_mv = df.DungeonRunner(g_mv, build_profile(), log=lambda _s: None)
_t_mv = g_mv.t
ok_mv = r_mv.wait_anchor_still(build_profile()["farm"]["boss_present"],
                              8.0, "BOSS 身形")
check("画面在动的帧不判定，停下后才识别到 BOSS", ok_mv is True)
check("确实是等了几帧静止后才认（不是第一帧就认）", g_mv.t - _t_mv >= 0.9,
      f"{g_mv.t - _t_mv:.1f}s")

g_mv2 = FakeGame(frames_move_first=10 ** 6)
g_mv2.state["body"] = True         # 画面一直在动（在走路/旁边小怪在动）
r_mv2 = df.DungeonRunner(g_mv2, build_profile(), log=lambda _s: None)
check("画面一直在动 → 坚决不判定成 BOSS（防小怪误判）",
      r_mv2.wait_anchor_still(build_profile()["farm"]["boss_present"],
                              2.0, "BOSS 身形") is False)

# 严格阈值：相似度 0.70 的小怪不能算 BOSS
p_bd = build_profile()
_bd_spec = dict(p_bd["farm"]["boss_present"], roi=[0.0, 0.0, 0.2, 0.2],
                sim=0.60, min_sim=0.75)
r_bd = df.DungeonRunner(FakeGame(), p_bd, log=lambda _s: None)
_dummy_frame = FakeGame().grab()
r_bd.anchor_metrics = lambda sp, fr: (0.70, 0.20)
check("相似度 0.70（像小怪）< min_sim 0.75 → 不认成 BOSS",
      r_bd.boss_body_visible(_bd_spec, _dummy_frame) is False,
      str(getattr(r_bd, "_last_body_sim", None)))
r_bd.anchor_metrics = lambda sp, fr: (0.88, 0.22)
check("相似度 0.88（真 BOSS）→ 认",
      r_bd.boss_body_visible(_bd_spec, _dummy_frame) is True)
check("默认 min_sim 0.75 写进标定",
      df.DEFAULT_PROFILE["farm"]["boss_present"].get("min_sim") == 0.75)

# 静止 + 连续 3 帧命中才认（need=3）
g_st = FakeGame()
g_st.state["body"] = True
r_st = df.DungeonRunner(g_st, build_profile(), log=lambda _s: None)
check("静止后连续 3 帧命中 → 认作到 BOSS",
      r_st.wait_anchor_still(p_bd["farm"]["boss_present"], 10.0, "BOSS 身形",
                             need=3, matcher=r_st.boss_body_visible,
                             still_seconds=0.8) is True)

# ---- 进度条：就算框得只剩条子（没有背景），和第一帧比也能量出来 ----
p_pr = build_profile()
p_pr["enter"]["progress"] = {"roi": [0.30, 0.508, 0.40, 0.07],
                             "min_fill": 0.90, "samples": 2,
                             "interval": 0.05}
g_pr = FakeGame(fill_time=0.5, fill_max=1.0)
g_pr.load_start = 0.0
r_pr = df.DungeonRunner(g_pr, p_pr, log=lambda _s: None)
check("进度条（框得只剩条子）也能一路量到完成",
      r_pr.wait_progress(5.0) is True)

g_pr2 = FakeGame(fill_time=0.5, fill_max=0.5)
g_pr2.load_start = 0.0
r_pr2 = df.DungeonRunner(g_pr2, p_pr, log=lambda _s: None)
check("进度条只到一半 → 不算加载完成", r_pr2.wait_progress(3.0) is False)
check("看得到条子就记下来（不会当成「没测到进度条」）",
      r_pr2._last_progress_seen is True, str(r_pr2._last_progress_seen))

# ---- 测不到进度条时：点过「进入游戏」就先按已进本继续（不再回地图重进）----
p_ae = build_profile()
p_ae["enter"].update({"travel_wait": 1.0, "dialog_timeout": 3.0,
                      "blind_confirm_after": 1.0, "retry": 2,
                      "assume_entered": True})
g_ae = FakeGame(fill_time=0.01, fill_max=0.0, enter_appears=True)
logs_ae = []
r_ae = df.DungeonRunner(g_ae, p_ae, log=logs_ae.append)
ok_ae = r_ae.enter_dungeon()
_clicks_ae = [a[1] for a in g_ae.actions if a[0] == "click"]
check("测不到进度条 → 仍然算进本（不回去重复进本）", ok_ae is True)
check("只点了一次「进入游戏」", g_ae.confirm_count == 1,
      str(g_ae.confirm_count))
check("日志写明了为什么继续",
      any("先按已进本继续" in l for l in logs_ae),
      str([l for l in logs_ae if "进度条" in l][:2]))

# ---- 快照目录只留最近 N 张（跑一晚上不会把磁盘塞满）----
import tempfile as _tempfile

_prune_dir = _tempfile.mkdtemp(prefix="runs_prune_")
try:
    import os as _os
    import time as _t2
    for i in range(12):
        path = _os.path.join(_prune_dir, f"f{i:02d}.png")
        with open(path, "wb") as fh:
            fh.write(b"x")
        _os.utime(path, (_t2.time() - 100 + i, _t2.time() - 100 + i))
    df._prune_snapshots(_prune_dir, keep=5)
    _left = sorted(_os.listdir(_prune_dir))
    check("快照清理只保留最新 5 张", len(_left) == 5, str(_left))
    check("留下的是最新的", _left == ["f07.png", "f08.png", "f09.png",
                                      "f10.png", "f11.png"], str(_left))
finally:
    import shutil as _shutil
    _shutil.rmtree(_prune_dir, ignore_errors=True)

# ---- 调试日志无限变大 → 自动只留尾巴 ----
_log_path = _tempfile.mktemp(suffix="_cap.log")
try:
    with open(_log_path, "wb") as fh:
        fh.write((b"x" * 100 + b"\n") * 30000)   # ~3MB
    _before = _os.path.getsize(_log_path)
    df.app.append_debug_log(_log_path, ["tail-line"])
    _after = _os.path.getsize(_log_path)
    with open(_log_path, encoding="utf-8", errors="ignore") as fh:
        _tail = fh.read()[-200:]
    check("调试日志超过上限会自动截断（不会无限变大）",
          _before > df.app.MAX_DEBUG_LOG_BYTES
          and _after <= df.app.MAX_DEBUG_LOG_BYTES
          and "tail-line" in _tail,
          f"{_before}->{_after}")
finally:
    try:
        _os.remove(_log_path)
    except OSError:
        pass

# ---- OCR 线程复用：任务不变就不再起停 ----
g_reuse = FakeGame()
r_reuse = df.DungeonRunner(g_reuse, build_profile(), log=lambda _s: None)
r_reuse.start_ocr_worker([("hp", 2.0)])
_w1 = r_reuse._ocr_worker
r_reuse.start_ocr_worker([("hp", 2.0)])
check("同样的 OCR 任务 → 复用同一个线程", r_reuse._ocr_worker is _w1)
r_reuse.stop_ocr_worker()

# ---- 省 CPU：血量/BOSS 血量默认 3 秒读一次（4 开时 OCR 是大头）----
check("玩家血量默认 3 秒读一次",
      df.DEFAULT_PROFILE["farm"]["hp_check_every"] == 3.0,
      str(df.DEFAULT_PROFILE["farm"]["hp_check_every"]))
check("BOSS 血量默认 3 秒读一次",
      df.DEFAULT_PROFILE["farm"]["boss_hp"]["ocr_every"] == 3.0,
      str(df.DEFAULT_PROFILE["farm"]["boss_hp"]["ocr_every"]))
_p_cpu = df._normalize_profile({
    "farm": {"hp_check_every": 2.0, "boss_hp": {"roi": [0, 0, 1, 1],
                                                "ocr_every": 2.0}},
    "loop": {}, "fatigue": {},
})
check("旧标定 2 秒 → 自动升到 3 秒",
      _p_cpu["farm"]["hp_check_every"] == 3.0
      and _p_cpu["farm"]["boss_hp"]["ocr_every"] == 3.0,
      str((_p_cpu["farm"]["hp_check_every"],
           _p_cpu["farm"]["boss_hp"]["ocr_every"])))

# ---- 血量 OCR 放后台：攻击循环不再被截图/OCR 卡住 ----
import time as _time

g_w = FakeGame()
p_w = build_profile()          # 带 hp_roi + 阈值
r_w = df.DungeonRunner(g_w, p_w, log=lambda _s: None)
r_w.start_ocr_worker([("hp", 0.5)])
for _ in range(80):
    if r_w._ocr_value("hp") is not None:
        break
    _time.sleep(0.02)
check("后台线程读到了血量", r_w._ocr_value("hp") == 2000,
      str(r_w._ocr_value("hp")))
check("主循环 hp_now() 直接读缓存（不再同步 OCR）", r_w.hp_now() == 2000)
r_w.stop_ocr_worker()


def _slow_hp_ocr(data, w, h, roi):
    _time.sleep(0.30)
    return 2000, 3000, ""


df.app.ocr_hp_from_bgra = _slow_hp_ocr
try:
    g_slow = FakeGame()
    r_slow = df.DungeonRunner(g_slow, build_profile(), log=lambda _s: None)
    _t0 = _time.time()
    r_slow.combat(3.0, desc="慢OCR挂机")
    _dt = _time.time() - _t0
finally:
    df.app.ocr_hp_from_bgra = lambda data, w, h, roi: (2000, 3000, "2000/3000")
check("OCR 慢 0.3s 也不拖累挂机（3 秒挂机 < 1.5 秒真实耗时）",
      _dt < 1.5, f"{_dt:.2f}s")
check("挂机中途照样在按 A",
      any(a == ("tap", "a") for a in g_slow.actions))

# ---- 点击坐标：截图是「客户区」，点击也必须按客户区换算 --------------
# capture_client_bgra 会把 PrintWindow 的整窗图裁成客户区再返回，
# 所以标定点是客户区归一化；click_norm 必须 ClientToScreen + GetClientRect。
# 模拟 window 1296x759、客户区 1280x720、客户区原点(108,231)=窗口(100,200)+(8,31)。
_rec = []
_orig_post = df.app.post_click_client
_orig_rect = df.win32gui.GetWindowRect
_orig_client = df.win32gui.GetClientRect
_orig_c2s = df.win32gui.ClientToScreen
df.win32gui.GetWindowRect = lambda hwnd: (100, 200, 1396, 959)
df.win32gui.GetClientRect = lambda hwnd: (0, 0, 1280, 720)
df.win32gui.ClientToScreen = lambda hwnd, pt: (108 + int(pt[0]), 231 + int(pt[1]))
df.app.post_click_client = lambda hwnd, x, y: _rec.append((x, y)) or True
try:
    g_c = df.WinGame(12345, {"allow_grab": False, "input_mode": "background",
                             "click_mode": "background",
                             "prime_activate": False}, log=lambda _s: None)
    ok_c = g_c.click_norm((0.5, 0.5))
finally:
    df.app.post_click_client = _orig_post
    df.win32gui.GetWindowRect = _orig_rect
    df.win32gui.GetClientRect = _orig_client
    df.win32gui.ClientToScreen = _orig_c2s
check("后台点击：0.5/0.5 → 客户区(640,360)",
      ok_c is True and _rec == [(640, 360)], str(_rec))

# 默认 click_mode=real：即使输入模式选「纯后台」，标定点也走真实鼠标
# （后台 PostMessage 在有的游戏里点歪，角色就“跑乱”）
_rec3 = []
_orig_gcp = df.win32api.GetCursorPos
_orig_set3 = df.win32api.SetCursorPos
_orig_evt3 = df.win32api.mouse_event
_orig_fg3 = df.win32gui.GetForegroundWindow
df.win32gui.GetWindowRect = lambda hwnd: (100, 200, 1396, 959)
df.win32gui.GetClientRect = lambda hwnd: (0, 0, 1280, 720)
df.win32gui.ClientToScreen = lambda hwnd, pt: (108 + int(pt[0]), 231 + int(pt[1]))
df.win32gui.GetForegroundWindow = lambda: 12345
df.win32api.GetCursorPos = lambda: (5, 6)
df.win32api.SetCursorPos = lambda pt: _rec3.append((int(pt[0]), int(pt[1]))) or True
df.win32api.mouse_event = lambda *a: None
try:
    g_c3 = df.WinGame(12345, {"allow_grab": False, "input_mode": "background",
                              "prime_activate": False, "block_input": False},
                      log=lambda _s: None)
    g_c3._activate_foreground = lambda: True
    ok_c3 = g_c3.click_norm((0.25, 0.25))
finally:
    df.win32api.GetCursorPos = _orig_gcp
    df.win32api.SetCursorPos = _orig_set3
    df.win32api.mouse_event = _orig_evt3
    df.win32gui.GetForegroundWindow = _orig_fg3
    df.win32gui.GetWindowRect = _orig_rect
    df.win32gui.GetClientRect = _orig_client
    df.win32gui.ClientToScreen = _orig_c2s
check("纯后台输入模式：标定点默认仍用真实鼠标（点完还原光标）",
      ok_c3 is True and _rec3[:1] == [(428, 411)] and _rec3[-1] == (5, 6),
      str(_rec3))

# 真实鼠标：客户区归一化 → 屏幕坐标
_rec2 = []
_orig_set = df.win32api.SetCursorPos
_orig_mouse = df.win32api.mouse_event
_orig_fg = df.win32gui.GetForegroundWindow
df.win32gui.GetWindowRect = lambda hwnd: (100, 200, 1396, 959)
df.win32gui.GetClientRect = lambda hwnd: (0, 0, 1280, 720)
df.win32gui.ClientToScreen = lambda hwnd, pt: (108 + int(pt[0]), 231 + int(pt[1]))
df.win32gui.GetForegroundWindow = lambda: 12345
df.win32api.SetCursorPos = lambda pt: _rec2.append((int(pt[0]), int(pt[1]))) or True
df.win32api.mouse_event = lambda *a: None
try:
    g_c2 = df.WinGame(12345, {"allow_grab": True, "input_mode": "hybrid",
                              "prime_activate": False, "block_input": False},
                      log=lambda _s: None)
    ok_c2 = g_c2.click_norm((0.25, 0.25))
finally:
    df.win32api.SetCursorPos = _orig_set
    df.win32api.mouse_event = _orig_mouse
    df.win32gui.GetForegroundWindow = _orig_fg
    df.win32gui.GetWindowRect = _orig_rect
    df.win32gui.GetClientRect = _orig_client
    df.win32gui.ClientToScreen = _orig_c2s
check("真实鼠标：0.25/0.25 → 屏幕(428,411)", ok_c2 is True and _rec2[0] == (428, 411),
      str(_rec2[:2]))

# 鼠标宏录制也要按「客户区」归一化（和截图/点击一致）
_orig_gwr2 = df.app.win32gui.GetWindowRect
_orig_gcr2 = df.app.win32gui.GetClientRect
_orig_c2s2 = df.app.win32gui.ClientToScreen
df.app.win32gui.GetWindowRect = lambda hwnd: (100, 200, 1396, 959)
df.app.win32gui.GetClientRect = lambda hwnd: (0, 0, 1280, 720)
df.app.win32gui.ClientToScreen = lambda hwnd, pt: (108 + int(pt[0]), 231 + int(pt[1]))
try:
    _rec_macro = df.app.MacroRecorder(12345)
    _pt_macro = _rec_macro._norm_point(108 + 640, 231 + 360)   # 客户区正中心
finally:
    df.app.win32gui.GetWindowRect = _orig_gwr2
    df.app.win32gui.GetClientRect = _orig_gcr2
    df.app.win32gui.ClientToScreen = _orig_c2s2
check("鼠标宏录制坐标按客户区归一化（中心 → 0.5/0.5）",
      _pt_macro is not None
      and abs(_pt_macro[0] - 0.5) < 0.01 and abs(_pt_macro[1] - 0.5) < 0.01,
      str(_pt_macro))

# ---- 试运行标定点：按界面顺序逐个点（真实鼠标）----
_p_prof = build_profile()
_pts = df.profile_test_points(_p_prof)
_labels = [x["label"] for x in _pts]
check("试运行标定点：只收集已标定的点、顺序正确",
      _labels == ["① 副本入口", "①「进入游戏」按钮", "② BOSS 点",
                  "③「退出副本」按钮", "③「确认」按钮", "④ 疲劳图标"],
      str(_labels))
check("试运行标定点：地图点是开图点，按钮/图标不开图",
      _pts[0]["open_map"] is True and _pts[2]["open_map"] is True
      and _pts[1]["open_map"] is False, str(_pts[:3]))

_g_tp = FakeGame()
_r_tp = df.DungeonRunner(_g_tp, _p_prof, log=lambda _s: None)
_ok_tp = _r_tp.test_points(_pts, "自检点位")
_tp_clicks = [a[1] for a in _g_tp.actions if a[0] == "click"]
_tp_maps = [a[1] for a in _g_tp.actions if a[0] == "tap" and a[1] == "m"]
check("试运行标定点：每个点都点了 + 开图点都按了 M",
      _ok_tp is True and len(_tp_clicks) == len(_pts)
      and len(_tp_maps) == sum(1 for x in _pts if x["open_map"]),
      f"click={len(_tp_clicks)}/{len(_pts)} map={len(_tp_maps)}")
check("试运行标定点：没有点时不崩、返回 False",
      df.DungeonRunner(FakeGame(), _p_prof,
                       log=lambda _s: None).test_points([], "空") is False)

# ---- 地图点第一下被吃 → 画面没变就重试一次 -------------------
class _SameFrameGame(FakeGame):
    def __init__(self):
        super().__init__()
        self._f = make_frame()

    def grab(self):
        return self._f

_p_retry = build_profile()
_p_retry["detect"]["click_retry"] = True
g_retry = _SameFrameGame()
r_retry = df.DungeonRunner(g_retry, _p_retry, log=lambda _s: None)
r_retry._click_map_point(PT_BOSS, make_frame())
_clicks_retry = [a for a in g_retry.actions
                 if a[0] == "click"
                 and a[1] == tuple(round(float(v), 3) for v in PT_BOSS)]
check("地图点完画面没变化 → 自动重试一次",
      len(_clicks_retry) == 2, str(g_retry.actions))

g_noretry = _SameFrameGame()
r_noretry = df.DungeonRunner(g_noretry, build_profile(), log=lambda _s: None)
r_noretry._click_map_point(PT_BOSS, make_frame())
_clicks_nr = [a for a in g_noretry.actions if a[0] == "click"]
check("关掉 click_retry 后不重试", len(_clicks_nr) == 1, str(g_noretry.actions))

# ---- 设置/菜单界面（整屏变灰）识别 + ESC 退出 -------------------
def _solid_frame(bgr, w=W, h=H):
    arr = np.zeros((h, w, 4), np.uint8)
    arr[..., 0] = bgr[0]
    arr[..., 1] = bgr[1]
    arr[..., 2] = bgr[2]
    arr[..., 3] = 255
    return (w, h, arr.tobytes())

def _colorful_frame(w=W, h=H):
    arr = np.zeros((h, w, 4), np.uint8)
    arr[..., 3] = 255
    for y in range(0, h, 8):
        for x in range(0, w, 8):
            if ((x // 8) + (y // 8)) % 2:
                arr[y:y + 8, x:x + 8] = [40, 40, 220, 255]   # 红
            else:
                arr[y:y + 8, x:x + 8] = [220, 40, 40, 255]   # 蓝
    return (w, h, arr.tobytes())

_p_gray = build_profile()
_p_gray["detect"]["settings_esc"] = True   # 该功能默认关了，用例里显式打开
_r_gray = df.DungeonRunner(FakeGame(), _p_gray, log=lambda _s: None)
check("整屏变灰 → 识别成设置/菜单界面",
      _r_gray.settings_overlay_visible(_solid_frame((128, 128, 128))) is True)
check("彩色画面 → 不误判成设置界面",
      _r_gray.settings_overlay_visible(_colorful_frame()) is False)
check("很暗的画面 → 不误判（暗不是菜单）",
      _r_gray.settings_overlay_visible(_solid_frame((40, 40, 40))) is False)

class _GrayGame(FakeGame):
    def __init__(self, frame):
        super().__init__()
        self._frame = frame

    def grab(self):
        return self._frame

g_gray = _GrayGame(_solid_frame((128, 128, 128)))
_r_gray2 = df.DungeonRunner(g_gray, _p_gray, log=lambda _s: None)
_did = _r_gray2.clear_settings_overlay("自检")
check("只有画面变灰、OCR 没证据 → 一下 ESC 都不按",
      _did is False
      and not any(a == ("tap", "esc") for a in g_gray.actions),
      str(g_gray.actions))

def _settings_ocr(data, w, h, roi):
    arr = np.frombuffer(data, np.uint8).reshape((h, w, 4))[..., :3]
    if int(arr.max()) - int(arr.min()) <= 8:
        return "音效 画质 分辨率 返回游戏"
    return ""

class _MenuGame(_GrayGame):
    client_size = (W, H)
    def __init__(self, closes_after=1):
        super().__init__(_solid_frame((128, 128, 128)))
        self.settings_open = True
        self.closes_after = max(1, int(closes_after))
        self.esc_count = 0
    def grab(self):
        if self.settings_open:
            return _solid_frame((128, 128, 128))
        return _colorful_frame()
    def tap(self, name):
        super().tap(name)
        if name == "esc":
            self.esc_count += 1
            if self.esc_count >= self.closes_after:
                self.settings_open = False
        return True

_real_text_ocr = df.app.ocr_text_from_bgra
df.app.ocr_text_from_bgra = _settings_ocr
try:
    g_menu = _MenuGame(closes_after=1)
    r_menu = df.DungeonRunner(g_menu, _p_gray, log=lambda _s: None)
    _did_menu = r_menu.clear_settings_overlay("自检")
    check("OCR 读到设置文字 → 有证据才按 ESC，关了只按 1 下",
          _did_menu is True and g_menu.esc_count == 1
          and g_menu.settings_open is False,
          f"esc={g_menu.esc_count} open={g_menu.settings_open}")
    g_stuck = _MenuGame(closes_after=99)
    r_stuck = df.DungeonRunner(g_stuck, _p_gray, log=lambda _s: None)
    r_stuck.clear_settings_overlay("自检")
    check("设置菜单关不掉 → 最多按 2 下 ESC",
          g_stuck.esc_count == 2, f"esc={g_stuck.esc_count}")
finally:
    df.app.ocr_text_from_bgra = _real_text_ocr

_g_col = _GrayGame(_colorful_frame())
_r_col = df.DungeonRunner(_g_col, _p_gray, log=lambda _s: None)
_did2 = _r_col.clear_settings_overlay("自检")
check("正常彩色画面不会乱按 ESC",
      _did2 is False
      and not any(a == ("tap", "esc") for a in _g_col.actions),
      str(_g_col.actions))

# 回收界面：只在地图还开着时才按 ESC，否则不要盲按（会打开设置）
_g_noref = FakeGame()
_r_noref = df.DungeonRunner(_g_noref, build_profile(), log=lambda _s: None)
_r_noref._last_map_frame = None
_r_noref.recover_ui("自检-无参考")
check("回收界面：没有地图参考 → 不按 ESC",
      not any(a == ("tap", "esc") for a in _g_noref.actions),
      str(_g_noref.actions))

_g_closed = _GrayGame(_colorful_frame())
_r_closed = df.DungeonRunner(_g_closed, build_profile(), log=lambda _s: None)
_r_closed._last_map_frame = make_frame()   # 当前已回游戏画面，差异大
_r_closed.recover_ui("自检-地图已关")
check("回收界面：地图已关 → 不按 ESC",
      not any(a == ("tap", "esc") for a in _g_closed.actions),
      str(_g_closed.actions))

_g_open = _SameFrameGame()
_p_open = build_profile()
_p_open["enter"]["recover_esc"] = 1
_r_open = df.DungeonRunner(_g_open, _p_open, log=lambda _s: None)
_r_open._last_map_frame = make_frame()      # 当前还是同一张地图 → 应该 ESC
_r_open.recover_ui("自检-地图还开着")
check("回收界面：地图还开着 → 按 ESC",
      any(a == ("tap", "esc") for a in _g_open.actions),
      str(_g_open.actions))

# ---- 多开不互相卡节奏：OCR 抢不到锁就跳过，不挡攻击 ----
check("能识别「多开的兄弟窗口」标题",
      df.is_game_title("CreatureCurios - 冰牙鲨鱼") is True
      and df.is_game_title("Chrome") is False
      and df.is_game_title("CreatureCurios 后台按键器") is True)

p_mo = build_profile()
p_mo["farm"]["boss_hp"] = {"roi": ROI_BOSS_HP, "mode": "ocr", "kill_hp": 0,
                           "miss": 2, "ocr_every": 0.0, "grace": 0.0}
g_mo = FakeGame()
g_mo.state["body"] = True
r_mo = df.DungeonRunner(g_mo, p_mo, log=lambda _s: None)
_calls = {"n": 0}
_real_ocr2 = df.app.ocr_text_from_bgra


def _counting_ocr(data, w, h, rect):
    _calls["n"] += 1
    return "冰牙鲨 18000/18000"


df.app.ocr_text_from_bgra = _counting_ocr
try:
    # 先正常读一次
    r_mo._hp_ocr_at = -1.0
    check("OCR 正常时能读到血量", r_mo.boss_hp_visible() is True)
    _before = _calls["n"]
    # 另一个窗口（另一个线程）占着 OCR 锁
    _held = threading.Event()
    _free = threading.Event()

    def _holder():
        df._OCR_LOCK.acquire()
        _held.set()
        _free.wait(3.0)
        df._OCR_LOCK.release()

    _ht = threading.Thread(target=_holder, daemon=True)
    _ht.start()
    _held.wait(2.0)
    try:
        r_mo._hp_ocr_at = -1.0
        _t0 = g_mo.t
        got = r_mo.boss_hp_visible()
        _dt = g_mo.t - _t0
    finally:
        _free.set()
        _ht.join(2.0)
    check("别的窗口在 OCR 时：立刻返回、不调用 OCR",
          got is True and _calls["n"] == _before, f"calls={_calls['n']}")
    check("跳过时不会卡住（耗时≈0）", _dt < 0.2, f"{_dt:.2f}s")
    check("跳过时打了标记（外层据此不记漏读）", r_mo._hp_skipped is True)
    r_mo._hp_ocr_at = -1.0
    r_mo.boss_hp_visible()
    check("正常读到后跳过标记清掉", r_mo._hp_skipped is False)
finally:
    df.app.ocr_text_from_bgra = _real_ocr2

# ---- 打怪期间完全不碰鼠标（只发后台按键）----
class _InputSpy(FakeGame):
    def __init__(self):
        super().__init__()
        self.kinds = []

    def tap(self, name):
        self.kinds.append(("tap", name))
        return super().tap(name)

    def click_norm(self, point):
        self.kinds.append(("click",))
        return super().click_norm(point)


g_spy = _InputSpy()
r_spy = df.DungeonRunner(g_spy, build_profile(), log=lambda _s: None)
r_spy.hp_now = lambda: 5000
r_spy.combat(2.0, desc="打怪验证")
check("打怪期间一次鼠标点击都没有（鼠标在哪都能打）",
      not any(k[0] == "click" for k in g_spy.kinds), str(g_spy.kinds[:6]))
check("打怪期间在发 A / 拾取空格",
      ("tap", "a") in g_spy.kinds and ("tap", "space") in g_spy.kinds,
      str(g_spy.kinds[:6]))

# ---- 打怪挂机走后台（不需要窗口在前台）----
class _FgGame(FakeGame):
    def __init__(self):
        super().__init__()
        self.pinned = 0
        self.restored = 0

    def pin_user_foreground(self):
        self.pinned += 1

    def restore_user_foreground(self, quiet=False):
        self.restored += 1


p_bg = build_profile()
p_bg["fatigue"] = {"enabled": True, "low": -600, "high": 600,
                   "pt": [0.1, 0.9], "roi": [0.4, 0.05, 0.2, 0.05]}
p_bg["loop"] = dict(p_bg["loop"], link_fatigue=True, fatigue_every=10.0,
                    default_action="farm")
p_bg["farm"]["farm_pt"] = [0.20, 0.30]
g_bg = _FgGame()
logs_bg = []
r_bg = df.DungeonRunner(g_bg, p_bg, log=logs_bg.append)
_bg_vals = [0, -700]
_bg_i = {"i": 0}


def _bg_fatigue(**_kw):
    v = _bg_vals[min(_bg_i["i"], len(_bg_vals) - 1)]
    _bg_i["i"] += 1
    return v, 1000, ""


r_bg.fatigue_check = _bg_fatigue
r_bg.run_round()
check("打怪前记下你的窗口、到点后把前台还给你",
      g_bg.pinned >= 1 and g_bg.restored >= 1,
      f"pinned={g_bg.pinned} restored={g_bg.restored}")
check("打怪挂机日志写明后台发键",
      any("后台 PostMessage 发送" in l for l in logs_bg),
      str([l for l in logs_bg if "后台" in l]))
check("识别阈值可配（sim / sim_loose / poll）",
      all(k in df.DEFAULT_PROFILE["detect"]
          for k in ("sim", "sim_loose", "ink_min", "poll")))

# ---- 9) 停止事件 ----------------------------------------------------
stop = threading.Event()
stop.set()
g9 = FakeGame()
r9 = df.DungeonRunner(g9, build_profile(), log=lambda _s: None, stop_event=stop)
r9.run_round()
check("停止事件立即生效", g9.t < 10.0, f"t={g9.t:.1f}")

# ---- 10) 开地图 / 盲点保护（按 3.25.17 的做法：不靠画面猜） --------------
# 3.25.17 的做法：抢前台 → 按 M → 等 0.8s → 点地图点。
# 现在只加了两个“确定性”的保险，不再用画面差异判断地图开没开：
#   · 上次按了 M 但还没点成功 → 地图很可能还开着，下次不再按 M；
#   · 没抢到前台 → 按 M 会被吃掉 → 这一次不点（避免点到世界里走偏）。
class MapToggleGame(FakeGame):
    """地图开/关的假窗口：按 M 切换，click_norm 可以设置成功/失败。"""

    def __init__(self, click_ok=True, foreground_ok=True):
        super().__init__()
        self.click_ok = click_ok
        self.foreground_ok = foreground_ok
        self.map_open = False

    def ensure_foreground(self):
        return self.foreground_ok

    def tap(self, name):
        self.actions.append(("tap", name))
        if name == "m":
            self.map_open = not self.map_open
        return True

    def click_norm(self, point, keep_cursor=False):
        ok = super().click_norm(point)
        return ok and self.click_ok


def make_map_runner(game, **over):
    prof = build_profile(**over)
    prof.setdefault("enter", {})["recover_esc"] = over.pop("recover_esc", 0)
    r = df.DungeonRunner(game, prof, log=lambda _s: None)
    return r


g_map = MapToggleGame()
r_map = make_map_runner(g_map)
_m0 = [a for a in g_map.actions if a == ("tap", "m")]
_ok0 = r_map.open_map()
_m1 = [a for a in g_map.actions if a == ("tap", "m")]
check("开地图：没开过就按 M 一次（3.25.17 做法）",
      _ok0 is True and len(_m0) == 0 and len(_m1) == 1 and r_map._map_assumed_open,
      f"m={len(_m1)} assumed={r_map._map_assumed_open}")

_click_ok = r_map._click_map_point((0.2, 0.3), r_map._last_map_frame)
check("点地图：点成功后状态回到“没开”（下次会重新按 M）",
      _click_ok is True and r_map._map_assumed_open is False)
r_map.open_map()
_m2 = [a for a in g_map.actions if a == ("tap", "m")]
check("开地图：上一轮点成功了 → 下一次会重新按 M",
      len(_m2) == 2, f"m={len(_m2)}")

# 点击失败 → 地图还开着 → 下次不要再按 M（再按就关掉）
g_fail = MapToggleGame(click_ok=False)
r_fail = make_map_runner(g_fail)
r_fail.open_map()
_ok_fail = r_fail._click_map_point((0.2, 0.3))
_m_after_fail = [a for a in g_fail.actions if a == ("tap", "m")]
r_fail.open_map()
_m_after_fail2 = [a for a in g_fail.actions if a == ("tap", "m")]
check("点击失败：地图状态保持“开着”，下一次不再按 M（防止把地图按关）",
      _ok_fail is False and r_fail._map_assumed_open is True
      and len(_m_after_fail) == 1 and len(_m_after_fail2) == 1,
      f"ok={_ok_fail} m={len(_m_after_fail2)}")

# 没抢到前台 → 按 M 会被吃掉 → open_map 返回 False，_goto 一下都不点
g_fg = MapToggleGame(foreground_ok=False)
g_fg.hwnd = 0x1234
r_fg = make_map_runner(g_fg)
_ok_fg = r_fg.open_map()
_goto_ok = r_fg._goto((0.2, 0.3), 1.0, "走偏测试点")
check("没抢到前台：open_map 返回 False，不去点地图点",
      _ok_fg is False and _goto_ok is False
      and not [a for a in g_fg.actions if a[0] == "click"]
      and not [a for a in g_fg.actions if a == ("tap", "m")],
      f"open={_ok_fg} goto={_goto_ok}")

# 地图还开着就别开打（这是“乱打怪”的直接原因：在地图界面上打怪）
g_fight = MapToggleGame()
r_fight = make_map_runner(g_fight)
r_fight._map_assumed_open = True
_ok_fight = r_fight.fight_until_finish()
check("地图还开着：拒绝开打（不会在地图界面上“乱打怪”）",
      _ok_fight is False
      and not [a for a in g_fight.actions if a == ("tap", "a")],
      f"ok={_ok_fight}")

# 回收界面：只有“按了 M 但没点成功”才按 ESC
def make_rec(recover_esc, assumed):
    g = MapToggleGame()
    p = build_profile()
    p["enter"]["recover_esc"] = recover_esc
    r = df.DungeonRunner(g, p, log=lambda _s: None)
    r._map_assumed_open = assumed
    return g, r


for _esc, _asm, _want, _name in (
        (0, False, 0, "配置 0 次 → 一下都不按（不会打开设置）"),
        (0, True, 0, "配置 0 次 + 地图可能开着 → 也不按，等下次直接点"),
        (1, False, 1, "显式配了 1 次 → 按 3.25.17 的做法收一下"),
        (1, True, 1, "按了 M 没点成功 + 配 1 次 → 按 1 次"),
        (2, True, 2, "配置 2 次 → 按 2 次")):
    g, r = make_rec(_esc, _asm)
    r.recover_ui("测试")
    n = len([a for a in g.actions if a == ("tap", "esc")])
    check(f"回收界面：{_name}", n == _want, f"esc={n} want={_want}")

print()
if fails:
    print("FAIL:", fails)
    sys.exit(1)
print("PASS: 副本引擎 v3.21（后台按键 + 连续挂机 + 抢占开关 + 喝药/仓库/联动）全部通过")
