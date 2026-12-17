"""
检测器模块：封装 YOLO 模型，输出结构化的玩家/怪物检测结果。

关键改动（2026-12-09）：
  · 类别按模型自带的 names 解析，不再盲目信任硬编码 ID；
  · Player 与 Monster 分开输出，怪物列表永远不含玩家；
  · Ladder 单独输出到 frame.ladders（巡逻换层用），不混进 monsters；
  · 多 Player 时按“画面锚点 + 上一帧位置”选出自己的角色，避免把路人当本体；
  · 输出框底边（脚底）坐标，供同层判断使用；
  · 推理异常只记日志并返回空结果，不把主循环打崩。

通用类别映射（2026-12-16 第一步）：
  · 类别名不再依赖 Ground/Ladder/Mushroom/Pig/Player/Slime/Snail/Stump 这 8 个
    固定英文名，换一份训练集导出的 pt/onnx 不用改代码。名字表来源优先级：
      模型元数据 names > 模型同目录 classes.txt > 模型同目录 data.yaml
      > 旧 8 类兜底 ID；
    语义分组（谁是主角/路人/忽略/怪物/梯子）的优先级：
      配置显式类名列表 > 模型元数据内置别名 > 旧兜底 ID；
  · 解析出 player_ids / other_player_ids / monster_ids / ignored_ids / ladder_ids，
    怪物支持 "*" 通配（除主角/路人/忽略/梯子外全部算怪）；
  · 模型里没有 Ladder 类是正常状态：ladder_ids 为空，不抛异常也不打 ERROR；
  · Detection 增加 class_name，FrameDetections 增加 other_players。

第二步（2026-12-16）：
  · Ground 依赖彻底拆掉：地面不再参与任何决策——平台边界/站立高度/巡逻折返/
    本层判定全部由 MinimapTracker + map_topology 驱动，模型没有 Ground 类正常；
  · Ladder 帧结果只保留给可视化与诊断：换层入口只走拓扑 ladder 边的 x 坐标，
    frame.ladders 为空不会让爬梯/换台报错；
  · legacy 兜底（模型无可用类名）同时又开了怪物通配时，把 id 0（旧 Ground）
    自动排除出 monster_ids 并只提示一次——通配分支认不出地面框，必须兜底。
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from dataclasses import dataclass, field, replace
from typing import Optional

import numpy as np

# ultralytics/torch 是重型可选依赖：离线自检注入假模型时不加载真实权重，
# 不应该因为环境没装 ultralytics 就连模块导入都失败。真正构造检测器时再报错。
try:
    from ultralytics import YOLO
except Exception:                                                # noqa: BLE001
    YOLO = None

from . import config as cfg
from .config import (
    CONF_THRESHOLD, DEVICE, IMGSZ, IOU_THRESHOLD, MAX_DET,
    MONSTER_CONF_THRESHOLD, PLAYER_ANCHOR_RADIUS, PLAYER_ANCHOR_X,
    PLAYER_ANCHOR_Y, PLAYER_CONF_THRESHOLD, PLAYER_TRACK_MAX_DIST, USE_HALF,
)

logger = logging.getLogger("auto-maple.detector")

# 旧 8 类兜底表：只在模型与 classes.txt/data.yaml 都没有可用类名时用来“显示”。
# 语义（谁是主角/怪/梯子）仍由 config 的 CLASS_PLAYER/CLASS_MONSTER/CLASS_LADDER
# 兜底 ID 决定，这里只是让日志和 Detection.class_name 可读。
LEGACY_CLASS_NAMES = {
    0: "Ground", 1: "Ladder", 2: "Mushroom", 3: "Pig",
    4: "Player", 5: "Slime", 6: "Snail", 7: "Stump",
}
# 模型元数据里代表“自己”的内置别名：只有配置没命中时才会用到。
# 为什么要内置：中文训练集常把类名直接叫「主角色」，若只认英文 Player，
# 换模型就必须改代码，违背“换训练集不改代码”的目标。
PLAYER_NAME_ALIASES = ("player", "self", "主角", "主角色", "玩家", "自己")
# 梯子/绳子的内置别名：漏认会把梯子通配进怪物列表，被当成攻击目标。
LADDER_NAME_ALIASES = ("ladder", "rope", "梯子", "绳梯", "绳子", "绳", "梯")
# onnx 丢 metadata 时 ultralytics 会造 class0/class1… 这类占位名，视为“没名字”。
_PLACEHOLDER_RE = re.compile(r"^class\d+$", re.IGNORECASE)
# 旧 8 类兜底表里 id 0 是 Ground（地面/平台框）。第二步起地面、平台边界与站立
# 高度全部由小地图 + 拓扑决定，地面框对下游没有任何用途；但“legacy 兜底 + 怪物
# 通配”的组合下 _parse 的通配分支认不出它是地面，会把它当怪去追、还会算进本层
# 怪数与群攻阈值。这个 ID 只用于兜底自保，不是重新引入类别硬编码。
LEGACY_GROUND_ID = 0


def normalize_names(names):
    """把 names 统一成 {int: str}；支持 dict 与 list/tuple 两种写法。"""
    if isinstance(names, dict):
        items = names.items()
    elif isinstance(names, (list, tuple)):
        items = enumerate(names)
    else:
        return {}
    out = {}
    for key, value in items:
        try:
            index = int(key)
        except (TypeError, ValueError):
            continue
        text = str(value).strip()
        if text:
            out[index] = text
    return out


def is_placeholder_name(name):
    """class0 / class1 … 这类占位名不算可用类名。"""
    return bool(_PLACEHOLDER_RE.match(str(name).strip()))


def usable_names(names):
    """过滤占位名后的 id→类名表；全是占位名时返回空 dict。"""
    return {index: text for index, text in normalize_names(names).items()
            if not is_placeholder_name(text)}


def read_classes_txt(path):
    """读模型同目录 classes.txt：一行一类，UTF-8（允许中文与 BOM）。

    行号即类别 ID，空行只跳过、不重排：中间空一行若把后面全部前移，
    所有 ID 都会错位，比“少一个类名”更难排查。
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    names = {index: text.strip() for index, text in enumerate(lines)
             if text.strip() and not text.strip().startswith("#")}
    return names or None


