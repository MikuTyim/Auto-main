# Auto-main 只读功能体检报告（地图与定位 + 视觉）

- 体检对象：`https://github.com/MikuTyim/Auto-main.git`
- 工作库：`/workspace/Auto-main-007pcjr3`，HEAD `112ffca`，与 `origin/main` 同一提交；体检前工作区干净，本次仅新增本报告
- 体检范围：客户端地图解包/加载、切图识别、角色定位、梯绳对齐、HP/MP 读取
- 体检方式：Linux 沙箱静态阅读 + `python -m compileall -q src tools`；未安装依赖、未连真机、未改代码、未提交
- 重要前提：团队文档里的 MSBot-CN 是**目标架构**（113 类 ONNX、592 张地图 JSON、小地图黄点、世界坐标反演），**Auto-main 不是它的实现**。本报告只认 Auto-main 现有代码。

## 0. 一句话结论

Auto-main 是一个 1,596 行 Python 的「单屏 YOLO 打怪原型」：只有截帧、YOLO 检测、屏幕像素选目标、按键四件事；**地图数据、切图识别、世界坐标、小地图、梯绳、死亡恢复全部没有**；HP/MP 读取能出数，但比例语义和 ROI 标定都有硬伤。按正常挂机标准，当前只能在一个固定屏幕里打视野内的怪，不能称为“自动练级”。

## 1. 事实基线

