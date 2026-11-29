# -*- coding: utf-8 -*-
"""结构化步骤日志（flow_log.py）自检。

跑法：python verify_flow_log.py

覆盖：
  · StepLog 写 .jsonl + .log，步骤有 start/ok/fail/metric，summary 有失败步骤
  · report() 能把一个 trace 变成人看得懂的步骤表（含失败原因）
  · diagnose() 按关键数字给出可能原因（开图/寻路/找BOSS）
  · 只保留最近 N 轮（_prune）
  · DungeonRunner 真跑一小段 → trace 里能看到「开图 / 寻路」步骤和 summary
  · 假窗口（hwnd=0）不写 trace，不会把真日志挤掉
"""
import json
import os
import tempfile

import numpy as np

import flow_log as fl

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f"  {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def read(path):
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


TMP = tempfile.mkdtemp(prefix="cck_trace_")
fl.trace_dir = lambda: TMP

# ---------------------------------------------------------------------------
# 1) 基本写入
# ---------------------------------------------------------------------------
logs = []
sl = fl.StepLog("测试", 0x1234, log=logs.append, title="自检")
st1 = sl.start("开图", 按键="m", 前台="本窗口")
st1.metric(diff=0.05, still=0.002)
st1.fail("地图没打开")
st2 = sl.start("寻路", 点=(0.2, 0.3))
st2.metric(d12=0.14, 压着="本窗口")
st2.ok(到达="锚点命中")
summary_text = sl.summary(False, "地图没打开")

recs = read(sl.jsonl_path)
evs = [r.get("ev") for r in recs]
check("jsonl 里有 run_start/start/metric/ok/fail/summary",
      evs[:1] == ["run_start"] and "start" in evs and "metric" in evs
      and "ok" in evs and "fail" in evs and evs[-1] == "summary", str(evs))
check("summary 里带 steps 和失败原因",
      recs[-1].get("ok") is False and recs[-1].get("reason") == "地图没打开"
      and len(recs[-1].get("steps") or []) == 2, str(recs[-1])[:200])
check(".log 文件也写了（人类可读）", os.path.exists(sl.log_path)
      and "开图" in open(sl.log_path, encoding="utf-8").read())
check("界面日志回调也收到了（带步骤号）",
      any("[S01]" in l for l in logs) and any("[S02]" in l for l in logs))
check("summary 文本里有“失败在”和可能原因",
      "失败在 S01" in summary_text and "可能原因" in summary_text,
      summary_text[:200])
check("ok/fail 重复调用不会记两次",
      (lambda: (st1.fail("again"), len([r for r in read(sl.jsonl_path)
                                       if r.get("ev") == "fail"]))[1])() == 1)

# ---------------------------------------------------------------------------
# 2) report() / diagnose()
# ---------------------------------------------------------------------------
rep = fl.report(path=sl.jsonl_path)
check("report 里有版本/结果/步骤表",
      "版本" in rep and "结果：失败" in rep and "S01 开图" in rep, rep[:300])
check("report 里有最后几行日志", "最后 40 行日志" in rep)

st_open = fl.Step(None, 1, "开图", {})
st_open.metrics = {"diff": 0.01}
check("diagnose：按M后画面几乎没变 → 指向 M 没生效",
      "M 没生效" in fl.diagnose(st_open), fl.diagnose(st_open))
st_fg = fl.Step(None, 2, "开图", {})
st_fg.metrics = {"前台": False}
check("diagnose：没抢到前台 → 提示被别的窗口吃掉",
      "前台" in fl.diagnose(st_fg), fl.diagnose(st_fg))
st_path = fl.Step(None, 3, "寻路", {})
st_path.metrics = {"d12": 0.0, "压着": "本窗口", "前台": "本窗口"}
check("diagnose：点完画面完全没变 → 点击没生效",
      "没生效" in fl.diagnose(st_path), fl.diagnose(st_path))
st_cover = fl.Step(None, 4, "寻路", {})
st_cover.metrics = {"d12": 0.2, "压着": "0xB10AA", "前台": "本窗口"}
check("diagnose：点击点被别的窗口压着 → 窗口重叠",
      "窗口重叠" in fl.diagnose(st_cover), fl.diagnose(st_cover))
st_boss = fl.Step(None, 5, "找BOSS", {})
st_boss.metrics = {"最相似": 0.21}
check("diagnose：BOSS 相似度太低 → 样本不对/没到",
      "样本" in fl.diagnose(st_boss), fl.diagnose(st_boss))

