"""
UI检测模块：检测HP/MP条状态，并提供整帧“画面签名”给异常监控用。
"""

import cv2
import numpy as np
from .config import (
    BAR_BASE_SIZE, HP_BAR_REGION, MP_BAR_REGION, HP_THRESHOLD, MP_THRESHOLD,
)


class UIDetector:
    """UI状态检测器"""
    
    def __init__(self):
        self.hp_percentage = 1.0
        self.mp_percentage = 1.0

    @staticmethod
    def frame_signature(img, size=(16, 9)):
        """把整帧压成 16x9 灰度签名，供“卡在同一画面过久”比较。

        返回 tuple[int]（长度 size[0]*size[1]）；取不到图像/缩放失败返回 None，
        主循环会跳过该帧的卡画面判断，而不是误报。
        """
        try:
            if img is None or getattr(img, "size", 0) == 0:
                return None
            small = cv2.resize(
                img, (int(size[0]), int(size[1])), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            return tuple(int(v) for v in gray.reshape(-1).tolist())
        except Exception:                                        # noqa: BLE001
            return None
    
    @staticmethod
    def scale_region(region, img):
        """把 1366x768 基准下的 HP/MP 坐标缩放到当前帧。"""
        try:
            sx = img.shape[1] / float(BAR_BASE_SIZE[0])
            sy = img.shape[0] / float(BAR_BASE_SIZE[1])
            return {
                "x": int(round(region["x"] * sx)),
                "y": int(round(region["y"] * sy)),
                "width": max(1, int(round(region["width"] * sx))),
                "height": max(1, int(round(region["height"] * sy))),
            }
        except Exception:                                        # noqa: BLE001
            return dict(region)

    def extract_bar_roi(self, img, region):
        """
        从图像中提取指定区域的ROI
        
        参数:
            img: 原始图像
            region: 区域字典 {"x": x, "y": y, "width": w, "height": h}
        
        返回值:
            numpy.ndarray: 提取的区域图像
        """
        x = int(region["x"])
        y = int(region["y"])
        w = int(region["width"])
        h = int(region["height"])
        
        # 边界检查
        if x < 0:
            x = 0
        if y < 0:
            y = 0
        if x + w > img.shape[1]:
            w = img.shape[1] - x
        if y + h > img.shape[0]:
            h = img.shape[0] - y
        
        if w <= 0 or h <= 0:
            return None
        
        return img[y:y+h, x:x+w]
    
    def detect_hp_bar(self, img):
        """
        检测HP条百分比
        
        参数:
            img: 截图图像 (numpy.ndarray)
        
        返回值:
            float: HP百分比 (0-1)
        """
        hp_roi = self.extract_bar_roi(img, self.scale_region(HP_BAR_REGION, img))
        if hp_roi is None or hp_roi.size == 0:
            return 1.0
        
        # 转换为HSV色彩空间
        hsv = cv2.cvtColor(hp_roi, cv2.COLOR_BGR2HSV)
        
        # HP条通常是红色或绿色
        # 检测红色（血量条） - 冒险岛HP条通常是红色
        lower_red1 = np.array([0, 50, 50])
        upper_red1 = np.array([10, 255, 255])
        lower_red2 = np.array([170, 50, 50])
        upper_red2 = np.array([180, 255, 255])
        
        # 检测绿色（满血时可能是绿色）
        lower_green = np.array([40, 50, 50])
        upper_green = np.array([80, 255, 255])
        
        # 红色掩码
        mask1 = cv2.inRange(hsv, lower_red1, upper_red1)
        mask2 = cv2.inRange(hsv, lower_red2, upper_red2)
        red_mask = cv2.bitwise_or(mask1, mask2)
        
        # 绿色掩码
        green_mask = cv2.inRange(hsv, lower_green, upper_green)
        
        # 合并掩码
        combined_mask = cv2.bitwise_or(red_mask, green_mask)
        
        # 计算血量像素比例
        colored_pixels = cv2.countNonZero(combined_mask)
        total_pixels = max(1, hp_roi.shape[0] * hp_roi.shape[1])
        
        if total_pixels > 0:
            percentage = colored_pixels / total_pixels
            # 限制在0-1之间
            percentage = max(0.0, min(1.0, percentage))
            self.hp_percentage = percentage
            return percentage
        
        return 1.0
    
    def detect_mp_bar(self, img):
        """
        检测MP条百分比
        
        参数:
            img: 截图图像 (numpy.ndarray)
        
        返回值:
            float: MP百分比 (0-1)
        """
        mp_roi = self.extract_bar_roi(img, self.scale_region(MP_BAR_REGION, img))
        if mp_roi is None or mp_roi.size == 0:
            return 1.0
        
        # 转换为HSV色彩空间
        hsv = cv2.cvtColor(mp_roi, cv2.COLOR_BGR2HSV)
        
        # MP条通常是蓝色
        lower_blue = np.array([100, 50, 50])
        upper_blue = np.array([130, 255, 255])
        
        # 蓝色掩码
        blue_mask = cv2.inRange(hsv, lower_blue, upper_blue)
        
        # 计算蓝量像素比例
        blue_pixels = cv2.countNonZero(blue_mask)
        total_pixels = max(1, mp_roi.shape[0] * mp_roi.shape[1])
        
        if total_pixels > 0:
            percentage = blue_pixels / total_pixels
            # 限制在0-1之间
            percentage = max(0.0, min(1.0, percentage))
            self.mp_percentage = percentage
            return percentage
        
        return 1.0
    
    def detect_both(self, img):
        """
        同时检测HP和MP条
        
        参数:
            img: 截图图像 (numpy.ndarray)
        
        返回值:
            tuple: (hp_percentage, mp_percentage)
        """
        hp = self.detect_hp_bar(img)
        mp = self.detect_mp_bar(img)
        return hp, mp
    
    def need_heal(self):
        """检查是否需要补血"""
        return self.hp_percentage < HP_THRESHOLD
    
    def need_mp(self):
        """检查是否需要补蓝"""
        return self.mp_percentage < MP_THRESHOLD


class UIVisualizer:
    """UI可视化工具（用于调试）"""
    
    @staticmethod
    def draw_ui_info(img, hp_percent, mp_percent):
        """
        在图像上绘制HP/MP信息
        
        参数:
            img: 原始图像
            hp_percent: HP百分比
            mp_percent: MP百分比
        
        返回值:
            numpy.ndarray: 标注后的图像
        """
        annotated = img.copy()
        
        # 绘制HP条位置框（按当前帧缩放）
        hp = UIDetector.scale_region(HP_BAR_REGION, annotated)
        x, y, w, h = hp["x"], hp["y"], hp["width"], hp["height"]
        color = (0, 0, 255) if hp_percent < HP_THRESHOLD else (0, 255, 0)
        cv2.rectangle(annotated, (x, y), (x+w, y+h), color, 2)
        cv2.putText(annotated, f"HP: {hp_percent*100:.1f}%", 
                    (x, y-10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)
        
        # 绘制MP条位置框（按当前帧缩放）
        mp = UIDetector.scale_region(MP_BAR_REGION, annotated)
        x, y, w, h = mp["x"], mp["y"], mp["width"], mp["height"]
        color = (0, 0, 255) if mp_percent < MP_THRESHOLD else (255, 0, 0)
        cv2.rectangle(annotated, (x, y), (x+w, y+h), color, 2)
        cv2.putText(annotated, f"MP: {mp_percent*100:.1f}%", 
                    (x, y-10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)
        
        # 在左下角添加状态提示
        status_text = ""
        if hp_percent < HP_THRESHOLD:
            status_text += "HP LOW "
        if mp_percent < MP_THRESHOLD:
            status_text += "MP LOW "
        
        if status_text:
            cv2.putText(annotated, status_text, 
                        (10, img.shape[0] - 20), 
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
        
        return annotated