# -*- coding: utf-8 -*-
"""分批打副本/BOSS：同一时间只放 N 个窗口进副本，其余在打怪点后台挂机。

为什么要这样：4 开同时打 BOSS 时，OCR + 截图 + 真实鼠标点击一起抢 CPU，
算力不够 → 帧率掉、识别率下降、点歪。1~2 个窗口时很稳。

做法：
  · 全局「闸门」记录谁正在副本/BOSS 阶段（`_HOLDERS`）；
  · 每个窗口进 BOSS 前先申请名额：拿到才去（`acquire`）；
  · 拿不到就**继续在打怪点后台挂机**（哪怕疲劳已到下限也不去打 BOSS），
    每 `boss_batch_poll` 秒重试一次；
  · 拿到名额的窗口打完（不管成功失败）必须归还（`release`），
    这样后面的窗口能轮换上去。

名额是**进程内**共享的：多开就是同一个程序里的多个线程，
所以一把锁 + 一个字典就够了，不需要跨进程。

安全兜底：名额带租约（`lease` 秒），窗口崩溃/卡死时会被自动回收，
不会出现“名额被永久占住，其它窗口永远排不上”的僵局。
"""
from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()
# hwnd -> {"since": float, "renew": float}
_HOLDERS: dict = {}

# 默认值（调用方一般会显式传进来，这里只是兜底）
DEFAULT_LIMIT = 2
DEFAULT_LEASE = 900.0


def _purge(lease: float) -> None:
    """清掉租约过期的名额（调用方需已持有 _LOCK）。"""
    now = time.monotonic()
    for hwnd, info in list(_HOLDERS.items()):
        if now - float(info.get("renew", 0.0)) > lease:
            _HOLDERS.pop(hwnd, None)


def active_count(lease: float = DEFAULT_LEASE) -> int:
    """现在有几个窗口占着名额（过期的先清掉）。"""
    with _LOCK:
        _purge(lease)
        return len(_HOLDERS)


def holders_text(lease: float = DEFAULT_LEASE) -> str:
    with _LOCK:
        _purge(lease)
        return "、".join(f"0x{h:X}" for h in _HOLDERS) or "（无）"


def acquire(hwnd: int, limit: int = DEFAULT_LIMIT,
            lease: float = DEFAULT_LEASE) -> tuple[bool, str]:
    """申请一个「进副本/BOSS」名额。返回 (拿到没, 说明)。

    limit <= 0 表示不限制（任何窗口都能进）。
    """
    hwnd = int(hwnd or 0)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    try:
        lease = max(30.0, float(lease))
    except (TypeError, ValueError):
        lease = DEFAULT_LEASE
    if limit <= 0:
        with _LOCK:
            _HOLDERS[hwnd] = {"since": time.monotonic(),
                              "renew": time.monotonic()}
        return True, "不限制（boss_batch_size<=0）"
    now = time.monotonic()
    with _LOCK:
        _purge(lease)
        if hwnd in _HOLDERS:               # 已经是我自己的名额
            _HOLDERS[hwnd]["renew"] = now
            return True, "本来就是自己的名额"
        if len(_HOLDERS) < limit:
            _HOLDERS[hwnd] = {"since": now, "renew": now}
            return True, f"拿到名额（{len(_HOLDERS)}/{limit}）"
        busy = "、".join(f"0x{h:X}" for h in _HOLDERS)
        return False, f"名额满了（{len(_HOLDERS)}/{limit}，占用：{busy}）"


def renew(hwnd: int) -> None:
    """续租（长时间 BOSS 战时定期调用，防止被误回收）。"""
    with _LOCK:
        if int(hwnd) in _HOLDERS:
            _HOLDERS[int(hwnd)]["renew"] = time.monotonic()


def release(hwnd: int) -> None:
    """归还名额（打完 / 失败 / 停止都要调）。"""
    with _LOCK:
        _HOLDERS.pop(int(hwnd or 0), None)


def release_all() -> None:
    with _LOCK:
        _HOLDERS.clear()