def parse_data_yaml_names_text(text):
    """无 PyYAML 时解析 data.yaml 的 names 段（list / dict 两种写法）。

    只认 names 这一段，其余键（path/train/val）忽略；缩进退回到 names 同级即停，
    避免把后面的别的键当成类名。
    """
    lines = str(text or "").splitlines()
    start = None
    inline = ""
    for index, raw in enumerate(lines):
        if re.match(r"^\s*names\s*:", raw):
            start = index
            inline = raw.split(":", 1)[1]
            break
    if start is None:
        return {}
    inline = inline.split("#", 1)[0].strip()
    if inline:
        if inline.startswith("[") and inline.endswith("]"):
            parts = [part.strip().strip("'\"") for part in inline[1:-1].split(",")]
            return {index: part for index, part in enumerate(
                part for part in parts if part)}
        return {}
    base_indent = len(lines[start]) - len(lines[start].lstrip())
    listed, mapped = [], {}
    for raw in lines[start + 1:]:
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent <= base_indent:
            break
        body = raw.strip().split(" #", 1)[0].strip()
        if body.startswith("-"):
            listed.append(body[1:].strip().strip("'\""))
            continue
        match = re.match(r"^([^:]+):\s*(.+)$", body)
        if not match:
            return {}
        try:
            key = int(match.group(1).strip().strip("'\""))
        except ValueError:
            return {}
        mapped[key] = match.group(2).strip().strip("'\"")
    if mapped:
        return mapped
    return {index: text for index, text in enumerate(listed) if text}


def read_data_yaml_names(path):
    """读模型同目录 data.yaml 的 names；有 PyYAML 就交给它，没有就走最小解析。"""
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            text = handle.read()
    except OSError:
        return None
    try:
        import yaml
    except Exception:                                            # noqa: BLE001
        yaml = None
    if yaml is not None:
        try:
            data = yaml.safe_load(text)
        except Exception:                                        # noqa: BLE001
            data = None
        if isinstance(data, dict):
            names = usable_names(data.get("names"))
            if names:
                return names
    names = usable_names(parse_data_yaml_names_text(text))
    return names or None


