"""
主程序模块：整合 YOLO 识别、玩家选择、最近怪物选择与自动攻击。

2026-12-09 优化：
  · 修复“跳帧时 results=None → 玩家/目标消失”的旧 bug：始终复用最近一次检测结果；
  · YOLO 只产出结构化检测，玩家与怪物严格分开，怪物列表不会被 Player 污染；
  · 多个 Player 时用“上一帧位置 + 画面锚点”选自己的角色，避免锁定路人；
  · 主循环非阻塞，移动/攻击/跳跃/补药分别冷却，响应更快；
  · 增加帧率、推理耗时、目标距离、忽略玩家数等日志；
  · 异常时统一释放按键，不把方向键留在按下状态。

2026-12-16 第一阶段：主循环不再自己写 if/else 战斗分支，改由 CombatFSM
统一决策（群攻/Buff/拾取/无怪巡逻/拉黑脱困/安全下跳），这里只负责
截图、推理、玩家跟踪和绘制；每帧调用 controller.tick() 收尾按键保持。
"""

from __future__ import annotations

import atexit
import logging
import os
import signal
import sys
import time
import traceback

import cv2
import pywintypes

from .config import (
    INFERENCE_INTERVAL, LOG_DIR, LOG_LEVEL,
    MAX_FPS, MODEL_PATH, PLAYER_ANCHOR_X, PLAYER_ANCHOR_Y,
    PLAYER_GRACE_SEC, POTION_MIN_VALID, SHOW_WINDOW, WINDOW_TITLE,
)
from .controller import GameController
from .combat_fsm import CombatFSM
from .detector import FrameDetections, YoloDetector
from .keyboard_backend import precheck_input
from .ui_detector import UIDetector, UIVisualizer
from .utils import is_on_same_platform
from .window_manager import (
    ScreenCapture, ensure_foreground, find_game_window, get_window_rect,
)

logger = logging.getLogger("auto-maple")