| 项 | 事实 | 证据 |
|---|---|---|
| 代码规模 | 体检前 13 个文件，10 个 Python 文件，Python 1,596 行 | `find` / `wc -l` |
| 仓库历史 | 只有 1 个提交 `112ffca Update README.md` | `git log --all --oneline` |
| 目录 | 只有 `src/`、`tools/`；无 `map_data/`、`models/`、`config/`、`assets/`、`vision/`、`navigation/` | 目录扫描 |
| 语法 | `compileall` 通过，无语法错误 | 命令 exit 0 |
| 离线自检 | 沙箱无 numpy/cv2/ultralytics/pywin32，`tools/verify_yolo_logic.py` 无法 import；纯 stdlib 的 `src.utils` 可跑 | 模块探测 |
| 模型 | `models/best.pt` 被 `.gitignore` 排除 | [.gitignore:28-30](file:///workspace/Auto-main-007pcjr3/.gitignore#L28-L30) |
| 类别 | 8 类：Ground/Ladder/Mushroom/Pig/Player/Slime/Snail/Stump | [config.py:26-33](file:///workspace/Auto-main-007pcjr3/src/config.py#L26-L33) |
| 配置 | 不是 YAML，是 81 行 Python 常量；无深合并 | [config.py](file:///workspace/Auto-main-007pcjr3/src/config.py) |

## 2. 总表

| # | 体检项 | 状态 | 优先级 | 关键证据 |
|---|---|---|---|---|
| 1 | 客户端地图解包/加载 | **完全缺失** | P0 | 无 `map_data/`；全仓库无 `json`/`yaml` 解析；`Ladder` 只出现在注释 |
| 2 | 切图自动识别 | **完全缺失** | P0 | 无 OCR、无小地图比对、无地图状态机 |
| 3 | 角色定位 | **半成品有坑** | P0 | 只有 YOLO 屏幕锚点+跟踪；无红点/小地图/世界坐标 |
| 4 | 梯绳图元与主视口对齐 | **完全缺失** | P1（含梯绳地图升 P0） | `Ladder` 不在推理 `class_filter` 中 |
| 5 | 血条/蓝条读取 | **半成品有坑** | P0 | 颜色像素占比直接当血条百分比；ROI 固定 1366×768 |

## 3. 逐项核对

### 3.1 客户端地图解包/加载 —— 完全缺失

核对结果：

- 仓库没有 `map_data/`、`models/`、`assets/` 等数据目录，只有 `src/` 与 `tools/`。
- 全部 import 中没有 `json`、`yaml`；[requirements.txt:36](file:///workspace/Auto-main-007pcjr3/requirements.txt#L36) 虽然有 `PyYAML`，但没有任何代码使用。
- 没有 skeleton / foothold / ladder / portal 的数据结构、解析器、索引或加载入口。
- 唯一出现 `Ladder` 的地方是 [config.py:26](file:///workspace/Auto-main-007pcjr3/src/config.py#L26) 的模型类别注释；它不是地图图元。
- 没有客户端资源路径、解包脚本、地图坐标转换。

影响与触发：

- 任何需要跨平台、上下层、传送门、回城的地图都无法处理。
- 控制器只有水平方向 + 跳跃（[controller.py:144-164](file:///workspace/Auto-main-007pcjr3/src/controller.py#L144-L164)），角色走到地图边界只会继续按方向键或原地待机。
- “同层”判断只是两个检测框脚底 y 差小于 45px（[utils.py:40-46](file:///workspace/Auto-main-007pcjr3/src/utils.py#L40-L46)、[config.py:48](file:///workspace/Auto-main-007pcjr3/src/config.py#L48)），不是地图 foothold 连通性。

### 3.2 切图自动识别 —— 完全缺失

核对结果：

- 无 OCR：`requirements.txt` 没有 pytesseract / easyocr / paddleocr，代码里也没有任何 OCR 调用。
- 无小地图比对：全仓库无 `minimap`、`map_name`、`portal` 相关代码。
- 主循环没有“地图身份/切图状态”：[main.py:250-402](file:///workspace/Auto-main-007pcjr3/src/main.py#L250-L402) 只有截帧 → 推理 → 选目标 → 战斗。
- `WINDOW_TITLE` 只用于查找窗口（[window_manager.py:37-71](file:///workspace/Auto-main-007pcjr3/src/window_manager.py#L37-L71)），不读地图名。
- 没有切图确认（连续 N 帧同名）、没有失败回退、没有超时处理。

影响与触发：

- 角色被传送、回城、掉线重登到新图后，程序仍按旧画面逻辑运行。
- 新图视野内没怪时进入 `待机（附近无怪）`（[main.py:318-320](file:///workspace/Auto-main-007pcjr3/src/main.py#L318-L320)），不会识别换图，也不会恢复。
- 无法判断“当前是否在读图/黑屏/过场动画”，这期间 YOLO 可能输出空结果。

### 3.3 角色定位 —— 半成品有坑

已实现：

- YOLO 输出 `Player` 类，`_parse` 把玩家和怪物分开（[detector.py:158-183](file:///workspace/Auto-main-007pcjr3/src/detector.py#L158-L183)）。
- `select_player` 两级选择：上一帧位置 260px 内 → 画面锚点 `(0.50, 0.58)` 420px 内（[detector.py:186-219](file:///workspace/Auto-main-007pcjr3/src/detector.py#L186-L219)、[config.py:58-64](file:///workspace/Auto-main-007pcjr3/src/config.py#L58-L64)）。
- 短暂漏检沿用上一帧：`PLAYER_GRACE_SEC=0.45`（[main.py:172-174](file:///workspace/Auto-main-007pcjr3/src/main.py#L172-L174)）。
- 目标距离用双方脚底欧氏距离（[utils.py:111-114](file:///workspace/Auto-main-007pcjr3/src/utils.py#L111-L114)）。

具体坑与触发条件：

| 坑 | 证据 | 触发条件 | 后果 |
|---|---|---|---|
| 陈旧引用 1.0s，与配置 0.45s 不一致 | [main.py:163](file:///workspace/Auto-main-007pcjr3/src/main.py#L163) 用 `< 1.0`，[main.py:172](file:///workspace/Auto-main-007pcjr3/src/main.py#L172) 用 `PLAYER_GRACE_SEC` | 本体被遮挡 0.45~1.0s，同时有路人走到旧位置 260px 内 | `select_player` 把路人当本体并刷新 `last_player_seen`，锁错人 |
| 锚点半径 420px 太窄 | [detector.py:219](file:///workspace/Auto-main-007pcjr3/src/detector.py#L219)、[config.py:62](file:///workspace/Auto-main-007pcjr3/src/config.py#L62) | 角色在地图左右边缘、传送后落点靠边、镜头切换 | 两级都选不到，返回 `None` |
| 本体 `None` 立即清目标 | [main.py:312-317](file:///workspace/Auto-main-007pcjr3/src/main.py#L312-L317) | 上一行的任一情况 | 释放方向键、清空目标，挂机停摆 |
| 只有屏幕坐标 | [utils.py:49-67](file:///workspace/Auto-main-007pcjr3/src/utils.py#L49-L67) | 窗口尺寸变化、镜头滚动 | 距离阈值失真；没有世界坐标可用于寻路 |
| 无小地图/红点 | 全仓库无 `minimap` | 本体被特效/怪物完全遮挡 | 只能等 YOLO 再检出，没有第二定位源 |
| NPC/路人可能被标成 Player | [README.md:98-101](file:///workspace/Auto-main-007pcjr3/README.md#L98-L101) | 模型把 NPC 识别为 Player 且更靠近锚点 | 选错本体，朝 NPC 走 |

补充：没有“死亡/复活/回城”状态。角色死亡后 YOLO 看不到 Player，程序只会释放方向键并停在原地。

### 3.4 梯绳图元与主视口对齐 —— 完全缺失（含梯绳地图升 P0）

核对结果：

- 模型 names 里有 `Ladder`（[config.py:26](file:///workspace/Auto-main-007pcjr3/src/config.py#L26)），但 `class_filter` 只包含 player_ids | monster_ids（[detector.py:108](file:///workspace/Auto-main-007pcjr3/src/detector.py#L108)），推理时用 `classes=self.class_filter`（[detector.py:138](file:///workspace/Auto-main-007pcjr3/src/detector.py#L138)）。**Ladder 根本不会进入推理结果**，`_parse` 也不会保留它。
- 没有梯绳模板、没有 ROI、没有 `is_attached` / 对齐误差、没有上/下键。
- 控制器只有左右和跳（[controller.py:144-164](file:///workspace/Auto-main-007pcjr3/src/controller.py#L144-L164)），没有上下。

影响与触发：

- 地图里有绳/梯才能到达的平台，角色永远上不去。
- `ALLOW_ABOVE_LAYER_TARGET=True` 只会让它原地跳（[controller.py:154-164](file:///workspace/Auto-main-007pcjr3/src/controller.py#L154-L164)），不会爬。
- 如果目标在梯子上层、水平距离又超过 `JUMP_HORIZONTAL_MAX=130`（[config.py:55](file:///workspace/Auto-main-007pcjr3/src/config.py#L55)），控制器既不跳也不爬，会在平台边缘来回走。

### 3.5 血条/蓝条读取 —— 半成品有坑

已实现：

- 固定 ROI + 按 1366×768 等比缩放（[ui_detector.py:19-32](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L19-L32)、[config.py:75-77](file:///workspace/Auto-main-007pcjr3/src/config.py#L75-L77)）。
- HP 用红/绿 HSV 掩码，MP 用蓝 HSV 掩码（[ui_detector.py:65-152](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L65-L152)）。
- 主循环每帧读一次并交给 `auto_heal`（[main.py:284-286](file:///workspace/Auto-main-007pcjr3/src/main.py#L284-L286)）；`POTION_MIN_VALID=0.01` 防误判（[config.py:81](file:///workspace/Auto-main-007pcjr3/src/config.py#L81)、[controller.py:216-222](file:///workspace/Auto-main-007pcjr3/src/controller.py#L216-L222)）。

具体坑与触发条件：

| 坑 | 证据 | 触发条件 | 后果 |
|---|---|---|---|
| 颜色像素占 ROI 比例 ≠ 血条百分比 | [ui_detector.py:104-113](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L104-L113) | 血条有边框/内边距/上下留白 | 满条占比不是 1.0，`HP_THRESHOLD=0.5` 不是 50% 血 |
| HUD 通常固定像素，但代码按客户区等比缩放 ROI | [ui_detector.py:19-32](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L19-L32)、[config.py:77](file:///workspace/Auto-main-007pcjr3/src/config.py#L77) | 客户区不是 1366×768（改窗口/换分辨率） | ROI 漂到 UI 外，读 0 或 1 |
| 红+绿合并，无法区分满血绿和掉血红 | [ui_detector.py:96-102](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L96-L102) | 背景有红/绿 UI 元素 | 比例被污染 |
| 危血保护阈值同时挡住真实低血 | [controller.py:216-222](file:///workspace/Auto-main-007pcjr3/src/controller.py#L216-L222)、[config.py:81](file:///workspace/Auto-main-007pcjr3/src/config.py#L81) | HP 真的低于 1% | 不喝药，角色死亡 |
| ROI 无效时返回 1.0 | [ui_detector.py:76-77](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L76-L77)、[ui_detector.py:128-129](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L128-L129) | 区域越界/窗口异常 | 静默永不补药，只在 5s 限频日志提示（[main.py:287-293](file:///workspace/Auto-main-007pcjr3/src/main.py#L287-L293)） |
| 无数字血条/最大 HP/死亡判定 | 无血条文字读取 | 需要精确血量或判断死亡 | 只能做粗略比例，不能做死亡恢复 |

> 按用户要求，本节只列读取现状，不展开喝药策略。

**比例语义示意**：ROI 高 14px，如果实际血条高 8px、满条时颜色像素占比约 `8/14 = 0.571`；阈值 0.5 对应满条的 `0.5/0.571 ≈ 87.5%`。也就是说，一条满比例的血条会在约 87% 时就触发补药，而不是 50%。具体数值需真机截图确认。

## 4. Top P0 清单（影响正常挂机）

| 排名 | P0 问题 | 证据 | 直接后果 | 最小修复方向 |
|---|---|---|---|---|
| 1 | 开箱不可运行 | [.gitignore:28-30](file:///workspace/Auto-main-007pcjr3/.gitignore#L28-L30) 排除模型；仓库无 `models/`；[README.md:35](file:///workspace/Auto-main-007pcjr3/README.md#L35) 只是文字引用 | clone 后 `python run.py` 在模型加载处失败退出（[main.py:121-123](file:///workspace/Auto-main-007pcjr3/src/main.py#L121-L123)） | 发布模型与最小资产；启动前校验文件与类别名，失败给出明确提示 |
| 2 | 无地图数据/加载链路 | 无 `map_data/`；无 json/yaml 解析 | 不能跨图、跨平台、走传送门；边界靠脚底像素差 | 新增 `src/map_data/`（schema+loader+index），先手写 1 张验证地图 |
| 3 | 无切图识别与回退 | 无 OCR/小地图/地图状态机 | 换图后仍按旧画面跑；新图没怪就永久待机 | 新增 `src/vision/map_ocr.py` + `src/navigation/map_context.py` |
| 4 | 无世界坐标 | 距离全是屏幕像素（[utils.py:111-114](file:///workspace/Auto-main-007pcjr3/src/utils.py#L111-L114)） | 镜头滚动/分辨率变化后阈值漂移；无法做路线 | 新增 `src/vision/minimap.py` + `src/navigation/world_locator.py` |
| 5 | 本体丢失即停摆，且可能锁路人 | [main.py:163-172](file:///workspace/Auto-main-007pcjr3/src/main.py#L163-L172)、[detector.py:214-219](file:///workspace/Auto-main-007pcjr3/src/detector.py#L214-L219)、[main.py:312-317](file:///workspace/Auto-main-007pcjr3/src/main.py#L312-L317) | 地图边缘/传送/遮挡后释放按键；0.45~1.0s 内可能锁定路人 | 统一 grace 时间；增加小地图定位兜底；ID 跟踪而不是只看距离 |
| 6 | 血条读数不可信 | [ui_detector.py:104-113](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L104-L113)、[ui_detector.py:19-32](file:///workspace/Auto-main-007pcjr3/src/ui_detector.py#L19-L32)、[controller.py:216-222](file:///workspace/Auto-main-007pcjr3/src/controller.py#L216-L222) | 可能满血就喝、也可能危血不喝 | 按血条填充宽度归一化；ROI 真机标定；无效读数显式 `valid=False` |
| 7 | 无死亡/回城/重连 | [main.py:287-293](file:///workspace/Auto-main-007pcjr3/src/main.py#L287-L293) 只警告 | 角色死亡后永久停摆 | 在 `MapContext` 增加 DEAD 状态，交给上层回城/重登（本期只留接口） |

## 5. 缺失项最小落地设计

> 以下是为了让 Auto-main 具备“地图与定位”最小闭环的模块划分，不要求一次做完；每个模块都能单独自检。

### 5.1 目录与模块划分

```text
src/
  map_data/
    __init__.py
    schema.py          # Foothold / Portal / Ladder / MapData
    loader.py          # load_map(map_id) -> MapData
    index.py           # MapIndex: map_id/name -> 文件
  vision/
    minimap.py         # 小地图深色画布 + 黄点
    map_ocr.py         # 地图名模板匹配
    ladder.py          # 梯绳感知与对齐
    bars.py            # 血/蓝条读数（替换 ui_detector 的比例算法）
  navigation/
    world_locator.py   # 小地图像素 -> 世界坐标
    map_context.py     # 地图状态机（识别/确认/切换/失败）
tools/
  verify_map_loader.py
  verify_minimap_locate.py
  verify_world_locator.py
  verify_map_ocr.py
  verify_map_context.py
  verify_ladder_align.py
  verify_bars.py
```

依赖：`numpy`、`opencv-python`（已在 [requirements.txt:18-19](file:///workspace/Auto-main-007pcjr3/requirements.txt#L18-L19)）、标准库 `json`；**不新增 pip 依赖**。地图 JSON 由现有地图数据/真机录制生成，不建议在本项目里做 Unity 资源解包。

### 5.2 地图数据：`src/map_data/schema.py` + `loader.py`

```python
@dataclass(frozen=True)
class Foothold:
    id: int
    x1: int; y1: int; x2: int; y2: int
    prev: int = 0; next: int = 0

@dataclass(frozen=True)
class Portal:
    id: int
    name: str
    type: int                    # 0=普通传送点, 2=脚本/回城等
    x: int; y: int
    target_map: str = ""
    target_portal: str = ""

@dataclass(frozen=True)
class Ladder:
    id: int
    x: int
    y_top: int; y_bottom: int
    kind: str                    # "ladder" | "rope"

@dataclass(frozen=True)
class MapData:
    map_id: str
    name: str
    bounds: tuple[int, int, int, int]     # left, top, right, bottom（世界坐标）
    minimap: tuple[int, int, int, int]    # x, y, w, h（1366x768 基准客户区）
    footholds: tuple[Foothold, ...]
    portals: tuple[Portal, ...]
    ladders: tuple[Ladder, ...]

class MapDataError(ValueError):
    def __init__(self, code: str, detail: str): ...

def load_map(map_id: str, root: str = MAP_DATA_DIR) -> MapData:
    """读取 <root>/<map_id>.json 并做结构校验。"""
```

校验规则（loader 内完成）：

- `bounds` 必须 `left < right`、`top < bottom`。
- foothold / portal / ladder 的坐标必须落在 `bounds` 内。
- `id` 在各自集合内唯一；重复直接 `MapDataError("duplicate_id", ...)`。
- 缺文件抛 `MapDataError("not_found", ...)`，不返回空对象。

### 5.3 小地图定位：`src/vision/minimap.py`

```python
@dataclass(frozen=True)
class MinimapFix:
    roi: tuple[int, int, int, int]
    dot: tuple[int, int]          # 小地图内像素坐标
    confidence: float

class MinimapLocator:
    def __init__(self, cfg: MinimapConfig): ...
    def locate(self, frame_bgr: np.ndarray,
               last: MinimapFix | None = None) -> MinimapFix | None:
        """深色画布检测 + HSV 黄点二遍扫描；找不到返回 None。"""
```

实现要点：

1. 深色画布：灰度阈值 `V <= 60` 的连通域，宽高比 1.5~3.0，面积不小于 80×60。
2. 黄点：HSV `[18,90,90] ~ [38,255,255]`，面积 2~64px；多个点时优先离 `last.dot` 最近，否则取离画布中心最近。
3. 连续 `MINIMAP_CONFIRM_FRAMES=2` 帧命中才输出，避免过场动画误判。

### 5.4 世界坐标：`src/navigation/world_locator.py`

```python
@dataclass(frozen=True)
class WorldPose:
    x: float
    y: float
    confidence: float
    source: str                   # "minimap" | "screen" | "dead_reckon"

class WorldLocator:
    def __init__(self, map_data: MapData,
                 pixels_per_world: float = SCREEN_PIXELS_PER_WORLD): ...
    def update(self, fix: MinimapFix | None,
               player_screen: tuple[float, float] | None,
               now: float) -> WorldPose | None:
        """小地图优先；两帧之间用屏幕位移积分补平滑。"""
```

换算：

```text
nx = (dot_x - minimap.x) / minimap.w
ny = (dot_y - minimap.y) / minimap.h
world_x = bounds.left + clamp(nx, 0, 1) * (bounds.right - bounds.left)
world_y = bounds.top  + clamp(ny, 0, 1) * (bounds.bottom - bounds.top)
```

小地图丢失时，用 `player_screen` 的帧间位移 / `pixels_per_world` 做 dead reckoning，`confidence` 随时间衰减；超过 2s 没有小地图就返回 `None`，不要无限积分。

### 5.5 地图名识别：`src/vision/map_ocr.py`

```python
@dataclass(frozen=True)
class MapNameMatch:
    map_id: str
    name: str
    score: float

class MapNameRecognizer:
    def __init__(self, templates_dir: str,
                 threshold: float = MAP_NAME_MATCH_THRESHOLD): ...
    def read(self, frame_bgr: np.ndarray,
             roi: tuple[int, int, int, int]) -> MapNameMatch | None:
        """对地图名 ROI 做多尺度模板匹配，取最高分。"""
```

- Phase 1 用模板匹配（`cv2.matchTemplate` + `TM_CCOEFF_NORMED`，尺度 0.9/1.0/1.1），不引入 tesseract 二进制依赖。
- 模板来自真机截图，放 `assets/map_names/<map_id>.png`；仓库当前没有该目录，需要新建并纳入发版检查。
- 匹配分低于阈值返回 `None`，由状态机决定重试/失败。

### 5.6 切图状态机：`src/navigation/map_context.py`

```python
class MapPhase(Enum):
    UNKNOWN = "unknown"
    IDENTIFYING = "identifying"
    READY = "ready"
    SWITCHING = "switching"
    FAILED = "failed"

@dataclass(frozen=True)
class MapSnapshot:
    phase: MapPhase
    map: MapData | None
    pose: WorldPose | None
    reason: str

class MapContext:
    def __init__(self, index: MapIndex, ocr: MapNameRecognizer,
                 locator: WorldLocator): ...
    def update(self, frame_bgr: np.ndarray,
               player_screen: tuple[float, float] | None,
               now: float) -> MapSnapshot: ...
```

状态迁移：

- `UNKNOWN → IDENTIFYING`：首帧开始识别。
- `IDENTIFYING → READY`：连续 `MAP_CONFIRM_FRAMES=3` 帧同名，且小地图黄点有效。
- `READY → SWITCHING`：地图名变化，或小地图黄点单帧跳变超过 `MAP_SWITCH_JUMP_PX=24`。
- `SWITCHING → READY`：连续 3 帧新图同名 + 黄点有效。
- `SWITCHING` 超过 `MAP_SWITCH_TIMEOUT=5.0s` → `FAILED`；调用方必须释放按键，回城/重登由上层实现。

### 5.7 梯绳感知：`src/vision/ladder.py` + detector 小改

优先复用模型已有的 `Ladder` 类，而不是另做模板：

1. `YoloDetector.__init__` 增加 `self.ladder_ids`。
2. `self.class_filter = sorted(player_ids | monster_ids | ladder_ids)`。
3. `FrameDetections` 增加 `ladders` 字段，`_parse` 把 Ladder 放进 `ladders`，**不要放进 monsters**。

```python
@dataclass(frozen=True)
class LadderPercept:
    x: float
    y_top: float
    y_bottom: float
    direction: str                # "up" | "down"
    score: float

class LadderPerceiver:
    def perceive(self, frame_bgr: np.ndarray,
                 player_box: tuple[float, float, float, float],
                 ladders: tuple[Ladder, ...]) -> LadderPercept | None: ...
    def alignment_error(self, percept: LadderPercept,
                        player_box: tuple[float, float, float, float]) -> float: ...
```

抓附判定：`abs(player_feet_x - percept.x) <= LADDER_ALIGN_TOLERANCE(6px)`，且脚底 y 落在 `[y_bottom - 10, y_bottom + 30]`；满足后按上/下键，否则先左右微调。没有 `ladders` 地图数据时，用模型 Ladder 框作为感知源。

### 5.8 血/蓝条读数：`src/vision/bars.py`

```python
@dataclass(frozen=True)
class BarReading:
    ratio: float
    valid: bool
    fill_px: int

class BarReader:
    def __init__(self, region: dict, kind: str,
                 base_size: tuple[int, int] = BAR_BASE_SIZE): ...
    def read(self, frame_bgr: np.ndarray) -> BarReading:
        """按颜色列填充宽度归一化，而不是整块 ROI 的像素占比。"""
```

算法：

1. 按基准尺寸取 ROI，裁掉 `BAR_INNER_MARGIN=2` 边框。
2. HSV 掩码后按列统计：该列颜色像素 ≥ 内高 50% 记为填充列。
3. 从左边缘找连续填充段，`ratio = run_len / inner_w`。
4. `valid=False`：ROI 越界、连续段 < `BAR_VALID_MIN_RUN=3` 且不是 0、连续 3 帧比例跳变 > 0.3。

这样 `ratio=0` 表示空条，`ratio=1` 表示满条，和 `HP_THRESHOLD=0.5` 的语义一致；`POTION_MIN_VALID` 只用于“无效读数”判断，不再和真实低血混在一起。

### 5.9 配置新增键（继续放在 `src/config.py`）

```python
# 地图/定位
MAP_DATA_DIR = "map_data"
MAP_NAME_ROI = (10, 10, 220, 24)
MAP_NAME_MATCH_THRESHOLD = 0.86
MAP_CONFIRM_FRAMES = 3
MAP_SWITCH_TIMEOUT = 5.0
MAP_SWITCH_JUMP_PX = 24

# 小地图
MINIMAP_REGION = (10, 10, 180, 110)      # 自动检测失败时的兜底
MINIMAP_YELLOW_HSV = ((18, 90, 90), (38, 255, 255))
MINIMAP_DOT_AREA = (2, 64)
MINIMAP_CONFIRM_FRAMES = 2

# 世界坐标
SCREEN_PIXELS_PER_WORLD = 1.0

# 梯绳
LADDER_ALIGN_TOLERANCE = 6
LADDER_FOOT_GAP = (-10, 30)

# 血/蓝条
BAR_INNER_MARGIN = 2
BAR_VALID_MIN_RUN = 3
```

所有 HSV 与 ROI 数值必须用真机日志做前后对比后再定稿，不能凭感觉调。

### 5.10 自检脚本与断言

| 脚本 | 最小断言 |
|---|---|
| `tools/verify_map_loader.py` | 3 份 fixture：合法图返回 `MapData`；`bounds` 反序抛 `MapDataError("bad_bounds")`；重复 portal id 抛 `duplicate_id`；缺文件抛 `not_found` |
| `tools/verify_minimap_locate.py` | 合成 1366×768：深色画布 + 黄点 (100,80) → 返回点误差 ≤2px；全黑帧 → `None`；亮背景 → `None`；两个黄点 → 选离 `last` 最近 |
| `tools/verify_world_locator.py` | 地图 bounds `(-1500,-900,1500,900)`、minimap 200×120：左上角点 → `(-1500,-900)` ±1；同一点连续两帧 → 世界坐标不漂移；黄点丢失 1 帧 → `source="screen"`，超过 2s → `None` |
| `tools/verify_map_ocr.py` | 用 `cv2.putText` 生成模板图 → 自匹配 ≥0.99 且返回正确 `map_id`；随机噪声 → `None`；连续 3 帧同名 → `READY`，1 帧 → `IDENTIFYING` |
| `tools/verify_map_context.py` | 模拟“旧图 READY → 黄点跳变 → 新图 3 帧同名” → `SWITCHING` 后 `READY`；新图一直识别不到 → 5s 后 `FAILED` 且 `reason` 非空 |
| `tools/verify_ladder_align.py` | 玩家脚底 x=100、梯 x=100 → 误差 0、可抓附；x=120 → 误差 20、不可抓附；`direction` 按上下分布正确 |
| `tools/verify_bars.py` | 105×14 ROI 画 0/20/50/100% 填充 → `ratio` 误差 ≤0.07 且 `valid=True`；全黑 ROI → `valid=False`；ROI 越界 → `valid=False` |
| `tools/verify_yolo_logic.py`（扩展） | Ladder 只进 `ladders` 不进 `monsters`；`PLAYER_GRACE_SEC` 之后不再复用上一帧本体；`class_filter` 同时含 Player/Monster/Ladder |

## 6. 建议实施顺序

1. **P0 可运行性**：补模型/资产与启动校验（`tools/verify_assets.py`），保证 clone 后可复现。
2. **P0 读数**：先重写 `bars.py` 的归一化与 `valid` 语义，用真机截图做 0/25/50/75/100% 五点标定。
3. **P0 本体**：统一 grace 到 `PLAYER_GRACE_SEC`；加“上一帧 ID/位置 + 小地图”双源；丢失超过阈值时显式停机而不是盲走。
4. **P0 地图**：`map_data` schema + loader，先手写 1 张训练地图验证；再接小地图与地图名。
5. **P0 切图**：`MapContext` 状态机，先做“识别 + 确认 + FAILED 停机”，回城/重登留给上层。
6. **P1 梯绳**：打开 detector 的 Ladder 类，做感知与对齐；含梯绳地图的优先级升到 P0。
7. **P1 效率**：把攻击/跳跃阈值从绝对像素改为按客户区高度归一化；补目标在平台边缘的跳/走策略。
8. **P2 防封**：去掉每帧 `SetForegroundWindow`（[main.py:283](file:///workspace/Auto-main-007pcjr3/src/main.py#L283)），加随机停顿时长、攻击间隔抖动、操作频率上限；这部分最后做，先保证功能正确。

## 7. 真机待验清单（静态体检无法替代）

- `models/best.pt` 实际是否存在、names 是否仍是 8 类、`Player` 是否会把 NPC 框进去。
- 1366×768 下 `HP_BAR_REGION` / `MP_BAR_REGION` 是否正好命中血蓝条；换 1280×720、1920×1080 各测一次。
- 地图名文字位置、小地图深色画布位置、黄点 HSV 实测范围。
- 角色走到地图左右边缘时是否会被 420px 锚点丢弃；传送/回城后落点靠边是否丢失。
- 含梯绳地图是否卡平台；`Ladder` 类实际召回率。
- 每项 HSV/ROI 调整都要附真机日志前后对比（团队红线）。

## 8. 复现命令

```bash
cd /workspace/Auto-main-007pcjr3
git log --all --oneline
find . -path ./.git -prune -o -type f -print
grep -rn "ladder\|foothold\|portal\|minimap\|ocr\|matchTemplate" src tools
python -m compileall -q src tools
python - <<'PY'
from src.utils import is_on_same_platform, select_nearest_monster
# 纯 stdlib 复现同层/异层/迟滞行为
PY
```

沙箱内 `python -m tools.verify_yolo_logic` 会因缺少 `numpy`/`ultralytics` 失败，需在 Windows 真机环境运行；本次未安装任何依赖。

---

**体检结论**：Auto-main 的视觉部分只有“YOLO 检测 + 两块 HSV 血条”可用；地图、切图、世界坐标、梯绳、死亡恢复均为 0。优先修 P0 的“可运行、读数、本体丢失、地图/切图”五项，否则任何“自动练级”描述都不成立。
