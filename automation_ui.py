#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动化合页（主界面「自动化合」标签页）

批一：① 锻造 → ② 宠物存取（存装备进宠物、等充能、取出，往返 N 次）。
流程实现在 automation_flow.py，这页只负责标定 + 参数 + 日志。

往后加步骤的约定：
  · 界面：写一个 _build_xxx() 返回 QWidget，插到 __init__ 的 root.addWidget 里
  · 参数：都放在 self.settings（automation_flow.DEFAULTS 的结构）里，
    改了调 self._save()，0.5 秒防抖写 automation.json
  · 跑流程：automation_flow.AutomationRunner，QThread 里跑，F9 停止
"""

from __future__ import annotations

import datetime
import json
import os
import threading
from typing import Optional

import creature_curios_keyer as app
import automation_flow as af
import dungeon_flow as df

try:
    import win32gui
except ImportError:  # pragma: no cover
    win32gui = None  # type: ignore

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

# 和副本页用同一套浅色样式；dungeon_ui 万一没加载成功也不至于整页变黑
try:
    from dungeon_ui import LIGHT_QSS, pick_point, qimage_from_frame
except Exception:  # pragma: no cover
    LIGHT_QSS = ""
    pick_point = None
    qimage_from_frame = None

SETTINGS_NAME = "automation.json"
SLOT_SINGLE = 9          # 单开用的槽位号（多开是 0~3，别撞）


def settings_path() -> str:
    return os.path.join(df._base_dir(), SETTINGS_NAME)


def load_settings() -> dict:
    try:
        with open(settings_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data: dict) -> str:
    path = settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    return path


def _hint(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setWordWrap(True)
    lab.setObjectName("muted")
    return lab


def pick_anchor(parent, hwnd: int, current: Optional[dict], title: str,
                info: str) -> Optional[dict]:
    """框一块「识别区域」，返回 {roi, grid, sig, sim}（和副本页同一套算法）。"""
    if not hwnd:
        QMessageBox.warning(parent, "没有绑定窗口",
                            "请先到「单开挂机」页绑定游戏窗口。")
        return None
    frame = app.capture_client_bgra(hwnd)[0]
    if frame is None:
        QMessageBox.warning(parent, "截图失败", "抓不到游戏画面（窗口是否最小化？）")
        return None
    cache = {"frame": frame}
    image = qimage_from_frame(frame)

    initial = None
    roi = (current or {}).get("roi")
    if roi:
        w, h = image.width(), image.height()
        initial = (
            int(roi[0] * w), int(roi[1] * h),
            max(5, int(roi[2] * w)), max(3, int(roi[3] * h)),
        )

    def recapture():
        cap = app.capture_client_bgra(hwnd)[0]
        if cap is None:
            return None
        cache["frame"] = cap
        return qimage_from_frame(cap)

    dialog = app.RegionSelectDialog(
        image, initial, recapture, parent, title,
        info + chr(10) + "（框完点「保存区域」；只框固定不变的部分）",
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    rect = dialog.selected_roi()
    if rect is None:
        return None
    f = cache["frame"]
    w, h = f[0], f[1]
    roi_norm = [
        round(rect[0] / w, 6), round(rect[1] / h, 6),
        round(rect[2] / w, 6), round(rect[3] / h, 6),
    ]
    return {
        "roi": roi_norm,
        "grid": 12,
        "sig": df.signature(df.crop_norm(f, roi_norm), 12),
        "sim": 0.85,
        "sim_loose": 0.60,
        "ink_min": 0.05,
        "tol": 18.0,
    }


def pick_roi_only(parent, hwnd: int, current, title: str,
                  info: str) -> Optional[list[float]]:
    """只框区域、不比图（OCR 用）：返回归一化 roi。"""
    if not hwnd:
        QMessageBox.warning(parent, "没有绑定窗口",
                            "请先到「单开挂机」页绑定游戏窗口。")
        return None
    frame = app.capture_client_bgra(hwnd)[0]
    if frame is None:
        QMessageBox.warning(parent, "截图失败", "抓不到游戏画面（窗口是否最小化？）")
        return None
    cache = {"frame": frame}
    image = qimage_from_frame(frame)

    initial = None
    if current:
        w, h = image.width(), image.height()
        initial = (
            int(current[0] * w), int(current[1] * h),
            max(5, int(current[2] * w)), max(3, int(current[3] * h)),
        )

    def recapture():
        cap = app.capture_client_bgra(hwnd)[0]
        if cap is None:
            return None
        cache["frame"] = cap
        return qimage_from_frame(cap)

    dialog = app.RegionSelectDialog(
        image, initial, recapture, parent, title,
        info + chr(10) + "（框完点「保存区域」；四周留一点背景）",
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    rect = dialog.selected_roi()
    if rect is None:
        return None
    f = cache["frame"]
    w, h = f[0], f[1]
    return [
        round(rect[0] / w, 6), round(rect[1] / h, 6),
        round(rect[2] / w, 6), round(rect[3] / h, 6),
    ]


class AutomationThread(QThread):
    """后台跑「锻造 → 宠物存取」，日志用信号回主线程。"""

    line = Signal(str)
    done = Signal(bool)

    def __init__(self, hwnd: int, cfg: dict, dry: bool = False, parent=None,
                 prefix: str = ""):
        super().__init__(parent)
        self.hwnd = int(hwnd)
        self.cfg = cfg
        self.dry = bool(dry)
        self.prefix = prefix
        self.start_delay = 0.0
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        ok = False
        if self.start_delay > 0:
            self.line.emit(f"错开启动：等 {self.start_delay:.1f} 秒再开始"
                           "（多开不要同时抢前台）")
            if self._stop.wait(self.start_delay):
                self.line.emit("已停止")
                self.done.emit(False)
                return
        runner = None
        try:
            runner = af.AutomationRunner(
                self.hwnd, self.cfg, log=self.line.emit,
                stop_event=self._stop, dry=self.dry, prefix=self.prefix,
            )
            ok = runner.run()
        except Exception as exc:  # pragma: no cover
            self.line.emit(f"[错误] {type(exc).__name__}: {exc}")
            ok = False
        finally:
            if runner is not None:
                try:
                    runner.cleanup_on_stop()
                except Exception:
                    pass
        if self._stop.is_set():
            self.line.emit("已停止")
        self.done.emit(ok)


class AutomationTab(QWidget):
    """「自动化合」页：① 锻造 → ② 宠物存取。

    顶部还有「一键模式」：只做 ② 宠物充能取出（识别/定时）+ 原地挂机，
    一键开启/关闭，多开时对所有已选窗口一起生效。
    """

    hotkey_start = Signal()
    hotkey_stop = Signal()

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.settings = af.merge_config(load_settings())
        self.threads: dict[int, AutomationThread] = {}
        self._multi_warned = False
        self._spins: dict[tuple[str, str], QDoubleSpinBox] = {}
        self._loading = True

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(500)
        self._save_timer.timeout.connect(self._save_now)

        self.setStyleSheet(LIGHT_QSS)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        scroll.setWidget(body)
        outer.addWidget(scroll)

        root = QVBoxLayout(body)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)
        root.addWidget(self._build_header())
        root.addWidget(self._build_simple())
        self.box_forge = self._build_forge()
        root.addWidget(self.box_forge)
        root.addWidget(self._build_pet())
        root.addWidget(self._build_farm())
        root.addWidget(self._build_time())
        root.addWidget(self._build_multi())
        root.addWidget(self._build_run())
        root.addStretch(1)

        self._loading = False
        self._refresh_all()
        self._install_hotkeys()

    # ------------------------------------------------------------------
    # 当前游戏窗口
    # ------------------------------------------------------------------
    def _build_header(self) -> QWidget:
        box = QGroupBox("当前游戏窗口")
        row = QHBoxLayout(box)
        self.lbl_window = QLabel("未绑定")
        self.lbl_window.setWordWrap(True)
        btn = QPushButton("刷新")
        btn.setFixedWidth(80)
        btn.clicked.connect(self._refresh_all)
        row.addWidget(self.lbl_window, 1)
        row.addWidget(btn)
        return box

    # ------------------------------------------------------------------
    # 一键模式（简单模式：只做宠物充能 + 原地挂机）
    # ------------------------------------------------------------------
    def _build_simple(self) -> QWidget:
        box = QGroupBox("一键模式：原地挂机 + 宠物充能取出（不做锻造）")
        v = QVBoxLayout(box)

        row = QHBoxLayout()
        self.btn_one_start = QPushButton("▶ 一键开启（挂机 + 宠物充能）")
        self.btn_one_start.setObjectName("primary")
        self.btn_one_start.setMinimumHeight(42)
        self.btn_one_start.setToolTip(
            "对「多开」里所有已选窗口同时开始：原地平A/技能/拾取/喝药 + "
            "按「取出方式」自动或定时取出充能装备。" + chr(10) +
            "一个窗口都没选时，只跑「单开挂机」页绑定的那个窗口。")
        self.btn_one_start.clicked.connect(self._one_click_start)
        self.btn_one_stop = QPushButton("⏹ 一键关闭（全部窗口）")
        self.btn_one_stop.setMinimumHeight(42)
        self.btn_one_stop.setEnabled(False)
        self.btn_one_stop.setToolTip(
            "停止所有窗口的挂机和宠物充能取出；宠物界面还开着会自动按开界面键关掉。")
        self.btn_one_stop.clicked.connect(self._one_click_stop)
        row.addWidget(self.btn_one_start, 2)
        row.addWidget(self.btn_one_stop, 1)
        v.addLayout(row)

        row2 = QHBoxLayout()
        self.chk_simple = QCheckBox("简单模式：跳过 ① 锻造，只做 ② 宠物存取")
        self.chk_simple.setChecked(False)
        self.chk_simple.setToolTip(
            "勾上后「开始 / F8」也只跑宠物充能；不需要标定锻造那一堆点位。")
        self.chk_simple.toggled.connect(self._on_simple_toggled)
        self.chk_simple_forever = QCheckBox("一直循环（点「一键关闭」才停）")
        self.chk_simple_forever.setChecked(True)
        self.chk_simple_forever.setToolTip(
            "不勾就按「② 宠物存取」里的「往返次数」跑完自动停。")
        self.chk_simple_forever.toggled.connect(
            lambda v: self._set_value("simple", "forever", bool(v)))
        row2.addWidget(self.chk_simple)
        row2.addWidget(self.chk_simple_forever)
        row2.addStretch(1)
        v.addLayout(row2)

        v.addWidget(_hint(
            "一键开启 = 原地挂机 + 宠物充能取出（「识别到充能成功就取出」或"
            "「定时到点取出」，按 ② 里的「取出方式」来）。" + chr(10) +
            "一键关闭 = 挂机停 + 充能取出停（F8 / F9 也是一样的效果）。" + chr(10) +
            "多开：先在上面「多开」里选好窗口，一键开启会把它们一起开起来。"))
        return box

    def _on_simple_toggled(self, on: bool) -> None:
        self._set_value("simple", "enabled", bool(on))
        self._apply_simple_visibility()

    def _apply_simple_visibility(self) -> None:
        """简单模式下把「① 锻造」藏掉，并说明「往返次数」会不会生效。"""
        chk_simple = getattr(self, "chk_simple", None)
        simple = bool(chk_simple is not None and chk_simple.isChecked())
        box = getattr(self, "box_forge", None)
        if box is not None:
            box.setVisible(not simple)
        chk_forever = getattr(self, "chk_simple_forever", None)
        if chk_forever is not None:
            chk_forever.setEnabled(simple)
        forever = bool(chk_forever is not None and chk_forever.isChecked())
        spin = getattr(self, "spin_rounds", None)
        if spin is not None:
            spin.setEnabled(not (simple and forever))

    def _one_click_start(self) -> None:
        if self._any_running():
            self._log("已经在运行了（先点「一键关闭」/ F9）")
            return
        self.chk_simple.setChecked(True)
        self.settings.setdefault("simple", {})["enabled"] = True
        self._apply_simple_visibility()
        self._save_now()
        self._log("一键开启：原地挂机 + 宠物充能取出"
                  + ("（一直循环）" if self.chk_simple_forever.isChecked()
                     else "（按往返次数）"))
        self._start_all(dry=False)

    def _one_click_stop(self) -> None:
        if not self._any_running():
            self._log("一键关闭：现在没有在跑的窗口")
            return
        self._log("一键关闭：停止挂机 + 停止宠物充能取出")
        self._stop_all()

    def _refresh_one_click_state(self) -> None:
        running = self._any_running()
        if hasattr(self, "btn_one_start"):
            self.btn_one_start.setEnabled(not running)
        if hasattr(self, "btn_one_stop"):
            self.btn_one_stop.setEnabled(running)

    # ------------------------------------------------------------------
    # ① 锻造
    # ------------------------------------------------------------------
    def _build_forge(self) -> QWidget:
        box = QGroupBox("① 锻造：打开锻造 → 打造分页 → 材料/装备 → +号 → 打造")
        g = QGridLayout(box)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnMinimumWidth(0, 130)
        g.setColumnStretch(1, 1)

        self.btn_forge_window = QPushButton("框选")
        self.btn_forge_window.setFixedWidth(72)
        self.btn_forge_window.clicked.connect(
            lambda: self._pick_anchor("forge", "window", "锻造页面识别区域",
                                      "把锻造页面打开，框住里面固定不变的一块"
                                      "（比如标题/边框），用来判断锻造页面出来了没有。")
        )
        self.lbl_forge_window = QLabel("未设置")
        self.lbl_forge_window.setObjectName("muted")
        g.addWidget(QLabel("锻造页面识别区域"), 0, 0)
        g.addWidget(self.lbl_forge_window, 0, 1)
        g.addWidget(self.btn_forge_window, 0, 2)

        points = [
            ("open_pt", "① 打开锻造页面（点一下）",
             "点一下游戏里打开锻造页面的按钮/图标；程序会点它，然后等锻造页面被认出来。"),
            ("tab_pt", "② 打造分页",
             "锻造窗口里的「打造」那个分页标签位置。"),
            ("mat_pt", "③ 选择材料",
             "选材料那一下（点一下会跳出材料选择，程序只点这一下）。"),
            ("equip_pt", "④ 选择装备",
             "选装备那一下。"),
            ("plus_pt", "⑤ +号",
             "数量旁边的 + 号，按「点+号次数」连续点。"),
            ("craft_pt", "⑥ 打造按钮",
             "最后那个「打造」按钮，按「点打造次数」连续点。"),
        ]
        self.lbl_pt: dict[str, QLabel] = {}
        row = 1
        for key, label, info in points:
            btn = QPushButton("设置")
            btn.setFixedWidth(72)
            btn.clicked.connect(
                lambda _=False, k=key, t=label, i=info: self._pick_point(k, t, i)
            )
            lbl = QLabel("未设置")
            lbl.setObjectName("muted")
            g.addWidget(QLabel(label), row, 0)
            g.addWidget(lbl, row, 1)
            g.addWidget(btn, row, 2)
            self.lbl_pt[key] = lbl
            row += 1

        row_counts = QHBoxLayout()
        row_counts.addWidget(QLabel("点+号次数"))
        self.spin_plus_times = QSpinBox()
        self.spin_plus_times.setRange(0, 99)
        self.spin_plus_times.setFixedWidth(70)
        self.spin_plus_times.setSuffix(" 次")
        self.spin_plus_times.valueChanged.connect(
            lambda v: self._set_value("forge", "plus_times", int(v))
        )
        row_counts.addWidget(self.spin_plus_times)
        row_counts.addWidget(QLabel("点打造次数"))
        self.spin_craft_times = QSpinBox()
        self.spin_craft_times.setRange(0, 99)
        self.spin_craft_times.setFixedWidth(70)
        self.spin_craft_times.setSuffix(" 次")
        self.spin_craft_times.valueChanged.connect(
            lambda v: self._set_value("forge", "craft_times", int(v))
        )
        row_counts.addWidget(self.spin_craft_times)
        row_counts.addWidget(_hint("打造几次，下面宠物就往返几次（默认都是 8）"), 1)
        g.addLayout(row_counts, row, 0, 1, 3)
        return box

    # ------------------------------------------------------------------
    # ② 宠物存取
    # ------------------------------------------------------------------
    def _build_pet(self) -> QWidget:
        box = QGroupBox("② 宠物存取：按 S 开宠物 → 一键放入 → 等充能完毕 → 一键取出")
        g = QGridLayout(box)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnMinimumWidth(0, 130)
        g.setColumnStretch(1, 1)

        self.btn_pet_window = QPushButton("框选")
        self.btn_pet_window.setFixedWidth(72)
        self.btn_pet_window.clicked.connect(
            lambda: self._pick_anchor("pet", "window", "宠物界面识别区域",
                                      "按 S 把宠物界面打开，框住固定不变的一块，"
                                      "用来判断宠物界面出来了没有。")
        )
        self.lbl_pet_window = QLabel("未设置")
        self.lbl_pet_window.setObjectName("muted")
        g.addWidget(QLabel("宠物界面识别区域"), 0, 0)
        g.addWidget(self.lbl_pet_window, 0, 1)
        g.addWidget(self.btn_pet_window, 0, 2)

        self.btn_charge = QPushButton("框选")
        self.btn_charge.setFixedWidth(72)
        self.btn_charge.clicked.connect(self._pick_charge)
        self.lbl_charge = QLabel("未设置")
        self.lbl_charge.setObjectName("muted")
        g.addWidget(QLabel("充能识别区域"), 1, 0)
        g.addWidget(self.lbl_charge, 1, 1)
        g.addWidget(self.btn_charge, 1, 2)

        # ---- 充能判定：图形对比（白 +1/+2）或 OCR ----
        row_mode = QHBoxLayout()
        row_mode.addWidget(QLabel("识别方式"))
        self.combo_charge_mode = QComboBox()
        self.combo_charge_mode.addItem("图形对比：看装备上白色 +1/+2", "icon")
        self.combo_charge_mode.addItem("OCR：读「充能完毕」文字", "ocr")
        self.combo_charge_mode.setMinimumWidth(250)
        self.combo_charge_mode.currentIndexChanged.connect(
            lambda: self._set_charge_mode()
        )
        row_mode.addWidget(self.combo_charge_mode)
        row_mode.addStretch(1)
        g.addLayout(row_mode, 2, 0, 1, 3)

        # ---- 取出方式：识别模式 / 定时模式 ----
        row_take = QHBoxLayout()
        row_take.addWidget(QLabel("取出方式"))
        self.combo_takeout = QComboBox()
        self.combo_takeout.addItem("识别模式：识别到充能成功就取出", "auto")
        self.combo_takeout.addItem("定时模式：定时到点就取出", "timer")
        self.combo_takeout.setMinimumWidth(250)
        self.combo_takeout.currentIndexChanged.connect(
            lambda: self._set_takeout_mode()
        )
        row_take.addWidget(self.combo_takeout)
        row_take.addWidget(QLabel("定时"))
        self.spin_timer = QDoubleSpinBox()
        self.spin_timer.setRange(1.0, 3600.0)
        self.spin_timer.setSingleStep(5.0)
        self.spin_timer.setDecimals(0)
        self.spin_timer.setValue(60.0)
        self.spin_timer.setSuffix(" 秒")
        self.spin_timer.setFixedWidth(100)
        self.spin_timer.valueChanged.connect(
            lambda v: self._set_value("pet", "timer_seconds", float(v))
        )
        row_take.addWidget(self.spin_timer)
        self.lbl_takeout_hint = _hint("")
        row_take.addWidget(self.lbl_takeout_hint, 1)
        g.addLayout(row_take, 3, 0, 1, 3)

        row_sample = QHBoxLayout()
        self.btn_sample_charged = QPushButton("采「充能成功」样本")
        self.btn_sample_charged.setToolTip(
            "把充好的装备（上面有白色 +1/+2）显示在框里，点它抓 5 张样本"
        )
        self.btn_sample_charged.clicked.connect(
            lambda: self._sample_charge("charged"))
        self.btn_sample_plain = QPushButton("采「未充能」样本")
        self.btn_sample_plain.setToolTip(
            "把还没充能的装备显示在框里，点它抓 5 张样本"
        )
        self.btn_sample_plain.clicked.connect(
            lambda: self._sample_charge("uncharged"))
        self.btn_compare = QPushButton("对比一次")
        self.btn_compare.setToolTip("对着当前画面比一次，日志里看两个相似度")
        self.btn_compare.clicked.connect(self._compare_charge)
        self.btn_clear_samples = QPushButton("清空样本")
        self.btn_clear_samples.clicked.connect(self._clear_charge_samples)
        row_sample.addWidget(self.btn_sample_charged)
        row_sample.addWidget(self.btn_sample_plain)
        row_sample.addWidget(self.btn_compare)
        row_sample.addWidget(self.btn_clear_samples)
        row_sample.addStretch(1)
        g.addLayout(row_sample, 4, 0, 1, 3)

        self.lbl_charge_samples = QLabel("成功样本 0 张 / 未充能样本 0 张")
        self.lbl_charge_samples.setObjectName("muted")
        g.addWidget(self.lbl_charge_samples, 5, 0, 1, 3)

        row_thr = QHBoxLayout()
        row_thr.addWidget(QLabel("成功相似度≥"))
        self.spin_charge_sim = QDoubleSpinBox()
        self.spin_charge_sim.setRange(0.30, 0.99)
        self.spin_charge_sim.setSingleStep(0.01)
        self.spin_charge_sim.setDecimals(2)
        self.spin_charge_sim.setFixedWidth(80)
        self.spin_charge_sim.setToolTip(
            "和「充能成功样本」像到这个数才算充好；「对比一次」会报实测值"
        )
        self.spin_charge_sim.valueChanged.connect(
            lambda v: self._set_charge_value("sim", round(float(v), 2))
        )
        row_thr.addWidget(self.spin_charge_sim)
        row_thr.addWidget(QLabel("还要比未充能高≥"))
        self.spin_charge_margin = QDoubleSpinBox()
        self.spin_charge_margin.setRange(-0.50, 0.50)
        self.spin_charge_margin.setSingleStep(0.01)
        self.spin_charge_margin.setDecimals(2)
        self.spin_charge_margin.setFixedWidth(80)
        self.spin_charge_margin.setToolTip(
            "必须比「未充能样本」至少更像这么多；填 0 就是只要像成功样本就行"
        )
        self.spin_charge_margin.valueChanged.connect(
            lambda v: self._set_charge_value("margin", round(float(v), 2))
        )
        row_thr.addWidget(self.spin_charge_margin)
        row_thr.addWidget(_hint("拿不准就盯着「对比一次」的数字调；"
                                "+1/+2 跟底色差得少就把阈值调到 0.90 以上"), 1)
        g.addLayout(row_thr, 6, 0, 1, 3)

        row_text = QHBoxLayout()
        row_text.addWidget(QLabel("充能完毕文字"))
        self.edit_charge_text = QLineEdit("充能完毕")
        self.edit_charge_text.setFixedWidth(110)
        self.edit_charge_text.setToolTip(
            "OCR 模式下，「充能识别区域」里读到这几个字就算充能好了"
        )
        self.edit_charge_text.editingFinished.connect(
            lambda: self._set_value(
                "pet", "charge_text", self.edit_charge_text.text().strip())
        )
        row_text.addWidget(self.edit_charge_text)
        self.btn_test_charge = QPushButton("试读一次")
        self.btn_test_charge.setToolTip("对着当前画面 OCR 一次，看能不能读到字")
        self.btn_test_charge.clicked.connect(self._test_charge_ocr)
        row_text.addWidget(self.btn_test_charge)
        row_text.addWidget(_hint("（只有选 OCR 方式才用这行）"), 1)
        g.addLayout(row_text, 7, 0, 1, 3)

        for i, (key, label, info) in enumerate([
            ("in_pt", "⑦ 一键放入", "宠物界面里的「一键放入」按钮。"),
            ("out_pt", "⑧ 一键取出", "宠物界面里的「一键取出」按钮。"),
        ]):
            btn = QPushButton("设置")
            btn.setFixedWidth(72)
            btn.clicked.connect(
                lambda _=False, k=key, t=label, inf=info: self._pick_point(k, t, inf)
            )
            lbl = QLabel("未设置")
            lbl.setObjectName("muted")
            g.addWidget(QLabel(label), 8 + i, 0)
            g.addWidget(lbl, 8 + i, 1)
            g.addWidget(btn, 8 + i, 2)
            self.lbl_pt[key] = lbl

        row_rounds = QHBoxLayout()
        row_rounds.addWidget(QLabel("往返次数"))
        self.spin_rounds = QSpinBox()
        self.spin_rounds.setRange(0, 99)
        self.spin_rounds.setFixedWidth(70)
        self.spin_rounds.setSuffix(" 次")
        self.spin_rounds.setValue(8)
        self.spin_rounds.valueChanged.connect(
            lambda v: self._set_value("pet", "rounds", int(v))
        )
        row_rounds.addWidget(self.spin_rounds)
        self.btn_sync_rounds = QPushButton("= 打造次数")
        self.btn_sync_rounds.setToolTip("把往返次数设成和「点打造次数」一样")
        self.btn_sync_rounds.clicked.connect(self._sync_rounds)
        row_rounds.addWidget(self.btn_sync_rounds)
        row_rounds.addWidget(QLabel("结束按 ESC"))
        self.spin_esc = QSpinBox()
        self.spin_esc.setRange(0, 5)
        self.spin_esc.setFixedWidth(60)
        self.spin_esc.setSuffix(" 次")
        self.spin_esc.valueChanged.connect(
            lambda v: self._set_value("pet", "esc_times", int(v))
        )
        row_rounds.addWidget(self.spin_esc)
        row_rounds.addWidget(QLabel("开宠物键"))
        self.edit_pet_key = QLineEdit("s")
        self.edit_pet_key.setFixedWidth(44)
        self.edit_pet_key.editingFinished.connect(
            lambda: self._set_value(
                "pet", "open_key", self.edit_pet_key.text().strip() or "s")
        )
        row_rounds.addWidget(self.edit_pet_key)
        row_rounds.addStretch(1)
        g.addLayout(row_rounds, 10, 0, 1, 3)

        row_close = QHBoxLayout()
        self.chk_close_while = QCheckBox(
            "等充能时先按 ESC 关掉宠物界面（宠物面板挡着打不了怪就勾上），充能好了再按 S 打开"
        )
        self.chk_close_while.setChecked(False)
        self.chk_close_while.toggled.connect(
            lambda v: self._set_value("pet", "close_while_charging", bool(v))
        )
        row_close.addWidget(self.chk_close_while)
        row_close.addWidget(QLabel("按几次"))
        self.spin_esc_while = QSpinBox()
        self.spin_esc_while.setRange(1, 5)
        self.spin_esc_while.setFixedWidth(56)
        self.spin_esc_while.setSuffix(" 次")
        self.spin_esc_while.valueChanged.connect(
            lambda v: self._set_value("pet", "esc_while_charging", int(v))
        )
        row_close.addWidget(self.spin_esc_while)
        row_close.addStretch(1)
        g.addLayout(row_close, 11, 0, 1, 3)
        return box

    # ------------------------------------------------------------------
    # 充能期间挂机（打死怪才会充能）
    # ------------------------------------------------------------------
    def _build_farm(self) -> QWidget:
        box = QGroupBox(
            "② 充能期间保持挂机（充能是打通怪打出来的，等的时候必须接着打）"
        )
        g = QGridLayout(box)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnMinimumWidth(0, 110)
        g.setColumnStretch(1, 1)

        self.chk_farm = QCheckBox("等充能时一直发平A（不勾就干等，永远充不完）")
        self.chk_farm.setChecked(True)
        self.chk_farm.toggled.connect(
            lambda v: self._set_value("farm", "enabled", bool(v))
        )
        g.addWidget(self.chk_farm, 0, 0, 1, 4)

        def dspin(row: int, col: int, text: str, key: str,
                  low: float, high: float) -> QDoubleSpinBox:
            g.addWidget(QLabel(text), row, col)
            spin = QDoubleSpinBox()
            spin.setRange(low, high)
            spin.setSuffix(" 秒")
            spin.setMinimumWidth(90)
            spin.setMaximumWidth(110)
            spin.setSingleStep(0.1)
            spin.setDecimals(2)
            spin.valueChanged.connect(
                lambda v, k=key: self._set_value("farm", k, round(float(v), 2))
            )
            g.addWidget(spin, row, col + 1)
            self._spins[("farm", key)] = spin
            return spin

        row_a = QHBoxLayout()
        row_a.addWidget(QLabel("平A键"))
        self.edit_attack_key = QLineEdit("a")
        self.edit_attack_key.setFixedWidth(44)
        self.edit_attack_key.editingFinished.connect(
            lambda: self._set_value(
                "farm", "attack_key", self.edit_attack_key.text().strip() or "a")
        )
        row_a.addWidget(self.edit_attack_key)
        row_a.addWidget(QLabel("间隔"))
        self._make_farm_spin(row_a, "interval", 0.05, 5.0)
        row_a.addWidget(QLabel("拾取键"))
        self.edit_pickup_key = QLineEdit("space")
        self.edit_pickup_key.setFixedWidth(64)
        self.edit_pickup_key.editingFinished.connect(
            lambda: self._set_value(
                "farm", "pickup_key", self.edit_pickup_key.text().strip())
        )
        row_a.addWidget(self.edit_pickup_key)
        self.chk_pickup_on_a = QCheckBox("每次平A后拾取")
        self.chk_pickup_on_a.setChecked(True)
        self.chk_pickup_on_a.toggled.connect(
            lambda v: self._set_value("farm", "pickup_on_a", bool(v))
        )
        row_a.addWidget(self.chk_pickup_on_a)
        row_a.addWidget(QLabel("定时拾取"))
        self._make_farm_spin(row_a, "pickup_every", 0.0, 600.0)
        row_a.addStretch(1)
        g.addLayout(row_a, 1, 0, 1, 4)

        row_p = QHBoxLayout()
        row_p.addWidget(QLabel("喝药键"))
        self.edit_potion_keys = QLineEdit("q,w")
        self.edit_potion_keys.setFixedWidth(82)
        self.edit_potion_keys.setToolTip("可以写多个，逗号隔开：q,w（依次按）")
        self.edit_potion_keys.editingFinished.connect(
            lambda: self._set_value(
                "farm", "potion_keys", self.edit_potion_keys.text().strip())
        )
        row_p.addWidget(self.edit_potion_keys)
        row_p.addWidget(QLabel("喝药间隔"))
        self._make_farm_spin(row_p, "potion_every", 0.0, 600.0)
        self.chk_skills = QCheckBox("放技能")
        self.chk_skills.setChecked(True)
        self.chk_skills.toggled.connect(
            lambda v: self._set_value("farm", "use_skills", bool(v))
        )
        row_p.addWidget(self.chk_skills)
        row_p.addWidget(QLabel("技能1"))
        self.edit_skill1 = QLineEdit("1")
        self.edit_skill1.setFixedWidth(44)
        self.edit_skill1.editingFinished.connect(
            lambda: self._set_value(
                "farm", "skill1", self.edit_skill1.text().strip() or "1")
        )
        row_p.addWidget(self.edit_skill1)
        self._make_farm_spin(row_p, "skill1_every", 0.0, 600.0)
        row_p.addWidget(QLabel("技能2"))
        self.edit_skill2 = QLineEdit("2")
        self.edit_skill2.setFixedWidth(44)
        self.edit_skill2.editingFinished.connect(
            lambda: self._set_value(
                "farm", "skill2", self.edit_skill2.text().strip() or "2")
        )
        row_p.addWidget(self.edit_skill2)
        self._make_farm_spin(row_p, "skill2_every", 0.0, 600.0)
        row_p.addStretch(1)
        g.addLayout(row_p, 2, 0, 1, 4)

        g.addWidget(_hint(
            "全部后台 PostMessage 发送：不用切前台、不动鼠标（窗口别最小化）。"
            "这里只做平A/技能/拾取/定时喝药；需要按血量喝药就去「副本流程」页用那套。"
        ), 3, 0, 1, 4)
        return box

    def _make_farm_spin(self, row: QHBoxLayout, key: str,
                        low: float, high: float) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(low, high)
        spin.setSuffix(" 秒")
        spin.setFixedWidth(88)
        spin.setSingleStep(0.1)
        spin.setDecimals(2)
        spin.valueChanged.connect(
            lambda v, k=key: self._set_value("farm", k, round(float(v), 2))
        )
        row.addWidget(spin)
        self._spins[("farm", key)] = spin
        return spin

    # ------------------------------------------------------------------
    # 时间 / 输入
    # ------------------------------------------------------------------
    def _build_time(self) -> QWidget:
        box = QGroupBox("时间参数 / 输入方式")
        g = QGridLayout(box)
        g.setHorizontalSpacing(18)
        g.setVerticalSpacing(10)
        g.setColumnStretch(1, 1)
        g.setColumnStretch(3, 1)

        def pair(row: int, col: int, text: str, group: str, key: str,
                 low: float, high: float) -> QDoubleSpinBox:
            g.addWidget(QLabel(text), row, col)
            spin = QDoubleSpinBox()
            spin.setRange(low, high)
            spin.setSuffix(" 秒")
            spin.setMinimumWidth(96)
            spin.setMaximumWidth(120)
            spin.valueChanged.connect(
                lambda v, gr=group, k=key: self._set_value(gr, k, round(float(v), 2))
            )
            g.addWidget(spin, row, col + 1)
            self._spins[(group, key)] = spin
            return spin

        pair(0, 0, "等锻造页面", "time", "open_timeout", 1.0, 120.0)
        pair(0, 2, "每步缓冲", "time", "ui_wait", 0.0, 10.0)
        pair(1, 0, "打造间隔", "time", "craft_gap", 0.1, 10.0)
        pair(1, 2, "等宠物界面", "time", "pet_timeout", 1.0, 120.0)
        pair(2, 0, "等充能完毕", "time", "charge_timeout", 5.0, 600.0)
        pair(2, 2, "轮内缓冲", "time", "round_gap", 0.0, 10.0)
        pair(3, 0, "两步之间", "time", "step_gap", 0.0, 120.0)

        row_in = QHBoxLayout()
        row_in.addWidget(QLabel("输入模式"))
        self.combo_input_mode = QComboBox()
        self.combo_input_mode.addItem("混合（推荐）：点击时借鼠标，键盘后台", "hybrid")
        self.combo_input_mode.addItem("前台：整个流程占用鼠标键盘", "foreground")
        self.combo_input_mode.addItem("纯后台：只发消息（游戏可能不认）", "background")
        self.combo_input_mode.setMinimumWidth(300)
        self.combo_input_mode.currentIndexChanged.connect(
            lambda: self._set_value(
                "input", "input_mode", self.combo_input_mode.currentData() or "hybrid")
        )
        row_in.addWidget(self.combo_input_mode)
        row_in.addStretch(1)
        g.addLayout(row_in, 4, 0, 1, 4)

        self.chk_allow_grab = QCheckBox(
            "允许抢占鼠标键盘（我在电脑前时勾选；不勾=纯后台，绝不动光标/不切前台）"
        )
        self.chk_allow_grab.toggled.connect(
            lambda v: self._set_value("input", "allow_grab", bool(v))
        )
        g.addWidget(self.chk_allow_grab, 5, 0, 1, 4)

        self.chk_block_input = QCheckBox("点击时短暂屏蔽外部鼠标键盘（需要管理员运行）")
        self.chk_block_input.toggled.connect(
            lambda v: self._set_value("input", "block_input", bool(v))
        )
        g.addWidget(self.chk_block_input, 6, 0, 1, 4)

        row_switch = QHBoxLayout()
        row_switch.addWidget(QLabel("切窗口后等"))
        self.spin_switch_gap = QDoubleSpinBox()
        self.spin_switch_gap.setRange(0.0, 3.0)
        self.spin_switch_gap.setSingleStep(0.05)
        self.spin_switch_gap.setDecimals(2)
        self.spin_switch_gap.setSuffix(" 秒")
        self.spin_switch_gap.setFixedWidth(90)
        self.spin_switch_gap.setToolTip(
            "多开时换到另一个窗口后先等这么久再动手，防止点击/按键串到别的窗口"
        )
        self.spin_switch_gap.valueChanged.connect(
            lambda v: self._set_value("input", "switch_gap", round(float(v), 2))
        )
        row_switch.addWidget(self.spin_switch_gap)
        row_switch.addWidget(QLabel("点完保持"))
        self.spin_hold_gap = QDoubleSpinBox()
        self.spin_hold_gap.setRange(0.0, 3.0)
        self.spin_hold_gap.setSingleStep(0.05)
        self.spin_hold_gap.setDecimals(2)
        self.spin_hold_gap.setSuffix(" 秒")
        self.spin_hold_gap.setFixedWidth(90)
        self.spin_hold_gap.setToolTip(
            "点完/按完压住这么久才让别的窗口接手，多开防串台就是靠这两个值"
        )
        self.spin_hold_gap.valueChanged.connect(
            lambda v: self._set_value("input", "hold_gap", round(float(v), 2))
        )
        row_switch.addWidget(self.spin_hold_gap)
        row_switch.addWidget(_hint("多开串台就调大这两个值（比如 0.5 / 0.3）"), 1)
        g.addLayout(row_switch, 7, 0, 1, 4)
        return box

    # ------------------------------------------------------------------
    # 运行
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 多开（每行一个窗口，各跑各的）
    # ------------------------------------------------------------------
    def _build_multi(self) -> QWidget:
        box = QGroupBox("多开（每行一个窗口；各跑各的，共用同一套标定）")
        g = QGridLayout(box)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnStretch(1, 1)

        self.multi_combos: list[QComboBox] = []
        self.multi_states: list[QLabel] = []
        self.multi_buttons: list[QPushButton] = []
        self.multi_names: list[QLabel] = []
        self._name_readers: dict = {}
        for i in range(4):
            combo = QComboBox()
            combo.setMinimumWidth(260)
            combo.currentIndexChanged.connect(
                lambda _=0, idx=i: self._refresh_slot_name(idx))
            name_lbl = QLabel("角色: --")
            name_lbl.setObjectName("muted")
            name_lbl.setMinimumWidth(120)
            state = QLabel("未运行")
            state.setObjectName("muted")
            btn = QPushButton("开始")
            btn.setFixedWidth(72)
            btn.clicked.connect(lambda _=False, idx=i: self._toggle_slot(idx))
            g.addWidget(QLabel(f"窗口 {i + 1}"), i, 0)
            g.addWidget(combo, i, 1)
            g.addWidget(name_lbl, i, 2)
            g.addWidget(btn, i, 3)
            g.addWidget(state, i, 4, 1, 2)
            self.multi_combos.append(combo)
            self.multi_states.append(state)
            self.multi_buttons.append(btn)
            self.multi_names.append(name_lbl)

        row = QHBoxLayout()
        self.btn_refresh_windows = QPushButton("刷新窗口列表")
        self.btn_refresh_windows.clicked.connect(self._refresh_windows)
        btn_names = QPushButton("读取名字")
        btn_names.setToolTip("用主界面「框选角色名区域」那块区域 OCR 读角色名")
        btn_names.clicked.connect(self._read_all_names)
        btn_all = QPushButton("全部开始")
        btn_all.clicked.connect(lambda: [self._toggle_slot(i) for i in range(4)
                                        if self.multi_buttons[i].text() == "开始"])
        btn_stop_all = QPushButton("全部停止")
        btn_stop_all.clicked.connect(self._stop_all)
        btn_arrange = QPushButton("恢复标定大小(1280x720)")
        btn_arrange.setToolTip(
            "自动排列/缩放窗口会让画面比例变化，标定点位和疲劳区域就失效了；这个按钮把窗口客户区恢复成 1280x720（位置不变），点位就能重新对上。")
        btn_arrange.clicked.connect(self._restore_multi)
        row.addWidget(self.btn_refresh_windows)
        row.addWidget(btn_names)
        row.addWidget(btn_arrange)
        row.addWidget(btn_all)
        row.addWidget(btn_stop_all)
        row.addWidget(_hint(
            "F8 会启动这里所有已选窗口（一个都没选就跑单开的绑定窗口）；F9 全部停。"
            "多开建议把输入模式改成「纯后台」，否则几个窗口会互相抢前台。\n"
            "⚠ 几个窗口客户区尺寸要一致（如 1280x720），否则点位/按钮会点偏"
        ), 1)
        g.addLayout(row, 4, 0, 1, 6)
        return box

    def _restore_multi(self) -> None:
        if any(t.isRunning() for t in self.threads.values()):
            self._log("有窗口在运行，先停止再恢复窗口大小")
            return
        hwnds = [c.currentData() for c in self.multi_combos if c.currentData()]
        if not hwnds:
            QMessageBox.information(self, "没有窗口", "先在多开里选好窗口。")
            return
        n = df.restore_window_size(hwnds, df.DEFAULT_CLIENT_SIZE)
        self._log(f"已把 {n} 个窗口客户区恢复成 1280x720（点位/疲劳区域可继续用）")
        self._refresh_windows()

    def _refresh_slot_name(self, index: int) -> None:
        """刷新某一行的角色名（用主程序 NameReader + 角色名区域）。"""
        if not (0 <= index < len(self.multi_names)):
            return
        label = self.multi_names[index]
        hwnd = self.multi_combos[index].currentData()
        if not hwnd:
            label.setText("角色: --")
            return
        roi = getattr(self.host, "_name_roi_norm", None)
        if not roi:
            label.setText("角色: 未设置区域")
            label.setStyleSheet("color: #ffb454;")
            label.setToolTip("去「多开挂机」页点「框选角色名区域」，框一次就行")
            return
        if win32gui and win32gui.IsIconic(int(hwnd)):
            label.setText("角色: 窗口最小化")
            return
        old = self._name_readers.get(index)
        if old is not None:
            try:
                if old.isRunning():
                    old.stop()
            except Exception:
                pass
        label.setText("角色: 读取中…")
        try:
            reader = app.NameReader(int(hwnd), roi, parent=self)
        except Exception as exc:
            label.setText("角色: 读取失败")
            self._log(f"读角色名失败：{exc}")
            return
        self._name_readers[index] = reader

        def on_result(name: str, message: str, idx: int = index) -> None:
            if not (0 <= idx < len(self.multi_names)):
                return
            text = (name or "").strip()
            if text:
                self.multi_names[idx].setText(f"角色: {text}")
                self.multi_names[idx].setStyleSheet(
                    "color: #15803d; font-weight: 600;")
            else:
                self.multi_names[idx].setText("角色: 识别失败")
                self.multi_names[idx].setToolTip(str(message))

        reader.result.connect(on_result)
        reader.finished.connect(reader.deleteLater)
        reader.start()

    def _read_all_names(self) -> None:
        for i in range(len(self.multi_combos)):
            self._refresh_slot_name(i)

    def _build_run(self) -> QWidget:
        box = QGroupBox("运行（F8 开始 / F9 停止，本页在选中时生效）")
        lay = QVBoxLayout(box)
        row = QHBoxLayout()
        self.btn_probe = QPushButton("看一眼当前判定")
        self.btn_probe.setToolTip(
            "抓一帧，把「锻造页面 / 宠物界面 / 充能区域」现在最像多少打出来"
            "（不发任何按键）。认不出来时先用它看是画面没开还是阈值太严。"
        )
        self.btn_probe.clicked.connect(self._probe)
        self.btn_dry = QPushButton("试跑（不按键）")
        self.btn_dry.setToolTip("只走识别和日志，不真的点击/按键，用来验证标定")
        self.btn_dry.clicked.connect(lambda: self._start(dry=True))
        self.btn_start = QPushButton("▶ 开始（F8）")
        self.btn_start.setObjectName("primary")
        self.btn_start.setMinimumHeight(38)
        self.btn_start.clicked.connect(lambda: self._start(dry=False))
        self.btn_stop = QPushButton("停止（F9）")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop)
        self.lbl_state = QLabel("未运行")
        self.lbl_state.setObjectName("muted")
        self.btn_report = QPushButton("诊断报告")
        self.btn_report.setToolTip("把这轮每一步的耗时/关键数字/失败原因整理成报告")
        self.btn_report.clicked.connect(self._diag_report)
        row.addWidget(self.btn_probe)
        row.addWidget(self.btn_dry)
        row.addWidget(self.btn_start)
        row.addWidget(self.btn_stop)
        row.addWidget(self.btn_report)
        row.addWidget(self.lbl_state, 1)
        lay.addLayout(row)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(190)
        self.log.setPlaceholderText("运行日志")
        # 只保留最近 1500 行 + 关掉 undo 栈，不然跑一晚上界面会越来越卡
        self.log.setMaximumBlockCount(1500)
        self.log.setUndoRedoEnabled(False)
        self.log.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        lay.addWidget(self.log)
        return box

    # ------------------------------------------------------------------
    # 标定
    # ------------------------------------------------------------------
    def _pick_anchor(self, group: str, key: str, title: str, info: str) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口", "请先绑定游戏窗口。")
            return
        spec = pick_anchor(self, hwnd, (self.settings.get(group) or {}).get(key),
                           title, info)
        if spec is None:
            return
        self.settings.setdefault(group, {})[key] = spec
        self._save()
        self._refresh_labels()
        self._log(f"已设置：{title}")

    def _pick_charge(self) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口", "请先绑定游戏窗口。")
            return
        current = ((self.settings.get("pet") or {}).get("charge") or {}).get("roi")
        roi = pick_roi_only(
            self, hwnd, current, "充能识别区域",
            "框住装备上会显示「白色 +1 / +2」的那一小块（一个装备格的位置最好）；"
            "框好后用下面的「采「充能成功」样本 / 采「未充能」样本」各抓几张，"
            "程序靠对比两块区域来判断充好没。",
        )
        if roi is None:
            return
        charge = self.settings.setdefault("pet", {}).setdefault("charge", {})
        charge["roi"] = roi
        self._save()
        self._refresh_labels()
        self._log(f"已设置：充能识别区域 {roi}")

    # ---- 充能样本：成功（白 +1/+2）/ 未充能 --------------------------
    def _charge_cfg(self) -> dict:
        charge = self.settings.setdefault("pet", {}).setdefault("charge", {})
        for key, value in (("mode", "icon"), ("sim", 0.85), ("margin", 0.03),
                           ("grid", 12), ("tol", 18.0)):
            charge.setdefault(key, value)
        charge.setdefault("charged", {}).setdefault("sigs", [])
        charge.setdefault("uncharged", {}).setdefault("sigs", [])
        return charge

    def _set_charge_mode(self) -> None:
        mode = self.combo_charge_mode.currentData() or "icon"
        self._charge_cfg()["mode"] = mode
        self._save()
        if self._loading:
            return
        self._log("充能判定方式 → " + (
            "图形对比（看装备上白色 +1/+2）" if mode == "icon"
            else "OCR（读「充能完毕」文字）"))

    def _set_takeout_mode(self) -> None:
        mode = self.combo_takeout.currentData() or "auto"
        self._set_value("pet", "takeout_mode", mode)
        self._refresh_takeout_hint()
        if self._loading:
            return
        self._log("取出方式 → " + (
            "识别模式（识别到充能成功就取出）" if mode == "auto"
            else f"定时模式（放入后等 {self.spin_timer.value():.0f} 秒就取出）"))

    def _refresh_takeout_hint(self) -> None:
        mode = self.combo_takeout.currentData() or "auto"
        timer_on = mode == "timer"
        self.spin_timer.setEnabled(timer_on)
        for w in (self.combo_charge_mode, self.btn_sample_charged,
                  self.btn_sample_plain, self.btn_compare,
                  self.btn_clear_samples, self.btn_charge,
                  self.spin_charge_sim, self.spin_charge_margin,
                  self.edit_charge_text, self.btn_test_charge):
            try:
                w.setEnabled(not timer_on)
            except Exception:
                pass
        self.lbl_takeout_hint.setText(
            "定时模式：不看充能图标，放入后挂着打怪，到点直接取出（充能区域/样本都不用标）"
            if timer_on else
            "识别模式：等装备上出现白色 +1/+2 再取出（识别区域和两套样本都要标）")

    def _set_charge_value(self, key: str, value) -> None:
        if self._loading:
            return
        self._charge_cfg()[key] = value
        self._save()

    def _charge_frame(self):
        hwnd = self._hwnd()
        if not hwnd:
            return None
        frame = app.capture_client_bgra(hwnd)[0]
        if frame is None:
            self._log("截图失败（窗口是否最小化？）")
        return frame

    def _sample_charge(self, kind: str) -> None:
        charge = self._charge_cfg()
        if not charge.get("roi"):
            QMessageBox.warning(self, "还没框区域", "先点「框选」框出充能识别区域。")
            return
        pet = self.settings.get("pet") or {}
        total = max(1, int(pet.get("charged_samples", 5) or 5))
        interval = max(50, int(float(pet.get("sample_interval", 0.25) or 0.25) * 1000))
        self._sampling = {"kind": kind, "sigs": [], "left": total,
                          "total": total, "interval": interval}
        self._log(("开始采「充能成功」样本" if kind == "charged"
                   else "开始采「未充能」样本") + f"：{total} 张")
        self._tick_sample()

    def _tick_sample(self) -> None:
        state = getattr(self, "_sampling", None)
        if not state:
            return
        charge = self._charge_cfg()
        frame = self._charge_frame()
        if frame is not None:
            patch = df.crop_norm(frame, charge["roi"])
            if patch is not None and patch.size:
                state["sigs"].append(
                    df.signature(patch, int(charge.get("grid", 12) or 12)))
        state["left"] -= 1
        done = len(state["sigs"])
        self.lbl_charge_samples.setText(
            f"采集中… {len(state['sigs'])}/{state.get('total', len(state['sigs']))}")
        if state["left"] > 0:
            QTimer.singleShot(state["interval"], self._tick_sample)
            return
        self._sampling = None
        if not state["sigs"]:
            self._log("一张都没采到（截图失败？窗口最小化了？）")
            self._refresh_labels()
            return
        bucket = ("charged" if state["kind"] == "charged" else "uncharged")
        charge.setdefault(bucket, {}).setdefault("sigs", []).extend(state["sigs"])
        self._save()
        self._refresh_labels()
        self._log(f"已保存 {len(state['sigs'])} 张样本（"
                 + ("充能成功" if bucket == "charged" else "未充能")
                 + f"，共 {len((charge.get(bucket) or {}).get('sigs') or [])} 张）")

    def _probe(self) -> None:
        """「看一眼当前判定」：不发按键，只把各识别区域现在的相似度报出来。"""
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口", "请先绑定游戏窗口。")
            return
        frame = app.capture_client_bgra(hwnd)[0]
        if frame is None:
            self._log("看一眼：截图失败（窗口最小化？）")
            return
        for line in af.diagnose(frame, af.merge_config(self.settings)):
            self._log("看一眼：" + line)

    def _compare_charge(self) -> None:
        charge = self._charge_cfg()
        if not charge.get("roi"):
            self._log("先框「充能识别区域」再对比")
            return
        frame = self._charge_frame()
        if frame is None:
            return
        metrics = af.charge_metrics(frame, charge)
        self._log("对比一次：" + af.describe_metrics(metrics, charge))

    def _clear_charge_samples(self) -> None:
        charge = self._charge_cfg()
        charge["charged"] = {"sigs": []}
        charge["uncharged"] = {"sigs": []}
        self._save()
        self._refresh_labels()
        self._log("已清空充能样本（成功 / 未充能 都清了）")

    def _pick_point(self, key: str, title: str, info: str) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口", "请先绑定游戏窗口。")
            return
        if pick_point is None:
            QMessageBox.warning(self, "加载失败", "dungeon_ui 没加载，点位框选不可用。")
            return
        group = "pet" if key in ("in_pt", "out_pt") else "forge"
        current = (self.settings.get(group) or {}).get(key) or None
        pt = pick_point(self, hwnd, title, info, None, current)
        if not pt:
            return
        self.settings.setdefault(group, {})[key] = pt
        self._save()
        self._refresh_labels()
        self._log(f"已设置：{title}")

    def _test_charge_ocr(self) -> None:
        roi = ((self.settings.get("pet") or {}).get("charge") or {}).get("roi")
        hwnd = self._hwnd()
        if not roi or not hwnd:
            self._log("先框「充能识别区域」并绑定窗口，再试读")
            return
        frame = app.capture_client_bgra(hwnd)[0]
        if frame is None:
            self._log("截图失败（窗口是否最小化？）")
            return
        w, h, data = frame
        try:
            rect = app.roi_from_norm(tuple(float(v) for v in roi), w, h)
            text = (app.ocr_text_from_bgra(data, w, h, rect) or "").strip()
        except Exception as exc:
            self._log(f"OCR 失败：{type(exc).__name__}: {exc}")
            return
        self._log(f"充能区域 OCR：{text or '（没读到字）'}")

    # ------------------------------------------------------------------
    # 运行
    # ------------------------------------------------------------------
    def _start(self, dry: bool = False) -> None:
        """单开：用主界面绑定的那个窗口跑（单独占 SLOT_SINGLE）。"""
        if self._slot_running(SLOT_SINGLE):
            self._log("已经在运行了（F9 先停）")
            return
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口", "请先到「单开挂机」页绑定游戏窗口。")
            return
        if not self._check_ready():
            return
        self._launch(SLOT_SINGLE, hwnd, dry=dry)

    def _start_all(self, dry: bool = False) -> None:
        """F8：多开里选了窗口的就全部开跑；一个都没选就跑单开的绑定窗口。"""
        if not self._check_ready():
            return
        started = 0
        used: set[int] = set()
        for i in range(len(self.multi_combos)):
            hwnd = self.multi_combos[i].currentData()
            if not hwnd:
                continue
            hwnd = int(hwnd)
            if hwnd in used or self._slot_running(i):
                continue
            used.add(hwnd)
            self._launch(i, hwnd, dry=dry)
            started += 1
        if not started:
            if self._any_running():
                self._log("已经在运行了（F9 先停）")
                return
            self._start(dry=dry)

    def _any_running(self) -> bool:
        return any(thread.isRunning() for thread in self.threads.values())

    def _check_ready(self) -> bool:
        simple = bool((self.settings.get("simple") or {}).get("enabled"))
        missing = af.missing_items(self.settings, simple=simple)
        if missing:
            QMessageBox.warning(
                self, "还没标定完",
                "下面这些还没设置，跑了也没用：\n\n"
                + "\n".join("· " + m for m in missing),
            )
            self._log("无法开始：还缺 " + "、".join(missing))
            return False
        self._save_now()
        return True

    def _launch(self, slot: int, hwnd: int, dry: bool = False) -> None:
        cfg = af.merge_config(self.settings)
        prefix = ("" if slot == SLOT_SINGLE
                  else f"[窗口{slot + 1} 0x{int(hwnd):X}] ")
        thread = AutomationThread(hwnd, cfg, dry=dry, parent=self,
                                  prefix=prefix)
        if slot != SLOT_SINGLE:
            # 多开错开启动：0.4 / 0.8 / 1.2 秒，别几个窗口一起抢前台
            thread.start_delay = 0.4 * (slot + 1)
        thread.line.connect(self._log)
        thread.done.connect(lambda ok, s=slot: self._on_done(s, ok))
        thread.finished.connect(lambda s=slot: self._release_slot(s))
        self.threads[slot] = thread
        self._update_slot_ui(slot, running=True, dry=dry)
        if (not self._multi_warned and len(self.threads) >= 2
                and bool((self.settings.get("input") or {}).get("allow_grab"))
                and str((self.settings.get("input") or {})
                        .get("input_mode") or "hybrid") != "background"):
            self._multi_warned = True
            self._log("多开提示：现在是「借真实鼠标点击」模式，几个窗口会互相抢前台，"
                      "锻造/取出的点击容易被打断。多开建议把「输入模式」改成「纯后台」"
                      "（或只勾「点击时短暂屏蔽外部鼠标键盘」）")
        self._log(f"{self._slot_name(slot)} 开始（句柄 0x{hwnd:X}）"
                  + ("（试跑，不发按键）" if dry else ""))
        thread.start()

    @staticmethod
    def _slot_name(slot: int) -> str:
        return "单开窗口" if slot == SLOT_SINGLE else f"窗口{slot + 1}"

    def _slot_running(self, slot: int) -> bool:
        thread = self.threads.get(slot)
        return thread is not None and thread.isRunning()

    def _update_slot_ui(self, slot: int, running: bool, dry: bool = False) -> None:
        if 0 <= slot < len(self.multi_buttons):
            self.multi_buttons[slot].setText("停止" if running else "开始")
            self.multi_states[slot].setText(
                ("运行中…（试跑）" if dry else "运行中…") if running else "未运行")
        if slot == SLOT_SINGLE:
            self.btn_start.setEnabled(not running)
            self.btn_dry.setEnabled(not running)
            self.btn_stop.setEnabled(running)
            self.lbl_state.setText(
                ("运行中…（试跑，不按键）" if dry else "运行中…")
                if running else "未运行")
        self._refresh_one_click_state()

    def _toggle_slot(self, slot: int) -> None:
        thread = self.threads.get(slot)
        if thread is not None and thread.isRunning():
            thread.stop()
            self.multi_states[slot].setText("正在停止…")
            return
        hwnd = self.multi_combos[slot].currentData()
        if not hwnd:
            QMessageBox.warning(self, "没有窗口", f"窗口 {slot + 1} 还没选游戏窗口。")
            return
        if not self._check_ready():
            return
        self._launch(slot, int(hwnd), dry=False)

    def _stop_all(self) -> None:
        if not self.threads:
            self._log("当前没有在跑")
            return
        for slot, thread in list(self.threads.items()):
            thread.stop()
            if slot < len(self.multi_states):
                self.multi_states[slot].setText("正在停止…")
        if SLOT_SINGLE in self.threads:
            self.lbl_state.setText("正在停止…")
        self._log(f"已请求停止（{len(self.threads)} 个窗口，最多 1 秒内生效）")


    def _diag_report(self) -> None:
        """生成「诊断报告」：本轮/最近几轮的步骤表 + 失败原因 + 日志尾巴。"""
        try:
            import flow_log
            text = flow_log.report(last_runs=2)
            path = flow_log.save_report(text)
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", f"{type(exc).__name__}: {exc}")
            return
        self._log("========== 诊断报告 ==========")
        for line in text.splitlines():
            self._log(line)
        self._log(f"报告已保存：{path}")
        QMessageBox.information(
            self, "诊断报告",
            "已生成诊断报告：" + (chr(10) + path if path else "") + chr(10)
            + chr(10) + "内容已经写进本页日志（可以直接复制发人）。")

    def _stop(self) -> None:
        self._stop_all()

    def _on_done(self, slot: int, ok: bool) -> None:
        self._log(f"{self._slot_name(slot)} 流程结束："
                  + ("成功" if ok else "未完成"))
        if slot == SLOT_SINGLE and not self._slot_running(SLOT_SINGLE):
            self.lbl_state.setText("完成" if ok else "已停止")

    def _release_slot(self, slot: int) -> None:
        thread = self.threads.pop(slot, None)
        if thread is not None:
            thread.deleteLater()
        self._update_slot_ui(slot, running=False)

    # ------------------------------------------------------------------
    # 窗口列表
    # ------------------------------------------------------------------
    def _refresh_windows(self) -> None:
        """刷新多开的下拉框，并把窗口按顺序自动排到 4 行里（不重复）。"""
        try:
            wins = df.list_windows("CreatureCurios")
        except Exception as exc:
            self._log(f"枚举窗口失败：{exc}")
            return
        wins = sorted(wins, key=lambda item: (item[1], item[0]))
        bound = self._hwnd()
        if bound:
            wins.sort(key=lambda item: 0 if item[0] == bound else 1)
        for combo in self.multi_combos:
            keep = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            for hwnd, title in wins:
                cw, ch = df.window_client_size(int(hwnd))
                sz = f" {cw}x{ch}" if cw > 0 else ""
                combo.addItem(f"{title[:30]} [0x{hwnd:X}]{sz}", hwnd)
            combo.blockSignals(False)
            if keep:
                idx = combo.findData(keep)
                combo.setCurrentIndex(idx if idx >= 0 else -1)
        for i, combo in enumerate(self.multi_combos):
            if i in self.threads:
                continue                      # 这行正在跑，别动它
            combo.blockSignals(True)
            if i < len(wins):
                idx = combo.findData(wins[i][0])
                combo.setCurrentIndex(idx if idx >= 0 else -1)
            else:
                combo.setCurrentIndex(-1)
            combo.blockSignals(False)
        for i in range(len(self.multi_combos)):
            if self.multi_combos[i].currentData():
                self._refresh_slot_name(i)
        self._log(f"窗口列表已刷新：找到 {len(wins)} 个窗口")

    # ------------------------------------------------------------------
    # 热键（F8 开始 / F9 停止）
    # ------------------------------------------------------------------
    def _install_hotkeys(self) -> None:
        self.hotkey_start.connect(self._on_hotkey_start,
                                  Qt.ConnectionType.QueuedConnection)
        self.hotkey_stop.connect(self._on_hotkey_stop,
                                 Qt.ConnectionType.QueuedConnection)
        self._log(f"自动化合 v{getattr(app, 'APP_VERSION', '?')}"
                  f"（{getattr(app, 'APP_VERSION_DATE', '')}）"
                  f"  参数文件：{settings_path()}")
        register = getattr(self.host, "register_tab_hotkeys", None)
        if callable(register):
            if register(self):
                self._log("F8 开始 / F9 停止（与其他页共用，按当前标签页生效）")
            else:
                self._log("F8/F9 热键没注册上（keyboard 库不可用）")
        else:
            self._log("主窗口不支持统一热键，本页请用按钮开始/停止")

    def _on_hotkey_start(self) -> None:
        self._log("[F8] 开始")
        self._start_all(dry=False)

    def _on_hotkey_stop(self) -> None:
        self._log("[F9] 停止")
        self._stop_all()

    # ------------------------------------------------------------------
    # 数据 / 状态
    # ------------------------------------------------------------------
    def _hwnd(self) -> int:
        hwnd = int(getattr(self.host, "target_hwnd", 0) or 0)
        if hwnd and win32gui and win32gui.IsWindow(hwnd):
            return hwnd
        return 0

    def _log(self, text: str) -> None:
        self.log.appendPlainText(f"[{datetime.datetime.now():%H:%M:%S}] {text}")
        try:
            app.append_capped_text(
                app.FLOW_LOG_PATH,
                f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] [自动化] {text}"
                + chr(10),
                app.MAX_DEBUG_LOG_BYTES)
        except Exception:
            pass

    def _set_value(self, group: str, key: str, value) -> None:
        if self._loading:
            return
        self.settings.setdefault(group, {})[key] = value
        self._save()

    def _sync_rounds(self) -> None:
        times = int((self.settings.get("forge") or {}).get("craft_times", 8) or 0)
        if times <= 0:
            self._log("「点打造次数」是 0，没什么可同步的")
            return
        self.spin_rounds.setValue(min(99, times))

    def _save(self) -> None:
        try:
            self._save_timer.start()
        except Exception:
            self._save_now()

    def _save_now(self) -> None:
        try:
            save_settings(self.settings)
        except Exception as exc:
            self._log(f"[警告] 保存失败：{exc}")

    def _refresh_all(self) -> None:
        hwnd = self._hwnd()
        if hwnd and win32gui is not None:
            self.lbl_window.setText(
                f"已绑定：0x{hwnd:08X}  {win32gui.GetWindowText(hwnd)}"
            )
        else:
            self.lbl_window.setText("未绑定（请到「单开挂机」页绑定）")
        self._load_ui()
        self._refresh_windows()

    def _load_ui(self) -> None:
        self._loading = True
        try:
            forge = self.settings.get("forge") or {}
            pet = self.settings.get("pet") or {}
            tim = self.settings.get("time") or {}
            inp = self.settings.get("input") or {}

            self.spin_plus_times.setValue(int(forge.get("plus_times", 8) or 0))
            self.spin_craft_times.setValue(int(forge.get("craft_times", 8) or 0))
            self.spin_rounds.setValue(int(pet.get("rounds", 8) or 0))
            self.spin_esc.setValue(int(pet.get("esc_times", 1) or 0))
            self.chk_close_while.setChecked(
                bool(pet.get("close_while_charging", False)))
            self.spin_esc_while.setValue(
                int(pet.get("esc_while_charging", 1) or 1))
            farm = self.settings.get("farm") or {}
            self.chk_farm.setChecked(bool(farm.get("enabled", True)))
            self.edit_attack_key.setText(str(farm.get("attack_key") or "a"))
            self.edit_pickup_key.setText(str(farm.get("pickup_key") or ""))
            self.chk_pickup_on_a.setChecked(bool(farm.get("pickup_on_a", True)))
            self.edit_potion_keys.setText(str(farm.get("potion_keys") or ""))
            self.chk_skills.setChecked(bool(farm.get("use_skills", True)))
            self.edit_skill1.setText(str(farm.get("skill1") or "1"))
            self.edit_skill2.setText(str(farm.get("skill2") or "2"))
            self.edit_charge_text.setText(str(pet.get("charge_text") or "充能完毕"))
            charge = pet.get("charge") or {}
            mode = str(charge.get("mode") or "icon")
            index = self.combo_charge_mode.findData(mode)
            self.combo_charge_mode.setCurrentIndex(index if index >= 0 else 0)
            takeout = str(pet.get("takeout_mode") or "auto")
            idx = self.combo_takeout.findData(takeout)
            self.combo_takeout.setCurrentIndex(idx if idx >= 0 else 0)
            self.spin_timer.setValue(float(pet.get("timer_seconds", 60.0) or 60.0))
            self.spin_charge_sim.setValue(float(charge.get("sim", 0.85) or 0.85))
            self.spin_charge_margin.setValue(
                float(charge.get("margin", 0.03) or 0.0))
            self.edit_pet_key.setText(str(pet.get("open_key") or "s"))

            for (group, key), spin in self._spins.items():
                default = af.DEFAULTS.get(group, {}).get(key, 1.0)
                spin.setValue(float((self.settings.get(group) or {})
                                    .get(key, default)))

            plan = self.settings.get("simple") or {}
            self.chk_simple.setChecked(bool(plan.get("enabled", False)))
            self.chk_simple_forever.setChecked(
                bool(plan.get("forever", True)))
            self._apply_simple_visibility()

            mode = str(inp.get("input_mode") or "hybrid")
            index = self.combo_input_mode.findData(mode)
            self.combo_input_mode.setCurrentIndex(index if index >= 0 else 0)
            self.chk_allow_grab.setChecked(bool(inp.get("allow_grab", False)))
            self.chk_block_input.setChecked(bool(inp.get("block_input", True)))
            self.spin_switch_gap.setValue(float(inp.get("switch_gap", 0.35) or 0.0))
            self.spin_hold_gap.setValue(float(inp.get("hold_gap", 0.15) or 0.0))
        finally:
            self._loading = False
        self._refresh_labels()

    def _refresh_labels(self) -> None:
        forge = self.settings.get("forge") or {}
        pet = self.settings.get("pet") or {}
        self.lbl_forge_window.setText(
            "已设置" if (forge.get("window") or {}).get("roi") else "未设置")
        self.lbl_pet_window.setText(
            "已设置" if (pet.get("window") or {}).get("roi") else "未设置")
        self.lbl_charge.setText(
            "已设置" if (pet.get("charge") or {}).get("roi") else "未设置")
        charge = pet.get("charge") or {}
        n_charged = len((charge.get("charged") or {}).get("sigs") or [])
        n_plain = len((charge.get("uncharged") or {}).get("sigs") or [])
        if getattr(self, "_sampling", None):
            return          # 采集中，不要抢它的提示文字
        self._refresh_takeout_hint()
        self.lbl_charge_samples.setText(
            f"充能成功样本 {n_charged} 张 / 未充能样本 {n_plain} 张"
            + ("（已就绪）" if n_charged and n_plain else
               "（图形对比需要两边都采几张）"))
        for key, lbl in self.lbl_pt.items():
            group = "pet" if key in ("in_pt", "out_pt") else "forge"
            value = (self.settings.get(group) or {}).get(key)
            if value:
                lbl.setText(f"{value[0]:.3f}, {value[1]:.3f}")
            else:
                lbl.setText("未设置")


# ---------------------------------------------------------------------------
# 单独跑这一页调试用：python automation_ui.py
# ---------------------------------------------------------------------------
if __name__ == "__main__":  # pragma: no cover
    import sys

    from PySide6.QtWidgets import QApplication

    qa = QApplication.instance() or QApplication(sys.argv)

    class _Host(QWidget):
        target_hwnd = 0

    win = AutomationTab(_Host())
    win.resize(1100, 900)
    win.show()
    sys.exit(qa.exec())
