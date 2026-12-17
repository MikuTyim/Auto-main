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

第二阶段：异常监控与生存兜底
  · 路人持续出现 → CrowdGuard 触发 pause/avoid/alert，暂停时先抬键再冻结 FSM；
  · HP/MP 连续无效、同画面过久、截图连续失败、推理连续失败 → AnomalyMonitor
    报警（默认抬键暂停，可配 STOP_ON_ANOMALY 直接退出）；
  · atexit + SIGTERM/SIGBREAK 统一抬键，finally 只按实际结果打印是否释放成功。

第三阶段：怪物血条与换台
  · 对每个怪物框上方裁局部 ROI 做 HSV 血条检测（不开全屏扫描），结果合并进
    Detection（track_id/platform_id/has_hp_bar/hp_ratio/is_dying）；
  · 本平台活怪数达标且踩稳 0.2~0.3s 后，复用巡逻/爬梯换台；
  · 换台前显式检查 CrowdGuard 与异常监控：暂停/异常时禁止换台并统一抬键。

第四阶段：小地图分层基准与实机标定
  · LayerResolver 每帧读小地图黄点 my，用层 key 替代屏幕 floor(Y/90) 做分层；
    小地图未配置/检测失效时自动回退屏幕带号（向后兼容）；
  · --dry-run 强制 NullDriver：截图/推理/血条/CrowdGuard/异常监控/FSM 全跑，
    但不发真实按键；--no-window 关预览；--debug-save 定期存调试图；
  · DEBUG_HUD 绘制血条 ROI、hp_ratio、platform、小地图黄点；周期性打印标定指标。

第五阶段：平台拓扑 / 防掉台 / 卡死自愈 / 离线标定
  · MAP_TOPOLOGY(_PATH) 定义平台节点与梯子/下跳/跳跃边，换台按最短路走；
  · 小地图有效时按平台 x_min/x_max 刹车/折返，避免 avoid 或追怪走掉平台；
  · StuckWatchdog：小地图长时间无位移或爬梯连续失败 → 抬键 + 反向微移/小跳；
  · --calib-image 对静态图跑小地图黄点 + 怪物血条检测并导出标定图。

第六阶段：外部接管 / 拓扑录制 / 拟人化
  · OverrideBridge 监听文件/HTTP/TCP/适配器信号，接管瞬间抬键并冻结
    FSM/Buff/拾取/CrowdGuard 移动与卡死、画面静止计时；失联超时按策略处理；
  · --record-topology 强制 dry-run，F1/F2/F3 标记梯子/下跳/跳跃，F4 导出；
  · 攻击间隔/折返停顿/前摇/下跳按键加入有界随机抖动；换层后落地缓冲。

第七阶段：空壳接口补齐 / 自动切图 / 真机联调
  · 换线/回城可配安全序列（默认关闭），接到 CrowdGuard 升级钩子；
  · override_bridge 增加 shared 共享状态源 + tools/example_override_signal.py；
  · config_custom.yaml 外置参数（缺 PyYAML 回退内置解析），类型/范围/未知键校验；
  · 拓扑目录按地图名索引，F5 重载 / F6 切换并重置寻路；
  · --diagnose 强制 dry-run，周期打印分层/梯子匹配/接管/录制热键状态。

第八阶段：三项挂机实战增强（全部默认关闭，关闭时主循环整块跳过）
  · 职业位移赶路技：CombatFSM 在巡逻/走向拓扑连接点分支调用 dash.DashSkill，
    刹车距离/平台边界/爬梯/换台/下跳/暂停期间自动停用（见 src/dash.py）；
  · 掉线/回登录界面守护：login_guard.LoginGuard 连续帧确认后抬键停手，按
    LOGIN_GUARD_ACTION 暂停或退出，恢复时复位基准不补触发；
  · 无药/持续低血兜底：low_hp_guard.LowHPGuard 统计窗口内补药仍低血的次数，
    达到上限后走既有 TOWN_RETURN_STEPS 回城或直接停机告警，不裸发按键、不重试。
