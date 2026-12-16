"""
窗口管理模块：负责游戏窗口的查找、定位和截图
"""

import win32gui
import win32con
import mss
import numpy as np
from .config import WINDOW_TITLE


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
    """屏幕截图管理器"""
    
    def __init__(self):
        self.sct = mss.mss()
    
    def capture(self, rect):
        """
        截取指定区域的屏幕
        
        参数:
            rect: 窗口区域字典 {"left": x, "top": y, "width": w, "height": h}
        
        返回值:
            numpy.ndarray: 截图图像
        """
        if rect["width"] <= 0 or rect["height"] <= 0:
            return None
        
        try:
            screenshot = self.sct.grab(rect)
            img = np.array(screenshot)
            return img[:, :, :3].copy()
        except Exception:
            return None
