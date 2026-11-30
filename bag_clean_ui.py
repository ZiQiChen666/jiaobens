#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「清理背包」分页（支持多个背包分页）

    B 开背包 → 认出背包界面 → 点杂货铺
    → 对每个分页：点分页标签 → 依次「右键格子 → 出售按键 → 确定」
      每次点之前看「内容区域」：连续 N 次为空 = 这一页清空 → 换下一页
    → 按 B 关背包

标定/参数存：<APPDATA>\\CreatureCuriosKeyer\\bag_profile.json
执行逻辑在 bag_clean.py，这一页只负责标定 + 参数 + 日志 + 多开。
"""

from __future__ import annotations

import datetime
import threading
from typing import Optional

import creature_curios_keyer as app
import dungeon_flow as df
import bag_clean as bc
import dungeon_ui as dui
from automation_ui import LIGHT_QSS, _hint, pick_anchor, pick_roi_only

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

try:
    import win32gui
except ImportError:  # pragma: no cover
    win32gui = None

SLOT_SINGLE = -1
SLOT_COUNT = 4


# ---------------------------------------------------------------------------
# 后台线程
# ---------------------------------------------------------------------------
class BagThread(QThread):
    line = Signal(str)
    done = Signal(bool)

    def __init__(self, hwnd: int, profile: dict, dry: bool = False,
                 parent=None, prefix: str = ""):
        super().__init__(parent)
        self.hwnd = int(hwnd)
        self.profile = profile
        self.dry = bool(dry)
        self.prefix = prefix
        self.start_delay = 0.0
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        ok = False
        if self.start_delay > 0:
            self.line.emit(f"错开启动：等 {self.start_delay:.1f} 秒再开始")
            if self._stop.wait(self.start_delay):
                self.done.emit(False)
                return
        try:
            game = df.WinGame(
                self.hwnd, self.profile, log=self.line.emit, dry=self.dry,
                snapshot_dir=df.snapshot_dir(), prefix=self.prefix,
                stop_event=self._stop,
            )
            runner = bc.BagRunner(
                game, self.profile, log=self.line.emit,
                stop_event=self._stop, verbose=True,
            )
            ok = runner.run()
        except Exception as exc:  # pragma: no cover
            self.line.emit(f"[错误] {type(exc).__name__}: {exc}")
            ok = False
        if self._stop.is_set():
            self.line.emit("已停止")
        self.done.emit(ok)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------
class BagTab(QWidget):
    """清理背包：多分页标定 + 一键清理（支持多开）。"""

    hotkey_start = Signal()
    hotkey_stop = Signal()

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.profile = bc.load_profile()
        self.threads: dict[int, BagThread] = {}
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
        root.addWidget(self._build_common())
        root.addWidget(self._build_page())
        root.addWidget(self._build_params())
        root.addWidget(self._build_input())
        root.addWidget(self._build_multi())
        root.addWidget(self._build_run())
        root.addStretch(1)

        self._loading = False
        self._refresh_all()
        self._install_hotkeys()

    # ------------------------------------------------------------------
    # 顶部 / 公共标定
    # ------------------------------------------------------------------
    def _build_header(self) -> QWidget:
        box = QGroupBox("清理背包（B 开背包 → 杂货铺 → 各分页依次右键 → 出售键/确定）")
        row = QHBoxLayout(box)
        self.lbl_window = QLabel("未绑定")
        self.lbl_window.setWordWrap(True)
        btn = QPushButton("刷新")
        btn.setFixedWidth(80)
        btn.clicked.connect(self._refresh_all)
        row.addWidget(self.lbl_window, 1)
        row.addWidget(btn)
        return box

    def _build_common(self) -> QWidget:
        box = QGroupBox("公共标定（所有分页共用）")
        g = QGridLayout(box)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnMinimumWidth(0, 120)
        g.setColumnStretch(1, 1)

        self.btn_bag = QPushButton("框选")
        self.btn_bag.setFixedWidth(72)
        self.btn_bag.clicked.connect(self._pick_bag)
        self.lbl_bag = QLabel("未设置")
        self.lbl_bag.setObjectName("muted")
        g.addWidget(QLabel("背包界面识别区域"), 0, 0)
        g.addWidget(self.lbl_bag, 0, 1)
        g.addWidget(self.btn_bag, 0, 2)

        self._pt_labels: dict[str, QLabel] = {}
        for row, (key, name, tip) in enumerate((
                ("shop", "杂货铺", "背包界面上打开「杂货铺/商店」的按钮位置"),
                ("confirm", "确定按钮", "右键材料后弹窗里「确定」的位置（不点确定可留空）"),
        ), start=1):
            btn = QPushButton("标点")
            btn.setFixedWidth(72)
            btn.clicked.connect(lambda _=False, k=key, n=name, t=tip:
                                self._pick_point(k, n, t))
            lbl = QLabel("未设置")
            lbl.setObjectName("muted")
            g.addWidget(QLabel(name), row, 0)
            g.addWidget(lbl, row, 1)
            g.addWidget(btn, row, 2)
            self._pt_labels[key] = lbl

        g.addWidget(_hint(
            "背包界面识别区域：把背包打开再框标题/边框这种固定不变的一小块。"
            "「确定」如果不用点（只按出售键）可以留空。"), 3, 0, 1, 3)
        return box

    # ------------------------------------------------------------------
    # 分页（下拉框）
    # ------------------------------------------------------------------
    def _build_page(self) -> QWidget:
        box = QGroupBox("分页（清理其他页：新建一个分页，标它自己的标签/格子/内容区域）")
        v = QVBoxLayout(box)

        row = QHBoxLayout()
        row.addWidget(QLabel("当前分页"))
        self.combo_page = QComboBox()
        self.combo_page.setMinimumWidth(180)
        self.combo_page.currentIndexChanged.connect(self._on_page_changed)
        row.addWidget(self.combo_page)
        btn_new = QPushButton("新建分页")
        btn_new.clicked.connect(self._add_page)
        btn_del = QPushButton("删除当前分页")
        btn_del.clicked.connect(self._del_page)
        row.addWidget(btn_new)
        row.addWidget(btn_del)
        row.addWidget(QLabel("名称"))
        self.edit_page_name = QLineEdit()
        self.edit_page_name.setFixedWidth(120)
        self.edit_page_name.editingFinished.connect(self._on_page_name)
        row.addWidget(self.edit_page_name)
        row.addStretch(1)
        v.addLayout(row)

        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnMinimumWidth(0, 120)
        g.setColumnStretch(1, 1)

        self.btn_page_tab = QPushButton("标点")
        self.btn_page_tab.setFixedWidth(72)
        self.btn_page_tab.clicked.connect(self._pick_page_tab)
        self.lbl_page_tab = QLabel("未设置")
        self.lbl_page_tab.setObjectName("muted")
        g.addWidget(QLabel("分页标签点位"), 0, 0)
        g.addWidget(self.lbl_page_tab, 0, 1)
        g.addWidget(self.btn_page_tab, 0, 2)

        self.btn_page_content = QPushButton("框选")
        self.btn_page_content.setFixedWidth(72)
        self.btn_page_content.clicked.connect(self._pick_page_content)
        self.lbl_page_content = QLabel("未设置")
        self.lbl_page_content.setObjectName("muted")
        g.addWidget(QLabel("内容识别区域"), 1, 0)
        g.addWidget(self.lbl_page_content, 1, 1)
        g.addWidget(self.btn_page_content, 1, 2)

        g.addWidget(QLabel("内容占比低于"), 2, 0)
        row_min = QHBoxLayout()
        self.spin_content_min = QDoubleSpinBox()
        self.spin_content_min.setRange(0.0, 0.9)
        self.spin_content_min.setSingleStep(0.01)
        self.spin_content_min.setDecimals(2)
        self.spin_content_min.setValue(0.05)
        self.spin_content_min.setFixedWidth(80)
        self.spin_content_min.valueChanged.connect(self._on_content_min)
        row_min.addWidget(self.spin_content_min)
        row_min.addWidget(QLabel("算「空」；连续"))
        self.spin_empty_hits = QSpinBox()
        self.spin_empty_hits.setRange(1, 10)
        self.spin_empty_hits.setValue(2)
        self.spin_empty_hits.setFixedWidth(60)
        self.spin_empty_hits.valueChanged.connect(self._on_empty_hits)
        row_min.addWidget(self.spin_empty_hits)
        row_min.addWidget(QLabel("次为空 → 这一页清空，停止"))
        row_min.addStretch(1)
        g.addLayout(row_min, 2, 1, 1, 2)
        v.addLayout(g)

        v.addWidget(_hint(
            "内容识别区域：框住这一页「材料列表」那块（有没有东西一眼能看出来）。"
            "框了它就会「卖到没东西自动停」；不框就只按格子列表走一遍。"))

        self.list_slots = QListWidget()
        self.list_slots.setFixedHeight(120)
        self.list_slots.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection)
        v.addWidget(self.list_slots)

        row2 = QHBoxLayout()
        btn_add = QPushButton("添加格子（在截图上点）")
        btn_add.clicked.connect(self._add_slot)
        btn_del2 = QPushButton("删除选中")
        btn_del2.clicked.connect(self._del_slots)
        btn_up = QPushButton("上移")
        btn_up.clicked.connect(lambda: self._move_slot(-1))
        btn_down = QPushButton("下移")
        btn_down.clicked.connect(lambda: self._move_slot(1))
        btn_clear = QPushButton("清空")
        btn_clear.clicked.connect(self._clear_slots)
        for b in (btn_add, btn_del2, btn_up, btn_down, btn_clear):
            row2.addWidget(b)
        row2.addStretch(1)
        v.addLayout(row2)
        v.addWidget(_hint(
            "格子顺序就是右键顺序；可以只标几个常用格子，靠「内容区域判空」反复卖到空。"))
        return box

    # ------------------------------------------------------------------
    # 参数
    # ------------------------------------------------------------------
    def _build_params(self) -> QWidget:
        box = QGroupBox("参数")
        g = QGridLayout(box)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnMinimumWidth(0, 120)
        g.setColumnStretch(5, 1)

        g.addWidget(QLabel("开背包键"), 0, 0)
        self.edit_key = QLineEdit("b")
        self.edit_key.setFixedWidth(50)
        self.edit_key.editingFinished.connect(
            lambda: self._set_value("keys", "open_bag",
                                    self.edit_key.text().strip() or "b"))
        g.addWidget(self.edit_key, 0, 1)

        g.addWidget(QLabel("出售按键"), 1, 0)
        self.edit_sell = QLineEdit("")
        self.edit_sell.setFixedWidth(80)
        self.edit_sell.setPlaceholderText("留空=不按")
        self.edit_sell.setToolTip(
            "右键材料后按一下这个键（有些游戏卖东西是按键，不是点确定）。"
            "留空就不按；和「确定」可以只配一个，也可以都配。")
        self.edit_sell.editingFinished.connect(
            lambda: self._set_value("keys", "sell",
                                    self.edit_sell.text().strip()))
        g.addWidget(self.edit_sell, 1, 1)

        def dspin(row, col, text, key, low, high, step=0.1, suffix=" 秒"):
            g.addWidget(QLabel(text), row, col)
            sp = QDoubleSpinBox()
            sp.setRange(low, high)
            sp.setSingleStep(step)
            sp.setDecimals(2)
            sp.setSuffix(suffix)
            sp.setFixedWidth(96)
            sp.valueChanged.connect(
                lambda v, k=key: self._set_value("time", k, round(float(v), 2)))
            g.addWidget(sp, row, col + 1)
            return sp

        self.spin_buffer = dspin(0, 2, "每步缓冲", "buffer", 0.0, 10.0)
        self.spin_open_wait = dspin(0, 4, "按B后等", "open_wait", 0.5, 30.0)
        self.spin_confirm_wait = dspin(1, 2, "点确定后等", "confirm_wait", 0.0, 10.0)
        self.spin_page_wait = dspin(1, 4, "点分页后等", "page_wait", 0.0, 10.0)
        self.spin_settle = dspin(2, 2, "关背包后等", "settle", 0.0, 10.0)

        g.addWidget(QLabel("每个格子右键"), 2, 4)
        self.spin_repeat = QSpinBox()
        self.spin_repeat.setRange(1, 99)
        self.spin_repeat.setFixedWidth(70)
        self.spin_repeat.setSuffix(" 次")
        self.spin_repeat.valueChanged.connect(
            lambda v: self._set_value("time", "slot_repeat", int(v)))
        g.addWidget(self.spin_repeat, 2, 5)

        g.addWidget(QLabel("一页最多来回"), 3, 0)
        self.spin_max_rounds = QSpinBox()
        self.spin_max_rounds.setRange(1, 999)
        self.spin_max_rounds.setFixedWidth(80)
        self.spin_max_rounds.setSuffix(" 轮")
        self.spin_max_rounds.setToolTip("防止内容区域没框对时无限重复；默认 50 轮")
        self.spin_max_rounds.valueChanged.connect(
            lambda v: self._set_value("time", "max_rounds", int(v)))
        g.addWidget(self.spin_max_rounds, 3, 1)

        self.chk_close = QCheckBox("做完按 B 关背包")
        self.chk_close.toggled.connect(
            lambda v: self._set_value("time", "close_bag", bool(v)))
        g.addWidget(self.chk_close, 4, 0, 1, 3)
        return box

    # ------------------------------------------------------------------
    # 输入方式
    # ------------------------------------------------------------------
    def _build_input(self) -> QWidget:
        box = QGroupBox("输入方式")
        g = QGridLayout(box)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnStretch(1, 1)

        row = QHBoxLayout()
        row.addWidget(QLabel("模式"))
        self.combo_mode = QComboBox()
        self.combo_mode.addItem("混合（推荐）：点击时借鼠标，键盘后台", "hybrid")
        self.combo_mode.addItem("前台：整个流程占用鼠标键盘", "foreground")
        self.combo_mode.addItem("纯后台：只发消息（点击可能点歪）", "background")
        self.combo_mode.setMinimumWidth(300)
        self.combo_mode.currentIndexChanged.connect(
            lambda: self._set_value(
                "input_mode", None, self.combo_mode.currentData() or "hybrid"))
        row.addWidget(self.combo_mode)
        row.addStretch(1)
        g.addLayout(row, 0, 0, 1, 3)

        self.chk_grab = QCheckBox(
            "允许抢占鼠标键盘（需要真实鼠标点击时勾上；不勾=纯后台发消息）")
        self.chk_grab.toggled.connect(
            lambda v: self._set_value("allow_grab", None, bool(v)))
        g.addWidget(self.chk_grab, 1, 0, 1, 3)

        self.chk_block = QCheckBox("点击时短暂屏蔽外部鼠标键盘（需要管理员运行）")
        self.chk_block.toggled.connect(
            lambda v: self._set_value("block_input", None, bool(v)))
        g.addWidget(self.chk_block, 2, 0, 1, 3)
        return box

    # ------------------------------------------------------------------
    # 多开 / 运行
    # ------------------------------------------------------------------
    def _build_multi(self) -> QWidget:
        box = QGroupBox("多开（每行一个窗口，各跑各的，共用同一套标定）")
        g = QGridLayout(box)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.setColumnStretch(1, 1)

        self.multi_combos: list[QComboBox] = []
        self.multi_states: list[QLabel] = []
        self.multi_buttons: list[QPushButton] = []
        for i in range(SLOT_COUNT):
            combo = QComboBox()
            combo.setMinimumWidth(260)
            state = QLabel("未运行")
            state.setObjectName("muted")
            btn = QPushButton("开始")
            btn.setFixedWidth(72)
            btn.clicked.connect(lambda _=False, idx=i: self._toggle_slot(idx))
            g.addWidget(QLabel(f"窗口 {i + 1}"), i, 0)
            g.addWidget(combo, i, 1)
            g.addWidget(btn, i, 2)
            g.addWidget(state, i, 3, 1, 2)
            self.multi_combos.append(combo)
            self.multi_states.append(state)
            self.multi_buttons.append(btn)

        row = QHBoxLayout()
        btn_refresh = QPushButton("刷新窗口列表")
        btn_refresh.clicked.connect(self._refresh_windows)
        btn_all = QPushButton("全部开始")
        btn_all.clicked.connect(self._start_all)
        btn_stop_all = QPushButton("全部停止")
        btn_stop_all.clicked.connect(self._stop_all)
        for b in (btn_refresh, btn_all, btn_stop_all):
            row.addWidget(b)
        row.addStretch(1)
        g.addLayout(row, SLOT_COUNT, 0, 1, 5)
        return box

    def _build_run(self) -> QWidget:
        box = QGroupBox("运行（F8 开始 / F9 停止，本页在选中时生效）")
        lay = QVBoxLayout(box)
        row = QHBoxLayout()
        self.btn_one = QPushButton("▶ 一键清理背包（全部已选窗口）")
        self.btn_one.setObjectName("primary")
        self.btn_one.setMinimumHeight(40)
        self.btn_one.clicked.connect(self._start_all)
        self.btn_dry = QPushButton("试跑（不按键）")
        self.btn_dry.setToolTip("只走识别和日志，不真的点击/按键")
        self.btn_dry.clicked.connect(lambda: self._start_all(dry=True))
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop_all)
        self.btn_report = QPushButton("诊断报告")
        self.btn_report.clicked.connect(self._diag_report)
        self.lbl_state = QLabel("未运行")
        self.lbl_state.setObjectName("muted")
        row.addWidget(self.btn_one)
        row.addWidget(self.btn_dry)
        row.addWidget(self.btn_stop)
        row.addWidget(self.btn_report)
        row.addWidget(self.lbl_state, 1)
        lay.addLayout(row)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(180)
        self.log.setPlaceholderText("运行日志")
        self.log.setMaximumBlockCount(1500)
        self.log.setUndoRedoEnabled(False)
        self.log.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        lay.addWidget(self.log)
        return box

    # ------------------------------------------------------------------
    # 分页读写
    # ------------------------------------------------------------------
    def _pages(self) -> list:
        pages = self.profile.setdefault("pages", [])
        if not pages:
            pages.append(bc.default_page("材料"))
        return pages

    def _page_index(self) -> int:
        try:
            idx = int(self.profile.get("page_index", 0) or 0)
        except (TypeError, ValueError):
            idx = 0
        return max(0, min(idx, len(self._pages()) - 1))

    def _current_page(self) -> dict:
        return self._pages()[self._page_index()]

    def _refresh_pages_combo(self, select: Optional[int] = None) -> None:
        pages = self._pages()
        idx = self._page_index() if select is None else select
        self._loading = True
        try:
            self.combo_page.clear()
            for i, pg in enumerate(pages, 1):
                self.combo_page.addItem(
                    f"{i}. {pg.get('name') or f'分页{i}'}", i - 1)
            self.combo_page.setCurrentIndex(max(0, min(idx, len(pages) - 1)))
        finally:
            self._loading = False

    def _load_page_ui(self) -> None:
        """把“当前分页”的标定/参数显示到控件里。"""
        page = self._current_page()
        self._loading = True
        try:
            self.edit_page_name.setText(str(page.get("name") or ""))
            tab = page.get("tab_pt")
            self.lbl_page_tab.setText(
                f"{tab[0]:.3f}, {tab[1]:.3f}" if tab else "未设置")
            roi = page.get("content_roi")
            self.lbl_page_content.setText(
                f"{roi[0]:.3f}, {roi[1]:.3f}, {roi[2]:.3f}, {roi[3]:.3f}"
                if roi else "未设置（不判空）")
            self.spin_content_min.setValue(
                float(page.get("content_min", 0.05) or 0.0))
            self.spin_empty_hits.setValue(
                int(page.get("empty_hits", 2) or 2))
            self.list_slots.clear()
            for i, pt in enumerate(page.get("slots") or [], 1):
                try:
                    self.list_slots.addItem(
                        f"#{i}  ({float(pt[0]):.3f}, {float(pt[1]):.3f})")
                except (TypeError, ValueError, IndexError):
                    continue
        finally:
            self._loading = False

    def _on_page_changed(self, index: int) -> None:
        if self._loading or index < 0:
            return
        self.profile["page_index"] = int(index)
        self._save()
        self._load_page_ui()

    def _on_page_name(self) -> None:
        if self._loading:
            return
        name = self.edit_page_name.text().strip() or "未命名"
        self._current_page()["name"] = name
        self._save()
        self._refresh_pages_combo()

    def _add_page(self) -> None:
        pages = self._pages()
        page = bc.default_page(f"分页{len(pages) + 1}")
        pages.append(page)
        self.profile["page_index"] = len(pages) - 1
        self._save()
        self._refresh_pages_combo(select=len(pages) - 1)
        self._load_page_ui()
        self._log(f"新建分页：{page['name']}（标它的标签点位 + 格子 + 内容区域）")

    def _del_page(self) -> None:
        pages = self._pages()
        if len(pages) <= 1:
            self._log("至少留一个分页")
            return
        idx = self._page_index()
        name = pages[idx].get("name")
        if QMessageBox.question(
                self, "删除分页", f"确定删除分页「{name}」？（它的格子和标签一起删）"
        ) != QMessageBox.StandardButton.Yes:
            return
        pages.pop(idx)
        self.profile["page_index"] = max(0, min(idx, len(pages) - 1))
        self._save()
        self._refresh_pages_combo()
        self._load_page_ui()
        self._log(f"已删除分页：{name}")

    def _on_content_min(self, value: float) -> None:
        if self._loading:
            return
        self._current_page()["content_min"] = round(float(value), 3)
        self._save()

    def _on_empty_hits(self, value: int) -> None:
        if self._loading:
            return
        self._current_page()["empty_hits"] = int(value)
        self._save()

    # ------------------------------------------------------------------
    # 标定动作
    # ------------------------------------------------------------------
    def _pick_bag(self) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口",
                                "请先到「单开挂机」页绑定游戏窗口。")
            return
        spec = pick_anchor(
            self, hwnd, (self.profile.get("bag") or {}).get("window"),
            "背包界面识别区域",
            "把背包打开再框：框标题/边框这种固定不变的一小块。")
        if spec is None:
            return
        self.profile.setdefault("bag", {})["window"] = spec
        self._save()
        self._refresh_labels()
        self._log("已设置：背包界面识别区域")

    def _pick_point(self, key: str, name: str, tip: str) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口",
                                "请先到「单开挂机」页绑定游戏窗口。")
            return
        pt = dui.pick_point(
            self, hwnd, f"标定：{name}",
            tip + "（在截图上点一下那个位置；先让游戏停在能看到它的画面）",
            None, (self.profile.get("points") or {}).get(key))
        if not pt:
            return
        self.profile.setdefault("points", {})[key] = pt
        self._save()
        self._refresh_labels()
        self._log(f"已设置：{name} → {pt[0]:.3f}, {pt[1]:.3f}")

    def _pick_page_tab(self) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口",
                                "请先到「单开挂机」页绑定游戏窗口。")
            return
        page = self._current_page()
        pt = dui.pick_point(
            self, hwnd, f"标定：{page.get('name')} 的分页标签",
            "在背包上点一下这个分页（材料/装备/…）的标签位置。",
            None, page.get("tab_pt"))
        if not pt:
            return
        page["tab_pt"] = pt
        self._save()
        self._load_page_ui()
        self._log(f"[{page.get('name')}] 分页标签 → {pt[0]:.3f}, {pt[1]:.3f}")

    def _pick_page_content(self) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口",
                                "请先到「单开挂机」页绑定游戏窗口。")
            return
        page = self._current_page()
        roi = pick_roi_only(
            self, hwnd, page.get("content_roi"), "内容识别区域",
            "框住这一页的材料列表区域：有材料时里面花花绿绿，卖光后基本是底色。"
            "程序靠“内容占比”判断这一页是不是清空了。")
        if roi is None:
            return
        page["content_roi"] = roi
        self._save()
        self._load_page_ui()
        self._log(f"[{page.get('name')}] 内容区域 → {roi}")

    def _add_slot(self) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            QMessageBox.warning(self, "没有绑定窗口",
                                "请先到「单开挂机」页绑定游戏窗口。")
            return
        page = self._current_page()
        pt = dui.pick_point(
            self, hwnd, f"添加格子：{page.get('name')}",
            "在这一页的材料格子上点一下（要右键的那个位置）；可以连续添加多个。",
            None, None)
        if not pt:
            return
        page.setdefault("slots", []).append(pt)
        self._save()
        self._load_page_ui()
        self._log(f"[{page.get('name')}] 添加格子 {pt[0]:.3f}, {pt[1]:.3f}"
                  f"（共 {len(page['slots'])} 个）")

    def _del_slots(self) -> None:
        rows = sorted((i.row() for i in self.list_slots.selectedIndexes()),
                      reverse=True)
        if not rows:
            self._log("先选中要删的格子")
            return
        page = self._current_page()
        slots = page.setdefault("slots", [])
        for r in rows:
            if 0 <= r < len(slots):
                slots.pop(r)
        self._save()
        self._load_page_ui()
        self._log(f"已删除 {len(rows)} 个格子（还剩 {len(slots)} 个）")

    def _move_slot(self, delta: int) -> None:
        sel = [i.row() for i in self.list_slots.selectedIndexes()]
        if len(sel) != 1:
            self._log("上移/下移请只选一个")
            return
        page = self._current_page()
        slots = page.setdefault("slots", [])
        src, dst = sel[0], sel[0] + delta
        if not (0 <= src < len(slots) and 0 <= dst < len(slots)):
            return
        slots[src], slots[dst] = slots[dst], slots[src]
        self._save()
        self._load_page_ui()
        self.list_slots.setCurrentRow(dst)

    def _clear_slots(self) -> None:
        page = self._current_page()
        if not (page.get("slots") or []):
            return
        if QMessageBox.question(
                self, "清空", f"确定清空分页「{page.get('name')}」的所有格子？"
        ) != QMessageBox.StandardButton.Yes:
            return
        page["slots"] = []
        self._save()
        self._load_page_ui()
        self._log("已清空格子")

    # ------------------------------------------------------------------
    # 多开 / 运行
    # ------------------------------------------------------------------
    def _hwnd(self) -> int:
        hwnd = int(getattr(self.host, "target_hwnd", 0) or 0)
        if hwnd and win32gui and win32gui.IsWindow(hwnd):
            return hwnd
        return 0

    def _refresh_windows(self) -> None:
        try:
            wins = df.list_windows("CreatureCurios")
        except Exception as exc:
            self._log(f"枚举窗口失败：{exc}")
            return
        wins = sorted(wins, key=lambda item: (item[1], item[0]))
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
                continue                      # 这行在跑，别动它
            combo.blockSignals(True)
            if i < len(wins):
                idx = combo.findData(wins[i][0])
                combo.setCurrentIndex(idx if idx >= 0 else -1)
            else:
                combo.setCurrentIndex(-1)
            combo.blockSignals(False)
        self._log(f"窗口列表已刷新：找到 {len(wins)} 个窗口")

    def _start_all(self, dry: bool = False) -> None:
        missing = bc.missing_items(self.profile)
        if missing:
            QMessageBox.warning(
                self, "还没标定完",
                "下面这些还没设置，跑了也没用：\n\n"
                + "\n".join("· " + m for m in missing))
            self._log("无法开始：还缺 " + "、".join(missing))
            return
        self._save_now()
        started = 0
        used: set[int] = set()
        for i in range(SLOT_COUNT):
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
            hwnd = self._hwnd()
            if not hwnd:
                if self._any_running():
                    self._log("已经在运行了")
                else:
                    QMessageBox.warning(
                        self, "没有窗口",
                        "多开里选一个窗口，或到「单开挂机」页绑定游戏窗口。")
                return
            if self._slot_running(SLOT_SINGLE):
                self._log("已经在运行了（先点停止）")
                return
            self._launch(SLOT_SINGLE, hwnd, dry=dry)

    def _launch(self, slot: int, hwnd: int, dry: bool = False) -> None:
        prefix = ("" if slot == SLOT_SINGLE
                  else f"[窗口{slot + 1} 0x{int(hwnd):X}] ")
        thread = BagThread(hwnd, self.profile, dry=dry, parent=self,
                           prefix=prefix)
        if slot != SLOT_SINGLE:
            thread.start_delay = 0.4 * (slot + 1)
        thread.line.connect(self._log)
        thread.done.connect(lambda ok, s=slot: self._on_done(s, ok))
        thread.finished.connect(lambda s=slot: self._release_slot(s))
        self.threads[slot] = thread
        self._update_slot_ui(slot, running=True, dry=dry)
        self._log(f"{self._slot_name(slot)} 开始清理背包（0x{hwnd:X}）"
                  + ("（试跑，不按键）" if dry else ""))
        thread.start()

    @staticmethod
    def _slot_name(slot: int) -> str:
        return "单开窗口" if slot == SLOT_SINGLE else f"窗口{slot + 1}"

    def _slot_running(self, slot: int) -> bool:
        thread = self.threads.get(slot)
        return thread is not None and thread.isRunning()

    def _any_running(self) -> bool:
        return any(t.isRunning() for t in self.threads.values())

    def _toggle_slot(self, slot: int) -> None:
        thread = self.threads.get(slot)
        if thread is not None and thread.isRunning():
            thread.stop()
            self.multi_states[slot].setText("正在停止…")
            return
        hwnd = self.multi_combos[slot].currentData()
        if not hwnd:
            QMessageBox.warning(self, "没有窗口",
                                f"窗口 {slot + 1} 还没选游戏窗口。")
            return
        missing = bc.missing_items(self.profile)
        if missing:
            QMessageBox.warning(self, "还没标定完",
                                "还缺：" + "、".join(missing))
            return
        self._save_now()
        self._launch(slot, int(hwnd), dry=False)

    def _stop_all(self) -> None:
        if not self.threads:
            self._log("当前没有在跑")
            return
        for slot, thread in list(self.threads.items()):
            thread.stop()
            if 0 <= slot < len(self.multi_states):
                self.multi_states[slot].setText("正在停止…")
        self.lbl_state.setText("正在停止…")
        self._log(f"已请求停止（{len(self.threads)} 个窗口）")

    def _on_done(self, slot: int, ok: bool) -> None:
        self._log(f"{self._slot_name(slot)} 清理结束："
                  + ("成功" if ok else "未完成"))

    def _update_slot_ui(self, slot: int, running: bool, dry: bool = False) -> None:
        if 0 <= slot < len(self.multi_buttons):
            self.multi_buttons[slot].setText("停止" if running else "开始")
            self.multi_states[slot].setText(
                ("运行中…（试跑）" if dry else "运行中…") if running else "未运行")
        self.lbl_state.setText(
            ("运行中…（试跑，不按键）" if dry else "运行中…")
            if running else "未运行")
        self.btn_one.setEnabled(not self._any_running())
        self.btn_dry.setEnabled(not self._any_running())
        self.btn_stop.setEnabled(self._any_running())

    def _release_slot(self, slot: int) -> None:
        thread = self.threads.pop(slot, None)
        if thread is not None:
            thread.deleteLater()
        self._update_slot_ui(slot, running=False)

    def _diag_report(self) -> None:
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
            + chr(10) + "内容已经写进本页日志。")

    # ------------------------------------------------------------------
    # 热键 / 保存 / 刷新
    # ------------------------------------------------------------------
    def _install_hotkeys(self) -> None:
        self.hotkey_start.connect(self._on_hotkey_start,
                                  Qt.ConnectionType.QueuedConnection)
        self.hotkey_stop.connect(self._on_hotkey_stop,
                                 Qt.ConnectionType.QueuedConnection)
        self._log(f"清理背包 v{getattr(app, 'APP_VERSION', '?')}"
                  f"  参数文件：{bc.profile_path()}")
        register = getattr(self.host, "register_tab_hotkeys", None)
        if callable(register):
            if register(self):
                self._log("F8 开始 / F9 停止（与其他页共用，按当前标签页生效）")
            else:
                self._log("F8/F9 热键没注册上（keyboard 库不可用）")

    def _on_hotkey_start(self) -> None:
        self._log("[F8] 全部开始")
        self._start_all(dry=False)

    def _on_hotkey_stop(self) -> None:
        self._log("[F9] 停止")
        self._stop_all()

    def _set_value(self, group: str, key: Optional[str], value) -> None:
        if self._loading:
            return
        if key is None:
            self.profile[group] = value
        else:
            self.profile.setdefault(group, {})[key] = value
        self._save()

    def _save(self) -> None:
        try:
            self._save_timer.start()
        except Exception:
            self._save_now()

    def _save_now(self) -> None:
        try:
            bc.save_profile(self.profile)
        except Exception as exc:
            self._log(f"[警告] 保存失败：{exc}")

    def _refresh_all(self) -> None:
        hwnd = self._hwnd()
        if hwnd and win32gui is not None:
            self.lbl_window.setText(
                f"已绑定：0x{hwnd:08X}  {win32gui.GetWindowText(hwnd)}")
        else:
            self.lbl_window.setText("未绑定（请到「单开挂机」页绑定）")
        self._load_ui()
        self._refresh_windows()

    def _load_ui(self) -> None:
        self._loading = True
        try:
            p = bc.normalize(self.profile)
            self.profile = p
            keys = p.get("keys") or {}
            tm = p.get("time") or {}
            self.edit_key.setText(str(keys.get("open_bag") or "b"))
            self.edit_sell.setText(str(keys.get("sell") or ""))
            self.spin_buffer.setValue(float(tm.get("buffer", 1.0)))
            self.spin_open_wait.setValue(float(tm.get("open_wait", 3.0)))
            self.spin_confirm_wait.setValue(float(tm.get("confirm_wait", 1.0)))
            self.spin_page_wait.setValue(float(tm.get("page_wait", 1.0)))
            self.spin_settle.setValue(float(tm.get("settle", 0.5)))
            self.spin_repeat.setValue(int(tm.get("slot_repeat", 1) or 1))
            self.spin_max_rounds.setValue(int(tm.get("max_rounds", 50) or 50))
            self.chk_close.setChecked(bool(tm.get("close_bag", True)))
            idx = self.combo_mode.findData(str(p.get("input_mode") or "hybrid"))
            self.combo_mode.setCurrentIndex(idx if idx >= 0 else 0)
            self.chk_grab.setChecked(bool(p.get("allow_grab", False)))
            self.chk_block.setChecked(bool(p.get("block_input", True)))
        finally:
            self._loading = False
        self._refresh_pages_combo()
        self._load_page_ui()
        self._refresh_labels()

    def _refresh_labels(self) -> None:
        win = (self.profile.get("bag") or {}).get("window") or {}
        self.lbl_bag.setText("已设置" if win.get("roi") else "未设置")
        pts = self.profile.get("points") or {}
        for key, lbl in self._pt_labels.items():
            pt = pts.get(key)
            lbl.setText(f"{pt[0]:.3f}, {pt[1]:.3f}" if pt else "未设置")

    def _log(self, text: str) -> None:
        self.log.appendPlainText(f"[{datetime.datetime.now():%H:%M:%S}] {text}")
        try:
            app.append_capped_text(
                app.FLOW_LOG_PATH,
                f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] [清背包] {text}"
                + chr(10),
                app.MAX_DEBUG_LOG_BYTES)
        except Exception:
            pass