def resolve_name_table(model_names=None, model_path=""):
    """按优先级确定 id→类名表，返回 (names, source)。

    优先级：模型元数据 names > classes.txt > data.yaml > 旧 8 类兜底（返回空表）。
    “配置里的显式类名列表”不参与名字表，它是语义覆盖，见 resolve_roles()。
    source 取值：model / classes.txt / data.yaml / legacy。
    """
    names = usable_names(model_names)
    if names:
        return names, "model"
    text = str(model_path or "").strip()
    directory = os.path.dirname(os.path.abspath(text)) if text else ""
    if directory:
        names = read_classes_txt(os.path.join(directory, "classes.txt"))
        if names:
            return names, "classes.txt"
        names = read_data_yaml_names(os.path.join(directory, "data.yaml"))
        if names:
            return names, "data.yaml"
    return {}, "legacy"


def _class_name_list(value):
    """把配置值统一成类名列表；返回 None 表示“通配”。

    支持 None、字符串 "*"、逗号分隔字符串与 list/tuple：
    YAML 里写 "*" 和写 [类名, ...] 都要能用，不能因为类型不同就静默失效。
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text in ("", "*"):
            return None
        return [part.strip() for part in text.split(",") if part.strip()]
    try:
        items = [str(item).strip() for item in value]
    except TypeError:
        return None
    return [item for item in items if item]


def resolve_roles(name_by_id, player_names=None, other_player_names=None,
                  ignored_names=None, monster_names=None, ladder_names=None):
    """把 id→类名表分组成五组 ID：主角 / 路人 / 忽略 / 怪物 / 梯子。

    name_by_id 为空（模型没有任何可用类名）时走旧 8 类兜底 ID；兜底态无法枚举
    通配全集，怪物直接用 CLASS_MONSTER。
    默认参数在调用时读 config 的运行时值（不是 import 常量）：外置
    config_custom.yaml 是在 detector 导入之后才 apply 的，写死会吞掉 YAML 覆盖。
    返回 dict：player_ids / other_player_ids / monster_ids / ignored_ids /
              ladder_ids / wildcard / player_source（config|alias|legacy）。
    """
    if player_names is None:
        player_names = getattr(cfg, "PLAYER_CLASS_NAMES", ["Player"])
    if other_player_names is None:
        other_player_names = getattr(cfg, "OTHER_PLAYER_CLASS_NAMES", [])
    if ignored_names is None:
        ignored_names = getattr(cfg, "IGNORED_CLASS_NAMES", [])
    if monster_names is None:
        monster_names = getattr(cfg, "MONSTER_CLASS_NAMES", "*")
    if ladder_names is None:
        ladder_names = ((getattr(cfg, "CLASS_LADDER_NAME", "Ladder"),)
                        + LADDER_NAME_ALIASES)

    def ids_for(wanted):
        wanted_set = {str(x).strip().lower() for x in (wanted or [])
                      if str(x).strip()}
        return {index for index, name in name_by_id.items()
                if str(name).strip().lower() in wanted_set}

    monster_list = _class_name_list(monster_names)
    wildcard = monster_list is None

    if not name_by_id:
        return {
            "player_ids": {int(cfg.CLASS_PLAYER)},
            "other_player_ids": set(),
            "monster_ids": {int(x) for x in cfg.CLASS_MONSTER},
            "ignored_ids": set(),
            "ladder_ids": {int(cfg.CLASS_LADDER)},
            "wildcard": wildcard,
            "player_source": "legacy",
        }

    player_ids = ids_for(_class_name_list(player_names))
    player_source = "config" if player_ids else ""
    if not player_ids:
        # 兼容旧键：CLASS_PLAYER_NAME 也算“配置级别名”，
        # 只改过它的老配置不该因为新键默认值而失效
        player_ids = ids_for((getattr(cfg, "CLASS_PLAYER_NAME", ""),))
        player_source = "config" if player_ids else ""
    if not player_ids:
        # 配置没命中（常见于换成中文训练集）：再按模型元数据的内置别名认一次，
        # 认不出来才留空，由 preflight 报 FAIL 说明怎么配。
        player_ids = ids_for(PLAYER_NAME_ALIASES)
        player_source = "alias" if player_ids else ""
    other_player_ids = ids_for(_class_name_list(other_player_names)) - player_ids
    ignored_ids = (ids_for(_class_name_list(ignored_names))
                   - player_ids - other_player_ids)
    ladder_ids = (ids_for(_class_name_list(ladder_names))
                  - player_ids - other_player_ids - ignored_ids)
    if wildcard:
        monster_ids = (set(name_by_id) - player_ids - other_player_ids
                       - ignored_ids - ladder_ids)
    else:
        monster_ids = (ids_for(monster_list) - player_ids - other_player_ids
                       - ignored_ids - ladder_ids)
    return {
        "player_ids": player_ids,
        "other_player_ids": other_player_ids,
        "monster_ids": monster_ids,
        "ignored_ids": ignored_ids,
        "ladder_ids": ladder_ids,
        "wildcard": wildcard,
        "player_source": player_source,
    }


def resolve_class_ids(names, wanted, fallback=()):
    """按模型 names 解析类别 ID；names 里没有时才用兜底 ID。

    抽成独立函数是为了能离线单测（不需要真的加载模型）。
    保留给旧调用与自检；新代码请用 resolve_roles()（带主角/路人/忽略/通配语义）。
    """
    wanted = {str(x).strip().lower() for x in wanted}
    try:
        ids = {int(k) for k, v in (names or {}).items()
               if str(v).strip().lower() in wanted}
    except Exception:                                            # noqa: BLE001
        ids = set()
    return ids or {int(x) for x in fallback}


@dataclass
class Detection:
    x1: float
    y1: float
    x2: float
    y2: float
    conf: float
    cls_id: int
    name: str
    # 解析出的类名：来源可能是模型 names / classes.txt / data.yaml / 旧兜底标签；
    # 没有任何可用名字时等于 str(cls_id)。下游按语义分组用 ID，展示用这个。
    class_name: str = ""
    # 第三阶段：由 monster_state / hp_bar_detector 填充的结构化字段。
    # 默认值保证 detector._parse 与旧调用不需要改。
    track_id: int = 0             # 跨帧稳定 id（0=尚未分配）
    platform_id: int = 0          # 屏幕空间平台带号（见 config.PLATFORM_BAND_PX）
    has_hp_bar: bool = False      # 本帧是否检测到怪物血条
    hp_ratio: Optional[float] = None  # 剩余比例；None=没测出来（不是满血）
    is_dying: bool = False        # 残血将死（选择/统计时剔除）

    @property
    def width(self):
        return max(0.0, self.x2 - self.x1)

    @property
    def height(self):
        return max(0.0, self.y2 - self.y1)

    @property
    def area(self):
        return self.width * self.height

    @property
    def center(self):
        return ((self.x1 + self.x2) / 2.0, (self.y1 + self.y2) / 2.0)

    @property
    def pos(self):
        """结构化目标里的 pos 字段（等价 center）。"""
        return self.center

    @property
    def bottom_center(self):
        """脚底中心：比框中心更适合判断是否在同一平台。"""
        return ((self.x1 + self.x2) / 2.0, self.y2)

    def iou(self, other):
        ix1 = max(self.x1, other.x1)
        iy1 = max(self.y1, other.y1)
        ix2 = min(self.x2, other.x2)
        iy2 = min(self.y2, other.y2)
        iw = max(0.0, ix2 - ix1)
        ih = max(0.0, iy2 - iy1)
        inter = iw * ih
        union = self.area + other.area - inter
        return inter / union if union > 0 else 0.0


@dataclass
class FrameDetections:
    detections: list = field(default_factory=list)
    players: list = field(default_factory=list)
    monsters: list = field(default_factory=list)
    ladders: list = field(default_factory=list)
    # 路人：OTHER_PLAYER_CLASS_NAMES 命中的框。与 players 分开，避免把路人
    # 当成本体候选；为空时 CrowdGuard 退回“players 除自己之外”的旧语义。
    other_players: list = field(default_factory=list)
    width: int = 0
    height: int = 0
    inference_ms: float = 0.0
    error: str = ""
    # P0-2 感知分级：原始阈值以上（player_raw）与过 PLAYER_CONF_THRESHOLD 后
    # 保留（player_kept）。两者不等说明是“置信度过滤”问题；相等但
    # select_player 仍返回 None 才是“选点/锚点”问题。
    player_raw: int = 0
    player_kept: int = 0
    # 逐帧采集元数据：帧号 + 采集时刻（单调 perf_counter）+ 墙钟 + 检测完成时刻。
    # 这些字段由 detect() 的包装层写入，随 FrameDetections 一路传给下游滤波。
    frame_id: int = 0
    capture_ts: float = 0.0
    capture_wall: float = 0.0
    detect_ts: float = 0.0
    # 沿用帧标记：True 表示这不是新采集的观测（推理节流复用上一帧结果），
    # 下游禁止把它当新观测参与速度/丢失计时。
    same_frame: bool = False
    reuse_count: int = 0

    def __bool__(self):
        return bool(self.detections or self.players or self.monsters
                    or self.ladders or self.other_players)

    def player(self):
        return self.players[0] if self.players else None

    @property
    def player_dropped(self):
        """被 PLAYER_CONF_THRESHOLD 丢掉的 Player 框数量。"""
        return max(0, int(self.player_raw) - int(self.player_kept))

    def capture_age_ms(self, now):
        """采集→现在 的年龄（ms）；没有采集时刻返回 0。"""
        if not self.capture_ts:
            return 0.0
        return max(0.0, (float(now) - float(self.capture_ts)) * 1000.0)

    def detect_age_ms(self, now):
        """检测完成→现在 的年龄（ms）。"""
        if not self.detect_ts:
            return 0.0
        return max(0.0, (float(now) - float(self.detect_ts)) * 1000.0)


def reuse_detections(frame):
    """沿用上一帧检测结果：复制一份并标 same_frame（原对象保持不变）。

    帧号与采集时刻保持原值：下游据此知道“最新一次真实观测是什么时候”，
    不能把复用帧当成新观测。
    """
    if frame is None:
        return FrameDetections(same_frame=True, error="no_frame")
    return replace(frame, same_frame=True,
                   reuse_count=int(getattr(frame, "reuse_count", 0) or 0) + 1)


class YoloDetector:
    """YOLO 目标检测器（pt 与 onnx 统一走 YOLO(path)，不按后缀分支）。"""

    def __init__(self, model_path, model=None):
        # model 只给离线自检注入假模型用；生产路径永远 YOLO(model_path)，
        # 由 ultralytics 自己按后缀选后端（按后缀写分支会把 onnx 挡在门外）。
        self.model_path = str(model_path or "")
        if model is None and YOLO is None:
            raise RuntimeError(
                "缺少依赖 ultralytics（含 torch）：请先安装 requirements.txt；"
                "只跑离线自检时可注入假模型，不需要真实 YOLO")
        self.model = model if model is not None else YOLO(model_path)
        raw_names = getattr(self.model, "names", {}) or {}
        name_by_id, source = resolve_name_table(raw_names, self.model_path)
        self.class_name_source = source

        self.names = dict(name_by_id)          # 兜底态为空：真实模型没有可用名字
        self._name_by_id = (dict(name_by_id) if name_by_id
                            else dict(LEGACY_CLASS_NAMES))
        self._id_by_name = {str(v).strip().lower(): int(k)
                            for k, v in name_by_id.items()}

        roles = resolve_roles(name_by_id)
        self.player_ids = set(roles["player_ids"])
        self.other_player_ids = set(roles["other_player_ids"])
        self.monster_ids = set(roles["monster_ids"])
        self.ignored_ids = set(roles["ignored_ids"])
        # 空集是正常状态：模型没有梯子类时爬梯/换台不可用，但打怪照旧
        self.ladder_ids = set(roles["ladder_ids"])
        self.wildcard_monsters = bool(roles["wildcard"])
        self.player_name_source = roles["player_source"]
        # legacy 兜底 + 通配的自保：此时模型没有任何类名，通配分支无法判断
        # “这个框其实是地面”，只能靠旧 8 类的约定把 id 0 挡在怪物集合之外。
        # 正常模型（有类名）永远走不到这里，这条自保不会误伤真实怪物类。
        self.excluded_monster_ids = set()
        if self.class_name_source == "legacy" and self.wildcard_monsters:
            self.monster_ids.discard(LEGACY_GROUND_ID)
            self.excluded_monster_ids = {LEGACY_GROUND_ID}

        # classes= 过滤只放行会参与下游决策的类别：忽略类与未定义类不送。
        # 梯子留在过滤里只为了可视化/诊断还能画出梯子框；换层决策从第二步起
        # 只走拓扑 ladder 边的 x，frame.ladders 为空不会让爬梯/换台失效。
        allowed = (self.player_ids | self.other_player_ids
                   | self.monster_ids | self.ladder_ids)
        self.class_filter = sorted(allowed) if allowed else None
        self.last_frame = FrameDetections()
        self._log_resolution()

    def _log_resolution(self):
        """加载时一次说清：用了哪一来源、解析出多少类、各组 ID 是多少。"""
        label = {"model": "模型元数据", "classes.txt": "classes.txt",
                 "data.yaml": "data.yaml", "legacy": "旧 8 类兜底"}.get(
                     self.class_name_source, self.class_name_source)
        logger.info(
            "类别解析：来源=%s（%d 类），主角=%s（依据=%s），路人=%s，"
            "怪物=%s%s，忽略=%s，梯子=%s，推理过滤=%s",
            label, len(self.names), sorted(self.player_ids),
            self.player_name_source or "-", sorted(self.other_player_ids),
            sorted(self.monster_ids), "（通配 *）" if self.wildcard_monsters else "",
            sorted(self.ignored_ids), sorted(self.ladder_ids),
            self.class_filter)
        if self.class_name_source == "legacy":
            logger.warning(
                "模型没有可用类名（names 为空或只有 class0.. 占位名），已改用旧 8 类"
                "兜底 ID：主角=%s 怪物=%s 梯子=%s。这类模型只能靠模型同目录的 classes.txt / "
                "data.yaml 提供类名：没有名字表时 PLAYER_CLASS_NAMES / MONSTER_CLASS_NAMES "
                "也映射不到 ID；只有认出主角/怪时这两个键才用得上。",
                sorted(self.player_ids), sorted(self.monster_ids), sorted(self.ladder_ids))
        if not self.ladder_ids:
            # 只是提示级别：模型没有梯子类不是错误，不能因此降级或拒绝启动
            logger.info("模型里没有梯子类（ladder_ids 为空，属正常状态）：换层入口"
                        "只走拓扑 ladder 边的 x，梯子类只用于画面可视化/诊断")
        if (self.class_name_source == "legacy"
                and getattr(self, "wildcard_monsters", False)):
            # 只在构造时打一次：这是兜底路径的自保，不是每帧告警
            logger.info(
                "旧 8 类兜底 + 通配：已把 id %d（旧 Ground 地面）排除出怪物集合；"
                "地面/平台边界由小地图 + 拓扑决定，地面框不参与选怪与本层计数",
                LEGACY_GROUND_ID)

    # ── 预热 ────────────────────────────────────────────────────────
    def warmup(self):
        """用空白图跑一次，避免第一帧把模型初始化/编译时间算进实时循环。"""
        try:
            dummy = np.zeros((int(IMGSZ), int(IMGSZ), 3), dtype=np.uint8)
            kwargs = {"conf": 0.9, "imgsz": int(IMGSZ), "verbose": False,
                      "max_det": 1}
            if self.class_filter:
                kwargs["classes"] = self.class_filter
            t0 = time.perf_counter()
            self.model(dummy, **kwargs)
            return (time.perf_counter() - t0) * 1000.0
        except Exception:                                        # noqa: BLE001
            return -1.0

    # ── 对外的主入口 ─────────────────────────────────────────────────
    def detect(self, img, roi=None, conf=None, player_conf=None,
               capture_ts=None, frame_id=0, capture_wall=0.0):
        """返回 FrameDetections，并把本帧的采集元数据一并带上。

        capture_ts 必须是抓帧处取的单调时钟（perf_counter），不能传处理时刻；
        frame_id 由抓帧方递增分配，用于识别“同一帧被重复使用”。
        """
        frame = self._detect(img, roi=roi, conf=conf, player_conf=player_conf)
        frame.capture_ts = float(capture_ts or 0.0)
        frame.capture_wall = float(capture_wall or 0.0)
        frame.frame_id = int(frame_id or 0)
        frame.detect_ts = time.perf_counter()
        frame.same_frame = False
        return frame

    def _detect(self, img, roi=None, conf=None, player_conf=None):
        """返回 FrameDetections（不是原始 results）。

        roi=(x, y, w, h) 时只在该区域推理并把框坐标映射回整帧，供玩家丢失后的
        局部重试使用；conf 可临时调低推理阈值，player_conf 控制 Player 保留阈值
        （默认 PLAYER_CONF_THRESHOLD，局部重试传 ≤0.12）。
        """
        t0 = time.perf_counter()
        if img is None or getattr(img, "size", 0) == 0:
            return FrameDetections(error="empty image")
        work = img
        offset = (0, 0)
        if roi is not None:
            roi_box = self._clip_roi(roi, img.shape[1], img.shape[0])
            if roi_box is None:
                return FrameDetections(
                    width=img.shape[1], height=img.shape[0],
                    error="invalid roi %r" % (roi,))
            x, y, w, h = roi_box
            work = img[y:y + h, x:x + w]
            offset = (x, y)
        base_conf = min(float(CONF_THRESHOLD),
                        float(PLAYER_CONF_THRESHOLD),
                        float(MONSTER_CONF_THRESHOLD))
        if conf is not None:
            base_conf = min(base_conf, float(conf))
        kwargs = {
            "conf": base_conf,
            "iou": float(IOU_THRESHOLD),
            "imgsz": int(IMGSZ),
            "max_det": int(MAX_DET),
            "verbose": False,
        }
        if self.class_filter:
            kwargs["classes"] = self.class_filter
        if DEVICE:
            kwargs["device"] = DEVICE
        if USE_HALF:
            kwargs["half"] = True
        try:
            results = self.model(work, **kwargs)
        except Exception as e:                                  # noqa: BLE001
            self.last_frame = FrameDetections(
                width=img.shape[1], height=img.shape[0],
                inference_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"{type(e).__name__}: {e}")
            return self.last_frame

        frame = self._parse(results, work.shape[1], work.shape[0],
                            player_threshold=player_conf)
        if offset != (0, 0):
            # 局部 ROI 推理：框坐标加回偏移，宽高恢复为整帧，下游无需感知 ROI
            ox, oy = offset
            for det in frame.detections:
                det.x1 += ox
                det.x2 += ox
                det.y1 += oy
                det.y2 += oy
        frame.width, frame.height = img.shape[1], img.shape[0]
        frame.inference_ms = (time.perf_counter() - t0) * 1000.0
        self.last_frame = frame
        return frame

    @staticmethod
    def _clip_roi(roi, width, height):
        """把 ROI 裁到画面内；非法/空区域返回 None。"""
        try:
            x, y, w, h = [int(round(float(v))) for v in roi]
        except Exception:                                        # noqa: BLE001
            return None
        x = max(0, min(x, max(0, width - 1)))
        y = max(0, min(y, max(0, height - 1)))
        w = min(w, width - x)
        h = min(h, height - y)
        if w <= 0 or h <= 0:
            return None
        return (x, y, w, h)

    def _parse(self, results, width, height, player_threshold=None):
        dets, players, monsters, ladders, others = [], [], [], [], []
        player_min = float(PLAYER_CONF_THRESHOLD if player_threshold is None
                           else player_threshold)
        # 自检里用 __new__ 构造的假 detector 只有这三个字段，其余取默认值
        player_ids = getattr(self, "player_ids", set())
        monster_ids = getattr(self, "monster_ids", set())
        ladder_ids = getattr(self, "ladder_ids", set())
        other_ids = getattr(self, "other_player_ids", set())
        ignored_ids = getattr(self, "ignored_ids", set())
        # legacy 兜底 + 通配时的自保集合（正常模型为空）：旧 Ground 框不进任何分组
        excluded_ids = getattr(self, "excluded_monster_ids", set()) or set()
        name_by_id = getattr(self, "_name_by_id", {})
        wildcard = bool(getattr(self, "wildcard_monsters", False))
        player_raw = 0
        try:
            boxes = results[0].boxes if results else None
        except Exception:
            boxes = None
        if boxes is None:
            return FrameDetections(width=width, height=height)
        for box in boxes:
            try:
                cls_id = int(box.cls[0])
                conf = float(box.conf[0])
                x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
            except Exception:
                continue
            if cls_id in ignored_ids:
                # 宠物/掉落物等负样本：连 detections 都不进，避免下游误用
                continue
            if cls_id in excluded_ids:
                # 兜底态的通配会把地面框当怪：这里直接丢掉，连 detections 也不进
                continue
            name = name_by_id.get(cls_id, str(cls_id))
            det = Detection(x1, y1, x2, y2, conf, cls_id, name,
                            class_name=name)
            dets.append(det)
            if cls_id in player_ids:
                # 原始阈值以上先记一笔，再看是否过玩家阈值：
                # raw 与 kept 分开统计，日志才能分辨“召回不足”还是“过滤太狠”
                player_raw += 1
                if conf >= player_min:
                    players.append(det)
            elif cls_id in other_ids:
                # 路人单列：不参与选“我”，供 CrowdGuard 用（阈值同玩家）
                if conf >= player_min:
                    others.append(det)
            elif cls_id in ladder_ids:
                # 梯子只是“可交互地形”，绝不进 monsters，否则会被当攻击目标
                if conf >= float(CONF_THRESHOLD):
                    ladders.append(det)
            elif cls_id in monster_ids or wildcard:
                # 通配时未在名字表里的类别也按怪物处理：模型元数据缺失时
                # 不会因为“枚举不到”把怪漏掉
                if conf >= float(MONSTER_CONF_THRESHOLD):
                    monsters.append(det)
        return FrameDetections(detections=dets, players=players,
                               monsters=monsters, ladders=ladders,
                               other_players=others,
                               width=width, height=height,
                               player_raw=player_raw,
                               player_kept=len(players))

    # ── 玩家选择（自己的角色）──────────────────────────────────────
    def select_player(self, frame, last_player=None):
        """从所有 Player 里选“我”。

        优先级：
          1. 上一帧本体附近（PLAYER_TRACK_MAX_DIST 内）→ 连续跟踪；
          2. 画面锚点附近（自己的角色通常在中下方）→ 最接近锚点的；
          3. 都没有则返回 None（宁可不打，也不要把路人当自己）。
        """
        if not frame or not frame.players:
            return None
        w = max(1, int(frame.width))
        h = max(1, int(frame.height))
        ax, ay = float(PLAYER_ANCHOR_X) * w, float(PLAYER_ANCHOR_Y) * h
        last_c = last_player.center if last_player is not None else None

        def _pick(pool, ref, max_dist):
            best, best_score = None, float("inf")
            for p in pool:
                cx, cy = p.center
                d = math.hypot(cx - ref[0], cy - ref[1])
                if d > float(max_dist):
                    continue
                score = d / max(1.0, float(max_dist)) - 0.05 * float(p.conf)
                if score < best_score:
                    best, best_score = p, score
            return best

        # 1) 先按上一帧位置连续跟踪（自己的角色通常不会瞬移）
        if last_c is not None:
            p = _pick(frame.players, last_c, PLAYER_TRACK_MAX_DIST)
            if p is not None:
                return p
        # 2) 跟踪丢失（跳跃/瞬移/遮挡）→ 回退到画面锚点，而不是直接放弃
        return _pick(frame.players, (ax, ay), PLAYER_ANCHOR_RADIUS)

    # ── 兼容旧调用 ──────────────────────────────────────────────────
    def find_player(self, results):
        if isinstance(results, FrameDetections):
            p = self.select_player(results)
            return p.center if p else None
        if not results:
            return None
        frame = self._parse(results, 1, 1)
        p = self.select_player(frame)
        return p.center if p else None

    def find_monsters(self, results):
        if isinstance(results, FrameDetections):
            return [m.center for m in results.monsters]
        if not results:
            return []
        frame = self._parse(results, 1, 1)
        return [m.center for m in frame.monsters]
