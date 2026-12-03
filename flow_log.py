#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""结构化步骤日志（排查用）。

为什么要这个：
    以前只有一个 flow_debug.log（纯文本），出问题只能一行行翻，而且
    “哪一步失败、当时的关键数字是多少”看不出来。现在每个 runner（副本流程 /
    跨图 / 自动化）都有一个 StepLog：

      · 人看的：还是走界面那套 log()，但每行前面带步骤号，成对出现：
          [S07] 开图(开图键=m) … START: 窗口=0x30FAE 前台=本窗口
          [S07] 开图(开图键=m) … OK 0.91s  diff=0.14 still=0.002 hint=像真的开了
      · 机器看的：%APPDATA%\\CreatureCuriosKeyer\\trace\\<类型>_<句柄>_<时间>.jsonl
          每行一个 JSON：{"ev":"start|metric|ok|fail|note|summary", ...}
        同目录还有一份同名的 .log（这一轮的人类可读日志）。
      · 一轮结束时写一条 summary：成功/失败、失败在哪一步、每步耗时和关键指标；
        界面日志里会打一段「诊断摘要」，可以直接复制发人。

特点：
    · 只保留最近 KEEP_FILES 个 trace 文件（默认 30 轮），不会无限涨；
    · 所有写盘异常都吞掉——日志出问题也绝不影响挂机（StepLog 不会抛异常）。
