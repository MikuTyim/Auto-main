"""
窗口管理模块：负责游戏窗口的查找、定位和截图
"""

import time
from dataclasses import dataclass

import win32gui
import win32con
import mss
import numpy as np
from .config import WINDOW_TITLE


@dataclass
class FrameMeta:
    """一帧的采集元数据：帧号 + 采集时刻（单调 + 墙钟）。

    为什么要有它：处理时刻（推理完/决策时）比采集时刻晚几十毫秒，拿处理时刻
    当采集时刻会让“滞后来源”永远算不清。captured_at 用 perf_counter（单调，
    不受对时/改表影响），captured_wall 给需要墙钟的模块（玩家丢失/怪物轨迹）
    用同一个采集瞬间。
    """

    frame_id: int
    captured_at: float
    captured_wall: float
    rect: dict = None
    width: int = 0
    height: int = 0
    ok: bool = True
    reason: str = ""
    same_frame: bool = False

    def age_ms(self, now):
        """采集到现在过了多少毫秒（now 必须是 perf_counter 口径）。"""
        try:
            return max(0.0, (float(now) - float(self.captured_at)) * 1000.0)
        except (TypeError, ValueError):
            return 0.0



def get_window_rect(hwnd):
    """
    获取游戏窗口在屏幕上的位置和大小
    
    参数:
        hwnd: 窗口句柄
    
    返回值:
        dict: {"left": x, "top": y, "width": w, "height": h}
    """
    try:
        rect = win32gui.GetClientRect(hwnd)
        left, top = win32gui.ClientToScreen(hwnd, (rect[0], rect[1]))
        right, bottom = win32gui.ClientToScreen(hwnd, (rect[2], rect[3]))
        return {"left": left, "top": top, "width": right - left, "height": bottom - top}
    except Exception:                                            # noqa: BLE001
        try:
            rect = win32gui.GetWindowRect(hwnd)
            return {"left": rect[0], "top": rect[1],
                    "width": max(0, rect[2] - rect[0]),
                    "height": max(0, rect[3] - rect[1])}
        except Exception:                                        # noqa: BLE001
            return {"left": 0, "top": 0, "width": 0, "height": 0}


def find_game_window():
    """查找游戏窗口并激活。

    先精确匹配标题；找不到再按“标题包含关键词”枚举，兼容标题前后带区服/版本号。
    会排除资源管理器/桌面等外壳窗口；SetForegroundWindow 被系统拒绝时不致命。
    """
    hwnd = win32gui.FindWindow(None, WINDOW_TITLE)
    if not hwnd:
        candidates = []

        def _enum(h, _):
            try:
                if not win32gui.IsWindowVisible(h):
                    return
                title = win32gui.GetWindowText(h) or ""
                cls = win32gui.GetClassName(h) or ""
                if WINDOW_TITLE in title and not any(
                        x in cls.lower() for x in ("shell", "progman", "workerw")):
                    candidates.append(h)
            except Exception:                                     # noqa: BLE001
                pass

        win32gui.EnumWindows(_enum, None)
        hwnd = candidates[0] if candidates else None
    if not hwnd:
        return None

    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:                                            # noqa: BLE001
        # 某些系统/前台锁会拒绝切换；句柄仍有效，继续截图
        pass
    return hwnd


def ensure_foreground(hwnd):
    """确保游戏窗口在前台（preview 窗口/用户点击抢焦点时也拉回来）。"""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False
    try:
        if win32gui.GetForegroundWindow() == hwnd:
            return True
        win32gui.SetForegroundWindow(hwnd)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:                                            # noqa: BLE001
        return False


class ScreenCapture:
    """屏幕截图管理器（带逐帧采集时间戳 / 帧号）。

    grabber 只给离线自检注入假截图用；生产路径走 mss。
    """

    def __init__(self, grabber=None):
        self._frame_id = 0
        self._grabber = grabber
        self.sct = None
        if grabber is None:
            try:
                self.sct = mss.mss()
            except Exception:                                    # noqa: BLE001
                # 非 Windows / 无显示环境：保留对象，capture 时明确失败
                self.sct = None

    def capture(self, rect):
        """兼容旧接口：只要图像（失败返回 None）。

        新代码用 capture_frame() 拿 (img, meta)，才能把采集时刻一路传下去。
        """
        img, _meta = self.capture_frame(rect)
        return img

    def capture_frame(self, rect, ts=None):
        """抓一帧并返回 (img, FrameMeta)。

        采集时刻在**抓帧之前**取（ts 可由调用方传入同一个单调时钟值），
        不能用抓完/推理完的时刻冒充。
        """
        self._frame_id += 1
        captured_at = float(ts) if ts is not None else time.perf_counter()
        meta = FrameMeta(
            frame_id=self._frame_id,
            captured_at=captured_at,
            captured_wall=time.time(),
            rect=dict(rect) if isinstance(rect, dict) else None,
        )
        if (not isinstance(rect, dict)
                or int(rect.get("width", 0) or 0) <= 0
                or int(rect.get("height", 0) or 0) <= 0):
            meta.ok = False
            meta.reason = "invalid_rect"
            return None, meta

        grabber = self._grabber or self._grab
        try:
            img = grabber(rect)
        except Exception as exc:                                 # noqa: BLE001
            meta.ok = False
            meta.reason = "grab_failed: %s" % exc
            return None, meta
        if img is None or getattr(img, "size", 0) == 0:
            meta.ok = False
            meta.reason = "empty_frame"
            return None, meta

        try:
            meta.height, meta.width = int(img.shape[0]), int(img.shape[1])
        except Exception:                                        # noqa: BLE001
            meta.height = meta.width = 0
        want = (int(rect.get("width", 0) or 0), int(rect.get("height", 0) or 0))
        if (meta.width, meta.height) != want:
            # 只标记不丢弃：保持旧行为（旧实现也不校验尺寸），但把原因写清楚
            meta.reason = "size_mismatch"
        return img, meta

    def _grab(self, rect):
        if self.sct is None:
            raise RuntimeError("截图后端不可用（mss 未初始化）")
        screenshot = self.sct.grab(rect)
        img = np.array(screenshot)
        return img[:, :, :3].copy()