# ---------------------------------------------------------------------------
# 3) 只保留最近 N 轮
# ---------------------------------------------------------------------------
for i in range(5):
    with open(os.path.join(TMP, f"x_1_{i}.jsonl"), "w", encoding="utf-8") as fh:
        fh.write("{}\n")
    with open(os.path.join(TMP, f"x_1_{i}.log"), "w", encoding="utf-8") as fh:
        fh.write("x\n")
fl._prune(TMP, keep=3)
left = sorted(n for n in os.listdir(TMP) if n.startswith("x_1_"))
check("_prune 只留最近 N 轮（.jsonl 和 .log 一起清）",
      len([n for n in left if n.endswith(".jsonl")]) <= 3
      and len(left) <= 6, str(left))

# ---------------------------------------------------------------------------
# 4) DungeonRunner 真跑一小段 → trace 里有步骤
# ---------------------------------------------------------------------------
import dungeon_flow as df


class FakeGame:
    hwnd = 0
    client_size = (1280, 720)
    alive = lambda self: True
    minimized = lambda self: False
    prefix = ""

    def __init__(self, hwnd=0x1234, fg_ok=True):
        self.hwnd = hwnd
        self.fg_ok = fg_ok
        self.t = 0.0
        self.actions = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, float(s))

    def tap(self, name, hold=0.05):
        self.actions.append(("tap", name))
        return True

    def grab(self):
        arr = np.full((120, 200, 4), 40, np.uint8)
        arr[..., 3] = 255
        return (200, 120, arr.tobytes())

    def snapshot(self, tag):
        self.actions.append(("snap", tag))

    def click_norm(self, point, keep_cursor=False):
        self.actions.append(("click", point))
        return True

    def ensure_foreground(self):
        return self.fg_ok

    def activate(self):
        return self.fg_ok

    def input_mode(self):
        return "hybrid"

    def allow_grab(self):
        return True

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


prof = df._merge(df.DEFAULT_PROFILE, {
    "keys": {"open_map": "m", "pickup": "space"},
    "mount": {"enabled": False},
    "farm": {"hp_threshold": 0},
})
prof["detect"] = dict(prof.get("detect") or {})
prof["detect"]["settings_esc"] = False

game = FakeGame()
import win32gui as _wg
_orig_fg = _wg.GetForegroundWindow
_wg.GetForegroundWindow = lambda: game.hwnd      # 假装游戏在前台（只读桩）
try:
    r = df.DungeonRunner(game, prof, log=lambda _s: None)
    r._new_trace("自检")
    r.open_map()
    r._goto((0.2, 0.3), 0.4, "测试点", sleep_after=False)
    r._round_summary(True, "")
finally:
    _wg.GetForegroundWindow = _orig_fg
trace_path = r.trace.jsonl_path
trecs = read(trace_path)
tnames = [x.get("name") for x in trecs if x.get("ev") == "start"]
check("副本流程的 trace 里有「开图 / 寻路」步骤",
      "开图" in tnames and "寻路" in tnames, str(tnames))
check("副本流程的 trace 有 summary（成功）",
      trecs[-1].get("ev") == "summary" and trecs[-1].get("ok") is True,
      str(trecs[-1])[:160])
_click = [a for a in game.actions if a[0] == "click"]
check("trace 里记了点击坐标", any(x.get("ev") == "metric" for x in trecs)
      and len(_click) == 1, str(_click))

# 没抢到前台 → 寻路失败，summary 里有失败步骤
game2 = FakeGame(fg_ok=False)
r2 = df.DungeonRunner(game2, prof, log=lambda _s: None)
r2._new_trace("自检失败")
ok2 = r2._goto((0.2, 0.3), 0.2, "测失败")
r2._round_summary(False, "开图失败")
t2 = read(r2.trace.jsonl_path)
check("没抢到前台：寻路失败 + summary 记录失败步骤",
      ok2 is False and t2[-1].get("ev") == "summary"
      and t2[-1].get("ok") is False
      and any(s.get("ok") is False
              for s in (t2[-1].get("steps") or [])), str(t2[-1])[:200])

# 假窗口 hwnd=0 不写 trace
game3 = FakeGame(hwnd=0)
r3 = df.DungeonRunner(game3, prof, log=lambda _s: None)
r3._new_trace("假窗口")
check("假窗口（hwnd=0）不创建 trace 文件", r3.trace is None)

# 报告落盘
saved = fl.save_report("测试报告")
check("save_report 能把报告写到文件",
      bool(saved) and os.path.exists(saved)
      and open(saved, encoding="utf-8").read() == "测试报告", str(saved))

print()
if fails:
    print("FAIL:", fails)
    raise SystemExit(1)
print("PASS: 结构化步骤日志（trace/log/report）自检通过")