"""

from __future__ import annotations

import datetime
import json
import os
import threading
import time
from typing import Callable, Optional

try:
    import creature_curios_keyer as app
except Exception:  # pragma: no cover - 单独跑本文件时也能用
    app = None


TRACE_DIR_NAME = "trace"
KEEP_FILES = 10          # 最多保留 10 轮（每轮 1 个 .jsonl + 1 个 .log）
MAX_LOG_BYTES = 1024 * 1024       # 单个 .log 最多 1MB（4 开时省内存）

_IO_LOCK = threading.Lock()


def trace_dir() -> str:
    if app is not None:
        base = app._data_folder()
    else:
        base = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                            "CreatureCuriosKeyer")
    folder = os.path.join(base, TRACE_DIR_NAME)
    try:
        os.makedirs(folder, exist_ok=True)
    except Exception:
        pass
    return folder


def _prune(folder: str, keep: int = KEEP_FILES) -> None:
    """只留最近 keep 轮（按修改时间），.jsonl 和 .log 一起清。"""
    try:
        names = [n for n in os.listdir(folder)
                 if n.endswith(".jsonl") or n.endswith(".log")]
        if not names:
            return
        files = []
        for n in names:
            p = os.path.join(folder, n)
            try:
                files.append((os.path.getmtime(p), p))
            except OSError:
                continue
        files.sort(reverse=True)
        # 按“轮”算：每轮一个 .jsonl，把它的 .log 一起留
        keep_stems = set()
        for _t, p in files:
            if p.endswith(".jsonl"):
                keep_stems.add(p[:-len(".jsonl")])
                if len(keep_stems) >= keep:
                    break
        # 两遍：先把不在 keep 里的全删掉（.jsonl 和 .log 都删，别留孤儿）
        for _t, p in files:
            stem = p[:-len(".jsonl")] if p.endswith(".jsonl") else p[:-len(".log")]
            if stem in keep_stems:
                continue
            try:
                os.remove(p)
            except OSError:
                pass
    except Exception:
        pass


def _stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


def _fmt(value) -> str:
    """把字段值压成一行短文本（太长就截断）。"""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    if isinstance(value, (tuple, list)):
        try:
            if all(isinstance(v, (int, float)) for v in value):
                return "(" + ", ".join(f"{float(v):.3f}".rstrip("0").rstrip(".")
                                      for v in value) + ")"
            return "[" + ",".join(str(v) for v in value[:4]) + "]"
        except Exception:
            return str(value)
    text = str(value).replace("\n", " ")
    return text if len(text) <= 60 else text[:57] + "…"


class Step:
    """一步。start() 时创建，ok()/fail() 时结束（重复调用只算一次）。"""

    def __init__(self, log: "StepLog", sid: int, name: str, fields: dict):
        self.log = log
        self.sid = sid
        self.no = f"S{sid:02d}"
        self.name = name
        self.fields = dict(fields or {})
        self.t0 = time.monotonic()
        self.done = False
        self.passed = False
        self.reason = ""
        self.metrics: dict = {}
        self._seen = []

    # ---- 内部 ----
    def _kv(self, data: dict) -> str:
        bits = []
        for k, v in (data or {}).items():
            if v is None or v == "":
                continue
            bits.append(f"{k}={_fmt(v)}")
        return "  ".join(bits)

    def _emit(self, ev: str, extra: dict) -> None:
        self.log._write(ev, self.no, self.name, extra)

    def _human(self, text: str) -> None:
        self.log._human(f"[{self.no}] {text}")

    # ---- 对外 ----
    def note(self, text: str) -> None:
        """只写人类可读日志（带步骤号）。"""
        try:
            self._human(f"{self.name} … {text}")
            self._emit("note", {"text": str(text)})
        except Exception:
            pass

    def metric(self, **fields) -> None:
        """记一组关键数字（不会结束这一步）。"""
        try:
            self.metrics.update(fields)
            kv = self._kv(fields)
            if kv:
                self._human(f"{self.name} · {kv}")
            self._emit("metric", fields)
        except Exception:
            pass

    def ok(self, **fields) -> None:
        try:
            if self.done:
                return
            self.done = True
            self.passed = True
            self.metrics.update(fields)
            if fields:
                self._human(f"{self.name} · {self._kv(fields)}")
            dur = time.monotonic() - self.t0
            self._human(f"{self.name} … OK {dur:.2f}s"
                        + (f"  {self._kv(self.metrics)}" if self.metrics else ""))
            self._emit("ok", {"dur": round(dur, 3), **self.metrics})
        except Exception:
            pass

    def fail(self, reason: str = "", **fields) -> None:
        try:
            if self.done:
                return
            self.done = True
            self.passed = False
            self.reason = str(reason or fields.pop("reason", "") or "")
            self.metrics.update(fields)
            dur = time.monotonic() - self.t0
            self._human(f"{self.name} … FAIL {dur:.2f}s  "
                        f"原因={self.reason or '?'}"
                        + (f"  {self._kv(self.metrics)}" if self.metrics else ""))
            self._emit("fail", {"dur": round(dur, 3), "reason": self.reason,
                                **self.metrics})
        except Exception:
            pass

    # 上下文管理器写法（可选）：with r.trace.start("x") as st: ... 自动 ok
    def __enter__(self) -> "Step":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self.fail(f"{exc_type.__name__}: {exc}")
            return False
        if not self.done:
            self.ok()
        return False


class StepLog:
    """一个 runner 一份：写界面日志 + 本轮 .log/.jsonl。"""

    def __init__(self, kind: str, hwnd: int = 0,
                 log: Optional[Callable[[str], None]] = None,
                 title: str = ""):
        self.kind = str(kind or "flow")
        self.hwnd = int(hwnd or 0)
        self._log = log or (lambda _s: None)
        self.title = str(title or "")
        self.started = time.time()
        self.steps: list[Step] = []
        self.seq = 0
        self.closed = False
        self.failed_step: Optional[Step] = None
        self.notes: list[str] = []      # 给报告用的最近人类日志
        stem = f"{self.kind}_{self.hwnd:X}_{_stamp()}"
        folder = trace_dir()
        self.jsonl_path = os.path.join(folder, stem + ".jsonl")
        self.log_path = os.path.join(folder, stem + ".log")
        self._pruned = False
        self._write("run_start", "-", "", {
            "kind": self.kind, "hwnd": f"0x{self.hwnd:X}", "title": self.title,
            "version": getattr(app, "APP_VERSION", "?"),
        })

    # ---- 内部 ----
    def _human(self, text: str) -> None:
        line = f"{text}"
        try:
            self._log(line)
        except Exception:
            pass
        if len(self.notes) < 400:
            self.notes.append(line)
        try:
            with _IO_LOCK:
                if os.path.exists(self.log_path) \
                        and os.path.getsize(self.log_path) > MAX_LOG_BYTES:
                    # 本轮日志太大就只保留后半（很少见）
                    with open(self.log_path, "rb") as fh:
                        fh.seek(-MAX_LOG_BYTES // 2, os.SEEK_END)
                        data = fh.read()
                    with open(self.log_path, "wb") as fh:
                        fh.write(data)
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    stamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
                    fh.write(f"[{stamp}] {text}\n")
        except Exception:
            pass
        if not self._pruned:
            self._pruned = True
            _prune(os.path.dirname(self.jsonl_path))

    def _write(self, ev: str, no: str, name: str, fields: dict) -> None:
        rec = {
            "t": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "ev": ev,
            "step": no,
            "name": name,
            "hwnd": f"0x{self.hwnd:X}",
        }
        if fields:
            rec.update(fields)
        try:
            with _IO_LOCK:
                with open(self.jsonl_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ---- 对外 ----
    def start(self, name: str, **fields) -> Step:
        self.seq += 1
        st = Step(self, self.seq, str(name), fields)
        self.steps.append(st)
        try:
            kv = st._kv(fields)
            self._human(f"[{st.no}] {st.name} … START:" + (f" {kv}" if kv else ""))
            st._emit("start", fields)
        except Exception:
            pass
        return st

    def note(self, text: str) -> None:
        """不属于某一步的日志（也落进本轮 .log）。"""
        try:
            self._human(text)
            self._write("note", "-", "", {"text": str(text)})
        except Exception:
            pass

    def summary(self, ok: bool, reason: str = "", **extra) -> str:
        """一轮结束：写 summary + 返回一段人类可读的「诊断摘要」。"""
        if self.closed:
            return ""
        self.closed = True
        dur = time.time() - self.started
        rows = []
        for st in self.steps:
            rows.append({
                "step": st.no, "name": st.name,
                "ok": bool(st.passed) if st.done else None,
                "dur": round(time.monotonic() - st.t0, 3) if not st.done else None,
                "reason": st.reason,
                "metrics": st.metrics,
            })
        failed = [st for st in self.steps if st.done and not st.passed]
        if failed and not reason:
            reason = failed[-1].reason or failed[-1].name
        self._write("summary", "-", "", {
            "ok": bool(ok), "reason": reason, "dur": round(dur, 1),
            "steps": rows, **extra,
        })
        lines = [f"=== 诊断摘要（{self.kind} 0x{self.hwnd:X}）===",
                 f"结果：{'成功' if ok else '失败'}  用时 {dur:.0f}s"
                 + (f"  原因：{reason}" if reason else "")]
        for st in self.steps:
            flag = ("OK  " if st.passed else "FAIL") if st.done else "未完成"
            d = (time.monotonic() - st.t0) if not st.done else 0.0
            extra_txt = ("  " + st._kv(st.metrics)) if st.metrics else ""
            lines.append(f"  {st.no} {st.name:<16} {flag}"
                         + (f" {d:5.1f}s" if not st.done else "")
                         + (f"  原因={st.reason}" if st.reason else "")
                         + extra_txt)
        if failed:
            st = failed[-1]
            lines.append(f"→ 失败在 {st.no}「{st.name}」：{st.reason or '（没写原因）'}")
            hint = diagnose(st)
            if hint:
                lines.append(f"→ 可能原因：{hint}")
        lines.append(f"→ 详细日志：{self.log_path}")
        lines.append(f"→ 机器可读：{self.jsonl_path}")
        text = "\n".join(lines)
        try:
            self._human(text)
        except Exception:
            pass
        return text


def diagnose(step: Step) -> str:
    """根据失败步骤的关键数字给一句人话（启发式，不是结论）。"""
    m = step.metrics or {}
    name = step.name

    def num(key, default=None):
        try:
            return float(m.get(key))
        except (TypeError, ValueError):
            return default

    if "开图" in name:
        diff = num("diff")
        if m.get("前台") is False or m.get("前台") == "否":
            return "没抢到前台，开图键 M 很可能被别的窗口吃掉了"
        if diff is not None and diff < 0.04:
            return "按 M 后画面几乎没变 → M 没生效（窗口不在前台/被抢焦点/游戏没响应）"
        if m.get("已开过"):
            return "程序认为地图还开着（上一次没点成功），这次没有再按 M"
        return "地图没打开（看 diff/hint，审批一下是不是被别的窗口挡住）"
    if "寻路" in name or "点地图" in name:
        d12 = num("d12")
        if m.get("压着") not in (None, "本窗口"):
            return f"点击点上压着别的窗口（{m.get('压着')}）→ 窗口重叠，点没落到游戏里"
        if m.get("前台") not in (None, "本窗口"):
            return f"点击时游戏不在前台（前台是 {m.get('前台')}）"
        if d12 is not None and d12 < 0.01:
            return "点完画面完全没变 → 这一下点击没生效（或点到的地方游戏不认）"
        if m.get("ocr_像地图"):
            return "点完画面还是地图界面 → 点没落到地图上（地图没开/点空了）"
        if d12 is not None and d12 >= 0.01:
            return ("点完画面在动（角色走了），但没走到目标 → 点位/地图视角不对，"
                    "或者路上被挡住（用「试运行标定点」看单个点准不准）")
        return "没走到目标（看 d06/d12 和 OCR 那一行判断是没走还是走偏）"
    if "BOSS" in name or "找BOSS" in name:
        sim = num("最相似")
        if sim is not None and sim < 0.6:
            return "画面和「BOSS 身形」样本差太多 → 样本不对（可能在地图开着时采的）或角色没到"
        return "到了位置但没认到 BOSS（看相似度/占比；必要时重新框 BOSS 身形并采样本）"
    if "打怪" in name or "打BOSS" in name:
        if m.get("地图还开着"):
            return "地图还开着就开打了（应该被拦住；把日志发我）"
        return "打怪阶段没结束（判死方式/血量区域可能不对）"
    if "进本" in name:
        return "进本没完成（看弹窗相似度/进度条）"
    return ""


def report(path: Optional[str] = None, last_runs: int = 3) -> str:
    """把一个（或最近几个）trace 生成分析文本。接口给界面/命令行共用。"""
    folder = trace_dir()
    files = []
    if path:
        files = [path]
    else:
        try:
            names = [n for n in os.listdir(folder) if n.endswith(".jsonl")]
        except Exception:
            names = []
        paths = [os.path.join(folder, n) for n in names]
        paths.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        files = paths[:max(1, int(last_runs))]
    if not files:
        return "（还没有 trace 日志；跑一轮之后再看）"
    out = []
    for p in reversed(files):
        out.append(_report_one(p))
    return "\n\n".join(out)


def _report_one(path: str) -> str:
    records = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except Exception:
                    continue
    except Exception as exc:
        return f"读不了 {path}：{exc}"
    if not records:
        return f"{os.path.basename(path)}：空"
    start = next((r for r in records if r.get("ev") == "run_start"), {})
    summary = next((r for r in reversed(records) if r.get("ev") == "summary"), {})
    lines = [f"===== {os.path.basename(path)} ====="]
    if start:
        lines.append(f"版本 {start.get('version')}  窗口 {start.get('hwnd')} "
                     f"{start.get('title') or ''}".rstrip())
    ok = summary.get("ok")
    lines.append("结果：" + ("成功" if ok else ("失败" if ok is False else "没有 summary"))
                 + (f"  原因：{summary.get('reason')}" if summary.get("reason") else "")
                 + (f"  用时 {summary.get('dur')}s" if summary.get("dur") else ""))
    steps = summary.get("steps") or []
    if steps:
        lines.append("步骤：")
        for s in steps:
            flag = ("OK  " if s.get("ok") else ("FAIL" if s.get("ok") is False
                                                else "未完成"))
            met = s.get("metrics") or {}
            met_txt = "  ".join(f"{k}={_fmt(v)}" for k, v in met.items())
            lines.append(f"  {s.get('step')} {str(s.get('name')):<18} {flag} "
                         f"{s.get('dur') if s.get('dur') is not None else ''}"
                         + (f"  原因={s.get('reason')}" if s.get("reason") else "")
                         + (f"  {met_txt}" if met_txt else ""))
        failed = [s for s in steps if s.get("ok") is False]
        if failed:
            st = failed[-1]
            lines.append(f"→ 失败在 {st.get('step')}「{st.get('name')}」："
                         f"{st.get('reason') or '（没写原因）'}")
    else:
        # 没有 summary（比如程序被强杀）：直接列步骤
        lines.append("步骤（没有 summary，程序可能被强杀）：")
        for r in records:
            if r.get("ev") in ("start", "ok", "fail"):
                bits = {k: v for k, v in r.items()
                        if k not in ("t", "ev", "step", "name", "hwnd")}
                lines.append(f"  {r.get('step')} {r.get('name')} {r.get('ev')} "
                             + "  ".join(f"{k}={_fmt(v)}" for k, v in bits.items()))
    log_path = path[:-len(".jsonl")] + ".log"
    if os.path.exists(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                tail = fh.readlines()[-40:]
            lines.append("最后 40 行日志：")
            lines.extend("  " + t.rstrip() for t in tail)
        except Exception:
            pass
    return "\n".join(lines)


def save_report(text: Optional[str] = None, last_runs: int = 3) -> str:
    """生成报告并写文件，返回文件路径。"""
    text = text if text is not None else report(last_runs=last_runs)
    target = os.path.join(os.path.dirname(trace_dir()),
                          f"report_{_stamp()}.txt")
    try:
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(text)
    except Exception:
        return ""
    return target


if __name__ == "__main__":  # 命令行：python flow_log.py [轮数]
    import sys

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    n = 1
    if len(sys.argv) > 1:
        try:
            n = max(1, int(sys.argv[1]))
        except ValueError:
            n = 1
    print(report(last_runs=n))