"""

from __future__ import annotations

import atexit
import logging
import os
import queue
import signal
import sys
import threading
import time
import traceback

import cv2
import pywintypes

from . import config as cfg
from . import preflight
from .calib_image import build_arg_parser, calib_image, parse_calib_box
from .config import (
    INFERENCE_INTERVAL, LOG_DIR, LOG_LEVEL,
    MAX_FPS, PLAYER_ANCHOR_X, PLAYER_ANCHOR_Y, WINDOW_TITLE,
)
from .controller import GameController
from .combat_fsm import CombatFSM
from .detector import FrameDetections, YoloDetector, reuse_detections
from .hp_bar_detector import MonsterHPBarDetector, monster_hp_roi
from .keyboard_backend import precheck_input
from .custom_config import apply_custom_config, report_text
from .diagnose import (
    build_diagnose_lines, frame_age_text, minimap_log_text, player_detect_text,
)
from .line_switch import ChannelAction
from .login_guard import LoginGuard
from .low_hp_guard import LowHPGuard
from .map_ocr import MapNameOCR
from .minimap_tracker import LayerResolver
from .monitor import AnomalyMonitor, CrowdGuard, other_player_list
from .monster_state import MonsterTracker, count_platform_alive
from .override_bridge import OverrideBridge, build_source
from .spawn_model import SpawnModelParams, SpawnModelRuntime
from .world_route import MapRouteRuntime
from .player_lost import PlayerLostTracker
from .pose_bridge import PoseBridge
from .pose_estimator import PoseEstimator, PoseObservation
from .run_logging import (
    elapsed_ms as event_elapsed, event as log_event, heartbeat,
    mark as event_mark, setup_logging, shutdown_logging,
)
from .topology_manager import MapRecognition, MapSwitchWatcher, TopologyManager
from .topology_recorder import TopologyRecorder
from .telemetry import TelemetryWriter, build_payload
from .ui_command import (COMMAND_POLL_PERIOD_SEC, CommandPoller,
                         CommandRouter, apply_route)
from .ui_detector import UIDetector, UIVisualizer
from .utils import is_on_same_platform
from .window_manager import (
    ScreenCapture, ensure_foreground, find_game_window, get_window_rect,
)

logger = logging.getLogger("auto-maple")

# Windows 控制台关闭事件（点控制台 X / 注销）与抬键预算。
# 系统给处理函数约 5 秒，超时直接 TerminateProcess；留 1 秒给日志与进程回收，
# 超时必须返回，否则连日志都留不下。
CONSOLE_CTRL_CLOSE_EVENT = 2
CONSOLE_CLOSE_RELEASE_BUDGET = 4.0


def _setup_logging():
    """统一日志（双通道 + 异步写盘 + 心跳分流），main() 第一行调用。

    以前放在 init() 里，外置配置摘要那几行还没进文件就丢了；现在提前到
    main() 第一行，配置/预检/模型加载的所有行都能落盘。
    """
    return setup_logging(LOG_DIR, LOG_LEVEL)


class _TopologyPoseView:
    """拓扑 → 姿态估计吸附用的只读视图（duck-typing 协议）。

    为什么要有这一层：
      · pose_estimator 不能 import map_topology（topology_manager 已经反向
        import minimap_tracker，再倒过来会成环），它只认 platforms()/ladders()
        两个只读方法；
      · 换图时 FSM 会整体替换 topology 对象，这里不缓存，每次调用都重新向
        provider 取，吸附永远跟着当前地图走，不会把上一张图的坐标吸进来；
      · 任何字段缺失/异常一律当空表返回，吸附自动退化，绝不把主循环打崩。
    """

    # 拓扑里竖直通道的两种边类型都按绳梯处理（rope 暂无键位，但坐标可用）。
    _LADDER_ACTIONS = ("ladder", "rope")

    def __init__(self, provider):
        self._provider = provider

    def _topology(self):
        try:
            topo = self._provider() if callable(self._provider) else self._provider
        except Exception:                                        # noqa: BLE001
            return None
        return topo

    @staticmethod
    def _band_center(y_band):
        """层 key → 小地图 ROI 像素中心线。

        与 pose_estimator._apply_snap 的平台换算同一口径：小于
        MINIMAP_LAYER_KEY_OFFSET 的值按“已经是像素”处理（屏幕带号的老拓扑），
        否则按层带换算。两处口径必须一致，否则吸附会吸到相邻层。
        """
        band = float(y_band)
        offset = int(getattr(cfg, "MINIMAP_LAYER_KEY_OFFSET", 1000))
        if band >= offset:
            step = max(0.01, float(getattr(cfg, "MINIMAP_LAYER_BAND_PX", 3.0)))
            return (band - offset + 0.5) * step
        return band

    def platforms(self):
        """[(platform_id, y_band, x_min, x_max), ...]；坏节点直接跳过。"""
        topo = self._topology()
        out = []
        for node in getattr(topo, "platforms", ()) or ():
            try:
                out.append((int(node.platform_id), int(node.y_band),
                            float(node.x_min), float(node.x_max)))
            except Exception:                                    # noqa: BLE001
                continue
        return out

    def ladders(self):
        """[(ladder_id, x, y_top, y_bot), ...]，坐标已换算成 ROI 像素。

        梯子的纵向范围取两端平台的层中心线：拓扑只存层 key，吸附需要像素，
        所以在这里一次性换算；双向边描述同一把梯子，按 (两端平台, x) 去重。
        """
        topo = self._topology()
        nodes = {}
        for node in getattr(topo, "platforms", ()) or ():
            try:
                nodes[int(node.platform_id)] = node
            except Exception:                                    # noqa: BLE001
                continue
        out, seen = [], set()
        for edge in getattr(topo, "edges", ()) or ():
            action = str(getattr(edge, "action", "") or "").lower()
            if action not in self._LADDER_ACTIONS:
                continue
            try:
                from_id = int(edge.from_id)
                to_id = int(edge.to_id)
                start = nodes[from_id]
                end = nodes[to_id]
                x = float(edge.x)
                if x <= 0.0:
                    # 拓扑缺 x 时默认 0：那不是一把真实梯子，宁可不上报，
                    # 否则贴左墙走位会被吸到 x=0。
                    continue
                y1 = self._band_center(start.y_band)
                y2 = self._band_center(end.y_band)
            except Exception:                                    # noqa: BLE001
                continue
            key = (min(from_id, to_id), max(from_id, to_id), round(x, 3))
            if key in seen:
                continue
            seen.add(key)
            out.append((len(out) + 1, x, min(y1, y2), max(y1, y2)))
        return out


def _pose_enabled():
    """姿态估计总开关：默认 False。关闭时主循环不构造/不订阅/不喂观测。"""
    return bool(getattr(cfg, "POSE_ESTIMATOR_ENABLED", False))


def _build_pose_estimator(topology_provider):
    """按配置构造 PoseEstimator；只有总开关打开时才会被调用。

    q/gate/coast 沿用 pose_estimator 模块默认：POSE_FILTER_* 是“喂给 FSM 的
    位置 (x,y)”那条链路的调参，与这里取层的估计器互不重叠（见 config.py）。
    这里只映射四个已落地的开关：
    SNAP→snap、IMPULSE→impulse_gain(开=1.0/关=0)、VISION→vision。
    """
    return PoseEstimator(
        topology=_TopologyPoseView(topology_provider),
        enabled=True,
        snap=bool(getattr(cfg, "POSE_SNAP_ENABLED", False)),
        impulse_gain=(1.0 if bool(getattr(cfg, "POSE_IMPULSE_ENABLED", False))
                      else 0.0),
        vision=bool(getattr(cfg, "POSE_VISION_ENABLED", False)),
    )


def _pose_observation(snapshot, now):
    """把 LayerResolver.snapshot() 压成一帧姿态观测（x/y 为小地图 ROI 像素）。

    只有“本帧真实检出”（valid+fresh+有点）才给位置；节流帧/丢失沿用帧一律
    x=y=None，让估计器只做 predict——否则同一个 5 帧中位点会被当成新观测
    反复喂进去，滤波会过度自信。frame 用来兜底校验点是否落在当前画面内。
    """
    snap = snapshot or {}
    point = snap.get("point")
    x = y = None
    if bool(snap.get("valid")) and bool(snap.get("fresh")) and point is not None:
        try:
            px, py = float(point[0]), float(point[1])
        except (TypeError, ValueError, IndexError):
            px = py = None
        if px is not None:
            frame = snap.get("frame")
            inside = True
            try:
                if frame:
                    inside = 0 <= px < int(frame[0]) and 0 <= py < int(frame[1])
            except (TypeError, ValueError, IndexError):
                inside = True       # frame 不可解析时不因此丢掉真实观测
            if inside:
                x, y = px, py
    return PoseObservation(t=float(now), x=x, y=y, source="minimap",
                           kind="detect" if x is not None else "hold")


class AutoMapleStory:
    """自动冒险岛主类。"""

    def __init__(self, dry_run=False, record_path="", diagnose=False,
                 skip_preflight=False, enable_telemetry=True):
        self.window_hwnd = None
        self.detector = None
        self.diag_mode = bool(diagnose)
        self.dry_run = bool(dry_run) or self.diag_mode   # 诊断模式绝不按真实键
        # --skip-preflight：逐条打印 FAIL 原文后继续启动（排障用，不静默）
        self.skip_preflight = bool(skip_preflight)
        self.record_path = str(record_path or "")
        if self.record_path:
            self.dry_run = True       # 录制期间绝不抢键
        self.recorder = (TopologyRecorder() if self.record_path else None)
        self._record_queue = queue.Queue()
        self._record_listener = None
        self._record_thread = None
        # --dry-run 强制空后端：完整跑截图/推理/决策，但不向游戏发真实按键
        self.controller = GameController(dry_run=self.dry_run)
        self.show_window = bool(cfg.SHOW_WINDOW)
        # 战斗/巡逻闭环：所有按键决策都交给状态机，主循环只喂检测结果
        self.fsm = CombatFSM(self.controller)
        # P0-1 玩家丢失状态机：main 维护 player_lost_since，lost 时
        # release_all + FSM suspend + 恢复钩子（钩子由外置配置选择）
        self.player_lost_since = None
        self.player_lost = PlayerLostTracker(
            clock=time.time,
            on_lost=self._on_player_lost,
            recover_hook=self._build_player_recover_hook(),
        )
        self.capturer = ScreenCapture()
        self.ui_detector = UIDetector()
        self.ui_visualizer = UIVisualizer()

        self.running = False
        self.frame_count = 0
        self.error_count = 0
        self.error_total = 0
        self.action_text = "等待中"
        # 事件日志：sid 每次运行随机、seq 单调；dur_ms 用 monotonic
        self._session_started = event_mark()
        self.topology_source = "manual"
        self.topology_score = None
        self._ocr_follow_enabled = bool(getattr(cfg, "MAP_OCR_ENABLED", False))
        self.map_ocr = None
        self.map_ocr_engine = None
        self._map_blocked_reason = ""
        self._map_blocked_at = 0.0
        self._override_event_at = 0.0
        self._channel_event_key = None
        self._channel_step_at = 0.0
        self._channel_started_at = 0.0

        self.last_frame_dets = FrameDetections()
        self.last_inference_time = 0.0
        self.last_inference_ms = 0.0
        self.last_status_log = 0.0
        self._last_infer_error_log = 0.0
        # 最近一帧的「采集→检测→决策」年龄文本（固定格式，日志/诊断共用）
        self.frame_age_text = frame_age_text(FrameDetections())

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

        # 第二阶段：路人保护 + 异常监控 + 强杀抬键
        self.crowd_guard = CrowdGuard()
        self.anomaly = AnomalyMonitor()
        self._pause_keys_released = False
        self._crowd_escalated = False
        self._hooks_installed = False
        # 控制台关闭钩子：回调对象要留引用（防 GC），_console_close_done 保证幂等
        self._console_ctrl_handler = None
        self._console_close_done = False

        # 第三阶段：怪物血条（局部 ROI）与结构化目标（track_id/platform/hp）
        self.hp_detector = MonsterHPBarDetector()
        self.monster_tracker = MonsterTracker()
        self.monster_targets = []
        self._hp_samples = []

        # 第四阶段：小地图主角标记 → 平台层基准；标定/调试状态
        self.layer = LayerResolver()
        # 姿态估计：把 5 帧中位数点换成“每帧预测”的 x/y；关闭时桥直接透传中位数。
        # topology 必须走 _TopologyPoseView：裸 MapTopology 没有 ladders()，
        # POSE_SNAP_ENABLED 打开时梯子吸附会静默失效。视图每次调用都重新向
        # FSM 取当前拓扑，换图后不用再手工替换 estimator.topology。
        self.pose = PoseBridge(
            topology=_TopologyPoseView(
                lambda: getattr(self.fsm, "topology", None)),
            clock=time.perf_counter)
        self.layer_band = None
        self.layer_band_source = "screen"
        self.minimap_state = {}
        # 状态估计接线（第一步，默认关）：关闭时 pose_est=None，不构造、不订阅输入、
        # 不喂观测，取层仍走 self.layer.band —— 与接线前逐字段等价。
        # 与上面的 PoseBridge 分工互不重叠：PoseBridge 改的是喂给 FSM 的位置，
        # 这里只负责 band()（见 config.py 两段开关的注释）。
        self.pose_est = None
        if _pose_enabled():
            try:
                self.pose_est = _build_pose_estimator(
                    lambda: getattr(self.fsm, "topology", None))
            except Exception as e:                               # noqa: BLE001
                logger.error("🧭 姿态估计器构造失败，回退 LayerResolver：%s", e)
                self.pose_est = None
            if self.pose_est is not None:
                self.fsm.pose = self.pose_est
                # 只有打开时才订阅短按：关闭态连回调都不挂，输入路径零事件。
                self.controller.tap_hook = self._on_pose_tap
                logger.info("🧭 姿态估计已接线：snap=%s impulse=%.1f vision=%s",
                            self.pose_est.snap, self.pose_est.impulse_gain,
                            self.pose_est.vision)

        # P0-2：本帧选点结果 ok/drop/conf/none（见 _update_player）
        self.player_pick = "none"
        self._last_debug_save = time.perf_counter()
        self._last_calib_log = 0.0
        self._last_fsm_state = ""

        # 第六阶段：外部高优接管 + 半自动拓扑录制
        self.override = OverrideBridge(build_source())
        self._override_release_done = False
        self._record_exported = ""
        self.last_signature = None

        # 第七阶段：换线/回城序列、多图拓扑、诊断
        self.channel_action = ChannelAction(
            self.controller, cfg.CHANNEL_SWITCH_STEPS, "channel")
        self.topology_manager = TopologyManager()
        # 阶段 B 运行时接线（默认关）：跨图宏观寻路 + 刷新点模型。
        # 关闭时不加载地图库/不喂观测，主循环行为与接线前逐字段一致。
        self.world_route = (MapRouteRuntime()
                            if bool(getattr(cfg, "NAV_WORLD_ROUTE_ENABLED", False))
                            else None)
        self.spawn_model = None
        if bool(getattr(cfg, "NAV_SPAWN_MODEL_ENABLED", False)):
            self.spawn_model = SpawnModelRuntime(params=SpawnModelParams(
                enabled=True,
                default_respawn_s=float(cfg.NAV_SPAWN_DEFAULT_RESPAWN_SEC),
                use_mob_time=bool(cfg.NAV_SPAWN_USE_MOB_TIME),
                respawn_scale=float(cfg.NAV_SPAWN_RESPAWN_SCALE),
                unseen_fill=float(cfg.NAV_SPAWN_UNSEEN_FILL),
                include_hidden=bool(cfg.NAV_SPAWN_INCLUDE_HIDDEN)))
        self._last_diagnose_log = 0.0
        # 已提示过“该图缺指纹”的地图名：每张图只提示一次，不按 20s 周期刷通用告警
        self._missing_fp_warned = set()
        # 强制小地图分层但不可信（minimap_required）时的告警限频与抬键标记
        self._last_minimap_gap_warn = 0.0
        self._minimap_gap_released = False
        # 第二步·控制台数据面：4Hz 遥测 + ≤5Hz 命令轮询。
        # --no-telemetry 时两个对象都不创建，主循环与输出行为保持不变。
        self._minimap_cost_ms = 0.0
        self._ui_paused = False
        self.ui_route = {"enabled": False, "waypoints": [], "index": 0}
        self.last_cmd_ack = {"seq": None, "ok": None, "error": None}
        self._last_cmd_poll = None   # 命令轮询节流：≤5Hz，不跟着帧率空转
        self.telemetry = TelemetryWriter() if enable_telemetry else None
        # 命令轮询与遥测解耦：--no-telemetry 只关写盘，暂停/急停仍应可用。
        self.command_poller = CommandPoller()
        self.command_router = CommandRouter(
            fsm=self.fsm,
            pause=self._ui_pause,
            resume=self._ui_resume,
            stop=self._emergency_release,
            switch_map=self._ui_switch_map,
            set_route=self._ui_set_route,
            set_ocr_follow=self._ui_set_ocr_follow,
            logger=logger)

        # 第八阶段：掉线守护 + 低血兜底（默认关闭；关闭时主循环整块跳过）
        self.login_guard = LoginGuard()
        self.low_hp = LowHPGuard()
        self._low_hp_logged = 0

        self._stop_listener = None
        self._fps_t0 = time.perf_counter()
        self._fps_frames = 0
        self.fps = 0.0

    def _on_pose_tap(self, event):
        """输入层短按事件 → 估计器冲量先验的唯一消费点。

        关闭态不会挂这个回调（controller.tap_hook=None），所以这里被调用就
        说明估计器已启用；事件只影响速度先验，不参与任何按键决策，回调异常
        也绝不能打断主循环。
        """
        if self.pose_est is None:
            return
        try:
            self.pose_est.apply_input([dict(event)])
        except Exception as e:                                   # noqa: BLE001
            logger.debug("姿态冲量登记失败（忽略本次 tap）：%s", e)

    # ── 初始化 ──────────────────────────────────────────────────────
    def init(self):
        # 日志已在 main() 第一行建立；这里不再重复 setup
        logger.info("=" * 58)
        logger.info("🚀 Auto-MapleStory 启动（YOLO 玩家/怪物分离 + 最近目标）")
        logger.info("=" * 58)
        # 按键后端预检：驱动缺失/位数不匹配必须在这里可见，不能等跑起来才发现
        pre = precheck_input()
        for line in pre.lines():
            logger.info("⌨️ %s", line)
        if pre.mode != "sendinput" and not pre.ready:
            logger.warning("⌨️ Interception 驱动不可用，本次实际后端=%s",
                           self.controller.backend)
        logger.info("⌨️ 本次实际后端: %s（%s）",
                    self.controller.backend, self.controller.backend_reason or "正常")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # 与 preflight 用同一个解析入口：自检查的文件就是运行时真正加载的文件
        model_path = preflight.resolve_model_path(root)
        logger.info("📦 加载模型: %s", model_path)
        try:
            self.detector = YoloDetector(model_path)
            logger.info("✅ 模型加载成功；玩家ID=%s 怪物ID=%s",
                        sorted(self.detector.player_ids),
                        sorted(self.detector.monster_ids))
            logger.info("   classes=%s", self.detector.names)
            # 模型加载后自检：类别解析/兜底 ID/预热耗时（预热也在这里完成）
            check = preflight.after_model(self.detector)
            self._log_preflight(check, "after_model")
            if check.has_fail and not self.skip_preflight:
                logger.error("⛔ 模型加载后自检未通过：%s",
                             "; ".join(check.fail_lines()))
                return False
            warm_ms = (check.warm_ms if check.warm_ms is not None
                       else self.detector.warmup())
            logger.info("🔥 YOLO 预热完成: %.0fms（之后每帧应约 30~80ms）",
                        warm_ms)
            # P0-1：丢失跟踪复用同一套 select_player，选点口径与正常帧一致
            self.player_lost.select_player = self.detector.select_player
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
        logger.info("🧭 分层基准=%s | 小地图=%s ROI=%s 内缩=%s | 调试HUD=%s 存图间隔=%.1fs",
                    cfg.PLATFORM_LAYER_SOURCE,
                    "启用" if cfg.MINIMAP_ENABLED else "关闭",
                    cfg.MINIMAP_ROI, cfg.MINIMAP_ROI_INSET, cfg.DEBUG_HUD,
                    float(cfg.DEBUG_SAVE_INTERVAL_SEC))
        logger.info("👤 玩家丢失: grace=%.2fs lost=%.1fs 重试conf=%.2f 间隔=%.2fs "
                    "ROI=%.0f%% 钩子=%s 告警间隔=%.0fs",
                    float(cfg.PLAYER_GRACE_SEC), float(cfg.PLAYER_LOST_SEC),
                    float(cfg.PLAYER_RETRY_CONF),
                    float(cfg.PLAYER_RETRY_INTERVAL_SEC),
                    float(cfg.PLAYER_RETRY_ROI_W) * 100.0,
                    cfg.PLAYER_LOST_RECOVER_HOOK or "none",
                    float(cfg.PLAYER_LOST_WARN_INTERVAL_SEC))
        if self.dry_run:
            logger.warning("🧪 dry-run：空输入驱动，只截图/推理/决策，不发送真实按键")
        topo = self.fsm.topology
        if topo.active:
            logger.info("🗺️ 平台拓扑: %s 节点=%d 边=%d%s",
                        topo.source or "inline", len(topo.platforms),
                        len(topo.edges),
                        ("；警告: " + topo.error_text()) if topo.errors else "")
        else:
            logger.info("🗺️ 未配置平台拓扑，使用纯分层模式%s",
                        ("；加载警告: " + topo.error_text())
                        if topo.errors else "")
        self._log_topology_errors(topo)
        if cfg.OVERRIDE_ENABLED and self.override.source is not None:
            logger.info("🎮 外部接管信号源=%s（失联 %.0fs 后按 %s 处理）",
                        self.override.source.name,
                        float(cfg.OVERRIDE_TIMEOUT_SEC),
                        cfg.OVERRIDE_STALE_ACTION)
        else:
            logger.info("🎮 未启用外部接管（OVERRIDE_SOURCE=%s）",
                        cfg.OVERRIDE_SOURCE)
        if self.recorder is not None:
            logger.warning("⏺ 拓扑录制模式：已强制 dry-run，不会按键。"
                           "F1=梯子 F2=下跳 F3=跳跃 F4=导出并退出；"
                           "控制台可输入 ladder/drop/jump/save/quit")
        if cfg.CHANNEL_ACTION_ENABLED:
            # 抢图升级 → 换线/回城；必须先真机核对键序再打开这个开关
            self.crowd_guard.channel_switch_hook = (
                lambda now, guard: self._start_channel("channel"))
            self.crowd_guard.return_town_hook = (
                lambda now, guard: self._start_channel("town"))
            logger.warning("🚪 换线/回城已启用：换线=%s | 回城=%s（键序需真机核对）",
                           self.channel_action.describe(),
                           " -> ".join(str(s.get("name")) for s in
                                       cfg.TOWN_RETURN_STEPS))
        else:
            logger.info("🚪 换线/回城未启用（CHANNEL_ACTION_ENABLED=False）")
        # 第八阶段：只在真正启用时才多打一行日志，关闭态保持与改动前一致
        if self.fsm.dash.enabled:
            logger.warning("🏃 位移赶路技已启用：%s（刹车/边界/爬梯/下跳期间自动停用）",
                           self.fsm.dash.describe())
        if self.login_guard.enabled:
            logger.warning("🔒 登录界面/掉线守护已启用：%s 策略=%s",
                           self.login_guard.describe(),
                           str(cfg.LOGIN_GUARD_ACTION).lower())
        if self.low_hp.enabled:
            logger.warning("🩸 低血兜底已启用：阈值=%.0f%% 窗口=%.0fs 次数=%d 策略=%s",
                           float(cfg.LOW_HP_SAFE_THRESHOLD) * 100,
                           float(cfg.LOW_HP_FAIL_WINDOW_SEC),
                           int(cfg.LOW_HP_FAIL_MAX_TRIGGERS),
                           str(cfg.LOW_HP_FALLBACK_ACTION).lower())
        manager = self.topology_manager
        if manager.names:
            logger.info("🗂️ 拓扑目录 %s：%d 张图（%s）；F5 重载 / F6 下一张",
                        manager.directory, len(manager.names),
                        ", ".join(manager.names[:5]))
            if cfg.MAP_TOPOLOGY_NAME:
                topo = manager.load(cfg.MAP_TOPOLOGY_NAME)
                if topo is not None:
                    self._reset_after_map_change(time.time(), topo)
                    self._prepare_nav_runtimes(topo)
                    logger.info("🗺️ 已按 MAP_TOPOLOGY_NAME 加载 %s",
                                cfg.MAP_TOPOLOGY_NAME)
                else:
                    reason = manager.errors[-1] if manager.errors else "未知原因"
                    logger.error("🗺️ MAP_TOPOLOGY_NAME=%s 加载失败：%s（保持纯分层模式）",
                                 cfg.MAP_TOPOLOGY_NAME, reason)
        else:
            logger.info("🗂️ 拓扑目录 %s 为空/不存在（单拓扑模式）",
                        manager.directory)
        if cfg.MAP_AUTO_SWITCH_ENABLED:
            logger.info("🛰️ 过图自动识图：开关=on 稳定 %.1fs(帧差<%.2f) "
                        "过图阈值=%.1f 最小置信=%.2f | %s",
                        float(cfg.MAP_STABLE_SEC), float(cfg.MAP_STABLE_DIFF),
                        float(cfg.MAP_CHANGE_MIN_DIFF),
                        float(cfg.MAP_FP_MIN_SCORE),
                        manager.fingerprint_summary())
            self._warn_missing_fingerprints(manager)
            for line in manager.fp_errors:
                logger.warning("🛰️ 指纹库: %s", line)
        else:
            logger.info("🛰️ 过图自动识图已关闭（MAP_AUTO_SWITCH_ENABLED=False），"
                        "F5/F6 手动切换仍可用")
        if getattr(self, "_ocr_follow_enabled", False):
            ok, err = self._ensure_map_ocr()
            if ok:
                logger.info("🔤 跟随 OCR 已启用（RapidOCR，地图名标题区识别）")
            else:
                logger.error("🔤 跟随 OCR 已配置开启但初始化失败：%s", err)
        else:
            logger.info("🔤 跟随 OCR 默认关闭（控制台可随时开关；"
                        "需已安装 rapidocr-onnxruntime）")
        if self.diag_mode:
            logger.warning("🩺 诊断模式：已强制 dry-run；每 %.0fs 打印"
                           "分层/梯子匹配/接管/录制热键/过图识图候选状态",
                           float(cfg.DIAGNOSE_INTERVAL_SEC))
        self._install_stop_hotkey()
        self._install_exit_hooks()
        return True

    def _install_stop_hotkey(self):
        """F12 全局停止；F5/F6 重载或切换平台拓扑（第七阶段）。"""
        try:
            from pynput import keyboard

            reload_key = getattr(keyboard.Key, str(cfg.MAP_HOTKEY_RELOAD),
                                 None)
            next_key = getattr(keyboard.Key, str(cfg.MAP_HOTKEY_NEXT), None)

            def _on_press(key):
                try:
                    if key == keyboard.Key.f12:
                        logger.warning("🛑 F12 全局停止：释放方向键并退出")
                        self.running = False
                        self.controller.release_all()
                        return False
                    if reload_key is not None and key == reload_key:
                        self._reload_topology()
                        return None
                    if next_key is not None and key == next_key:
                        self._cycle_topology()
                        return None
                except Exception as e:                           # noqa: BLE001
                    # F5/F6 曾经被这里静默吞掉：热键按了没反应，日志也查不到。
                    # 热键回调不能抛（会把 pynput 监听线程打断），但必须留痕。
                    logger.error("🗂️ 热键处理失败（F5/F6 不能静默失效）: %s\n%s",
                                 e, traceback.format_exc(limit=3))
                return None

            self._stop_listener = keyboard.Listener(on_press=_on_press)
            self._stop_listener.daemon = True
            self._stop_listener.start()
        except Exception as e:                                   # noqa: BLE001
            logger.warning("全局 F12 停止不可用（仍可按 q/关进程）：%s", e)

    def _install_exit_hooks(self):
        """正常退出与强杀都要抬键：atexit 覆盖解释器退出，SIGTERM/SIGBREAK 覆盖被结束。"""
        if self._hooks_installed:
            return
        self._hooks_installed = True
        atexit.register(self._emergency_release)
        for name in ("SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, self._on_exit_signal)
            except Exception as e:                               # noqa: BLE001
                logger.warning("注册 %s 抬键钩子失败（不影响主流程）: %s", name, e)
        self._install_console_close_hook()

    def _install_console_close_hook(self):
        """Windows 控制台被关闭（点 X / 注销）时兜底抬键。

        atexit 与 SIGTERM/SIGBREAK 都覆盖不到这条路径：关控制台时系统只给约
        5 秒，超时直接 TerminateProcess，方向键就会一直按着。ctypes 的 windll
        只在 Windows 存在，非 Windows 直接跳过；注册失败只告警、不影响启动。
        """
        if os.name != "nt":
            return
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            # BOOL WINAPI HandlerRoutine(DWORD)；回调对象必须留引用，
            # 否则被 GC 后系统会回调到已释放内存
            handler_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)
            self._console_ctrl_handler = handler_type(self._on_console_ctrl)
            if not kernel32.SetConsoleCtrlHandler(self._console_ctrl_handler, True):
                self._console_ctrl_handler = None
                logger.warning("注册控制台关闭抬键失败（关窗时请用 F12 或页面停止）")
        except Exception as e:                                   # noqa: BLE001
            self._console_ctrl_handler = None
            logger.warning("控制台关闭抬键钩子不可用（不影响主流程）: %s", e)

    def _on_console_ctrl(self, ctrl_type):
        """CTRL_CLOSE_EVENT：抬键并尽快返回；其他事件交回系统默认处理。

        回调在系统新建的线程里执行，既不能抛也不能久留：抬键放进独立线程，
        最多等 CONSOLE_CLOSE_RELEASE_BUDGET 秒；超时也返回，让窗口正常关掉，
        卡住只会等来 TerminateProcess，抬键反而更没机会。
        """
        if int(ctrl_type) != CONSOLE_CTRL_CLOSE_EVENT:
            return 0
        if self._console_close_done:
            return 1        # 幂等：同一个窗口可能收到多次关闭事件
        self._console_close_done = True
        try:
            self.running = False
            worker = threading.Thread(
                target=self._release_for_console_close,
                name="console-close-release", daemon=True)
            worker.start()
            worker.join(CONSOLE_CLOSE_RELEASE_BUDGET)
            if worker.is_alive():
                logger.error("🖥️ 控制台关闭：抬键 %.0fs 未完成，不阻塞关窗；"
                             "请手动确认角色没有继续移动/按着下键",
                             CONSOLE_CLOSE_RELEASE_BUDGET)
        except Exception as e:                                   # noqa: BLE001
            logger.error("🖥️ 控制台关闭时抬键异常（关窗继续）: %s", e)
        return 1

    def _release_for_console_close(self):
        """关窗线程体：与 atexit 走同一个 release_all，结果必须写进日志。"""
        try:
            if self.controller.release_all():
                logger.warning("🖥️ 控制台关闭：左右/下键已兜底抬起，即将退出")
            else:
                logger.error("❌ 控制台关闭时抬键失败：请手动确认角色没有继续移动/"
                             "没有按着下键")
        except Exception as e:                                   # noqa: BLE001
            logger.error("❌ 控制台关闭时抬键异常: %s", e)

    def _emergency_release(self):
        """强杀/解释器退出时兜底：尽量把左右与下键抬起来。"""
        self.running = False
        if not self.controller.release_all():
            logger.error("❌ 强杀抬键失败：请手动确认角色没有继续移动/按着下键")

    def _on_exit_signal(self, signum, _frame):
        logger.warning("收到信号 %s，安全抬键后退出", signum)
        self._emergency_release()
        raise SystemExit(1)

    # ── 第二步·webui 命令与遥测 ─────────────────────────────────────
    def _ui_pause(self, _args):
        """UI 暂停：抬键 + 冻结 FSM；与异常暂停同样走现有按键链路。"""
        wall = time.time()
        self._ui_paused = True
        self.fsm.suspend(wall, "webui 暂停")
        ok = self.controller.release_all()
        if ok:
            logger.warning("⏸ webui 暂停：已抬键，等待页面「恢复运行」")
            return True, None
        logger.error("❌ webui 暂停：抬键失败，请手动确认方向键")
        return False, "抬键失败，请手动确认角色没有继续移动/按着下键"

    def _ui_resume(self, _args):
        """UI 恢复：清暂停标记，按接管结束路径复位瞬态后重新巡逻。"""
        self._ui_paused = False
        self.fsm.exit_override(time.time())
        logger.info("▶ webui 恢复运行")
        return True, None

    def _ui_switch_map(self, args):
        """UI 切图：只切已索引的拓扑名，走与 F5/F6 相同的热切入口。"""
        name = str((args or {}).get("name") or "").strip()
        topo = self.topology_manager.load(name)
        if topo is None:
            detail = "；".join(list(self.topology_manager.errors)[-3:])
            return False, detail or f"拓扑目录里没有 {name!r}"
        self._apply_topology(topo, f"webui 切换地图 {name}", source="webui")
        return True, None

    def _ensure_map_ocr(self):
        """按需初始化地图名 OCR 引擎；返回 (ok, error)。"""
        engine = getattr(self, "map_ocr_engine", None)
        if engine is None:
            engine = MapNameOCR()
            self.map_ocr_engine = engine
        ok, err = engine.ensure_engine()
        if not ok:
            return False, err or "OCR 引擎不可用"
        self.map_ocr = engine.recognize
        return True, None

    def _ui_set_ocr_follow(self, args):
        """控制台「跟随 OCR」开关：运行时启用/关闭地图名 OCR 兜底识别。"""
        enabled = bool((args or {}).get("enabled"))
        if enabled:
            ok, err = self._ensure_map_ocr()
            if not ok:
                logger.error("🔤 跟随 OCR 启用失败：%s", err)
                return False, err or "OCR 引擎不可用"
        self._ocr_follow_enabled = enabled
        if enabled:
            logger.warning("🔤 跟随 OCR 已启用：过图稳定后按 OCR 地图名自动切换")
        else:
            logger.warning("🔤 跟随 OCR 已关闭")
        return True, None

    def _ocr_view(self):
        """遥测里的 OCR 状态：开关、引擎可用性、最近识别文本与错误。"""
        engine = getattr(self, "map_ocr_engine", None)
        available = MapNameOCR.available()
        error = ""
        last_text = ""
        if engine is not None:
            error = str(getattr(engine, "last_error", "") or "")
            last_text = str(getattr(engine, "last_text", "") or "")
        if not available:
            error = error or "未安装 rapidocr-onnxruntime"
        return {
            "enabled": bool(getattr(self, "_ocr_follow_enabled", False)),
            "available": bool(available),
            "last_text": last_text,
            "error": error,
        }

    def _ui_set_route(self, args):
        """路线命令：交给 ui_command.apply_route 分发（set_route 缺失时回退 apply_command）。

        合入后的 CombatFSM 只有 apply_command 入口；旧实现找不到 setter 就只把
        航点记在内存，回执成功但没落盘 sidecar。这里把 FSM 的 ok/error 带回 ack。
        """
        waypoints = list((args or {}).get("waypoints") or ())
        index = int((args or {}).get("index", 0) or 0)
        enabled = bool((args or {}).get("enabled", True))
        self.ui_route = {"enabled": enabled, "waypoints": waypoints,
                         "index": index}
        ok, error = apply_route(self.fsm, waypoints, index=index,
                                enabled=enabled)
        if ok is None:
            return True, None    # 两个入口都没有：只保留主循环状态
        return ok, error

    def _poll_ui_command(self, wall):
        """主循环 ≤5Hz 轮询命令文件；任何异常都只记日志，不打断抓帧。"""
        if self.command_poller is None or self.command_router is None:
            return
        # ≤5Hz：主循环帧率通常在 30-60Hz，不节流会每帧读一次命令文件。
        if (self._last_cmd_poll is not None
                and wall - self._last_cmd_poll < COMMAND_POLL_PERIOD_SEC):
            return
        self._last_cmd_poll = wall
        try:
            command = self.command_poller.poll(wall)
            if command is None:
                return
            ack = self.command_router.apply(command, wall)
            self.last_cmd_ack = {"seq": ack.get("seq"), "ok": ack.get("ok"),
                                 "error": ack.get("error")}
            # 命令回执立即落盘一次，页面下一次 4Hz 轮询就能看到，不必等
            # 常规节流窗口（250ms）过去。
            self._publish_telemetry(wall, force=True)
            if ack.get("ok"):
                logger.info("🕹️ webui 命令 %s seq=%s 已执行",
                            command["cmd"], command["seq"])
            else:
                logger.warning("🕹️ webui 命令 %s seq=%s 失败: %s",
                               command["cmd"], command["seq"],
                               ack.get("error"))
        except Exception as e:                                   # noqa: BLE001
            logger.warning("webui 命令轮询异常（本轮跳过）: %s", e)

    def _publish_telemetry(self, wall, force=False):
        """组装并写一帧遥测；4Hz 节流在 TelemetryWriter 内，这里只取值。"""
        if self.telemetry is None:
            return
        try:
            payload = build_payload(
                running=self.running,
                fsm=self.fsm,
                topology=getattr(self.fsm, "topology", None),
                minimap=self.minimap_state,
                minimap_cost_ms=self._minimap_cost_ms,
                player=self.player_detection,
                layer_band=self.layer_band,
                layer_source=self.layer_band_source,
                map_name=self.topology_manager.current,
                route=self.ui_route,
                ocr=self._ocr_view(),
                paused=(self._ui_paused or self.anomaly.paused
                        or bool(self.crowd_guard.pause_requested)
                        or self._crowd_escalated),
                cmd_ack=self.last_cmd_ack,
                ts=wall)
            self.telemetry.write(payload, force=force)
        except Exception as e:                                   # noqa: BLE001
            logger.debug("遥测组装失败（本轮跳过）: %s", e)

    # ── 启动自检 / 事件埋点 ─────────────────────────────────────────
    def _log_preflight(self, report, phase):
        """逐条打印自检结果，并写一条 preflight 事件（FAIL/WARN/OK 都要留痕）。"""
        for line in report.lines():
            if line.startswith(preflight.LEVEL_FAIL):
                logger.error("🧪 启动自检[%s] %s", phase, line)
            elif line.startswith(preflight.LEVEL_WARN):
                logger.warning("🧪 启动自检[%s] %s", phase, line)
            else:
                logger.info("🧪 启动自检[%s] %s", phase, line)
        log_event(
            "preflight", phase=phase, result=report.status.lower(),
            err="; ".join(report.fail_lines()) or None,
            msg=f"checks={len(report.checks)} warn={len(report.warn_lines())}")

    def _emit_map_block_events(self, wall):
        """map_switch.blocked 只在“进入/解除”各写一次，不逐帧刷。"""
        blocked = self._map_switch_block()
        previous = self._map_blocked_reason
        if blocked and blocked != previous:
            self._map_blocked_at = float(wall)
            log_event("map_switch", phase="blocked", result="blocked",
                      err=None, blocked_ms=0.0, msg=blocked)
        elif not blocked and previous:
            blocked_ms = max(
                0.0, (float(wall) - float(self._map_blocked_at)) * 1000.0)
            log_event(
                "map_switch", phase="unblock", result="ok",
                dur_ms=blocked_ms, blocked_ms=blocked_ms,
                msg=previous)
        self._map_blocked_reason = blocked

    def _emit_channel_step(self, wall, status):
        """换线/回城的步骤序号与耗时：状态变化才写，不逐帧写。"""
        action = self.channel_action
        step = int(getattr(action, "step_index", 0) or 0)
        key = (action.state, step)
        if status == "running" and key != self._channel_event_key:
            log_event(
                "channel_action", phase="step", result="running",
                kind=action.name, step=step,
                dur_ms=max(0.0, (float(wall) - float(
                    self._channel_step_at or wall)) * 1000.0),
                msg=action.action_text)
            self._channel_event_key = key
            self._channel_step_at = float(wall)
        if status in ("done", "timeout", "aborted"):
            log_event(
                "channel_action", phase="end",
                result="ok" if status == "done" else status,
                kind=action.name, step=step,
                dur_ms=max(0.0, (float(wall) - float(
                    self._channel_started_at or wall)) * 1000.0),
                err=action.last_error or None, msg=action.action_text)

    # ── 玩家/目标状态 ───────────────────────────────────────────────
    def _update_player(self, img, dets, now, capture_ts=None):
        """玩家选点 + 丢失状态机（0.45s 沿用 / 2s 内低阈值局部重试 / 超时 lost）。

        沿用帧（dets.same_frame）不算新观测：obs_ts 用该检测真实的采集时刻，
        否则推理节流期间每帧都会把 last_seen 刷新成“刚刚”，玩家丢了也判不出来。
        """
        obs_ts = getattr(dets, "capture_wall", 0.0) or now
        frame_ts = capture_ts if capture_ts is not None else dets.capture_ts
        player, pick = self.player_lost.update(
            dets, now,
            retry_detect=lambda roi, conf: self._detect_player_retry(
                img, roi, conf,
                capture_ts=frame_ts,
                frame_id=getattr(dets, "frame_id", 0)),
            obs_ts=obs_ts)
        self.player_pick = pick
        self.player_lost_since = self.player_lost.lost_since
        self.last_player_seen = self.player_lost.last_seen or 0.0
        if player is not None:
            self.player_detection = player
            self.player_pos = player.center
            if pick in ("ok", "same"):
                self.ignored_players = max(0, len(dets.players) - 1)
            return player
        self.player_detection = None
        self.player_pos = None
        self.ignored_players = 0
        return None

    def _apply_pose_estimator(self, capture_ts):
        """用 PoseEstimator 的 x/y 替换 5 帧中位数点，返回新的 minimap_state。

        只改 point/valid 两个字段：FSM 仍然只拿到 (x,y)+valid，接口不变；
        band() 仍走 LayerResolver，层 key 只由真实检出产生，预测值不参与换层。
        detected_point 保留原始中位数，供标定/诊断对照。
        """
        mm = self.minimap_state or {}
        point, valid = self.pose.update(
            capture_ts,
            median=mm.get("point"),
            raw=mm.get("raw"),
            fresh=bool(mm.get("fresh")),
            lost=(self.player_lost.state == "lost"),
        )
        state = dict(mm)
        state["detected_point"] = mm.get("point")
        state["point"] = point
        state["valid"] = bool(valid)
        state["pose"] = self.pose.snapshot()
        return state

    def _detect_player_retry(self, img, roi, conf, capture_ts=None, frame_id=0):
        """丢失窗口内的局部重试：ROI 推理 + 低阈值（由 tracker 负责节流）。"""
        try:
            return self.detector.detect(img, roi=roi, conf=conf,
                                        player_conf=conf,
                                        capture_ts=capture_ts,
                                        frame_id=frame_id)
        except Exception as e:                                   # noqa: BLE001
            logger.warning("👤 玩家局部重试失败: %s", e)
            return FrameDetections(width=img.shape[1], height=img.shape[0],
                                   capture_ts=float(capture_ts or 0.0),
                                   frame_id=int(frame_id or 0),
                                   error=f"{type(e).__name__}: {e}")

    def _on_player_lost(self, now):
        """玩家丢失超过 PLAYER_LOST_SEC：统一抬键（不是单发 keyUp）+ 冻结 FSM。"""
        if not self.controller.release_all():
            logger.error("❌ 玩家丢失抬键失败，请手动确认角色没有继续移动")
        self.fsm.suspend(now, "玩家丢失暂停")
        self._pause_keys_released = True

    def _build_player_recover_hook(self):
        """按外置配置构建恢复钩子；空/"none" 表示未配置（改由周期 WARNING 兜底）。"""
        name = str(cfg.PLAYER_LOST_RECOVER_HOOK or "").strip().lower()
        if name in ("", "none"):
            return None
        if name == "refocus":
            return self._hook_refocus_game
        logger.warning("👤 未知 PLAYER_LOST_RECOVER_HOOK=%r，按未配置处理", name)
        return None

    def _hook_refocus_game(self, _now):
        """内置恢复钩子：把游戏窗口拉回前台（失焦时截不到角色是常见原因）。"""
        if self.window_hwnd:
            ensure_foreground(self.window_hwnd)

    def _player_lost_step(self, wall):
        """lost 期间每帧：确保按键已抬 + 冻结 FSM；找回玩家后自动回到正常决策。"""
        if not self._pause_keys_released:
            if not self.controller.release_all():
                logger.error("❌ 玩家丢失抬键失败，请手动检查按键状态")
            self._pause_keys_released = True
        age = self.player_lost.lost_age(wall)
        return self.fsm.suspend(wall, f"玩家丢失 {age:.1f}s，等待恢复")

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

    def _log_fsm_transitions(self):
        """把换台/拉黑的原因单独打出来，方便回看触发条件是否合理。"""
        state = self.fsm.state
        if state == self._last_fsm_state:
            return
        previous, self._last_fsm_state = self._last_fsm_state, state
        if state == "switch":
            logger.info("🔀 换台：本平台活怪 %d ≥ 阈值 %d（层=%s/%s）",
                        self.fsm.platform_alive,
                        int(cfg.MOB_SWITCH_THRESHOLD),
                        self.layer_band, self.layer_band_source)
        elif state == "no_damage":
            logger.warning("🧱 打不动拉黑：锁定 %.1fs 血条未下降，拉黑 %.0fs",
                           float(cfg.TARGET_NO_DAMAGE_SEC),
                           float(cfg.TARGET_NO_DAMAGE_BLACKLIST_SEC))
        elif state == "escape":
            logger.warning("🪜 同目标超时/卡死脱困（来自 %s）", previous or "?")
        elif state in ("stuck_escape", "stuck_pause"):
            info = getattr(self.fsm, "last_stuck", None) or {}
            log_event(
                "stuck_escape",
                phase="pause" if state == "stuck_pause" else "escape",
                result="ok", fsm=state,
                no_move_s=info.get("no_move_s"),
                move_px=info.get("move_px"),
                climb_fails=info.get("climb_fails"),
                escape_count=info.get("escape_count"),
                action=info.get("action") or self.action_text,
                msg=info.get("reason") or "")

    def _log_calibration(self):
        """周期性打印实机标定指标：帧差、HP/MP 读数、小地图与分层来源。"""
        diff = self.anomaly.last_signature_diff
        minimap = self.minimap_state or {}
        point = minimap.get("point")
        map_state = ("ok" if minimap.get("valid")
                     else (minimap.get("error") or "none"))
        hb = sum(1 for m in self.last_frame_dets.monsters
                 if getattr(m, "has_hp_bar", False))
        logger.info(
            "[标定] 帧差=%s(阈值%.2f) HP=%.3f/MP=%.3f(%s) | "
            "小地图=%s %s 层=%s(%s) %s | "
            "路人=%s 状态=%s 平台怪=%d 显血怪=%d | 本帧目标=%d | %s",
            "n/a" if diff is None else f"{diff:.2f}",
            float(cfg.SCREEN_DIFF_THRESHOLD),
            self.hp_percent, self.mp_percent,
            "invalid" if self.anomaly.bars_invalid else "ok",
            map_state,
            f"({point[0]:.0f},{point[1]:.0f})" if point else "none",
            self.layer_band, self.layer_band_source,
            minimap_log_text(minimap),
            self.crowd_guard.status_text(), self.fsm.state,
            self.fsm.platform_alive, hb, len(self.monster_targets),
            self.frame_age_text)

    def _save_debug_frame(self, annotated, now):
        interval = float(cfg.DEBUG_SAVE_INTERVAL_SEC)
        if interval <= 0.0 or (now - self._last_debug_save) < interval:
            return
        self._last_debug_save = now
        try:
            os.makedirs(cfg.DEBUG_SAVE_DIR, exist_ok=True)
            path = os.path.join(
                cfg.DEBUG_SAVE_DIR,
                f"debug_{time.strftime('%Y%m%d_%H%M%S')}_{self.frame_count}.png")
            cv2.imwrite(path, annotated)
            logger.info("💾 调试图: %s", path)
        except Exception as e:                                   # noqa: BLE001
            logger.warning("调试图保存失败: %s", e)

    # ── 第二阶段：路人保护 / 异常暂停 ───────────────────────────────
    def _other_players(self, dets, player):
        """排除“自己”后的其他玩家：路人组优先，为空退回 players 减自己。

        取数口径统一放在 monitor.other_player_list（与 CrowdGuard 共用一份），
        模型把路人单独成类时不会再因为“players 只有主角”而漏判抢图。
        """
        return other_player_list(dets, player)

    def _on_anomaly_events(self, events):
        for text in events:
            logger.warning("🚨 %s", text)
        if events and cfg.STOP_ON_ANOMALY and self.anomaly.paused:
            logger.error("⛔ STOP_ON_ANOMALY=True：异常持续，安全退出")
            self.running = False

    def _pause_step(self, wall, player, others, frame_width):
        """异常/路人保护：抬键一次并冻结 FSM；avoid 模式下再按远离路人的方向。"""
        if not self._pause_keys_released:
            if not self.controller.release_all():
                logger.error("❌ 暂停抬键失败，请手动检查按键状态")
            self._pause_keys_released = True
        reason = (self.anomaly.reason_text() if self.anomaly.paused
                  else "路人保护暂停")
        avoid = (not self.anomaly.paused and self.crowd_guard.action == "avoid"
                 and self.crowd_guard.pause_requested)
        direction = (self.crowd_guard.avoid_direction(
            player, others, frame_width) if avoid else None)
        # 第五阶段：避让也要防掉台——贴平台边界就折返/停住。
        # 暂停期间主循环不再走 fsm.update()，边界会停在上一个平台，必须按当前
        # 平台刷新，否则 avoid 会拿旧边界把角色推出平台（P1）。
        self.fsm.refresh_bounds(player)
        direction = self.fsm.safe_direction(player, direction)
        # avoid 模式下不清方向，避免每帧 keyUp→keyDown 抖动
        action = self.fsm.suspend(wall, reason, clear_direction=not avoid)
        if direction and self.controller.held_dir != direction:
            self.controller.set_direction(direction)
        if direction:
            action = f"{action} | 向{direction}避让"
        return action

    def _minimap_required_step(self, wall):
        """强制小地图分层但小地图不可信：抬键暂停 + 限频告警。

        band()=(None,"minimap") 是“要求小地图但不可信”的显式信号。此时绝不能
        回退屏幕带号继续走位（会按错的层去爬梯/追怪），按接口约定暂停等待。
        """
        if not getattr(self, "_minimap_gap_released", False):
            self.controller.release_all()
            self._minimap_gap_released = True
        last = float(getattr(self, "_last_minimap_gap_warn", 0.0) or 0.0)
        if (float(wall) - last) >= 5.0:
            self._last_minimap_gap_warn = float(wall)
            logger.warning("🧭 PLATFORM_LAYER_SOURCE=minimap 但小地图不可信"
                           "（minimap_required）：已暂停走位，等待小地图恢复")
        return self.fsm.suspend(wall, "强制小地图分层但不可信，暂停等待")

    # ── 可视化 ──────────────────────────────────────────────────────
    def draw_visualization(self, img, dets, player, target, dist, action_text):
        annotated = img.copy()
        if dets is None:
            dets = FrameDetections()

        for d in dets.detections:
            is_player = d is player
            # 路人既可能是“同 Player 类里的第二个人”，也可能是单独的路人类：
            # 两种都要标成 OTHER，否则抢图时画面上看不出是谁触发的保护
            is_other_player = (not is_player) and (d in dets.players
                                                   or d in dets.other_players)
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
                    f"det {len(dets.detections)} "
                    f"({player_detect_text(dets, self.player_pick)}) | "
                    f"mobs {len(dets.monsters)}",
                    (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 0), 2)
        cv2.putText(annotated, f"Action: {action_text}",
                    (10, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
        anomaly_tag = (f"anomaly {self.anomaly.reason_text()}"
                       if self.anomaly.paused else "anomaly ok")
        cv2.putText(annotated,
                    f"state {self.fsm.state} | nearby {self.fsm.nearby_count} | "
                    f"platform {self.fsm.platform_alive}/"
                    f"{cfg.MOB_SWITCH_THRESHOLD} | "
                    f"ladders {len(dets.ladders)} | blacklist {self.blacklist_count} | "
                    f"{self.crowd_guard.status_text()} | {anomaly_tag}",
                    (10, 100), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 160, 0), 1)
        if target is not None and dist is not None:
            same = is_on_same_platform(player, target)
            hp_tag = ""
            if getattr(target, "has_hp_bar", False) and getattr(
                    target, "hp_ratio", None) is not None:
                hp_tag = f" hp={float(target.hp_ratio) * 100:.0f}%"
            elif getattr(target, "is_dying", False):
                hp_tag = " DYING"
            cv2.putText(annotated,
                        f"TARGET {target.name} d={dist:.0f}px{hp_tag} "
                        f"{'same-layer' if same else 'other-layer/jump'} "
                        f"ignored players {self.ignored_players}",
                        (10, 76), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 200, 255), 1)
        cv2.putText(annotated, "q quit | s save",
                    (10, 124), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (200, 200, 200), 1)
        # 第八阶段：地图来源/识别候选直接写到 HUD，识图失败时不用翻日志
        cv2.putText(annotated, self._map_hud_text(),
                    (10, 148), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 220, 160), 1)
        if cfg.DEBUG_HUD:
            self._draw_debug_overlay(annotated, dets, player)
        return self.ui_visualizer.draw_ui_info(
            annotated, self.hp_percent, self.mp_percent)

    # ── 换线/回城、多图拓扑、诊断（第七阶段）──────────────────────────
    def _start_channel(self, kind="channel"):
        """由 CrowdGuard 升级钩子调用：启动换线或回城安全序列。

        注意顺序：必须先判“是否有动作在跑”，再 configure。CrowdGuard 升级时会
        依次调用换线、回城两个钩子；如果先 configure 再 start，正在执行的换线
        序列会被改写成回城步骤，src/Name 也会变成 town，实机表现为换到一半去
        回城。有动作在跑时直接拒绝，不碰 steps/name。
        """
        label = "换线" if kind == "channel" else "回城"
        action = self.channel_action
        if action.active:
            log_event("channel_action", phase="start", result="busy",
                      kind=kind, err=f"当前序列 {action.name} 正在执行",
                      msg=label)
            logger.warning("🚪 忽略%s请求：%s 序列正在执行（不改写步骤）",
                           label, action.name)
            return False
        steps = (cfg.CHANNEL_SWITCH_STEPS if kind == "channel"
                 else cfg.TOWN_RETURN_STEPS)
        action.configure(steps, kind)
        started = action.start(time.time(), self.last_signature)
        if started:
            self._channel_started_at = float(time.time())
            self._channel_step_at = self._channel_started_at
            self._channel_event_key = (self.channel_action.state, 1)
            log_event("channel_action", phase="start", result="ok",
                      kind=kind, step=1,
                      msg=self.channel_action.describe())
            logger.warning("🚪 开始%s：%s", label,
                           self.channel_action.describe())
        elif self.channel_action.state == "disabled":
            log_event("channel_action", phase="start", result="disabled",
                      kind=kind, err="CHANNEL_ACTION_ENABLED=False",
                      msg=label)
            logger.info("🚪 忽略%s请求：CHANNEL_ACTION_ENABLED=False", label)
        else:
            log_event("channel_action", phase="start", result="fail",
                      kind=kind,
                      err=(self.channel_action.last_error
                           or self.channel_action.state), msg=label)
            logger.error("🚪 %s无法开始: %s", label,
                         self.channel_action.last_error
                         or self.channel_action.state)
        return started

    # ── 第八阶段：掉线守护 / 低血兜底 ────────────────────────────────
    def _login_guard_step(self, wall, info):
        """登录界面/掉线命中：抬键停手，再按 LOGIN_GUARD_ACTION 暂停或退出。"""
        if info.get("just_hit"):
            logger.error("🔒 登录界面/掉线检测命中：%s", info.get("reason") or "?")
            log_event("login_guard", phase="hit", result="ok",
                      action=str(info.get("action") or "pause"),
                      err=None, msg=info.get("reason") or "")
            if self.channel_action.active:
                self.channel_action.abort("登录界面/掉线打断换线/回城")
            if not self.controller.release_all():
                logger.error("❌ 登录界面守护抬键失败，请手动检查按键状态")
            self._pause_keys_released = True
            # 冻结决策：登录界面里继续巡逻/打怪毫无意义，还可能误按菜单键
            self.fsm.suspend(wall, "登录界面/掉线暂停")
        action = f"登录界面/掉线（{info.get('reason') or '?'}），已停手"
        if str(info.get("action") or "").lower() == "exit":
            logger.error("🔒 LOGIN_GUARD_ACTION=exit：安全退出（已抬键）")
            self.running = False
            return f"{action}；按策略退出"
        return f"{action}；按 pause 策略等待恢复"

    def _low_hp_step(self, wall, healed=False):
        """低血兜底：判定交给 LowHPGuard，动作复用既有安全序列，不裸发按键。"""
        info = self.low_hp.update(
            wall, hp=self.hp_percent,
            bars_valid=(not self.anomaly.bars_invalid), healed=healed)
        if info.get("just_escalated"):
            logger.error("🩸 低血兜底触发：%s", info.get("reason") or "")
            log_event("low_hp", phase="escalate", result="ok",
                      hp=round(float(self.hp_percent) * 100.0, 1),
                      action=str(info.get("action") or ""),
                      err=None, msg=info.get("reason") or "")
            if str(info.get("action")) == "town":
                # 先抬键再走回城序列：TOWN_RETURN_STEPS 自己会按需发键
                self.controller.release_all()
                if self._start_channel("town"):
                    self.low_hp.note_started(wall)
                    return
                log_event("low_hp", phase="town_fail", result="fail",
                          hp=round(float(self.hp_percent) * 100.0, 1),
                          err=(self.channel_action.last_error
                               or self.channel_action.state),
                          msg="回城序列无法开始")
                logger.error("🩸 回城序列无法开始（%s）：停手告警，不循环重试",
                             self.channel_action.last_error
                             or self.channel_action.state)
                self.low_hp.note_failure("回城序列无法开始")
                self.fsm.suspend(wall, "低血兜底回城失败")
                return
            logger.error("🩸 LOW_HP_FALLBACK_ACTION=stop：安全停机告警")
            self.low_hp.note_failure("按配置停机")
            self.controller.release_all()
            self.fsm.suspend(wall, "低血兜底停机")
            self.running = False
        elif info.get("triggers"):
            # 限频：只在计数变化时提示，避免每帧刷屏
            if info["triggers"] != self._low_hp_logged:
                self._low_hp_logged = info["triggers"]
                logger.warning("🩸 %s", info.get("reason") or "补药后仍低血")

    def _reset_after_map_change(self, wall, topology=None):
        """换图/换线统一入口：同时复位 FSM 与小地图层基准（LayerResolver）。

        只调 fsm.reset_after_map_change 会留下旧的小地图检测态/层 key，
        换图后前 0.25s 仍按上一张图的层去选拓扑节点（P1）。
        """
        result = self.fsm.reset_after_map_change(
            wall, topology, resolver=getattr(self, "layer", None))
        pose = getattr(self, "pose", None)
        if pose is not None:
            # estimator.topology 是 _TopologyPoseView（provider 形式），换图后
            # 它自己就会取到新拓扑；这里只清速度重新收敛，不再裸赋值 MapTopology
            # （裸对象没有 ladders()，会把梯子吸附悄悄关掉）。
            pose.reset("map_change")
        # self.pose_est（取层用）由 fsm.reset_after_map_change 统一 reset，
        # 它的拓扑视图也跟着 fsm.topology 走，这里不再重复复位。
        return result

    # ── 阶段 B：跨图寻路 / 刷新点模型运行时接线 ────────────────────────
    def _current_map_id(self, topology=None):
        """当前地图的 mapId；优先拓扑索引键，其次 conversion.map_id / 文件名。"""
        manager = getattr(self, "topology_manager", None)
        current = str(getattr(manager, "current", "") or "").strip()
        if current.isdigit():
            return int(current)
        if topology is None:
            topology = getattr(self.fsm, "topology", None)
        conv = getattr(topology, "conversion", None)
        if isinstance(conv, dict) and conv.get("map_id") is not None:
            try:
                return int(conv["map_id"])
            except (TypeError, ValueError):
                pass
        source = str(getattr(topology, "source", "") or "")
        stem = os.path.splitext(os.path.basename(source))[0]
        return int(stem) if stem.isdigit() else None

    def _prepare_nav_runtimes(self, topology):
        """换图/启动加载拓扑后重建刷新点模型并登记跨图宏观图。"""
        map_id = self._current_map_id(topology)
        runtime = getattr(self, "spawn_model", None)
        if runtime is not None:
            runtime.clear()
            summary = (runtime.load_map(map_id, topology)
                       if map_id is not None else None)
            if summary is None:
                reason = (runtime.errors[-1] if runtime.errors
                          else "当前拓扑没有数字 mapId")
                logger.warning("🔁 刷新点模型未启用/加载失败（map=%s）：%s",
                               map_id, reason)
            else:
                logger.info(
                    "🔁 刷新点模型已加载：map=%s 模式=%s 平台=%d 刷新点=%d "
                    "容量=%d 映射=%d", map_id, summary.get("mode"),
                    summary.get("platforms", 0),
                    summary.get("spawn_points", 0),
                    summary.get("capacity_total", 0),
                    summary.get("mapped_platforms", 0))
        world_route = getattr(self, "world_route", None)
        if world_route is not None:
            if map_id is not None:
                world_route.set_current_map(map_id)
                logger.info("🗺️ 跨图宏观寻路已启用：当前地图=%s 可见跨图门=%d",
                            map_id,
                            world_route.planner.portal_count(map_id))
            else:
                logger.warning("🗺️ 跨图宏观寻路：当前拓扑没有数字 mapId，"
                               "无法登记跨图门")
        self.fsm.spawn_predictions = {}

    def _update_spawn_runtime(self, wall, player, frame_width=0):
        """每帧喂观测并刷新 FSM 的换台目标预测（未启用时零开销）。"""
        runtime = getattr(self, "spawn_model", None)
        if runtime is None or not runtime.has_model:
            if getattr(self.fsm, "spawn_predictions", None):
                self.fsm.spawn_predictions = {}
            return
        topology = getattr(self.fsm, "topology", None)
        observed = {}
        if (topology is not None and getattr(topology, "active", False)
                and player is not None):
            feet = getattr(player, "bottom_center", None)
            center = getattr(player, "center", None)
            node = topology.node_for(
                self.layer_band,
                feet[1] if feet is not None else None,
                x=center[0] if center is not None else None)
            if node is not None:
                observed[int(node.platform_id)] = count_platform_alive(
                    self.monster_targets, player, frame_width)
        runtime.update(wall, observed)
        self.fsm.spawn_predictions = runtime.predicted_topology_counts(wall)

    def plan_world_route(self, target_map):
        """运行时跨图入口：返回当前图到 target_map 的下一步（dict 或 None）。"""
        runtime = getattr(self, "world_route", None)
        if runtime is None:
            return None
        topology = getattr(self.fsm, "topology", None)
        step = runtime.plan_to(topology, target_map)
        return step.to_dict() if step is not None else None

    def _apply_topology(self, topo, message, source="manual", score=None):
        """热切拓扑的唯一入口：三个调用点必须共用这一套签名。

        source/score 保留给自动识图（手动 F5/F6 传 manual/None），message 只进
        日志；以前定义里少了这两个参数，自动切图一触发就 TypeError。
        这里把 topo.errors 全文打出来：只报节点数会让“y_band 填错/坐标系不符”
        看起来像加载成功，实际运行中 node_for 永远命中不到。
        """
        now = time.time()
        self.controller.release_all()
        self._reset_after_map_change(now, topo)
        self._prepare_nav_runtimes(topo)
        self._crowd_escalated = False
        self.anomaly.reset_baselines(now)
        self.topology_source = str(source or "manual")
        self.topology_score = None if score is None else float(score)
        self._map_watcher().reset(self.last_signature)
        logger.info("🗂️ %s：节点=%d 边=%d，已重置寻路与状态（来源=%s%s）",
                    message, len(topo.platforms), len(topo.edges),
                    self.topology_source,
                    "" if self.topology_score is None
                    else f" 分数={self.topology_score:.2f}")
        self._log_topology_errors(topo)

    def _log_topology_errors(self, topo):
        """把拓扑校验问题逐条打全（ERROR）；空列表不输出。"""
        errors = list(getattr(topo, "errors", ()) or ())
        if not errors:
            return
        logger.error("🗂️ 拓扑校验发现 %d 条问题（按此拓扑走位可能不可用）：",
                     len(errors))
        for line in errors:
            logger.error("🗂️   %s", line)
        if not getattr(topo, "active", False):
            logger.error("🗂️ 拓扑在该分层模式下不可用（PLATFORM_LAYER_SOURCE=%s），"
                         "已回退纯分层模式；请核对 y_band/x 标定",
                         cfg.PLATFORM_LAYER_SOURCE)

    def _reload_topology(self):
        topo, message = self.topology_manager.reload()
        if topo is None:
            logger.warning("🗂️ 拓扑重载跳过：%s", message)
            return False
        self._apply_topology(topo, message, source="manual")
        return True

    def _cycle_topology(self):
        topo, message = self.topology_manager.switch_next()
        if topo is None:
            logger.warning("🗂️ 拓扑切换跳过：%s", message)
            return False
        self._apply_topology(topo, message, source="manual")
        return True

    # ── 第八阶段：过图自动识图热切 ───────────────────────────────────
    def _map_switch_block(self):
        """返回“此刻禁止判定过图”的原因；空串=允许判定。

        爬梯/换台/下跳、路人保护暂停、外部接管、异常暂停这几种状态下画面本来
        就在大幅变化或按键已被接管，拿帧签名判过图只会误切拓扑。
        """
        if self.override.active:
            return "外部接管"
        if self.recorder is not None:
            return "拓扑录制中"
        if self.channel_action.active:
            return "换线/回城序列"
        if self.anomaly.paused:
            return "异常暂停"
        if self.crowd_guard.pause_requested or self._crowd_escalated:
            return "路人保护暂停"
        if getattr(self.fsm, "busy_climbing", False):
            return "爬梯/换台途中"
        return ""

    def _map_watcher(self):
        """取过图判定器，缺失时补建。

        正常路径在 __init__ 里已经建好；这里再兜一层，防止“属性只在某个分支
        初始化”的历史问题把主循环打成每帧 AttributeError（P0：一帧都跑不了）。
        """
        watcher = getattr(self, "map_watcher", None)
        if watcher is None:
            watcher = MapSwitchWatcher()
            self.map_watcher = watcher
        return watcher

    def _map_switch_step(self, wall, signature, img):
        """每帧推进过图判定；稳定满足条件时才识图并热切。

        三种情况必须原样返回（等价于“没有这个功能”之前的运行行为）：
          · 开关关闭；
          · 没有拓扑候选（纯分层模式：没有拓扑目录 / 目录里没有合法拓扑），
            此时没有任何可切换目标，连帧签名统计都不做；
          · 判定器属性缺失（旧分支/测试用 __new__ 构造的实例）→ 惰性补建。
        主循环每帧都调这里，任何异常都会让整轮挂机直接退出。
        """
        manager = getattr(self, "topology_manager", None)
        if manager is None or not manager.names:
            return None
        ocr_follow = bool(getattr(self, "_ocr_follow_enabled", False))
        if not (cfg.MAP_AUTO_SWITCH_ENABLED or ocr_follow):
            return None
        self._emit_map_block_events(wall)
        event = self._map_watcher().update(
            wall, signature, blocked=self._map_switch_block())
        if event.get("just_changed"):
            log_event("map_switch", phase="changed", result="ok",
                      diff=event.get("diff"), msg="检测到画面突变")
            logger.info("🛰️ 检测到画面突变（帧差≥%.1f），等画面稳定 %.1fs 后识图",
                        float(cfg.MAP_CHANGE_MIN_DIFF),
                        float(cfg.MAP_STABLE_SEC))
        if event.get("abandoned"):
            log_event("map_switch", phase="abandoned", result="timeout",
                      err="画面未稳定", msg="放弃本次自动识图")
            logger.warning("🛰️ 过图后 %.0fs 画面仍未稳定，放弃本次自动识图",
                           float(cfg.MAP_CHANGE_SETTLE_MAX_SEC))
        if not event.get("trigger"):
            return None
        logger.info("🛰️ 画面已稳定 %.1fs，开始识别当前地图",
                    float(event.get("stable_for", 0.0)))
        self._auto_recognize_map(wall, img)
        return event

    def _warn_missing_fingerprints(self, manager, names=None):
        """缺指纹的地图：每张图一次性明确提示“无法自动切换”。

        旧实现只在启动时打一条汇总 WARNING，运行中识图失败又只有通用原因，
        真机上很难对上“到底哪张图没采指纹”。这里按地图名去重，只提示一次。
        """
        targets = list(names if names is not None
                       else manager.missing_fingerprints())
        warned = getattr(self, "_missing_fp_warned", None)
        if warned is None:
            warned = set()
            self._missing_fp_warned = warned
        fresh = [name for name in targets if name not in warned]
        if not fresh:
            return []
        warned.update(fresh)
        for name in fresh:
            logger.warning("🛰️ 该图缺指纹，无法自动切换：%s（采集："
                           "python -m tools.collect_map_fingerprint --name %s）",
                           name, name)
        return fresh

    def _auto_recognize_map(self, wall, img):
        """识别当前帧属于哪张图；命中才 load(name) 热切，未命中只告警。"""
        if (wall - float(getattr(self, "_last_map_switch_at",
                                 float("-inf")))) < float(
                cfg.MAP_SWITCH_COOLDOWN_SEC):
            log_event("map_switch", phase="recognize", result="skip",
                      err=None, msg="自动切图冷却中")
            return False
        started = event_mark()
        stable_ms = round(float(self._map_watcher().stable_for) * 1000.0, 1)
        manager = self.topology_manager
        manager.scan_fingerprints()      # 采集中/新增指纹无需重启即可生效
        ocr_enabled = bool(getattr(self, "_ocr_follow_enabled",
                                  bool(cfg.MAP_OCR_ENABLED)))
        result = manager.recognize(img, ocr=getattr(self, "map_ocr", None),
                                   ocr_enabled=ocr_enabled)
        self.map_recognition = result
        if not result.name:
            self._map_switch_note = (
                f"识图未命中({result.reason}) {result.candidate_text(2)}")
            log_event("map_switch", phase="recognize", result="miss",
                      src=result.source, err=result.reason or "无指纹库",
                      stable_ms=stable_ms,
                      dur_ms=event_elapsed(started),
                      msg=result.candidate_text(3) or "[]")
            logger.warning("🛰️ 过图后识图未命中：%s；候选=%s；保持拓扑 %s，"
                           "F5/F6 仍可手动切换",
                           result.reason or "无指纹库",
                           result.candidate_text(3) or "[]",
                           manager.current or "none")
            if not manager.fingerprints:
                # 一台机器上一张指纹都没采：直接点名缺指纹的图，别只给通用原因
                self._warn_missing_fingerprints(manager)
            return False
        if result.name == manager.current:
            self._map_switch_note = f"仍是 {result.name}"
            log_event("map_switch", phase="recognize", result="same",
                      to=result.name, src=result.source, score=result.score,
                      stable_ms=stable_ms, dur_ms=event_elapsed(started),
                      msg="与当前拓扑相同")
            logger.info("🛰️ 识图命中 %s（%.2f，来源=%s），与当前拓扑相同，跳过重载",
                        result.name, result.score, result.source)
            return False
        previous = manager.current
        topo = manager.load(result.name)
        if topo is None:
            self._map_switch_note = f"{result.name} 加载失败"
            log_event("map_switch", phase="recognize", result="fail",
                      to=result.name, src=result.source, score=result.score,
                      err=(manager.errors[-1] if manager.errors else "未知原因"),
                      stable_ms=stable_ms, dur_ms=event_elapsed(started),
                      msg="拓扑加载失败")
            logger.error("🛰️ 识图命中 %s（%.2f）但拓扑加载失败: %s",
                         result.name, result.score,
                         manager.errors[-1] if manager.errors else "未知原因")
            return False
        self._last_map_switch_at = wall
        self._map_switch_note = f"已切到 {result.name}"
        self._apply_topology(
            topo, f"自动识图切图 -> {result.name}",
            source=result.source, score=result.score)
        log_event("map_switch", phase="enter", from_=previous,
                  to=result.name, src=result.source, score=result.score,
                  fp=len(manager.fingerprints), diff=self._map_watcher().last_diff,
                  stable_ms=stable_ms, dur_ms=event_elapsed(started),
                  result="ok", msg=result.candidate_text(3) or "")
        logger.warning("🛰️ 过图自动切图：%s（来源=%s 分数=%.2f 候选=%s）",
                       result.name, result.source, result.score,
                       result.candidate_text(3) or "[]")
        return True

    def _map_hud_text(self):
        """预览/HUD 用的一行地图状态（来源/识别结果/候选分数）。"""
        manager = getattr(self, "topology_manager", None)
        if manager is None:
            return "map none (manual)"
        source = getattr(self, "topology_source", "manual")
        state = self._map_watcher().state
        if state != "idle":
            return (f"map {manager.current or '-'} src={source}"
                    f" [mapchange {state}]")
        rec = getattr(self, "map_recognition", None) or MapRecognition()
        if rec.name:
            return (f"map {manager.current or '-'} ({source}) "
                    f"recognized={rec.name} {rec.score:.2f}")
        base = (f"map {manager.current or '-'} ({source}) "
                f"auto={'on' if cfg.MAP_AUTO_SWITCH_ENABLED else 'off'} "
                f"fp={len(manager.fingerprints)}")
        note = getattr(self, "_map_switch_note", "")
        if note:
            return f"{base} | {note}"
        return base

    def _override_target_text(self):
        source = self.override.source
        if source is None:
            return ""
        if source.name == "file":
            return str(getattr(source, "path", ""))
        if source.name == "shared":
            return str(getattr(source, "path", ""))
        if source.name == "http":
            return str(getattr(source, "url", ""))
        if source.name == "tcp":
            return f"{getattr(source, 'host', '?')}:{getattr(source, 'port', '?')}"
        return "push"

    def _log_diagnose(self):
        """--diagnose：把真机待验项一次性打全，方便上号核对。"""
        minimap = self.minimap_state or {}
        topo = self.fsm.topology
        override_info = {
            "source": (self.override.source.name
                       if self.override.source is not None else "none"),
            "enabled": bool(cfg.OVERRIDE_ENABLED),
            "active": self.override.active,
            "stale": self.override.stale,
            "error": self.override.last_error,
            "target": self._override_target_text(),
        }
        record_info = {
            "hotkey": self._record_listener is not None,
            "samples": (self.recorder.samples if self.recorder else 0),
            "platforms": (len(self.recorder.platform_x)
                          if self.recorder else 0),
            "edges": len(self.recorder.edges) if self.recorder else 0,
            "pending": len(self.recorder.pending) if self.recorder else 0,
            "exported": self._record_exported,
        }
        player = self.player_detection
        extra = {
            "driver": self.controller.backend,
            "fps": self.fps,
            "hp": self.hp_percent,
            "mp": self.mp_percent,
            "fsm_state": self.fsm.state,
            "platform_alive": self.fsm.platform_alive,
            "diff": self.anomaly.last_signature_diff,
            "crowd": self.crowd_guard.status_text(),
            "anomaly": ("paused:" + self.anomaly.reason_text()
                        if self.anomaly.paused else "ok"),
            "feet_y": (f"{player.bottom_center[1]:.0f}"
                       if player is not None else "none"),
            # 玩家 x：同一 y_band 多平台时靠它消歧（diagnose 的 layer_hit 用）
            "x": (player.center[0] if player is not None else None),
        }
        # 第八阶段：候选地图/分数/当前拓扑来源/是否在过图判定中
        recognition = getattr(self, "map_recognition", None) or MapRecognition()
        watcher = self._map_watcher()
        map_switch = {
            "enabled": bool(cfg.MAP_AUTO_SWITCH_ENABLED),
            "state": watcher.state,
            "changed": watcher.changed,
            "stable_for": watcher.stable_for,
            "blocked": self._map_switch_block(),
            "name": recognition.name or self.topology_manager.current,
            "score": recognition.score,
            "source": getattr(self, "topology_source", "manual"),
            "candidates": list(recognition.candidates),
            "reason": recognition.reason,
            "fingerprints": len(self.topology_manager.fingerprints),
            "maps": len(self.topology_manager.names),
        }
        for line in build_diagnose_lines(
                layer_source=self.layer_band_source,
                layer_band=self.layer_band,
                minimap=minimap,
                ladders=self.last_frame_dets.ladders,
                topology=topo,
                topology_name=self.topology_manager.current,
                override=override_info,
                record=record_info,
                extra=extra,
                map_switch=map_switch,
                frame=self.last_frame_dets,
                decision_ts=time.perf_counter()):
            logger.info(line)
        if self.spawn_model is not None or self.world_route is not None:
            spawn = (self.spawn_model.summary()
                     if self.spawn_model is not None else None)
            route = (self.world_route.summary()
                     if self.world_route is not None else None)
            logger.info("[诊断] nav spawn=%s world_route=%s", spawn, route)

    def _draw_debug_overlay(self, annotated, dets, player):
        """调试图层：怪物血条 ROI/比例、脚底线、分层来源、小地图黄点。"""
        h, w = annotated.shape[:2]
        for m in dets.monsters:
            roi = monster_hp_roi(m, w, h)
            if roi is not None:
                cv2.rectangle(annotated, (roi[0], roi[1]), (roi[2], roi[3]),
                              (0, 255, 255), 1)
            ratio = getattr(m, "hp_ratio", None)
            if not getattr(m, "has_hp_bar", False):
                tag = "nobar"
            elif ratio is None:
                tag = "hp=ERR"
            else:
                tag = f"hp={float(ratio) * 100:.0f}%"
            if getattr(m, "is_dying", False):
                tag += " DYING"
            cv2.putText(annotated,
                        f"#{getattr(m, 'track_id', 0)} {tag} "
                        f"p{getattr(m, 'platform_id', 0)}",
                        (int(m.x1), min(h - 4, int(m.y2) + 12)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.38, (0, 255, 255), 1)
        if player is not None:
            feet = player.bottom_center
            cv2.line(annotated, (0, int(feet[1])), (w, int(feet[1])),
                     (0, 160, 255), 1)
            cv2.putText(annotated,
                        f"feetY={feet[1]:.0f} layer={self.layer_band}"
                        f"({self.layer_band_source})",
                        (10, max(16, int(feet[1]) - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 160, 255), 1)
        # 平台安全区间（第五阶段防掉台）：两条竖线，贴线就该刹车/折返
        bounds = getattr(self.fsm, "x_bounds", None)
        if bounds is not None:
            for x in (int(bounds[0]), int(bounds[1])):
                cv2.line(annotated, (x, 0), (x, h), (0, 200, 120), 1)
            cv2.putText(annotated,
                        f"bounds {bounds[0]:.0f}~{bounds[1]:.0f}",
                        (10, h - 26), cv2.FONT_HERSHEY_SIMPLEX, 0.42,
                        (0, 200, 120), 1)
        minimap = self.minimap_state or {}
        roi = minimap.get("roi")
        if roi is not None:
            cv2.rectangle(annotated, (roi[0], roi[1]), (roi[2], roi[3]),
                          (0, 255, 255), 1)
        point = minimap.get("point")
        if point is not None and roi is not None:
            cv2.circle(annotated,
                       (int(roi[0] + point[0]), int(roi[1] + point[1])),
                       4, (0, 255, 255), 2)
        state = "ok" if minimap.get("valid") else (
            minimap.get("error") or "none")
        if minimap.get("stale"):
            state += " stale"
        mm_tag = (f"({point[0]:.0f},{point[1]:.0f})"
                  if point is not None else "")
        age = minimap.get("age")
        cv2.putText(annotated,
                    f"minimap {state} {mm_tag} fresh={int(bool(minimap.get('fresh')))}"
                    f" age={'n/a' if age is None else f'{float(age):.1f}s'}",
                    (10, h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42,
                    (0, 255, 255), 1)
        if self.recorder is not None:
            cv2.putText(annotated,
                        f"REC platforms={len(self.recorder.platform_x)} "
                        f"edges={len(self.recorder.edges)} "
                        f"pending={len(self.recorder.pending)} "
                        f"(F1 ladder / F2 drop / F3 jump / F4 save)",
                        (10, h - 46), cv2.FONT_HERSHEY_SIMPLEX, 0.42,
                        (0, 0, 255), 1)

    # ── 外部接管 / 抢图升级 / 拓扑录制（第六阶段）────────────────────
    def _override_idle_step(self, wall):
        """接管期间的最小动作：确保抬键、冻结计时、让出 CPU。

        注意这里不调用 fsm.update / auto_heal / CrowdGuard 主动移动，保证
        整个接管期间不向按键后端发任何挂机按键。
        """
        if not self._override_release_done:
            self.controller.release_all()
            self._override_release_done = True
            self._pause_keys_released = True
        # 冻结 HP/MP 与画面静止计时；截图/推理异常仍照常统计（与接管无关）
        self.anomaly.update(wall, override=True)
        self.crowd_guard.update(wall, [], override=True)
        self.action_text = "外部接管中（已抬键，挂机暂停）"

    def _on_crowd_escalation(self, wall):
        logger.error("🚨 长时间被抢图（连续 %d 次 / 持续阈值 %.0fs）：升级告警",
                     self.crowd_guard.trigger_count,
                     float(cfg.CROWD_ESCALATE_AFTER_SEC))
        self.controller.release_all()
        self.fsm.suspend(wall, "抢图升级暂停")
        self._crowd_escalated = True
        if str(cfg.CROWD_ESCALATE_ACTION).lower() == "exit":
            logger.error("抢图升级策略=exit，安全停止挂机")
            self.running = False
        else:
            logger.warning("抢图升级策略=pause：已暂停挂机；"
                           "换线/回城钩子未接（crowd_guard.channel_switch_hook / "
                           "return_town_hook）")

    def _start_record_inputs(self):
        self._record_thread = threading.Thread(
            target=self._record_stdin_loop, daemon=True)
        self._record_thread.start()
        try:
            from pynput import keyboard
            mapping = {keyboard.Key.f1: "ladder",
                       keyboard.Key.f2: "drop",
                       keyboard.Key.f3: "jump",
                       keyboard.Key.f4: "save"}

            def _on_press(key):
                command = mapping.get(key)
                if command:
                    self._record_queue.put(command)

            self._record_listener = keyboard.Listener(on_press=_on_press)
            self._record_listener.daemon = True
            self._record_listener.start()
            logger.info("⏺ 录制热键已启用：F1 梯子 / F2 下跳 / F3 跳跃 / F4 导出并退出")
        except Exception as e:                                   # noqa: BLE001
            logger.warning("录制热键不可用（%s），请用控制台指令", e)

    def _stop_record_inputs(self):
        if self._record_listener is None:
            return
        try:
            self._record_listener.stop()
        except Exception:                                        # noqa: BLE001
            pass
        self._record_listener = None

    def _record_stdin_loop(self):
        """控制台指令输入线程；stdin 为 EOF 时直接退出，不影响主循环。"""
        try:
            while self.running:
                line = sys.stdin.readline()
                if not line:
                    return
                text = line.strip()
                if text:
                    self._record_queue.put(text)
        except Exception:                                        # noqa: BLE001
            return

    def _record_step(self, player):
        if self.recorder is None or player is None:
            return
        if self.layer_band is None or self.layer_band_source != "minimap":
            return
        self.recorder.observe(self.layer_band, player.center[0])
        while True:
            try:
                command = self._record_queue.get_nowait()
            except queue.Empty:
                break
            result = self.recorder.handle_command(command)
            if result.get("message"):
                logger.info("⏺ 录制: %s", result["message"])
            if command in ("save", "quit", "export"):
                self._export_topology()
            if result.get("stop"):
                self.running = False
                break

    def _export_topology(self):
        if self.recorder is None:
            return
        result = self.recorder.export(self.record_path)
        if result["ok"]:
            self._record_exported = result["path"]
            logger.info("⏺ %s", result["message"])
        else:
            logger.error("⏺ 拓扑导出失败: %s", result["message"])

    # ── 主循环 ──────────────────────────────────────────────────────
    def run(self):
        if not self.init():
            return False
        window_name = "YOLO-MS"
        if self.show_window:
            cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
            # 预览窗放屏幕右侧，尽量不挡 1366x768 游戏画面
            cv2.resizeWindow(window_name, 480, 270)
            cv2.moveWindow(window_name, 1420, 40)
            # namedWindow 会把预览窗激活，必须把游戏拉回前台，否则按键发给预览窗
            ensure_foreground(self.window_hwnd)

        self.running = True
        logger.info("🔄 进入主循环...")
        # 先写一帧 standby，页面在模型预热/等第一帧时也能看到“已启动”。
        self._publish_telemetry(time.time(), force=True)
        if self.recorder is not None:
            self._start_record_inputs()
        try:
            while self.running:
                loop_t0 = time.perf_counter()
                # 开帧：本帧各子系统的按键先入队，收帧时按固定顺序统一下发
                self.controller.begin_input_frame(self.frame_count)
                try:
                    # 0) 外部高优接管：进入即抬键冻结，期间不发任何挂机按键
                    wall = time.time()
                    # 命令轮询与遥测都在帧首：暂停/急停最多延迟一个轮询周期，
                    # 页面也能在 override/截图失败分支 continue 时继续刷新。
                    self._poll_ui_command(wall)
                    if not self.running:
                        # 急停已经抬键并置 running=False：本帧不能再抓图/发键。
                        break
                    self._publish_telemetry(wall)
                    if self._ui_paused:
                        # 暂停期间不抓图、不推理、不补药、不发键；只保留命令轮询，
                        # 这样 resume 一到就能立刻恢复，又不会在暂停中误按任何键。
                        self.fsm.suspend(wall, "webui 暂停")
                        time.sleep(0.05)
                        continue
                    ov = self.override.update(wall)
                    if ov["just_entered"]:
                        if self.channel_action.active:
                            self.channel_action.abort("外部接管打断换线/回城")
                        self.action_text = self.fsm.enter_override(wall)
                        self._override_release_done = True
                        self._pause_keys_released = True
                        self._override_event_at = event_mark()
                        log_event(
                            "override", phase="enter", result="ok",
                            src=(self.override.source.name
                                 if self.override.source is not None else "none"),
                            stale_s=float(cfg.OVERRIDE_TIMEOUT_SEC),
                            stale_action=str(cfg.OVERRIDE_STALE_ACTION),
                            msg="外部高优接管")
                        logger.warning("🎮 外部高优接管：已抬键，"
                                       "打怪/巡逻/Buff/拾取全部暂停")
                    if ov["just_stale"]:
                        log_event(
                            "override", phase="stale", result="stale",
                            src=(self.override.source.name
                                 if self.override.source is not None else "none"),
                            stale_s=float(cfg.OVERRIDE_TIMEOUT_SEC),
                            stale_action=str(cfg.OVERRIDE_STALE_ACTION),
                            err=str(cfg.OVERRIDE_STALE_ACTION),
                            msg="接管信号失联")
                        logger.error("⚠️ 接管信号失联超过 %.0fs，按 %s 处理",
                                     float(cfg.OVERRIDE_TIMEOUT_SEC),
                                     cfg.OVERRIDE_STALE_ACTION)
                    if ov["just_exited"]:
                        self.fsm.exit_override(wall)
                        self.anomaly.reset_baselines(wall)
                        # 接管期间画面可能已被外部操作改变（测谎传送/换图），
                        # 过图基准一起清掉，恢复后从当前帧重新判定，避免补触发。
                        self._map_watcher().reset(None)
                        self._override_release_done = False
                        self._pause_keys_released = False
                        self._last_fsm_state = ""
                        log_event(
                            "override", phase="exit", result="ok",
                            src=(self.override.source.name
                                 if self.override.source is not None else "none"),
                            stale_s=float(cfg.OVERRIDE_TIMEOUT_SEC),
                            stale_action=str(cfg.OVERRIDE_STALE_ACTION),
                            dur_ms=event_elapsed(self._override_event_at),
                            msg="外部接管结束")
                        logger.info("✅ 外部接管结束：已清路径与瞬态计时，"
                                    "重新规划后恢复挂机")
                    if self.override.active:
                        self._override_idle_step(wall)
                        time.sleep(float(cfg.OVERRIDE_IDLE_SLEEP_SEC))
                        continue

                    rect = get_window_rect(self.window_hwnd)
                    if rect["width"] <= 0 or rect["height"] <= 0:
                        time.sleep(0.05)
                        continue
                    now = time.perf_counter()
                    # 采集时刻在抓帧之前取：后续检测/决策/滤波都用它，不用处理时刻
                    img, frame_meta = self.capturer.capture_frame(rect, ts=now)
                    if img is None:
                        self.error_count += 1
                        self.error_total += 1
                        wall = time.time()
                        if not self._pause_keys_released:
                            if not self.controller.release_all():
                                logger.error("❌ 截图失败时抬键失败，请手动检查")
                            self._pause_keys_released = True
                        events = self.anomaly.update(wall, capture_ok=False)
                        self._on_anomaly_events(events)
                        self.action_text = self.fsm.suspend(
                            wall, self.anomaly.reason_text())
                        if self.anomaly.capture_should_stop():
                            logger.error("❌ 截图连续失败 %d 次，安全停止",
                                         self.anomaly.capture_fail_count)
                            self.running = False
                        time.sleep(0.02)
                        continue

                    # 本帧统一用采集墙钟：玩家丢失/怪物轨迹/异常计时都从这一刻起算
                    wall = frame_meta.captured_wall
                    # 用户点过预览窗/系统抢焦点时，先把游戏拉回前台再发按键
                    ensure_foreground(self.window_hwnd)
                    # 0.5) 掉线/回登录界面守护（第八阶段）：默认关闭时整块跳过，
                    #      开启后命中即抬键停手，不再发任何挂机按键
                    if self.login_guard.enabled:
                        guard = self.login_guard.update(wall, img)
                        if guard["hit"]:
                            self.action_text = self._login_guard_step(wall, guard)
                            # 冻结 HP/MP 与画面静止计时，避免在登录界面刷异常告警
                            self.anomaly.update(wall, override=True)
                            self.crowd_guard.update(wall, [], override=True)
                            if not self.running:
                                break
                            time.sleep(0.05)
                            continue
                        if guard["just_cleared"]:
                            log_event("login_guard", phase="cleared",
                                      result="ok", err=None,
                                      msg="已回到游戏画面")
                            logger.info("✅ 已回到游戏画面：复位检测基准，恢复挂机")
                            self.anomaly.reset_baselines(wall)
                            # 重新登录后地图可能已经变了：清路径与瞬态，重新规划
                            self._reset_after_map_change(wall)
                            self._pause_keys_released = False
                            self._last_fsm_state = ""
                    self.hp_percent, self.mp_percent = self.ui_detector.detect_both(img)
                    # bars_valid=False（异常监控判定读数为 0/UI 失效）时不狂按补药
                    prev_heal_time = self.last_heal_time
                    self.last_heal_time = self.controller.auto_heal(
                        self.hp_percent, self.mp_percent, self.last_heal_time,
                        bars_valid=(not self.anomaly.bars_invalid))
                    # 3.5) 无药/持续低血兜底（第八阶段）：默认关闭时整块跳过
                    if self.low_hp.enabled:
                        self._low_hp_step(
                            wall, healed=(self.last_heal_time != prev_heal_time))
                    signature = self.ui_detector.frame_signature(img)
                    self.last_signature = signature

                    # 1) 按间隔推理；跳帧时复用最近一次结果（修复旧版 None bug）
                    did_infer = False
                    if (now - self.last_inference_time) >= float(INFERENCE_INTERVAL):
                        dets = self.detector.detect(
                            img, capture_ts=frame_meta.captured_at,
                            frame_id=frame_meta.frame_id,
                            capture_wall=frame_meta.captured_wall)
                        self.last_frame_dets = dets
                        self.last_inference_time = now
                        self.last_inference_ms = dets.inference_ms
                        did_infer = True
                        if dets.error and (now - self._last_infer_error_log) >= 2.0:
                            self._last_infer_error_log = now
                            logger.warning("YOLO 推理异常（限频 2s）: %s", dets.error)
                    else:
                        # 同一帧被重复使用：复制并标 same_frame，帧号/采集时刻保持原值
                        dets = reuse_detections(self.last_frame_dets)
                    self.last_inference_ms = dets.inference_ms

                    player = self._update_player(img, dets, wall,
                                                 capture_ts=now)

                    # 2) 小地图黄点 → 当前层 key（优先 my，失效自动回退屏幕带号）
                    # 计时段只包住检测本身，耗时写进遥测；tracker 自己不记耗时。
                    mm_t0 = time.perf_counter()
                    self.minimap_state = self.layer.update(img, wall)
                    self._minimap_cost_ms = max(
                        0.0, (time.perf_counter() - mm_t0) * 1000.0)
                    # 喂给取层估计器的必须是“本帧真实检出”的快照：PoseBridge
                    # 会把 point/valid 换成滤波后的预测值，coast 期间 valid 仍为
                    # True，直接拿它当观测会把预测再喂一遍，越滤越自信。
                    minimap_raw = self.minimap_state
                    if self.pose.enabled:
                        # 姿态估计：用每帧预测的 x/y 替换 5 帧中位数；
                        # 时间基准是本次抓帧开始的单调时钟 now，不用帧序号。
                        self.minimap_state = self._apply_pose_estimator(now)
                    feet_y = (player.bottom_center[1]
                              if player is not None else None)
                    if self.pose_est is not None:
                        # 状态估计开：先把本帧真实检出喂进去，再让 FSM 统一取层。
                        # 关（默认）：一个字段都不碰，仍走原 LayerResolver.band。
                        self.pose_est.correct(
                            _pose_observation(minimap_raw, wall))
                        self.layer_band, self.layer_band_source = \
                            self.fsm.band(feet_y)
                    else:
                        self.layer_band, self.layer_band_source = \
                            self.layer.band(feet_y)
                    if self.recorder is not None:
                        self._record_step(player)

                    # 3) 怪物血条（只在推理帧跑 CV）+ 结构化成目标给状态机
                    if did_infer:
                        self._hp_samples = self.hp_detector.detect_batch(
                            img, dets.monsters)
                    self.monster_targets = self.monster_tracker.update(
                        dets.monsters, player, dets.width, wall,
                        None if dets.same_frame else self._hp_samples,
                        obs_ts=getattr(dets, "capture_wall", 0.0) or wall)

                    # 4) 异常监控：HP/MP 连续无效、同画面过久、截图/推理失败
                    events = self.anomaly.update(
                        wall, hp=self.hp_percent, mp=self.mp_percent,
                        signature=signature, capture_ok=True,
                        infer_ok=((not dets.error) if did_infer else True))
                    self._on_anomaly_events(events)

                    # 5) 路人/抢图保护（ignored_players 原先只是计数，这里才真正触发动作）
                    others = self._other_players(dets, player)
                    self.ignored_players = len(others)
                    self.crowd_guard.update(wall, others)
                    if self.crowd_guard.just_triggered:
                        logger.warning("🚶 其他玩家持续 %.0fs，进入 %s 保护",
                                       cfg.CROWD_TRIGGER_SEC,
                                       self.crowd_guard.action)
                    if self.crowd_guard.just_cleared:
                        self._crowd_escalated = False
                        logger.info("✅ 其他玩家已离开，恢复正常挂机")
                    if self.crowd_guard.just_escalated:
                        self._on_crowd_escalation(wall)

                    # 5.4) 阶段 B：刷新点模型喂本帧观测并更新换台预测；
                    # 若紧接着发生换图，_prepare_nav_runtimes 会清空预测。
                    self._update_spawn_runtime(wall, player, dets.width)

                    # 5.5) 第八阶段：过图 → 稳定 → 自动识图热切拓扑
                    self._map_switch_step(wall, signature, img)

                    # 6) 决策/执行：异常或路人保护时抬键暂停，否则交给状态机
                    self.controller.tick(wall)
                    if self.channel_action.active:
                        status = self.channel_action.update(
                            wall, signature,
                            diff=self.anomaly.last_signature_diff)
                        action = self.channel_action.action_text
                        self._pause_keys_released = True
                        self._emit_channel_step(wall, status)
                        if status == "done":
                            logger.info("🚪 换线/回城完成：重置拓扑/寻路并恢复巡逻")
                            self._crowd_escalated = False
                            self.crowd_guard.escalated = False
                            self._reset_after_map_change(wall)
                            self.anomaly.reset_baselines(wall)
                        elif status in ("timeout", "aborted"):
                            logger.error("🚪 换线/回城失败: %s"
                                         "（已停止动作，等待人工确认）",
                                         self.channel_action.last_error)
                            self.fsm.suspend(wall, "换线失败暂停")
                    elif self.player_lost.state == "lost":
                        # 玩家丢失是一等状态：优先于异常/路人保护，恢复后自动回到 combat
                        action = self._player_lost_step(wall)
                    elif self._ui_paused:
                        # webui 暂停是持续状态：每帧重新 suspend，防止下一帧
                        # 又被 FSM 的巡逻分支接管（只在收到 resume 后解除）。
                        action = self.fsm.suspend(wall, "webui 暂停")
                    elif (self.anomaly.paused or self.crowd_guard.pause_requested
                            or self._crowd_escalated):
                        action = self._pause_step(
                            wall, player, others, dets.width)
                    else:
                        self._pause_keys_released = False
                        # 换台/跨平台动作前再显式确认一次：暂停或异常时禁止
                        allow_switch = not (self.anomaly.paused
                                            or self.crowd_guard.pause_requested)
                        mm_valid = bool(self.minimap_state.get("valid"))
                        if self.layer_band is None \
                                and self.layer_band_source == "minimap":
                            # 强制只用小地图但本帧不可信：按接口约定不静默回退
                            # 屏幕带号（那样会用错层继续走位），抬键暂停并告警。
                            action = self._minimap_required_step(wall)
                        else:
                            self._minimap_gap_released = False
                            action = self.fsm.update(
                                player, self.monster_targets, dets.ladders,
                                now=wall, frame_width=dets.width,
                                allow_switch=allow_switch,
                                layer_band=self.layer_band,
                                layer_source=self.layer_band_source,
                                minimap_point=(self.minimap_state.get("point")
                                               if mm_valid else None),
                                minimap_valid=mm_valid,
                                stuck_enabled=allow_switch)
                    self._sync_target_view()
                    self._log_fsm_transitions()
                    target, dist = self.target_detection, self.target_dist
                    self._log_blacklist()
                    self.action_text = action

                    # 收帧：本帧各子系统的按键按“方向键 → 跳跃/技能 → 其他”统一下发，
                    # 同一出口、带 seq，短按对不会被别的键插进来。
                    self.controller.flush_input()
                    decision_ts = time.perf_counter()
                    self.frame_age_text = frame_age_text(dets, decision_ts)
                    # 逐帧年龄（DEBUG 级才落盘；[状态]/[标定]/[诊断] 行始终带它）
                    logger.debug("⌨️ 帧%d %s", frame_meta.frame_id,
                                 self.frame_age_text)

                    # 7) 可视化
                    annotated = self.draw_visualization(
                        img, dets, player, target, dist, action)
                    if self.show_window:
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

                    if now - self.last_status_log >= 5.0:
                        self.last_status_log = now
                        pl = (f"({player.center[0]:.0f},{player.center[1]:.0f})"
                              if player else "None")
                        tg = ((f"{target.name} d={dist:.0f}px")
                              if target is not None and dist is not None
                              else (target.name if target is not None else "None"))
                        lost_text = (
                            "-" if self.player_lost.state in ("ok", "no_player")
                            else "%s/%.1fs" % (
                                self.player_lost.state,
                                self.player_lost.lost_age(wall)))
                        # 心跳单独进 logs/heartbeat.log：事件日志只留状态变化与动作
                        heartbeat("[状态] fps=%.1f 推理=%.1fms 帧=%d 玩家=%s "
                                  "%s 目标=%s 路人=%d 状态=%s 丢失=%s "
                                  "周边怪=%d 平台怪=%d "
                                  "保护=%s 异常=%s 操作=%s | %s | %s",
                                  self.fps, self.last_inference_ms,
                                  self.frame_count, pl,
                                  player_detect_text(dets, self.player_pick),
                                  tg,
                                  self.ignored_players, self.fsm.state,
                                  lost_text,
                                  self.fsm.nearby_count,
                                  self.fsm.platform_alive,
                                  self.crowd_guard.status_text(),
                                  "paused" if self.anomaly.paused else "ok",
                                  action, self.frame_age_text,
                                  self.controller.arbiter.stats_text())
                    self._save_debug_frame(annotated, now)
                    if (now - self._last_calib_log) >= float(
                            cfg.CALIB_LOG_INTERVAL_SEC):
                        self._last_calib_log = now
                        self._log_calibration()
                    if self.diag_mode and (now - self._last_diagnose_log) >= float(
                            cfg.DIAGNOSE_INTERVAL_SEC):
                        self._last_diagnose_log = now
                        self._log_diagnose()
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
            released = self.controller.release_all()
            # 退出最后一帧固定写 estop：页面不会一直停在“运行中”。
            self.running = False
            self._publish_telemetry(time.time(), force=True)
            self._stop_record_inputs()
            if self.recorder is not None and cfg.RECORD_SAVE_ON_EXIT \
                    and not self._record_exported:
                result = self.recorder.export(self.record_path)
                if result["ok"]:
                    self._record_exported = result["path"]
                    logger.info("⏺ %s", result["message"])
                else:
                    logger.error("⏺ 拓扑导出失败: %s", result["message"])
            if self._stop_listener is not None:
                try:
                    self._stop_listener.stop()
                except Exception:                                # noqa: BLE001
                    pass
            if self.show_window:
                try:
                    cv2.destroyAllWindows()
                except Exception:                                # noqa: BLE001
                    pass
            if released:
                logger.info("✅ 已退出；左右/下键已兜底抬起，共处理 %d 帧",
                            self.frame_count)
            else:
                logger.error("⚠️ 已退出，但抬键失败：请手动确认角色没有继续移动/"
                             "没有按着下键（共 %d 帧）", self.frame_count)
            # 退出汇总一行：把本次运行的帧数/耗时/错误/抬键结果固化下来
            log_event(
                "session", result="ok" if released else "fail",
                release_ok=released, backend=self.controller.backend,
                dry=self.dry_run, fsm=self.fsm.state,
                fps=round(float(self.fps), 2),
                infer_ms=round(float(self.last_inference_ms), 2),
                err_cnt=int(self.error_total),
                dur_ms=event_elapsed(self._session_started),
                msg=f"frames={self.frame_count}")
        return True


def main(argv=None):
    # 日志必须是第一行：外置配置摘要、自检、模型加载都要进文件
    _setup_logging()
    try:
        return _main(argv)
    finally:
        shutdown_logging()


def _main(argv=None):
    parser = build_arg_parser()
    # 第二步的数据面开关：路径/频率固定，不新增配置键，只能命令行关闭。
    parser.add_argument("--no-telemetry", action="store_true",
                        help="关闭 logs/telemetry.json 遥测写入（webui 将回 503）")
    parser.add_argument("--trace-nav", default="", metavar="PATH",
                        help="启用导航轨迹录制（等价 NAV_TRACE_PATH=<PATH>）")
    args = parser.parse_args(argv)
    if args.trace_nav:
        # nav_trace 首次调用时才读环境变量，这里设置即可，不需要改它的接口。
        os.environ["NAV_TRACE_PATH"] = os.path.abspath(args.trace_nav)
    if args.debug_save is not None:
        cfg.DEBUG_SAVE_INTERVAL_SEC = max(0.0, float(args.debug_save))
    custom_path = args.custom_config or cfg.CUSTOM_CONFIG_PATH
    report = apply_custom_config(custom_path, strict=False)
    logger.info("⚙️ 外置配置: %s", report_text(report))
    if report["errors"]:
        for line in report["errors"]:
            logger.error("⚙️ 配置错误: %s", line)
        if cfg.CUSTOM_CONFIG_STRICT:
            logger.error("⚙️ CUSTOM_CONFIG_STRICT=True，拒绝启动")
            log_event("preflight", phase="config", result="fail",
                      err="; ".join(report["errors"]))
            return 2
    if args.calib_image:
        # 离线标定：只跑小地图黄点 + 怪物血条检测并导图，不启动游戏循环
        box = parse_calib_box(args.calib_box)
        result = calib_image(args.calib_image, box)
        if result["status"] != "ok":
            print(f"❌ 标定失败[{result['status']}]: {result['message']}")
            return 2
        print(f"✅ {result['message']}")
        return 0

    # 启动前静态自检：日志已就绪、app 还没构造，此时拦住最省事
    # --diagnose/--record-topology 在 app 内强制 dry-run，按同一口径检查后端
    preflight_dry = bool(args.dry_run or args.diagnose or args.record_topology)
    static_report = preflight.static(
        config_report=report, dry_run=preflight_dry)
    for line in static_report.lines():
        if line.startswith(preflight.LEVEL_FAIL):
            logger.error("🧪 启动自检 %s", line)
        elif line.startswith(preflight.LEVEL_WARN):
            logger.warning("🧪 启动自检 %s", line)
        else:
            logger.info("🧪 启动自检 %s", line)
    log_event("preflight", phase="static", result=static_report.status.lower(),
              err="; ".join(static_report.fail_lines()) or None,
              msg=f"checks={len(static_report.checks)} "
                  f"skip={bool(args.skip_preflight)}")
    gate = preflight.outcome(static_report, skip=args.skip_preflight)
    if gate["blocked"]:
        logger.error("⛔ 启动自检未通过（%d 项 FAIL）：按上面的修复建议改完再启动；"
                     "排障时可显式加 --skip-preflight",
                     len(gate["fail_lines"]))
        return 3
    if args.skip_preflight:
        # 跳过不等于通过：逐条把 FAIL 原文再打一遍，不能静默
        for line in gate["fail_lines"]:
            logger.error("⛔ 已跳过自检，但这条 FAIL 仍然存在：%s", line)
        log_event("preflight_skipped", result="skip",
                  err="; ".join(gate["fail_lines"]) or None,
                  msg="--skip-preflight")

    app = AutoMapleStory(dry_run=args.dry_run,
                         record_path=args.record_topology,
                         diagnose=args.diagnose,
                         skip_preflight=bool(args.skip_preflight),
                         enable_telemetry=not bool(args.no_telemetry))
    if args.no_window:
        app.show_window = False
    return 0 if app.run() else 3


if __name__ == "__main__":
    sys.exit(main())