def _setup_logging():
    if logger.handlers:
        return
    os.makedirs(LOG_DIR, exist_ok=True)
    logger.setLevel(getattr(logging, str(LOG_LEVEL).upper(), logging.INFO))
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    fh = logging.FileHandler(
        os.path.join(LOG_DIR, f"auto_maple_{time.strftime('%Y%m%d_%H%M%S')}.log"),
        encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    logger.propagate = False


class AutoMapleStory:
    """自动冒险岛主类。"""

    def __init__(self):
        self.window_hwnd = None
        self.detector = None
        self.controller = GameController()
        # 战斗/巡逻闭环：所有按键决策都交给状态机，主循环只喂检测结果
        self.fsm = CombatFSM(self.controller)
        self.capturer = ScreenCapture()
        self.ui_detector = UIDetector()
        self.ui_visualizer = UIVisualizer()

        self.running = False
        self.frame_count = 0
        self.error_count = 0
        self.action_text = "等待中"

        self.last_frame_dets = FrameDetections()
        self.last_inference_time = 0.0
        self.last_inference_ms = 0.0
        self.last_status_log = 0.0
        self._last_infer_error_log = 0.0
        self._last_bar_warn = 0.0

        self.player_pos = None
        self.player_detection = None
        self.last_player_seen = 0.0
        self.target_pos = None
        self.target_detection = None
        self.target_dist = None

        self.hp_percent = 1.0
        self.mp_percent = 1.0
        self.last_heal_time = 0.0
        self.ignored_players = 0
        self.blacklist_count = 0

        self._stop_listener = None
        self._fps_t0 = time.perf_counter()
        self._fps_frames = 0
        self.fps = 0.0

    # ── 初始化 ──────────────────────────────────────────────────────
    def init(self):
        _setup_logging()
        logger.info("=" * 58)
        logger.info("🚀 Auto-MapleStory 启动（YOLO 玩家/怪物分离 + 最近目标）")
        # 按键后端预检：驱动缺失/位数不匹配必须在这里可见，不能等跑起来才发现
        pre = precheck_input()
        for line in pre.lines():
            logger.info("⌨️ %s", line)
        if pre.mode != "sendinput" and not pre.ready:
            logger.warning("⌨️ Interception 驱动不可用，本次实际后端=%s",
                           self.controller.backend)
        logger.info("⌨️ 本次实际后端: %s（%s）",
                    self.controller.backend, self.controller.backend_reason or "正常")
        logger.info("=" * 58)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        model_path = MODEL_PATH if os.path.isabs(MODEL_PATH) else os.path.join(root, MODEL_PATH)
        # 打包后优先用 exe 同目录的 models/best.pt（方便替换模型），否则用内置资源
        if getattr(sys, "frozen", False):
            external = MODEL_PATH if os.path.isabs(MODEL_PATH) else os.path.join(
                os.path.dirname(sys.executable), MODEL_PATH)
            if os.path.exists(external):
                model_path = external
        logger.info("📦 加载模型: %s", model_path)
        try:
            self.detector = YoloDetector(model_path)
            logger.info("✅ 模型加载成功；玩家ID=%s 怪物ID=%s",
                        sorted(self.detector.player_ids),
                        sorted(self.detector.monster_ids))
            logger.info("   classes=%s", self.detector.names)
            warm_ms = self.detector.warmup()
            logger.info("🔥 YOLO 预热完成: %.0fms（之后每帧应约 30~80ms）", warm_ms)
        except Exception as e:                                   # noqa: BLE001
            logger.error("❌ 模型加载失败: %s", e)
            return False

        self.window_hwnd = find_game_window()
        if not self.window_hwnd:
            logger.error("❌ 找不到游戏窗口: %r", WINDOW_TITLE)
            return False
        rect = get_window_rect(self.window_hwnd)
        logger.info("✅ 游戏窗口 hwnd=%s 客户区=%sx%s",
                    self.window_hwnd, rect.get("width"), rect.get("height"))
        logger.info("📌 q 退出 | F12 全局停止 | s 截图 | 输入后端=%s | 推理间隔=%.0fms",
                    self.controller.backend, INFERENCE_INTERVAL * 1000)
        self._install_stop_hotkey()
        self._install_exit_hooks()
        return True

    def _install_exit_hooks(self):
        """解释器退出/被 SIGTERM 结束时也要抬键，避免方向键留在按下状态。"""
        atexit.register(self.controller.release_all)
        try:
            signal.signal(signal.SIGTERM, self._on_sigterm)
        except Exception as e:                                   # noqa: BLE001
            logger.warning("SIGTERM 抬键保护不可用: %s", e)

    def _on_sigterm(self, signum, _frame):
        logger.warning("收到 SIGTERM(%s)：释放方向键并退出", signum)
        self.running = False
        self.controller.release_all()

    def _install_stop_hotkey(self):
        """F12 全局停止：即使游戏是前台、预览窗没焦点也能刹车。"""
        try:
            from pynput import keyboard

            def _on_press(key):
                try:
                    if key == keyboard.Key.f12:
                        logger.warning("🛑 F12 全局停止：释放方向键并退出")
                        self.running = False
                        self.controller.release_all()
                        return False
                except Exception:                                # noqa: BLE001
                    pass
                return None

            self._stop_listener = keyboard.Listener(on_press=_on_press)
            self._stop_listener.daemon = True
            self._stop_listener.start()
        except Exception as e:                                   # noqa: BLE001
            logger.warning("全局 F12 停止不可用（仍可按 q/关进程）：%s", e)

    # ── 玩家/目标状态 ───────────────────────────────────────────────
    def _update_player(self, dets, now):
        """选自己的角色；短暂漏检时沿用上一帧，超过 grace 就清空。"""
        last = self.player_detection
        use_last = last is not None and (now - self.last_player_seen) < 1.0
        p = self.detector.select_player(dets, last if use_last else None)
        if p is not None:
            self.player_detection = p
            self.last_player_seen = now
            self.player_pos = p.center
            self.ignored_players = max(0, len(dets.players) - 1)
            return p

        if last is not None and (now - self.last_player_seen) <= float(PLAYER_GRACE_SEC):
            self.player_pos = last.center
            return last

        self.player_detection = None
        self.player_pos = None
        self.ignored_players = 0
        return None

    # ── 目标状态（选目标在 CombatFSM 内完成）────────────────────────
    def _sync_target_view(self):
        """把状态机的目标同步给可视化和日志，避免两处各选一次。"""
        self.target_detection = self.fsm.target
        self.target_pos = (self.target_detection.center
                           if self.target_detection is not None else None)
        self.target_dist = self.fsm.target_dist

    def _log_blacklist(self):
        count = len(self.fsm.blacklist)
        if count > self.blacklist_count:
            logger.warning("🧱 临时拉黑目标（现有 %d 个，%.0fs 后自动过期）",
                           count, float(self.fsm.blacklist.ttl))
        self.blacklist_count = count

    # ── 可视化 ──────────────────────────────────────────────────────
    def draw_visualization(self, img, dets, player, target, dist, action_text):
        annotated = img.copy()
        if dets is None:
            dets = FrameDetections()

        for d in dets.detections:
            is_player = d is player
            is_other_player = (not is_player) and (d in dets.players)
            is_target = d is target
            if is_player:
                color, label, thick = (0, 0, 255), f"ME {d.name} {d.conf:.2f}", 3
            elif is_other_player:
                color, label, thick = (255, 0, 255), f"OTHER {d.name}", 1
            elif is_target:
                color, label, thick = (0, 255, 255), f"TARGET {d.name} {d.conf:.2f}", 3
            elif d in dets.monsters:
                color, label, thick = (0, 255, 0), f"{d.name} {d.conf:.2f}", 2
            elif d in dets.ladders:
                color, label, thick = (255, 160, 0), f"LADDER {d.conf:.2f}", 1
            else:
                color, label, thick = (150, 150, 150), d.name, 1
            p1 = (int(d.x1), int(d.y1))
            p2 = (int(d.x2), int(d.y2))
            cv2.rectangle(annotated, p1, p2, color, thick)
            cv2.putText(annotated, label, (p1[0], max(14, p1[1] - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1)

        # 玩家锚点（自己的角色通常在中下方）
        h, w = annotated.shape[:2]
        ax, ay = int(w * PLAYER_ANCHOR_X), int(h * PLAYER_ANCHOR_Y)
        cv2.drawMarker(annotated, (ax, ay), (180, 180, 180),
                       cv2.MARKER_CROSS, 18, 1)

        if player is not None and target is not None:
            cv2.line(annotated, (int(player.center[0]), int(player.center[1])),
                     (int(target.center[0]), int(target.center[1])),
                     (0, 0, 255), 2)

        cv2.putText(annotated,
                    f"FPS {self.fps:.1f} | infer {self.last_inference_ms:.1f}ms | "
                    f"det {len(dets.detections)} (players {len(dets.players)} / mobs {len(dets.monsters)})",
                    (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 0), 2)
        cv2.putText(annotated, f"Action: {action_text}",
                    (10, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
        cv2.putText(annotated,
                    f"state {self.fsm.state} | nearby {self.fsm.nearby_count} | "
                    f"ladders {len(dets.ladders)} | blacklist {self.blacklist_count}",
                    (10, 100), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 160, 0), 1)
        if target is not None and dist is not None:
            same = is_on_same_platform(player, target)
            cv2.putText(annotated,
                        f"TARGET {target.name} d={dist:.0f}px "
                        f"{'same-layer' if same else 'other-layer/jump'} "
                        f"ignored players {self.ignored_players}",
                        (10, 76), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 200, 255), 1)
        cv2.putText(annotated, "q quit | s save",
                    (10, 124), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (200, 200, 200), 1)
        return self.ui_visualizer.draw_ui_info(
            annotated, self.hp_percent, self.mp_percent)

    # ── 主循环 ──────────────────────────────────────────────────────
    def run(self):
        if not self.init():
            return
        window_name = "YOLO-MS"
        if SHOW_WINDOW:
            cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
            # 预览窗放屏幕右侧，尽量不挡 1366x768 游戏画面
            cv2.resizeWindow(window_name, 480, 270)
            cv2.moveWindow(window_name, 1420, 40)
            # namedWindow 会把预览窗激活，必须把游戏拉回前台，否则按键发给预览窗
            ensure_foreground(self.window_hwnd)

        self.running = True
        logger.info("🔄 进入主循环...")
        try:
            while self.running:
                loop_t0 = time.perf_counter()
                try:
                    rect = get_window_rect(self.window_hwnd)
                    if rect["width"] <= 0 or rect["height"] <= 0:
                        time.sleep(0.05)
                        continue
                    img = self.capturer.capture(rect)
                    if img is None:
                        self.error_count += 1
                        time.sleep(0.02)
                        if self.error_count % 100 == 0:
                            logger.warning("截图连续为空（%d 次），检查窗口是否最小化",
                                           self.error_count)
                        continue

                    now = time.perf_counter()
                    # 用户点过预览窗/系统抢焦点时，先把游戏拉回前台再发按键
                    ensure_foreground(self.window_hwnd)
                    self.hp_percent, self.mp_percent = self.ui_detector.detect_both(img)
                    self.last_heal_time = self.controller.auto_heal(
                        self.hp_percent, self.mp_percent, self.last_heal_time)
                    if (self.hp_percent <= POTION_MIN_VALID
                            and self.mp_percent <= POTION_MIN_VALID
                            and now - self._last_bar_warn >= 5.0):
                        self._last_bar_warn = now
                        logger.warning(
                            "HP/MP 读数均为 0（UI 无效/角色死亡？）——已停止补药；"
                            "检查游戏分辨率与 config 的 HP_BAR_REGION/MP_BAR_REGION")

                    # 1) 按间隔推理；跳帧时复用最近一次结果（修复旧版 None bug）
                    if (now - self.last_inference_time) >= float(INFERENCE_INTERVAL):
                        dets = self.detector.detect(img)
                        self.last_frame_dets = dets
                        self.last_inference_time = now
                        self.last_inference_ms = dets.inference_ms
                        if dets.error and (now - self._last_infer_error_log) >= 2.0:
                            self._last_infer_error_log = now
                            logger.warning("YOLO 推理异常（限频 2s）: %s", dets.error)
                    else:
                        dets = self.last_frame_dets
                    self.last_inference_ms = dets.inference_ms

                    player = self._update_player(dets, now)

                    # 2) 决策/执行：战斗/巡逻/Buff/拾取/脱困全部由状态机完成
                    #    状态机吃 wall clock；loop 的 now 是 perf_counter，只用于帧率/推理间隔
                    wall = time.time()
                    self.controller.tick(wall)
                    action = self.fsm.update(
                        player, dets.monsters, dets.ladders,
                        now=wall, frame_width=dets.width)
                    self._sync_target_view()
                    target, dist = self.target_detection, self.target_dist
                    self._log_blacklist()
                    self.action_text = action

                    # 3) 可视化
                    annotated = self.draw_visualization(
                        img, dets, player, target, dist, action)
                    if SHOW_WINDOW:
                        cv2.imshow(window_name, annotated)
                        key = cv2.waitKey(1) & 0xFF
                        if key == ord('q'):
                            logger.info("👋 用户退出")
                            break
                        if key == ord('s'):
                            os.makedirs("screenshots", exist_ok=True)
                            path = os.path.join(
                                "screenshots",
                                f"detection_{time.strftime('%Y%m%d_%H%M%S')}.png")
                            cv2.imwrite(path, annotated)
                            logger.info("💾 截图: %s", path)
                    else:
                        # 无窗口模式仍要处理退出：Ctrl+C 由外层捕获
                        time.sleep(0.001)

                    self.frame_count += 1
                    self._fps_frames += 1
                    if now - self._fps_t0 >= 1.0:
                        self.fps = self._fps_frames / (now - self._fps_t0)
                        self._fps_t0 = now
                        self._fps_frames = 0

                    if now - self.last_status_log >= 2.0:
                        self.last_status_log = now
                        pl = (f"({player.center[0]:.0f},{player.center[1]:.0f})"
                              if player else "None")
                        tg = ((f"{target.name} d={dist:.0f}px")
                              if target is not None and dist is not None
                              else (target.name if target is not None else "None"))
                        logger.info("[状态] fps=%.1f 推理=%.1fms 帧=%d 玩家=%s "
                                    "目标=%s 路人=%d 状态=%s 周边怪=%d 操作=%s",
                                    self.fps, self.last_inference_ms,
                                    self.frame_count, pl, tg,
                                    self.ignored_players, self.fsm.state,
                                    self.fsm.nearby_count, action)
                    self.error_count = 0

                    # 4) 限制主循环帧率，避免空转
                    elapsed = time.perf_counter() - loop_t0
                    sleep_s = (1.0 / max(1, int(MAX_FPS))) - elapsed
                    if sleep_s > 0:
                        time.sleep(sleep_s)
                except pywintypes.error as e:
                    logger.warning("⚠️ 游戏窗口操作失败: %s", e)
                    self.controller.release_all()
                    time.sleep(0.5)
                    self.window_hwnd = find_game_window()
                    if not self.window_hwnd:
                        logger.error("❌ 游戏窗口已关闭，退出")
                        break
                except Exception as e:                           # noqa: BLE001
                    self.error_count += 1
                    logger.error("❌ 处理帧出错(%d): %s\n%s", self.error_count, e,
                                 traceback.format_exc(limit=3))
                    self.controller.release_all()
                    if self.error_count >= 20:
                        logger.error("连续错误过多，停止")
                        break
                    time.sleep(0.2)
        except KeyboardInterrupt:
            logger.info("收到 Ctrl+C")
        finally:
            self.controller.release_all()
            if self._stop_listener is not None:
                try:
                    self._stop_listener.stop()
                except Exception:                                # noqa: BLE001
                    pass
            if SHOW_WINDOW:
                try:
                    cv2.destroyAllWindows()
                except Exception:                                # noqa: BLE001
                    pass
            logger.info("✅ 已退出；方向键已释放，共处理 %d 帧", self.frame_count)


def main():
    AutoMapleStory().run()


if __name__ == "__main__":
    main()
