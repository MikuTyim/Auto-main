# CV 血条检测接线评估（只读，未改代码）

评估对象：Auto-main（`/workspace/Auto-main-61775anq`，分支 `trae/agent-b21bed9572ef065b`，HEAD `112ffca`）
评估方式：只读代码 + `python -m compileall -q src tools` 语法检查。**未修改任何源文件、未提交。**

---

## 0. 结论摘要

1. **坐标系是自洽的，但只靠"隐式契约"成立**：`get_window_rect()` 走的是 `GetClientRect + ClientToScreen`，帧是纯客户区、无边框，而 `HP_BAR_REGION` 也是客户区坐标 —— 两者能对上。但兜底路径 `GetWindowRect` 会把标题栏/边框算进来，此时 ROI 整体下移约一个标题栏高度，静默错位。这条兜底目前是**无标记**的，必须在帧上带坐标系标签。
2. **现有 `detect_hp_bar` 返回的是"ROI 内彩色像素面积占比"，不是血量比例**。ROI 是 105×14=1470 px，血条带边框/阴影时满血也只能读到约 0.84；`HP_THRESHOLD=0.5` 实际触发点约在视觉 59%。接新接口时**不能沿用 0.5 这个数**，必须重标定。
3. **无效读数与真实空血没有区分**：ROI 取不到时返回 `1.0`（永不补药），ROI 全黑时返回 `0.0`（被判为无效，也不补药）。两种情况都"安全但静默"，且方向相反。`BarReading.valid/reason` 正是为此而设，但必须明确 **invalid ≠ 0 ≠ 满血**。
4. **`auto_heal` 没有任何连续帧确认**：单帧噪声即可触发喝药，0.3s 冷却后若读数仍低会继续喝。新检测的 `confidence` 若不接进决策，等于白算。
5. **接线最小改动点只有 1 处**：[src/main.py](file:///workspace/Auto-main-61775anq/src/main.py#L284-L286) 的两行 `detect_both` / `auto_heal`。可以做到 `auto_heal` 签名、返回值、`verify_yolo_logic` 全部不动。

---

## 1. 现状事实核对

### 1.1 抓帧链路与客户区

| 环节 | 位置 | 事实 |
|---|---|---|
| 窗口定位 | [window_manager.py#L12-L34](file:///workspace/Auto-main-61775anq/src/window_manager.py#L12-L34) | 主路径 `GetClientRect` + 两次 `ClientToScreen`，得到**屏幕坐标下的客户区矩形**（不含标题栏/边框）。异常时才退回 `GetWindowRect`。 |
| 截帧 | [window_manager.py#L87-L111](file:///workspace/Auto-main-61775anq/src/window_manager.py#L87-L111) | `mss.grab(rect)` → `np.array` → `img[:, :, :3]`。mss 在 Windows 返回 **BGRA**，切前 3 通道后是 **BGR**，与 `cv2.COLOR_BGR2HSV` 一致。 |
| 帧尺寸 | 同上 | 帧高宽 **严格等于客户区**（不含边框、不含标题栏），左上角对应客户区 `(0,0)`。 |
| 取帧时机 | [main.py#L272-L283](file:///workspace/Auto-main-61775anq/src/main.py#L272-L283) | 先 `capture(rect)`，**后** `ensure_foreground(hwnd)`。mss 抓的是屏幕像素，若游戏被其它窗口压住，ROI 里读到的是别的窗口内容。 |

**结论**：`HP_BAR_REGION = {x:503, y:750, w:105, h:14}` 是客户区坐标，与帧坐标原点一致，所以**窗口移动不影响 ROI**（ROI 是相对帧的，不是相对屏幕的）。这一点现有实现是对的，不需要为窗口移动做任何补偿。

危险点在于 `y+h = 764`，距 768 只有 **4 px**：
- 帧高只要比 768 少 5 px（窗口微调、任务栏预留、非整数缩放取整），`extract_bar_roi` 就会静默裁掉底部，`ratio` 随裁剪面积漂移；
- 底部若压着聊天栏/快捷栏，被算作"非彩色"会拉低比例。

### 1.2 ROI 换算（缩放 / DPI / 非 1366×768）

[ui_detector.py#L19-L32](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L19-L32)：

```python
sx = img.shape[1] / 1366.0
sy = img.shape[0] / 768.0
x,y,w,h = round(x*sx), round(y*sy), max(1,round(w*sx)), max(1,round(h*sy))
```

| 场景 | 实际行为 | 判定 |
|---|---|---|
| 窗口移动 | ROI 不变 | 正确 |
| 等比放大到 1920×1080 | `sx=sy≈1.405`，ROI → `(707,1054,148,20)` | 正确，前提是游戏 HUD 随分辨率等比缩放 |
| 非等比（如 1600×768） | x/y 各自缩放，横向拉伸 | 勉强可用；血条会被拉宽，`ratio` 仍按面积算，可接受 |
| 帧比 1366×768 小 | 坐标等比缩小 | 可用，但 750/768 的贴边问题被放大 |
| **游戏内 UI 缩放**（分辨率不变、只缩放 HUD） | **没有任何补偿**，ROI 直接打空 | ❌ 高风险，见 §5 |
| **DPI ≠ 100%** | 取决于进程是否 DPI-aware。仓库**没有**显式 `SetProcessDpiAwareness`；`mss.mss()` 在 Windows 上会尝试设置 DPI 感知，而 `ScreenCapture` 在 `__init__` 里先构造、`get_window_rect` 在循环里后调用 —— 顺序恰好成立，但这是**隐式时序契约**。 | ⚠️ 换机器/改构造顺序就可能出现"帧尺寸 ≠ 客户区尺寸"的错位 |

`scale_region` 的异常兜底是 `return dict(region)`：缩放失败时**返回未缩放的 1366×768 坐标**，在 1080p 下就是错位，且无日志。这是"静默降级"。

### 1.3 现有 `ui_detector` 与 `auto_heal` 的契约

**返回值契约**

| 函数 | 返回 | 无效时 |
|---|---|---|
| [`UIDetector.detect_hp_bar`](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L65-L115) | `float 0..1`，同时写 `self.hp_percentage` | ROI 为空/尺寸 0 → **`1.0`**；ROI 全黑（0 彩色像素）→ **`0.0`** |
| [`detect_mp_bar`](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L117-L152) | 同上（蓝 H 100–130） | 同上 |
| [`detect_both`](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L154-L166) | `(hp, mp)` 二元组 | 同上 |
| [`need_heal`](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L168-L174) | `bool`，用 `HP_THRESHOLD=0.5` | — |

**`auto_heal` 契约**（[controller.py#L206-L226](file:///workspace/Auto-main-61775anq/src/controller.py#L206-L226)）

```python
def auto_heal(self, hp_percent, mp_percent, last_heal_time=None) -> float
```

- 先 `float(hp_percent)` —— **传 `None` 或 dataclass 会直接抛 TypeError**，适配层必须先降级成 float；
- 冷却 `HEAL_COOLDOWN = 0.3s`，HP/MP **共用**同一个冷却令牌；
- 触发条件：`POTION_MIN_VALID(0.01) < v < HP_THRESHOLD(0.5)`，严格不等号：`v == 0.01` 或 `v == 0.5` 都不喝；
- 返回值是"新的上次补药时间"，`main` 存回 `self.last_heal_time`（[main.py#L285-L286](file:///workspace/Auto-main-61775anq/src/main.py#L285-L286)）；
- **无连续帧确认、无迟滞、无恢复观察期**：喝完 0.3s 后只要读数还 <0.5 就继续喝。药水回血有 0.3~1s 延迟，这一条会导致**连喝 2~4 瓶**，是现存行为，不是新引入的。
- 阈值是 **import 时按值绑定**的模块常量（`from .config import HP_THRESHOLD`），运行时改 `config.HP_THRESHOLD` 不生效。新增键同理，必须显式 import 或经参数传入。

**已有一条配套告警**：[main.py#L287-L293](file:///workspace/Auto-main-61775anq/src/main.py#L287-L293) 在 `hp <= 0.01 且 mp <= 0.01` 时限频 5s 警告一次。注意：ROI 完全取不到时返回的是 `1.0`，这条告警**永远不会触发**，属于覆盖缺口。

### 1.4 算法层面的硬事实

HP 掩码 = 红 `H∈[0,10]∪[170,180]` + 绿 `H∈[40,80]`，`S,V ≥ 50`。

- **H∈(10,40) 的橙/黄区间完全没覆盖**。冒险岛血条中段常见黄/橙渐变，这段会被算成"非血量"，读数偏低 → 提前喝药。
- **H∈(80,100) 没覆盖**，MP 青蓝渐变会漏。
- 面积占比 ⇒ 满血上限受 ROI 内边距/边框/阴影限制。按 ROI 105×14、血条实际绘制约 101×10 估算，满血读数约 **0.68~0.84**，且低血量时右端高光/抗锯齿会让读数**非线性**。
- `S ≥ 50` 会把深色背景（S 高 V 低）排除，但地图亮色地形（草、雪）也可能落进掩码 → 若 ROI 打偏到场景，会读出随机值。

---

## 2. 新接口设计（`BarReading`）

建议**新开文件** `src/hp_bar.py`（只依赖 cv2/numpy，不 import win32，方便离线单测），`ui_detector.py` 保留为旧适配层。不要在 7.6k 行的巨型文件里继续加；本仓库虽无巨型文件，但把"纯函数检测"和"有状态适配"分开，才能让 `verify_*` 在无 win32 环境下跑。

### 2.1 数据结构语义（必须写死，避免误用）

| 字段 | 类型 | 语义 | 消费方怎么用 |
|---|---|---|---|
| `ratio` | `float` | 血槽**有效内宽**上的填充比，`0..1`；`valid=False` 时**无意义，禁止使用** | 只在 `valid` 时喂 `auto_heal` |
| `confidence` | `float 0..1` | "这一帧确实找到一个血条"的置信度（结构分，不是血量） | `< HP_BAR_MIN_CONFIDENCE` → 视为无效 |
| `valid` | `bool` | `roi` 在帧内 **且** 找到合格血条 **且** `confidence` 达标 | 唯一准入门槛 |
| `bbox` | `tuple(x,y,w,h)` | **全帧坐标**（已还原缩放），供可视化/日志/问题复现 | 直接画框 |
| `method` | `str` | `"cv_width"` / `"cv_area"` / `"legacy_hsv"` / `"hold"` / `"none"` | 日志区分来源 |
| `reason` | `str` | `"ok"` / `"roi_out_of_frame"` / `"roi_too_small"` / `"no_bar"` / `"low_confidence"` / `"empty_frame"` / `"low_hp_dark"` | 告警文案 + 自检断言 |

关键约束：**`ratio=0.0` 只允许在"确实检测到血条且血槽为空"时出现**；取不到就 `valid=False`，`ratio` 置 `0.0` 但 `reason` 必须非 `"ok"`。这样 §1.3 里"0.0 vs 1.0 语义打架"的问题被彻底拆开。

### 2.2 算法建议（比面积法稳）

```
1) 帧/ROI 校验：空帧 → empty_frame；ROI 越界裁剪后 < MIN_ROI_PX → roi_out_of_frame
2) BGR→HSV，按 profile（hp: 红+绿+黄 10-40；mp: 蓝+青 80-130）出掩码
3) 逐行（取 ROI 中间 20%~80% 行）求"最长连续彩色 run"
4) 取各 run 宽度的中位数 W_run，并记录其左右端点 → 得到血槽右端
5) 参考内宽 W_ref：优先用"整行彩色包络宽"（满血时 = 血槽宽）；检测不到包络则用
   ROI 宽 × HP_BAR_INNER_RATIO（默认 0.96，可校准）
6) ratio = clamp(W_run / max(1, W_ref), 0, 1)
7) confidence = min(1, W_run / MIN_RUN_PX) * 行一致性 * 颜色纯度
   行一致性 = 1 - std(run_w)/max(1, mean(run_w))
   颜色纯度 = 掩码像素数 / (run 宽 × 行高)
8) valid = conf >= HP_BAR_MIN_CONFIDENCE and W_ref >= MIN_BAR_W and W_run >= MIN_RUN_PX
```

相比面积法，`W_run/W_ref` 对 ROI 内边距、条高、抗锯齿不敏感，且**满血能稳定读 1.0**，阈值不需要再"猜偏移量"。

### 2.3 建议签名（纯函数，可离线测）

```python
# src/hp_bar.py
from dataclasses import dataclass
from typing import Optional, Tuple

@dataclass(frozen=True)
class BarReading:
    ratio: float
    confidence: float
    valid: bool
    bbox: Tuple[int, int, int, int]
    method: str
    reason: str

def detect_hp_bar(frame_bgr, roi=None, cfg=None) -> BarReading: ...
```

`roi=None` → 用 `cfg["roi"]`（缺省 `config.HP_BAR_REGION`）；`cfg=None` → 读 `config` 里的新常量。**不在函数内做任何 I/O、不做状态保持**，N-of-M 确认放到调用方。

---

## 3. 接线方案

### 方案 A（推荐先做，最小改动，可回滚）

目标：`main.py` 主循环只改 2~4 行，`auto_heal` 零改动，旧接口保留。

1. 新增 `src/hp_bar.py`（纯函数 + `BarReading`）。
2. 在 [ui_detector.py#L65-L115](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L65-L115) 的 `detect_hp_bar` 内做**委托 + 回退**，签名 `detect_hp_bar(self, img) -> float` **保持不变**：
   - 新方法 `valid` → 返回 `ratio`（并缓存最近一次 `BarReading` 到 `self.last_hp_reading` 供 UI/日志）；
   - `valid=False` 且 `HP_BAR_FALLBACK_TO_LEGACY` → 跑原 HSV 面积法，`method="legacy_hsv"`；
   - 两者都无效 → 返回**上一帧有效值**（`hold`，最多 `HP_BAR_HOLD_SEC` 秒），超过就返回 `0.0` 并在 `reason` 标注。
     这里**不要**返回 `1.0`，否则会退化成"永远不补药"。
3. `detect_mp_bar` 同样委托（profile=mp）。
4. `main.py`：`detect_both` 那行不动；在它之后加**确认逻辑**（见方案 B 第 3 条），或者干脆第一阶段不加，先只加日志。

好处：`auto_heal`、`verify_yolo_logic`、`UIVisualizer` 全都不受影响；出现问题时把 `HP_BAR_METHOD="legacy"` 一键回退。

### 方案 B（完整，含确认与可视化）

| # | 文件 | 函数/行 | 改动 |
|---|---|---|---|
| 1 | `src/hp_bar.py`（新增） | `detect_hp_bar` / `BarReading` | 纯函数检测 |
| 2 | [config.py#L74-L81](file:///workspace/Auto-main-61775anq/src/config.py#L74-L81) | 常量区 | 追加 §4 的键，**旧键一个不动** |
| 3 | [main.py#L284-L286](file:///workspace/Auto-main-61775anq/src/main.py#L284-L286) | `run()` 循环 | 1) 取 `BarReading`；2) N-of-M 确认；3) `valid` 才转 float 喂 `auto_heal`；4）invalid 时沿用上一有效值并限频告警 |
| 4 | [main.py#L287-L293](file:///workspace/Auto-main-61775anq/src/main.py#L287-L293) | 无效读数告警 | 由"HP/MP 都 <=0.01"改为"`reason != ok` 持续 N 秒"，覆盖 ROI 打空（旧逻辑覆盖不到） |
| 5 | [main.py#L352-L363](file:///workspace/Auto-main-61775anq/src/main.py#L352-L363) | 2s 状态日志 | 加 `hp=xx.x%(c=0.93,cv)`，出问题时一眼看出是读数低还是检测失效 |
| 6 | [main.py#L246](file:///workspace/Auto-main-61775anq/src/main.py#L246) / [ui_detector.py#L177-L222](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L177-L222) | `draw_ui_info` | 加**可选**参数 `bar_info=None`（默认不变），画 `bbox` + `ratio/conf/reason`，颜色按 `valid` 分绿/黄/红 |
| 7 | [controller.py#L206-L226](file:///workspace/Auto-main-61775anq/src/controller.py#L206-L226) | `auto_heal` | **第一阶段不改签名**。确认/迟滞放在 main，避免动这个"按键"路径 |

### 3.1 确认与迟滞（放在 main，不进 controller）

```
hist = deque(maxlen=HP_BAR_CONFIRM_WINDOW)     # 默认 5
每帧 append 当前有效 ratio；invalid 不 append（用 hold 值）
need_heal = 最近 CONFIRM_FRAMES(3) 个样本全部 < HP_THRESHOLD
          且 距上次喝药 >= HEAL_COOLDOWN
          且 当前 ratio 相对"上次喝药时刻"的涨幅 < HP_BAR_REARM_DELTA（默认 0.15）
触发后记 pre_heal_ratio；直到 ratio > pre_heal_ratio + REARM_DELTA 才重新武装
```

最后一条是新增收益：解决 §1.3 的"药水回血延迟导致连喝"。**它不影响退出/抬键链路**，只影响"要不要按 1/2 键"，红线安全。

### 3.2 旧检测保留方式

- `HP_BAR_METHOD`: `"cv"`（默认，新方法） / `"legacy"`（纯旧 HSV 面积） / `"shadow"`（两者都跑，只用新值，分歧 > 0.15 时打日志）。
- `method` 字段天然区分来源；日志与 `draw_ui_info` 都会打出来。
- `"shadow"` 是**上线首周的推荐档**：不改行为，只收集"新旧读数分歧"数据，用来定 `HP_THRESHOLD` 的新基准。

---

## 4. 配置键建议（`src/config.py`，纯常量，追加不删）

> 本仓库不是 YAML 深合并，`config.py` 就是普通模块；但"只增不删、语义不变"同样适用 —— `controller.py` / `ui_detector.py` 都按值 import，改名会直接 ImportError。

| 键 | 类型 | 建议默认 | 语义 / 为什么需要 |
|---|---|---|---|
| `HP_BAR_ENABLED` | bool | `True` | 总开关；关掉后完全走旧 `detect_both`，用于线上应急 |
| `HP_BAR_METHOD` | str | `"shadow"` | `cv` / `legacy` / `shadow`；见 §3.2 |
| `HP_BAR_ROI` | dict | 同 `HP_BAR_REGION` | 新方法的 ROI。**独立键**，这样旧路径坐标不被污染，便于 A/B |
| `HP_BAR_ROI_MODE` | str | `"scale"` | `scale`（按 `BAR_BASE_SIZE` 等比）/ `fixed`（像素原样）/ `search`（在 ±HP_BAR_SEARCH_PAD 内自动找条） |
| `HP_BAR_SEARCH_PAD` | int | `12` | `search` 模式的搜索边距（px），应对游戏内 UI 缩放 |
| `HP_BAR_HUE_RANGES` | list | `[(0,10),(10,40),(170,180),(40,80)]` | 补上橙/黄区间；每项 `(lo,hi)` |
| `HP_BAR_SAT_MIN` / `HP_BAR_VAL_MIN` | int | `50` / `40` | 掩码下限；V 调到 40 是为了暗场景 |
| `HP_BAR_MIN_CONFIDENCE` | float | `0.60` | 置信门槛，低于即 `valid=False`。宁可不喝，不可乱喝 |
| `HP_BAR_MIN_RUN_PX` | int | `6` | 最短有效填充宽度（px），挡住"单个亮点" |
| `HP_BAR_MIN_BAR_W` | int | `24` | 血槽参考宽度下限，挡住"只看到一个角" |
| `HP_BAR_INNER_RATIO` | float | `0.96` | 找不到包络时，`W_ref = ROI_w × 该值`；首次标定用 |
| `HP_BAR_CONFIRM_FRAMES` | int | `3` | 连续确认帧数（§3.1） |
| `HP_BAR_CONFIRM_WINDOW` | int | `5` | 滑动窗口长度 |
| `HP_BAR_HOLD_SEC` | float | `0.6` | 无效时沿用的最长时间；超时按无效处理（不补药 + 告警） |
| `HP_BAR_REARM_DELTA` | float | `0.15` | 喝药后需看到涨幅才重新武装（防连喝） |
| `HP_BAR_FALLBACK_TO_LEGACY` | bool | `True` | 新方法无效时是否回退旧 HSV |
| `HP_BAR_LOG_READING_SEC` | float | `5.0` | 读数/置信度周期性日志间隔（0 = 关） |
| `HP_BAR_UI_SHOW` | bool | `True` | 预览窗是否画 bbox/ratio/conf |

**阈值必须一起重标定**：`HP_THRESHOLD` / `MP_THRESHOLD` 现在是"ROI 面积占比"口径（满血≈0.84 → 0.5 实际约等于 59% 血）。换成"血槽内宽比值"后满血=1.0、半血=0.5，语义才对。建议新方法上线时把 `HP_THRESHOLD` 一次性改成 `0.55`，并在 `"shadow"` 模式跑两天确认分歧，再切 `"cv"`。`POTION_MIN_VALID` 语义不变，继续挡"0 读数狂喝"。

`MP_BAR_REGION` 保持原样即可；MP 用同一函数 + `profile="mp"`，不改接口。

---

## 5. UI 是否显示读数与置信度

**建议显示，但只在预览窗（`SHOW_WINDOW`），不加额外窗口。**

理由：
- 现有预览已画 HP/MP ROI 框与百分比（[ui_detector.py#L177-L222](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L177-L222)），但**框是按 `scale_region` 重算的，不是检测真实位置**；接线后改成画 `bbox`，能让"ROI 打偏"一眼可见 —— 这正是当前最难排查的故障。
- 置信度是判断"读数是真低还是检测失效"的唯一线索；没有它，线上日志里 `hp=0.0` 无法区分死亡、遮挡、ROI 错位。
- 形式建议：`HP: 43.2% (c=0.91, cv)` 一行文字 + 按 `valid` 变色的 bbox；`valid=False` 时打 `HP: -- (reason: no_bar)`，**不要显示 0%**，避免误导人工判读。
- 是否需要独立配置面板：**不需要**。本仓库无 UI 框架（纯 OpenCV 预览 + 控制台），加面板属于范围外。

---

## 6. 风险清单

| # | 风险 | 触发条件 | 后果 | 缓解 | 自检 |
|---|---|---|---|---|---|
| R1 | 多分辨率 HUD 不等比 | 16:10 / 4:3 / 非等比窗口 | ROI 打偏，读数随机 | `ROI_MODE="search"` + 启动时打印 `frame` 与换算后 ROI；ROI 越界直接 `valid=False` | 合成 1920×1080 / 1280×720 帧，断言 ratio 一致 |
| R2 | 窗口边框/标题栏混入 | `GetClientRect` 异常走 `GetWindowRect` 兜底 | ROI 下移约 31px，打到场景 | 在 `get_window_rect` 返回值加 `"space": "client"/"window"` 标记；`space=="window"` 时禁用检测并告警 | 单测兜底分支（monkeypatch `GetClientRect` 抛错） |
| R3 | DPI ≠ 100% | 系统缩放 125/150%，或构造顺序被改 | 帧尺寸 ≠ 客户区，ROI 错位 | 启动时显式 `SetProcessDpiAwareness` 并把 `frame.size` 与 `rect` 对比，不一致就拒绝启动检测 | 真机 100/125/150% 各跑一次，日志比对 |
| R4 | 游戏内 UI 缩放 | 玩家改了游戏 HUD 缩放/分辨率选项 | 条位置整体平移，`scale_region` 无解 | `search` 模式在 `y±PAD` 内找最长彩色行；找不到 → `valid=False` + 明确告警 | 真机切 HUD 缩放，观察 `reason` 与 `bbox` |
| R5 | 血条被遮挡/变色 | 聊天框、伤害飘字、地面高亮、低血量闪烁、橙黄渐变 | 读数跳变 / 偏低 → 提前喝药 | 补 H 10–40；`CONFIRM_FRAMES=3` 滑动确认；`confidence` 门槛 | 合成"半条+随机彩块遮挡"帧，断言 `valid=False` |
| R6 | 读数 0 误喝药 | ROI 全黑、场景纯色 | 0.3s 一轮狂按 1 键 | 沿用现有 `POTION_MIN_VALID`；新接口把"空血槽"与"检测失败"分到 `reason`；`valid=False` 时**保持上一有效值**而不是 0/1 | 单测：全黑帧 → 不调用 `heal()` |
| R7 | 读数 1.0 掩盖失效 | ROI 取不到 | 永不补药，角色被打死也不喝 | 删掉 `detect_hp_bar` 的 `return 1.0` 兜底，改 `reason="roi_out_of_frame"` + 限频告警 | 单测：ROI 越界 → `valid=False`，且 5s 内有 WARN |
| R8 | 药水回血延迟导致连喝 | 喝完 0.3s 血还没回满 | 一次残血喝 2~4 瓶 | `HP_BAR_REARM_DELTA` 涨幅重新武装 | 单测：模拟"3 帧低 → 喝 → 仍低 0.4s"只触发 1 次 |
| R9 | 游戏被其它窗口覆盖 | 预览窗/浏览器压住 ROI | 读到别的窗口像素 → 任意 ratio | 把 `ensure_foreground` 提到 `capture` **之前**（属现有缺陷，改动小）；`confidence` 兜底 | 真机故意遮挡，断言 `valid=False` |
| R10 | 全屏独占抓不到 | 玩家用独占全屏 | 帧全黑 | 启动时检测"连续 N 帧全黑"并提示改窗口化（现有 `error_count` 只处理 `None`） | 真机全屏模式冒烟 |
| R11 | 主循环开销 | 每帧多一次小 ROI 运算 | 60FPS 下可忽略（1470 px） | 不需要跳帧；但要保证 `detect_hp_bar` 无分配大图 | 打点 `time.perf_counter` 单帧 < 1ms |

红线确认：以上全部改动**不触碰** `release_all` / `finally` 抬键链路（[controller.py#L95-L98](file:///workspace/Auto-main-61775anq/src/controller.py#L95-L98)、[main.py#L390-L402](file:///workspace/Auto-main-61775anq/src/main.py#L390-L402)），也不新增退出路径。

---

## 7. 自检建议

### 7.1 新增 `tools/verify_hp_bar.py`（离线，合成帧，不碰窗口/按键）

用纯 numpy 画 1366×768 画布 + 实心条，覆盖：

| 用例 | 输入 | 期望 |
|---|---|---|
| T1 满血 | 条填满 ROI | `ratio ≈ 1.0 (±0.05)`、`valid=True`、`method="cv_width"`、`conf ≥ 0.8` |
| T2 半血 | 填 50% | `ratio ≈ 0.50 (±0.04)` |
| T3 空槽 | 只有边框 | `valid=True`、`ratio ≤ 0.05`、`reason="ok"` |
| T4 全黑帧 | zeros | `valid=False`、`reason="no_bar"`，**`heal()` 未被调用** |
| T5 ROI 越界 | `roi={"x":1300,...}` | `valid=False`、`reason="roi_out_of_frame"`、不抛异常 |
| T6 缩放一致 | 1366×768 与 2732×1536 各画 50% | 两者 `ratio` 差 < 0.03 |
| T7 橙黄条 | H=25 实心条 | `valid=True`（验证 §1.4 补色相） |
| T8 遮挡 | 条上盖 60% 随机彩块 | `valid=False` 或 `conf < MIN`，**不得**触发 `heal()` |
| T9 N-of-M | 2 帧低 + 1 帧高 | 不喝；连续 3 帧低 → 喝 1 次 |
| T10 回药延迟 | 喝后 0.4s 仍低 | 不再喝（`REARM_DELTA` 生效） |
| T11 回退 | `HP_BAR_METHOD="legacy"` | `detect_both` 返回值与改动前逐位一致 |
| T12 `auto_heal` 契约 | 传 `0.0 / 0.01 / 0.5 / 1.0` | 只有 `(0.01, 0.5)` 开区间触发，返回值语义不变 |

断言方式沿用 [verify_yolo_logic.py](file:///workspace/Auto-main-61775anq/tools/verify_yolo_logic.py#L31-L38) 的 `check()` 风格，末尾打印 `通过 N，失败 M` 并 `sys.exit(0/1)`。

### 7.2 回归与运行环境（本沙箱实测）

| 项 | 结果 |
|---|---|
| `python -m compileall -q src tools` | ✅ 通过（exit=0） |
| `python -m tools.verify_yolo_logic` | ❌ 本沙箱 `ModuleNotFoundError: numpy`（还依赖 ultralytics），**只能在 Windows 真机跑** |
| 新增 `verify_hp_bar.py` | 依赖 numpy/cv2，本沙箱同样不可执行；需真机跑。设计上只依赖 cv2+numpy、不 import win32/mss，保证在真机能 `python -m tools.verify_hp_bar` 直接跑 |

### 7.3 真机验收清单

1. `HP_BAR_METHOD="shadow"` 跑 10 分钟，日志里新旧读数分歧 >0.15 的次数（用来定 `HP_THRESHOLD`）。
2. 100% / 125% / 150% DPI 各跑一次，确认日志中 `frame` 尺寸 = 客户区尺寸。
3. 1366×768 与 1920×1080 窗口化各跑一次，确认 `bbox` 始终贴住血条。
4. 切换游戏内 HUD 缩放，确认 `reason` 变化而不是 `ratio` 乱跳。
5. 故意用窗口遮住血条，确认 5s 内出现 WARN 且**没有**喝药。
6. 满血目视 vs 预览窗 `HP:` 读数，误差 < 5%（标定 `HP_BAR_INNER_RATIO`）。
7. 退出链路回归：`q` / F12 / Ctrl+C 各一次，确认方向键抬起（本次改动不应影响，但要跑）。

---

## 8. 改动点汇总（按文件）

| 文件 | 函数 | 行 | 性质 | 阶段 |
|---|---|---|---|---|
| `src/hp_bar.py` | `detect_hp_bar` / `BarReading` / `BarStabilizer` | 新增 | 纯函数检测 + 稳定器 | A |
| [config.py](file:///workspace/Auto-main-61775anq/src/config.py#L74-L81) | 常量区 | 74–81 之后追加 | 只增不删 | A |
| [ui_detector.py](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L65-L152) | `detect_hp_bar` / `detect_mp_bar` / `detect_both` | 65–166 | 委托新实现 + legacy 回退，**签名不变** | A |
| [ui_detector.py](file:///workspace/Auto-main-61775anq/src/ui_detector.py#L177-L222) | `draw_ui_info` | 177–222 | 加 `bar_info=None` 可选参数画 bbox/conf | B |
| [main.py](file:///workspace/Auto-main-61775anq/src/main.py#L284-L293) | `run()` | 284–293 | 取 `BarReading`、确认、invalid 告警 | B |
| [main.py](file:///workspace/Auto-main-61775anq/src/main.py#L352-L363) | `run()` | 352–363 | 状态日志加 hp/mp/conf/method | B |
| [main.py](file:///workspace/Auto-main-61775anq/src/main.py#L246) | `draw_visualization` | 246 | 透传 `bar_info` | B |
| [main.py](file:///workspace/Auto-main-61775anq/src/main.py#L99-L135) | `init()` | 99–135 | 启动打印 frame 尺寸/换算后 ROI；DPI 与坐标系校验 | B |
| [window_manager.py](file:///workspace/Auto-main-61775anq/src/window_manager.py#L12-L34) | `get_window_rect` | 12–34 | 返回值加 `space` 标记（兼容：新增键，不改旧键） | B |
| `tools/verify_hp_bar.py` | 新增脚本 | — | 12 条离线用例 | A |
| `README.md` | "关键参数"表 | 70–101 | 补新键说明 | 收尾 |

`src/controller.py` 的 `auto_heal` **不在改动清单内**（阶段 A/B 都不改），仅在阶段 C 再评估"用 `BarReading` 直连 + 强行降级"的必要性。

## 9. 明确不做（out of scope）

- 不引入新依赖（OCR 读血量数字、YOLO 血条类别、模板匹配库）。
- 不改 `auto_heal` 签名/返回值、不改 `release_all`、不改 F12/`q` 退出路径。
- 不动 `models/`、`screenshots/`、`logs/`。
- 不把个人分辨率/角色名写成默认值。
- 不提交、不改分支（本次评估保持 `trae/agent-b21bed9572ef065b` 干净）。
