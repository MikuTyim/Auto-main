"""多图拓扑目录管理（第七阶段）+ 过图自动识图热切（第八阶段）。

第七阶段：地图名只是拓扑索引键
  · 启动时加载 cfg.MAP_TOPOLOGY_NAME 指向的拓扑（为空则用 MAP_TOPOLOGY /
    MAP_TOPOLOGY_PATH 的原有逻辑）；
  · 运行中用热键（默认 F5 重载、F6 切下一张）或外部信号切换索引；
  · 目录里每个 *.json 的文件名（stem）就是地图名。

第八阶段：过图后自动认地图
  · 过图判定复用帧签名（UIDetector.frame_signature + line_switch.signature_diff）：
    签名差 >= cfg.MAP_CHANGE_MIN_DIFF 记一次“过图”，随后相邻帧差连续低于
    cfg.MAP_STABLE_DIFF 并保持 cfg.MAP_STABLE_SEC 才算“过图完成”；
  · 识图只做小地图指纹：MINIMAP_ROI → cfg.MAP_FP_SIZE 小灰度图 → 水平差分
    感知哈希 + 块灰度均值。不引 torch/OCR 依赖，指纹库是普通 JSON；
  · 指纹库 = 拓扑目录下的 <地图名>.fp.json（用 tools/collect_map_fingerprint.py
    采集）。目录不存在/为空/JSON 损坏一律安全失效，只记警告；
  · 地图名 OCR 兜底：cfg.MAP_OCR_ENABLED / 控制台开关开启且注入回调时，指纹
    未命中再用 OCR 识别小地图标题，并按索引键 / 拓扑 map_name / 地图库 mapName
    解析到拓扑索引；未启用或未注入回调时直接跳过。

为什么指纹不放在每帧主循环：块中位数降采样是纯 Python 遍历（约 6 万像素），
只在“过图稳定后”触发一次，没必要也不应该每帧跑。

规划层状态（第一步）：每张图的禁用边存在拓扑 JSON 同目录的 nav_state.json，
由 map_topology.NavStateFile 读完挂到 MapTopology 上；本模块只保证扫描目录时
不把 nav_state.json 当成一张地图（否则 F6 会轮到它并报“没有 platforms”）。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

from . import config as cfg
from .line_switch import signature_diff
from .map_topology import (
    MapTopology, load_topology, nav_state_path, parse_topology,
)
from .minimap_tracker import minimap_roi_points

FINGERPRINT_SUFFIX = ".fp.json"
FINGERPRINT_VERSION = 1


def _normalize_ocr_text(text):
    """OCR 文本归一化：只保留文字/数字并转小写，忽略空格与标点。"""
    return "".join(ch.lower() for ch in str(text or "") if ch.isalnum())


# ── 小地图指纹 ──────────────────────────────────────────────────────
def _pixel_gray(pix):
    """BGR/BGRA/灰度像素 → 灰度值；解析不了返回 None。

    同时兼容 numpy 数组、list/tuple 和标量：numpy 标量没有 len()，
    会走 float(pix) 分支，所以灰度图与彩色图都能用同一套代码。
    """
    try:
        channels = len(pix)
    except TypeError:
        channels = 0
    if channels >= 3:
        try:
            return (0.114 * float(pix[0]) + 0.587 * float(pix[1])
                    + 0.299 * float(pix[2]))
        except Exception:                                        # noqa: BLE001
            return None
    if channels == 0:
        try:
            return float(pix)
        except Exception:                                        # noqa: BLE001
            return None
    try:
        return float(pix[0])
    except Exception:                                            # noqa: BLE001
        return None


def minimap_fingerprint(frame, roi=None, size=None):
    """对 MINIMAP_ROI 裁剪后取小地图指纹；帧/ROI 不可用返回 None。

    返回 {"size": [w, h], "gray": [...], "hash": [0/1...]}：
      · gray 是块灰度中位数（块中位数抗主角黄点/伤害数字这类小块高亮）；
      · hash 是每行水平方向差分的感知哈希（比绝对灰度更抗整体亮度变化）。
    """
    if frame is None:
        return None
    shape = getattr(frame, "shape", None)
    if shape is None:
        try:
            shape = (len(frame), len(frame[0]) if len(frame) else 0)
        except Exception:                                        # noqa: BLE001
            return None
    rect = minimap_roi_points(shape, roi)
    if rect is None:
        return None
    x1, y1, x2, y2 = rect
    try:
        fp_w, fp_h = size if size is not None else cfg.MAP_FP_SIZE
        fp_w, fp_h = max(2, int(fp_w)), max(2, int(fp_h))
    except Exception:                                            # noqa: BLE001
        return None

    span_x, span_y = x2 - x1, y2 - y1
    gray = []
    for j in range(fp_h):
        ya = y1 + (j * span_y) // fp_h
        yb = y1 + ((j + 1) * span_y) // fp_h
        if yb <= ya:
            yb = min(y2, ya + 1)
        for i in range(fp_w):
            xa = x1 + (i * span_x) // fp_w
            xb = x1 + ((i + 1) * span_x) // fp_w
            if xb <= xa:
                xb = min(x2, xa + 1)
            values = []
            for y in range(ya, yb):
                row = frame[y]
                for x in range(xa, xb):
                    value = _pixel_gray(row[x])
                    if value is not None:
                        values.append(value)
            if not values:
                return None
            values.sort()
            gray.append(round(values[len(values) // 2], 2))

    bits = []
    for j in range(fp_h):
        base = j * fp_w
        for i in range(fp_w - 1):
            bits.append(1 if gray[base + i + 1] >= gray[base + i] else 0)
    return {"size": [fp_w, fp_h], "gray": gray, "hash": bits}


def fingerprint_similarity(left, right):
    """两个指纹的相似度（0~1）；尺寸不一致或数据无效返回 None。

    打分口径：
      · 结构项 0.6 × (1 - 汉明距离 / 位数)：看小地图结构（台阶/传送点轮廓）；
      · 灰度项 0.4 × (1 - 平均绝对差 / 255)：看整体明暗，弥补哈希只看相对差。
    同一张图的稳定小地图通常 >= 0.90；不同地图一般 < 0.70，所以
    MAP_FP_MIN_SCORE 默认 0.85 留出了截图抖动余量。
    """
    for item in (left, right):
        if not isinstance(item, dict):
            return None
        if not item.get("hash") or not item.get("gray"):
            return None
    try:
        left_size = [int(v) for v in left.get("size") or []]
        right_size = [int(v) for v in right.get("size") or []]
    except Exception:                                            # noqa: BLE001
        return None
    if not left_size or left_size != right_size:
        return None
    left_hash = [1 if v else 0 for v in left["hash"]]
    right_hash = [1 if v else 0 for v in right["hash"]]
    left_gray = [float(v) for v in left["gray"]]
    right_gray = [float(v) for v in right["gray"]]
    if len(left_hash) != len(right_hash) or len(left_gray) != len(right_gray):
        return None
    if not left_hash or not left_gray:
        return None
    distance = sum(1 for a, b in zip(left_hash, right_hash) if a != b)
    hash_sim = 1.0 - distance / float(len(left_hash))
    mean_abs = sum(abs(a - b) for a, b in zip(left_gray, right_gray)) / len(
        left_gray)
    gray_sim = 1.0 - min(255.0, mean_abs) / 255.0
    score = 0.6 * hash_sim + 0.4 * gray_sim
    return max(0.0, min(1.0, score))


# ── 指纹库（<地图名>.fp.json）───────────────────────────────────────
def fingerprint_dir_of(directory=None):
    """指纹目录：cfg.MAP_FP_DIR 优先，空则与拓扑目录同目录。"""
    explicit = str(cfg.MAP_FP_DIR or "").strip()
    if explicit:
        return explicit
    return str(directory if directory is not None else cfg.MAP_TOPOLOGY_DIR)


def fingerprint_path(directory, name):
    return os.path.join(str(directory), f"{name}{FINGERPRINT_SUFFIX}")


def load_fingerprints(directory):
    """读目录里全部 <name>.fp.json；返回 (指纹表, 错误列表)，从不抛异常。

    目录不存在、没有指纹文件都返回空表——这是“指纹库为空时安全失效”的
    唯一开关点：上层看到空表就跳过识图，不报错、不影响挂机。
    """
    library = {}
    errors = []
    if not directory or not os.path.isdir(directory):
        return library, errors
    try:
        names = sorted(os.listdir(directory))
    except Exception as e:                                       # noqa: BLE001
        errors.append(f"读取指纹目录失败: {e}")
        return library, errors
    for name in names:
        if not name.lower().endswith(FINGERPRINT_SUFFIX):
            continue
        stem = name[:-len(FINGERPRINT_SUFFIX)]
        path = os.path.join(directory, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as e:                                   # noqa: BLE001
            errors.append(f"{name}: 指纹损坏被跳过（{e}）")
            continue
        if not isinstance(data, dict) or not data.get("hash") \
                or not data.get("gray") or not data.get("size"):
            errors.append(f"{name}: 指纹字段不全被跳过")
            continue
        data["name"] = str(data.get("name") or stem)
        library[stem] = data
    return library, errors


def save_fingerprint(directory, name, frame, roi=None, size=None):
    """把当前帧的小地图指纹写成 <name>.fp.json；返回 (ok, 路径或原因)。

    地图名必须是拓扑目录里已有的 stem（采集后直接 load(name) 才有效），
    这里只保证文件名合法，是否真有拓扑由调用方校验。
    """
    name = str(name or "").strip()
    if not name:
        return False, "缺少地图名"
    if (os.sep in name or (os.altsep and os.altsep in name)
            or name in (".", "..")):
        return False, f"地图名非法: {name!r}"
    fp = minimap_fingerprint(frame, roi=roi, size=size)
    if fp is None:
        return False, "小地图 ROI 不可用（帧无效或 ROI 太小）"
    payload = {
        "name": name,
        "version": FINGERPRINT_VERSION,
        "size": fp["size"],
        "hash": fp["hash"],
        "gray": fp["gray"],
        "roi": list(roi if roi is not None else cfg.MINIMAP_ROI),
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    try:
        os.makedirs(str(directory), exist_ok=True)
        path = fingerprint_path(directory, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
    except Exception as e:                                       # noqa: BLE001
        return False, f"写指纹失败: {e}"
    return True, path


def map_name_ocr_stub(_frame=None):
    """地图名 OCR 回调占位：未注入真实现时永远返回 None。

    主程序默认用 src/map_ocr.MapNameOCR（RapidOCR 可选依赖）作为实现；
    测试或第三方插件也可以给 AutoMapleStory.map_ocr 注入任意
    ``callable(frame) -> str|None``，并在开启 OCR 后于指纹未命中时兜底。
    """
    return None


@dataclass
class MapRecognition:
    """一次识图结果；name 为空表示未命中（原因写 reason）。"""

    name: str = ""
    score: float = 0.0
    source: str = "none"        # minimap / image / ocr / none
    candidates: list = field(default_factory=list)   # [(地图名, 分数)] 降序
    reason: str = ""

    def candidate_text(self, limit=3):
        if not self.candidates:
            return ""
        shown = [f"{name}:{score:.2f}" for name, score in
                 self.candidates[:max(1, int(limit))]]
        return "[" + ",".join(shown) + "]"

    def as_dict(self):
        return {
            "name": self.name,
            "score": float(self.score),
            "source": self.source,
            "candidates": [[name, round(float(score), 4)]
                           for name, score in self.candidates],
            "reason": self.reason,
        }


# ── 过图 → 稳定 → 识图 判定 ─────────────────────────────────────────
class MapSwitchWatcher:
    """过图判定状态机：只做时间与签名比较，不碰画面与拓扑。

    判据（阈值全部来自第七阶段，保持一个口径）：
      1. 与基准签名的差 >= MAP_CHANGE_MIN_DIFF → 记一次“过图”，进入 changed；
      2. 之后相邻两帧差 < MAP_STABLE_DIFF 视为静帧，连续静帧 >= MAP_STABLE_SEC；
      3. 稳定后还要确认“画面确实和突变前不同”，否则视为过图动画回弹，不触发；
      4. 过图后 MAP_CHANGE_SETTLE_MAX_SEC 内一直不稳定 → 放弃本次（读图循环/
         掉线），等下一次突变重新判定。

    调用方在爬梯/路人保护/接管/异常暂停时传 blocked=<原因>：这些状态下整个
    判定清零，恢复后从当前帧重新取基准，避免把梯子镜头抖动当过图。
    """

    def __init__(self, min_diff=None, stable_diff=None, stable_sec=None,
                 settle_max_sec=None):
        self.min_diff = float(cfg.MAP_CHANGE_MIN_DIFF
                              if min_diff is None else min_diff)
        self.stable_diff = float(cfg.MAP_STABLE_DIFF
                                 if stable_diff is None else stable_diff)
        self.stable_sec = float(cfg.MAP_STABLE_SEC
                                if stable_sec is None else stable_sec)
        self.settle_max_sec = float(cfg.MAP_CHANGE_SETTLE_MAX_SEC
                                    if settle_max_sec is None else settle_max_sec)
        self.state = "idle"          # idle / changed / stabilizing
        self.blocked_reason = ""
        self.last_diff = None
        self.last_step_diff = None
        self.change_count = 0        # 检测到多少次过图突变
        self.trigger_count = 0       # 真正触发过多少次识图
        self._anchor = None          # 突变判定基准签名
        self._pre_change = None      # 突变前一帧的签名（防动画回弹）
        self._prev = None            # 上一帧签名（判静帧）
        self._changed_at = 0.0
        self._stable_since = None
        self._now = 0.0

    @property
    def changed(self):
        """是否处于“过图判定中”（已检测到突变，正在等画面稳定）。"""
        return self.state in ("changed", "stabilizing")

    @property
    def stable_for(self):
        if self._stable_since is None:
            return 0.0
        return max(0.0, float(self._now) - self._stable_since)

    def reset(self, signature=None):
        """把基准重置到当前帧；手动切图/识别落空后由调用方显式调用。"""
        self.state = "idle"
        self._anchor = signature
        self._pre_change = None
        self._prev = signature
        self._stable_since = None
        self.blocked_reason = ""

    def update(self, now, signature=None, blocked=""):
        """每帧推进；返回事件 dict，trigger=True 时调用方才去识图。"""
        now = float(now)
        self._now = now
        event = {"trigger": False, "just_changed": False, "abandoned": False,
                 "reverted": False, "state": self.state, "diff": None,
                 "stable_for": 0.0, "blocked": ""}
        if blocked:
            # 爬梯/暂停/接管：先清判定再说话，恢复后从“解除那一刻”重新取基准，
            # 不能让阻断期间攒下的差异在解除后补触发一次识图。
            self.reset(signature)
            self.blocked_reason = str(blocked)
            event["state"] = self.state
            event["blocked"] = self.blocked_reason
            return event
        if signature is None:
            # 截图失败/无签名：既不算过图也不推进稳定计时，保持原状态
            return event
        self.blocked_reason = ""

        if self.state == "idle":
            diff = signature_diff(self._anchor, signature)
            self.last_diff = diff
            event["diff"] = diff
            if diff is not None and diff >= self.min_diff:
                self.state = "changed"
                self.change_count += 1
                self._changed_at = now
                self._pre_change = self._anchor
                self._prev = signature
                self._stable_since = now
                event["just_changed"] = True
            elif self._anchor is None:
                self._anchor = signature
            event["state"] = self.state
            return event

        step = signature_diff(self._prev, signature)
        self.last_step_diff = step
        self._prev = signature
        if step is not None and step < self.stable_diff:
            self.state = "stabilizing"
            if self._stable_since is None:
                self._stable_since = now
        else:
            # 画面还在动（读图动画/加载屏）：稳定计时归零，继续等
            self.state = "changed"
            self._stable_since = None
        stable_for = 0.0 if self._stable_since is None else (
            now - self._stable_since)
        event["stable_for"] = max(0.0, stable_for)

        if stable_for >= self.stable_sec:
            total = signature_diff(self._pre_change, signature)
            if total is not None and total >= self.min_diff:
                self.trigger_count += 1
                self.state = "idle"
                self._stable_since = None
                self._anchor = signature
                self._pre_change = None
                event["trigger"] = True
            else:
                # 动静一阵后又回到突变前的画面（过图失败/回弹）：不是换图
                self.state = "idle"
                self._stable_since = None
                self._anchor = signature
                self._pre_change = None
                event["reverted"] = True
        elif (now - self._changed_at) > self.settle_max_sec:
            self.state = "idle"
            self._stable_since = None
            self._anchor = signature
            self._pre_change = None
            event["abandoned"] = True
        event["state"] = self.state
        return event


class TopologyManager:
    """按地图名索引 topology 目录，提供加载/重载/轮换与过图识图。"""

    def __init__(self, directory=None, fingerprint_dir=None,
                 maps_dir=None, minimaps_dir=None):
        self.directory = str(directory if directory is not None
                             else cfg.MAP_TOPOLOGY_DIR)
        self.index = {}            # 地图名 -> 文件路径
        self.current = ""
        self.errors = []
        self.fingerprint_dir = str(
            fingerprint_dir if fingerprint_dir is not None
            else fingerprint_dir_of(self.directory))
        self.fingerprints = {}     # 地图名 -> 指纹 dict
        self.fp_errors = []
        self._ocr_aliases = None   # 归一化 OCR 文本 -> 拓扑索引键（懒构建）
        # Phase B：小地图原图 masked-NCC 判图（默认关，懒加载索引）
        self.maps_dir = str(maps_dir) if maps_dir is not None else ""
        self.minimaps_dir = (str(minimaps_dir) if minimaps_dir is not None
                             else "")
        self._image_index = None
        self._image_index_ready = False
        self.image_errors = []
        self.scan()

    # ── 索引 ────────────────────────────────────────────────────────
    def _nav_state_name(self):
        """sidecar 文件名（小写）：扫描拓扑目录时必须跳过它。

        否则 nav_state.json 会被当成第 N+1 张“地图”，F6 轮到它就报
        “没有 platforms 字段”，日志里全是假故障。
        """
        raw = str(getattr(cfg, "NAV_STATE_FILENAME", "") or "").strip()
        return (os.path.basename(raw) or "nav_state.json").lower()

    def scan(self):
        self.index = {}
        self.errors = []
        sidecar = self._nav_state_name()
        if not self.directory or not os.path.isdir(self.directory):
            pass
        else:
            try:
                names = sorted(os.listdir(self.directory))
            except Exception as e:                               # noqa: BLE001
                self.errors.append(f"读取拓扑目录失败: {e}")
                names = []
            for name in names:
                lower = name.lower()
                # <name>.fp.json 是第八阶段的指纹库，不能当成拓扑索引项
                if not lower.endswith(".json") or lower.endswith(
                        FINGERPRINT_SUFFIX):
                    continue
                if lower == sidecar:
                    continue
                stem = os.path.splitext(name)[0]
                self.index[stem] = os.path.join(self.directory, name)
        self._ocr_aliases = None
        self.scan_fingerprints()
        return self.index

    def scan_fingerprints(self):
        """重读指纹库；缺目录/空目录都会得到空表（安全失效）。"""
        self.fingerprints, self.fp_errors = load_fingerprints(
            self.fingerprint_dir)
        return self.fingerprints

    @property
    def names(self):
        return list(self.index.keys())

    def next_name(self):
        names = self.names
        if not names:
            return ""
        if self.current not in names:
            return names[0]
        return names[(names.index(self.current) + 1) % len(names)]

    def missing_fingerprints(self):
        """没有指纹的地图名（采集入口/诊断用）。"""
        return [name for name in self.names if name not in self.fingerprints]

    def fingerprint_summary(self):
        return (f"指纹库 {len(self.fingerprints)} 个 / 拓扑 {len(self.names)} 张"
                f"（{self.fingerprint_dir}）")

    # ── 加载 ────────────────────────────────────────────────────────
    def nav_state_path(self, name=None):
        """某张图（默认当前图）的导航状态 sidecar 路径；无对应文件返回 ""。

        规划层的禁用边存在拓扑 JSON 同目录的 nav_state.json（不写回地图 JSON），
        这里只负责把路径算出来，读写在 map_topology.NavStateFile 里。
        """
        key = str(name if name is not None else self.current or "").strip()
        path = self.index.get(key)
        if path is None and key and os.path.isfile(key):
            path = key
        if not path:
            return ""
        return nav_state_path(path)

    def load(self, name):
        """按名字加载；名字为空返回 None。损坏 JSON 记错误并返回 None。"""
        name = str(name or "").strip()
        if not name:
            return None
        path = self.index.get(name)
        if path is None:
            # 允许直接传路径（方便 --topology 之类的用法）
            if os.path.isfile(name):
                path = name
            else:
                self.errors.append(f"拓扑目录里没有 {name!r}")
                return None
        topo = load_topology(path=path)
        if getattr(topo, "sample", False):
            # 示例/模板的坐标全是编的，激活它去挂机会直接走掉平台。
            self.errors.append(
                f"{name}: 这是示例拓扑（sample=true），不可用于挂机；"
                f"请复制成自己的地图名并重新标定")
            return None
        if not topo.active:
            # 常见情况：目录里混进了别的项目的地图 JSON（没有 platforms 字段）。
            # parse_topology 对“没有 platforms”不会产出 error，这里补一句人话，
            # 否则日志只剩一个空原因，看不出“不是拓扑文件”还是“字段写坏了”。
            reason = topo.error_text() or "没有 platforms 字段（不是本项目的拓扑 JSON）"
            self.errors.append(f"{name}: {reason}")
            return None
        self.current = name
        return topo

    def _load_first_usable(self):
        """目录里第一个真正可用的拓扑（跳过示例/损坏/外部 JSON）。"""
        for name in self.names:
            topo = self.load(name)
            if topo is not None:
                return topo, name
        return None, ""

    def reload(self):
        """重新扫目录并重载当前地图；返回 (topology|None, message)。

        previous 为空（首次加载）时挑第一个可用拓扑；previous 已从目录消失时
        不再兜底 names[0]——旧行为会把示例/外部 JSON 静默当成本图，F5 一按就
        用错拓扑挂机。这时返回 None，让调用方提示用户按 F6 显式选择。
        """
        previous = self.current
        self.scan()
        if previous and previous in self.index:
            topo = self.load(previous)
            return topo, (f"重载 {previous}" if topo else f"{previous} 重载失败")
        if previous:
            return None, (f"原拓扑 {previous} 已不在拓扑目录，未自动改载其它图；"
                          f"请按 F6 显式选择")
        topo, name = self._load_first_usable()
        if topo is None:
            return None, "拓扑目录里没有可用拓扑（示例/损坏/外部 JSON 都会被跳过）"
        return topo, f"首次加载 {name}"

    def switch_next(self):
        name = self.next_name()
        if not name:
            return None, "没有可切换的拓扑"
        topo = self.load(name)
        if topo is not None:
            return topo, f"切换到 {name}"
        # 失败原因（示例/损坏/坐标系不符）要直接带给 F6，不能只说“加载失败”
        reason = self.errors[-1] if self.errors else "未知原因"
        return None, f"{name} 加载失败：{reason}"

    # ── 过图识图（第八阶段）──────────────────────────────────────────
    def _build_ocr_aliases(self):
        """构建 OCR 文本别名表：拓扑 map_name / 地图库 mapName -> 索引键。

        只读取目录里的 JSON 元数据（不解析完整拓扑），并按需扫描一次后缓存；
        scan() 重新扫描目录时清空缓存。
        """
        aliases = {}
        metadata = {}
        for name, path in self.index.items():
            key = _normalize_ocr_text(name)
            if key:
                aliases.setdefault(key, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    obj = json.load(fh)
            except Exception:                                    # noqa: BLE001
                continue
            if not isinstance(obj, dict):
                continue
            metadata[name] = obj
            map_name = obj.get("map_name")
            if isinstance(map_name, str) and map_name.strip():
                aliases.setdefault(_normalize_ocr_text(map_name), name)
            extra = obj.get("ocr_aliases")
            if isinstance(extra, (list, tuple)):
                for alias in extra:
                    if isinstance(alias, str) and alias.strip():
                        aliases.setdefault(_normalize_ocr_text(alias), name)
        # 地图库（与拓扑目录同级的 maps/）：mapName -> mapId，再映射到同名拓扑键。
        maps_dir = os.path.join(os.path.dirname(os.path.abspath(self.directory)),
                                "maps")
        if os.path.isdir(maps_dir):
            for name, obj in metadata.items():
                ids = [str(name)]
                for key in ("map_id", "mapId"):
                    value = obj.get(key)
                    if value is not None and str(value).strip():
                        ids.append(str(value).strip())
                for map_id in ids:
                    path = os.path.join(maps_dir, map_id + ".json")
                    if not os.path.isfile(path):
                        continue
                    try:
                        with open(path, "r", encoding="utf-8") as fh:
                            record = json.load(fh)
                    except Exception:                            # noqa: BLE001
                        continue
                    if not isinstance(record, dict):
                        continue
                    map_name = record.get("mapName") or record.get("map_name")
                    if isinstance(map_name, str) and map_name.strip():
                        aliases.setdefault(_normalize_ocr_text(map_name), name)
        return {key: value for key, value in aliases.items() if key}

    def _ocr_alias_map(self):
        aliases = getattr(self, "_ocr_aliases", None)
        if aliases is None:
            aliases = self._build_ocr_aliases()
            self._ocr_aliases = aliases
        return aliases

    def resolve_ocr_text(self, text):
        """把 OCR 文本解析成拓扑索引键；支持逐行/整句与别名模糊包含。"""
        raw = str(text or "").strip()
        if not raw:
            return ""
        index_norm = {_normalize_ocr_text(name): name for name in self.index}
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        candidates = [raw] + lines
        for candidate in candidates:
            norm = _normalize_ocr_text(candidate)
            if not norm:
                continue
            if norm in index_norm:
                return index_norm[norm]
            aliases = self._ocr_alias_map()
            if norm in aliases:
                return aliases[norm]
            for alias, name in sorted(aliases.items(),
                                      key=lambda item: len(item[0]),
                                      reverse=True):
                if len(alias) >= 2 and alias in norm:
                    return name
        return ""

    # ── 小地图原图判图（Phase B：masked-NCC，默认关）────────────────
    def _maps_dir(self):
        if self.maps_dir:
            return self.maps_dir
        return os.path.join(os.path.dirname(os.path.abspath(self.directory)),
                            "maps")

    def _image_index_or_none(self):
        """懒加载 MapFingerprintIndex；失败只记 image_errors，不影响主流程。"""
        if self._image_index_ready:
            return self._image_index
        self._image_index_ready = True
        try:
            from .map_fingerprint import (
                MapFingerprintIndex, default_minimaps_dir,
            )
            minimaps_dir = self.minimaps_dir or default_minimaps_dir()
            index = MapFingerprintIndex(
                maps_dir=self._maps_dir(), minimaps_dir=minimaps_dir)
            if not index.entries:
                detail = "；".join(index.load_errors[:2]) or "没有可用小地图原图"
                self.image_errors.append(f"小地图图像索引为空：{detail}")
                self._image_index = None
            else:
                self._image_index = index
        except Exception as e:                                   # noqa: BLE001
            self.image_errors.append(f"小地图图像索引初始化失败: {e}")
            self._image_index = None
        return self._image_index

    def _resolve_map_name_by_id(self, map_id):
        """把图像判图命中的 mapId 解析成拓扑索引键；解析不到返回 ""。"""
        try:
            key = str(int(map_id))
        except (TypeError, ValueError):
            return ""
        if key in self.index:
            return key
        # 拓扑 JSON 内可能写了 map_id / mapId 字段
        for name, path in self.index.items():
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    obj = json.load(fh)
            except Exception:                                    # noqa: BLE001
                continue
            if not isinstance(obj, dict):
                continue
            for field in ("map_id", "mapId"):
                value = obj.get(field)
                if value is not None and str(value).strip() == key:
                    return name
        # 兜底：地图库 maps/<mapId>.json 的 mapName → OCR 别名解析
        maps_dir = self._maps_dir()
        if maps_dir:
            map_path = os.path.join(maps_dir, key + ".json")
            if os.path.isfile(map_path):
                try:
                    with open(map_path, "r", encoding="utf-8") as fh:
                        record = json.load(fh)
                    map_name = (record.get("mapName") or record.get("map_name")
                                if isinstance(record, dict) else "")
                    if isinstance(map_name, str) and map_name.strip():
                        matched = self.resolve_ocr_text(map_name)
                        if matched:
                            return matched
                except Exception:                                # noqa: BLE001
                    pass
        return ""

    def _recognize_by_image(self, frame, roi):
        """小地图原图 masked-NCC 判图；返回 (MapRecognition|None, 失败原因)。"""
        index = self._image_index_or_none()
        if index is None or not index.entries:
            return None, (self.image_errors[-1] if self.image_errors else "")
        shape = getattr(frame, "shape", None)
        if shape is None:
            return None, "当前帧不可用，无法取小地图 ROI"
        rect = minimap_roi_points(shape, roi)
        if rect is None:
            return None, "小地图 ROI 不可用，无法做图像判图"
        x1, y1, x2, y2 = rect
        probe = frame[y1:y2, x1:x2]
        if probe is None or getattr(probe, "size", 0) == 0:
            return None, "小地图 ROI 为空，无法做图像判图"
        if probe.ndim == 2:
            try:
                import cv2
                probe = cv2.cvtColor(probe, cv2.COLOR_GRAY2BGR)
            except Exception:                                    # noqa: BLE001
                pass
        current_id = None
        if str(self.current).isdigit():
            current_id = int(self.current)
        result = index.identify(
            probe,
            current_map_id=current_id,
            top_k=int(getattr(cfg, "MAP_IMAGE_MATCH_TOP_K", 12)),
            min_score=float(getattr(cfg, "MAP_IMAGE_MATCH_MIN_SCORE", 0.78)),
            margin=float(getattr(cfg, "MAP_IMAGE_MATCH_MARGIN", 0.08)),
            full_search=bool(getattr(cfg, "MAP_IMAGE_MATCH_FULL_SEARCH",
                                     False)))
        if result.map_id is None:
            return None, result.reason
        name = self._resolve_map_name_by_id(result.map_id)
        if not name:
            return None, (f"图像判图命中 map_id={result.map_id}，"
                          f"但拓扑目录里没有对应拓扑")
        name_candidates = []
        for hit in result.candidates:
            resolved = self._resolve_map_name_by_id(hit.map_id)
            if resolved:
                name_candidates.append((resolved, float(hit.score)))
        return MapRecognition(
            name=name, score=float(result.score), source="image",
            candidates=name_candidates, reason=result.reason), ""

    def recognize(self, frame, ocr=None, roi=None, size=None,
                  ocr_enabled=None):
        """对当前帧认地图：小地图指纹 → 小地图原图 masked-NCC → OCR 兜底。

        只返回拓扑索引里存在的名字（否则 load() 也用不了）；未命中时把
        候选与分数留在结果的 candidates 里，供日志/HUD/diagnose 打印。
        ocr_enabled=None 时沿用 cfg.MAP_OCR_ENABLED；主循环传入运行时开关。
        MAP_IMAGE_MATCH_ENABLED=True 时，指纹未命中会补一次原图 masked-NCC 判图。
        """
        names = set(self.index)
        if not names:
            return MapRecognition(reason="拓扑目录为空，无候选地图")
        candidates = []
        best_reason = ""
        if self.fingerprints:
            probe = minimap_fingerprint(frame, roi=roi, size=size)
            if probe is None:
                best_reason = "小地图 ROI 不可用，取不到指纹"
            else:
                skipped = []
                for name in sorted(self.fingerprints):
                    if name not in names:
                        # 有指纹没拓扑：加载不了，直接跳过并留下原因
                        skipped.append(name)
                        continue
                    score = fingerprint_similarity(probe,
                                                   self.fingerprints[name])
                    if score is None:
                        skipped.append(name)
                        continue
                    candidates.append((name, score))
                candidates.sort(key=lambda item: item[1], reverse=True)
                if skipped:
                    best_reason = ("指纹尺寸不符或缺少对应拓扑: "
                                   + ",".join(skipped[:3]))
        else:
            best_reason = ("指纹库为空（用 python -m tools.collect_map_fingerprint "
                           "--name <地图名> 采集）")

        threshold = float(cfg.MAP_FP_MIN_SCORE)
        if candidates:
            best_name, best_score = candidates[0]
            second = candidates[1][1] if len(candidates) > 1 else None
            margin_ok = (second is None
                         or (best_score - second) >= float(cfg.MAP_FP_MARGIN))
            if best_score >= threshold and margin_ok:
                return MapRecognition(name=best_name, score=best_score,
                                      source="minimap",
                                      candidates=candidates)
            if best_score < threshold:
                best_reason = (f"置信度不足 {best_score:.2f} < {threshold:.2f}")
            else:
                best_reason = (f"候选打平 {best_score:.2f} vs {second:.2f}"
                               f"（需差 {float(cfg.MAP_FP_MARGIN):.2f}）")

        if bool(getattr(cfg, "MAP_IMAGE_MATCH_ENABLED", False)):
            image_hit, image_reason = self._recognize_by_image(frame, roi)
            if image_hit is not None:
                return image_hit
            if image_reason:
                best_reason = f"{best_reason}；{image_reason}".strip("；")

        ocr_on = bool(cfg.MAP_OCR_ENABLED if ocr_enabled is None
                      else ocr_enabled)
        if ocr_on:
            # 未注入回调时用占位实现（返回 None），所以这里不需要判空
            handler = ocr if ocr is not None else map_name_ocr_stub
            text = ""
            try:
                text = str(handler(frame) or "").strip()
            except Exception as e:                               # noqa: BLE001
                best_reason = f"{best_reason}；OCR 回调异常: {e}".strip("；")
            if text:
                matched = self.resolve_ocr_text(text)
                if matched:
                    return MapRecognition(name=matched, score=1.0,
                                          source="ocr",
                                          candidates=candidates,
                                          reason=f"OCR 命中 {text!r}")
                best_reason = f"OCR 得到 {text!r}，不在拓扑索引里"
            elif ocr is None:
                best_reason = f"{best_reason}；OCR 未注入回调".strip("；")
        return MapRecognition(candidates=candidates,
                              reason=best_reason or "未命中任何地图指纹")


def topology_from_dict(data, source="inline"):
    """测试/外部信号用：直接从 dict 造拓扑。"""
    return parse_topology(data, source=source)


__all__ = ["TopologyManager", "MapTopology", "MapRecognition",
           "MapSwitchWatcher", "fingerprint_path", "fingerprint_similarity",
           "load_fingerprints", "map_name_ocr_stub", "minimap_fingerprint",
           "nav_state_path", "save_fingerprint", "topology_from_dict"]
