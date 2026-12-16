# CV 血条检测 `detect_hp_bar` 只读验收方案

> 对象：`detect_hp_bar(frame_bgr, roi=None, cfg=None) -> BarReading(ratio, confidence, valid, bbox, method, reason)`
> 仓库：Auto-main（`MikuTyim/Auto-main`，默认分支 `main`）
> 性质：**只读设计**。本次未修改任何 `src/`、`tools/` 文件，未提交，未建 PR。本文档本身是唯一新增文件（未 `git add`）。
> 执行者：守拙（测试与发版保障）。算法实现归视觉负责人，接线归主循环负责人。

---

## 0. 一句话结论

方案可落地，但**有 4 个必须先定死的接口歧义**（§2.1），否则 6 条断言写不实、只能写成"看起来对"。
夹具用**代码生成**而不是提交 PNG：真值来自绘制参数，不来自像素反算。
现有 `UIDetector.detect_hp_bar` 存在结构性偏差与"失败即满血"缺陷，新检测的验收价值主要就在这两处，**对比回归只能做"补药决策级"对齐，不能做像素级相等**。

---

## 1. 现状核查（已读代码，非推测）

| 事实 | 位置 | 对验收的影响 |
|---|---|---|
| 现有 HP 检测是**方法** `detect_hp_bar(self, img) -> float`，无 confidence / valid / bbox / reason | [ui_detector.py](file:///workspace/Auto-main-p9dj7w9n/src/ui_detector.py#L65-L115) | 新接口是**新增**而非改造，无法用旧断言直接套 |
| ROI 固定 `HP_BAR_REGION = x503,y750,105×14`，基准 1366×768 | [config.py](file:///workspace/Auto-main-p9dj7w9n/src/config.py#L75-L77) | ROI 面积 1470 px；`1 px = 0.068%`，`2 px = 1.9%` → 精度门禁 `0.02` 的物理依据 |
| 无检测/越界时返回 **1.0**（满血） | [ui_detector.py](file:///workspace/Auto-main-p9dj7w9n/src/ui_detector.py#L76-L77) | 窗口最小化 / 分辨率异常 → 读成满血 → 不喝药 → 死亡。新检测必须 `valid=False` |
| 比例为 `彩色像素数 / ROI 总像素`，分母含边框与垂直内边距 | [ui_detector.py](file:///workspace/Auto-main-p9dj7w9n/src/ui_detector.py#L104-L113) | 满血也读不到 1.0。按 1px 边框 + 1px 内边距估算，内区占 ROI ≈ **0.67**，即"真实 74% 血"就触发 `HP_THRESHOLD=0.5` 补药 |
| 绿色掩码 `H 40~80` 与红色并联 | [ui_detector.py](file:///workspace/Auto-main-p9dj7w9n/src/ui_detector.py#L89-L102) | ROI 内任何绿色 UI（如 EXP 条、buff）都会虚高。**是否已误读需真机确认**（§6） |
| HP 与 MP 只隔 3 px（608 → 611） | config L75-L76 | 必须测"MP 蓝条不得读成 HP" |
| 调用点只有 `main.py:284` 的 `detect_both()`，消费方 `controller.auto_heal` 把 `<= POTION_MIN_VALID` 当"UI 无效" | [main.py](file:///workspace/Auto-main-p9dj7w9n/src/main.py#L284-L293)、[controller.py](file:///workspace/Auto-main-p9dj7w9n/src/controller.py#L206-L226) | 新接口返回 `None` 会**改变**现有"0.0 视为无效"的语义，需显式接线，属改动风险点 |
| 仓库**没有任何 CI**（无 `.github/`，工作树与 `main` 分支均确认） | `find . -name .github` 为空 | §5 的"CI 白名单"当前没有载体，只能给建库后的建议 |
| `UIDetector` 把读数存在 `self.hp_percentage` | ui_detector.py L16-L17 | 新接口是纯函数，**状态副作用测试**要单列（重复调用结果一致） |

---

## 2. 先决问题（不解决就无法写门禁断言）

### 2.1 接口歧义（需算法/接口方书面确认，验收据此冻结）

| # | 歧义 | 影响 | 建议定法 |
|---|---|---|---|
| Q1 | `roi` 是 `dict{"x","y","width","height"}` 还是 `(x,y,w,h)` 元组 | 决定能否直接喂 `config.HP_BAR_REGION` | 两者都接受，dict 优先（零适配接线） |
| Q2 | `roi=None` 到底是"用 config 的固定区域按帧缩放"还是"全帧搜索" | 决定"ROI 外不误检"的写法与是否可离线门禁 | 推荐 = 固定区域缩放（确定性、可测）；全帧搜索另开 `method="auto"` 分支 |
| Q3 | `bbox` 坐标空间（帧坐标 / ROI 局部）与单位 | IoU 断言、遮挡断言全靠它 | 帧坐标 `(x,y,w,h)` 整数；ROI 局部列为 reject |
| Q4 | `confidence` 的定义与量纲（是否 0~1 概率、无检测时的取值） | 绝对阈值 0.8/0.6/0.35 是否可写死 | 先只做**序关系**断言（clean > 遮挡 > 空白），绝对阈值待标定后冻结 |
| Q5 | `method` 的取值枚举、`reason` 的字典 | 只能断言"非空字符串" | 给出枚举表并写进文档，否则 `reason` 无法用于线上排障统计 |
| Q6 | `cfg` 的键名与默认值来源（`config.py` 常量 / 独立 dict） | 无法写"cfg 生效"测试 | 至少暴露 `min_confidence` / `max_occlusion` / `min_area`，否则阈值不可外部校准 |

**处置**：Q1~Q3 未定前，`verify_hp_bar` 只跑**显式 roi + 帧坐标**用例（可判定）；`roi=None` 与 auto 类用例标记 `PENDING`，**不计入绿也不计为红**，单列打印。

### 2.2 与现有实现的语义冲突（需用户签字，不由我改）

新接口 `ratio=None` 表示"读不到"，而 `controller.auto_heal` 现在把 `hp <= 0.01` 当"UI 无效、不补药"（[controller.py:217](file:///workspace/Auto-main-p9dj7w9n/src/controller.py#L217)）。
→ `None` 的失败语义（fail-open 沿用上次读数 / fail-closed 立即补药）是**玩法决策**，必须写进验收结论让用户确认，不能由测试侧默认。

---

## 3. 合成夹具设计

### 3.1 原则

1. **代码生成，不提交图片**。`tools/fixtures/hp_bar/` 只保留极少量（≤10 张、单张 <50 KB）真实截图金样本；合成夹具由 `tools/hp_bar_fixtures.py` 每次渲染。
2. **真值 = 绘制参数**，不从渲染像素反算。否则渲染器的 1px 量化误差会被当成"算法正确"。
3. **1 px 量化误差必须显式吸收**：`w=105` 时 1 px = 0.95%，故门禁 `0.02`；`w≤60` 或 `h≤8` 时 1 px ≥ 1.6%，单列**诊断组**（不判红也不判绿），否则测的是像素对齐不是算法。
4. 每例带 `expect_valid` 与 `tol`，**不允许在用例里临时放宽 tol**；tol 由用例类别决定，写在表里。
5. 渲染必须确定性（固定 `np.random.default_rng(seed)`），保证 CI 与本地同结果。

### 3.2 夹具规格（dataclass，建议原样落地）

```python
@dataclass(frozen=True)
class BarCase:
    name: str
    w: int                      # 条宽（px，未缩放）
    h: int                      # 条高
    ratio: float | None         # 真值；None = 本帧不应识别为血条
    frame_size: tuple = (1366, 768)
    roi: dict | None = None      # 显式 ROI；None 时按 config.HP_BAR_REGION 缩放
    fill_bgr: tuple = (40, 40, 205)
    empty_bgr: tuple = (26, 22, 26)
    bg_bgr: tuple = (58, 58, 58)
    border_px: int = 0           # 外边框宽度（不计入内区）
    padding_px: int = 0          # 边框内再留的空隙
    gradient: str = ""           # "" | "h"（沿填充方向）| "v"（垂直）
    occlude: tuple | None = None # 相对内区的 (x0,y0,x1,y1)
    occlude_bgr: tuple = (0, 0, 0)
    noise_sigma: float = 0.0
    jpeg_q: int = 0              # >0 时按该质量编码再解码，模拟截图压缩
    blend_white: float = 0.0     # 白色半透明蒙层 alpha
    expect_valid: bool = True
    tol: float = 0.02
    group: str = "A"             # A 精度 / B 尺寸 / C 外观 / D 退化 / E 遮挡 / F 分辨率 / G 负例 / H 稳定
```

渲染函数只做一件事：按 `border_px` + `padding_px` 算出**内区**，按 `ratio` 从左向右填 `fill_bgr`，再叠加渐变/噪声/压缩/遮挡。**永远不会**按像素统计结果去修正 `ratio`。

### 3.3 用例矩阵（约 40 例）

| 组 | 用例 | 关键参数 | 真值 / 期望 |
|---|---|---|---|
| **A 精度基线** | A1 满血 | 105×14，无边框 | `1.00`，`valid=True` |
| | A2 半血 | 同上 | `0.50` |
| | A3 空血 | 同上 | `0.00`（**绝不 1.0**） |
| | A4 四分之一 | 同上 | `0.25` |
| | A5 99% | 同上 | `0.99` |
| | A6 1% | 同上 | `0.01` |
| **B 尺寸** | B1/B2/B3 | 60×8 / 105×14 / 240×28，ratio 0.5 | 三例读数互相 `Δ≤0.02`；B1 归诊断组 |
| | B4/B5/B6 | 105×8 / 60×28 / 240×14 | 非等比尺寸不得改变比例 |
| **C 外观** | C1 水平渐变 | 亮→暗沿填充方向 | `Δ≤0.03` |
| | C2 垂直渐变 | 上亮下暗（防"只扫一行"的低级实现） | `Δ≤0.03` |
| | C3 1 px 边框 | 边框色接近背景 | `Δ≤0.03`（分母必须是内区） |
| | C4 3 px 边+内边距 | 模拟真机 UI 圆角 | `Δ≤0.03` |
| | C5 灰色 UI 面板背景 | 常见真机背景 | `Δ≤0.02` |
| | C6 **亮绿背景** | 复刻旧实现绿掩码误伤 | 不得把背景读成填充（`Δ≤0.03`） |
| | C7 高光/反光带 | 条内 3 px 白高光 | `Δ≤0.03` |
| | C8 右下 1 px 阴影 | 模拟描边 | `Δ≤0.02` |
| **D 退化** | D1 低对比度 | 暗红压暗红 | `Δ≤0.08` 或 `valid=False`；**禁止**"高置信+超差" |
| | D2 高斯噪声 σ=8 | — | `Δ≤0.05` |
| | D3 JPEG q=60 | 截图链路真实压缩 | `Δ≤0.05` |
| | D4 白蒙层 α=0.25 | 技能特效/变暗 | `Δ≤0.08` 或 `valid=False` |
| **E 遮挡** | E1 右侧 50% 黑面板 | 遮挡已填充段 | `ratio ≤ 真值+0.02` 且 `confidence ≤0.6` |
| | E2 中间 20% 遮挡 | 断开但不撕裂 | `Δ≤0.05`，confidence 下降 |
| | E3 遮挡 80% | 基本不可读 | `valid=False` 或 `confidence ≤0.4` |
| | E4 **红色遮挡物** | 用红色 UI 盖住未填充段 | **不得** `ratio > 真值+0.02`（naive 计数必虚高的正是这例） |
| | E5 只盖未填充段 | 可见部分完整 | `Δ≤0.02` |
| **F 分辨率** | F1 1366×768 全帧 | config ROI | `Δ≤0.02` |
| | F2 1920×1080 全帧 | ROI 缩放至 148×20 | `Δ≤0.02` vs F1 |
| | F3 2732×1536（精确 2.0×） | 验证缩放不引入系统性偏差 | `Δ≤0.02`，bbox 缩放后 `IoU≥0.9` |
| | F4 1600×900 | 非整数倍缩放 | 诊断组 |
| **G 安全负例** | G1 ROI 完全越界 | `x = frame_w + 10` | `valid=False`，`ratio is None`，**且 `ratio != 1.0`** |
| | G2 空/单通道/None 帧 | `None`、`(0,0,3)`、灰度 | 不抛异常，`valid=False` |
| | G3 ROI 零宽/负宽 | — | `valid=False` |
| | G4 ROI 纯黑（死亡/切图黑屏） | — | `valid=False`，`ratio != 1.0` |
| | G5 MP 蓝条画面 | 只画蓝条 | `valid=False` 或 `confidence <0.4` |
| | G6 ROI 外画满血红条 + ROI 内 50% | — | 读数等于 0.50（`Δ≤0.01`），bbox 不与 ROI 外交集 |
| | G7 散布红色伤害数字 | ROI 内零星红点，非连续带 | 不得判成 `ratio>0.8` |
| **H 稳定性** | H1 同图连跑 100 次 | — | `p95−p5 ≤ 0.01`，且 `method` 恒定 |
| | H2 调用顺序打乱 | A2 前后夹 G1 | 结果与顺序无关（抓隐藏全局缓存） |
| | H3 喝药动画 0.5→0.7→0.9 | 三帧 | 单调不减，无跳变 >0.05 |

---

## 4. 断言清单（门禁 / 诊断两级）

### 4.1 契约不变量（G0，必须 100% 通过，与精度无关）

| 断言 | 判据 |
|---|---|
| 恒不抛异常 | 全部用例 + `None`/空帧/灰度/负 ROI 均返回 `BarReading`（`main.py` 每帧调用，抛一次就崩主循环） |
| 字段类型 | `ratio: None|float[0,1]`；`confidence: float[0,1]` 且有限；`valid: bool`；`reason: str`；`method: str` 非空 |
| 逻辑自洽 | `valid=False ⇒ ratio is None`；`valid=True ⇒ ratio is not None and 0≤ratio≤1` |
| **禁止默认满血** | 所有 `expect_valid=False` 用例，`ratio != 1.0`（这是旧实现的缺陷，防回归的头号断言） |
| 空血不为满血 | A3 `ratio ≤0.02`，任何路径都不得返回 `1.0` |
| 不修改入参 | 调用前后 `frame_bgr` 哈希一致（`cv2` 原地写很常见） |
| 纯函数 | 同输入重复调用结果逐字段相等；`cfg=None` 与 `cfg={}` 等价 |
| 无状态泄漏 | 调 A2 → 调 G1 → 再调 A2，A2 两次结果一致（旧实现有 `self.hp_percentage`） |
| 导入纯净 | `import src.hp_bar` 后 `sys.modules` 不含 `win32gui`/`pywin32`/`ultralytics`（否则进不了 Linux CI） |
| cfg 真生效 | `cfg={"min_confidence": 0.99}` 时 A1~A6 全部转 `valid=False`（证明 cfg 不是摆设） |

### 4.2 精度门禁（G1）

| 用例组 | 阈值 | 依据 |
|---|---|---|
| A 基线 | `|Δ| ≤ 0.02` | 105 px 条上 2 px 量化 |
| B 尺寸（≥105×14） | `|Δ| ≤ 0.02`，跨尺寸互差 `≤0.02` | 比例必须与像素尺寸无关 |
| C 外观 | `|Δ| ≤ 0.03` | 边框/渐变各占 ~1 px 误差 |
| D 退化 | `≤0.05`（噪声/压缩）/ `≤0.08`（低对比/蒙层），且**允许弃权** | 退化下"读错但高置信"比"弃权"危害大 |
| F 分辨率 | 跨分辨率互差 `≤0.02`，`IoU ≥0.9` | 缩放 1.4056×，整数舍入 ~0.7% |

### 4.3 弃权与安全门禁（G2）

| 断言 | 判据 |
|---|---|
| `valid=False` 的**充分条件**（任一命中即应为 False） | ① 帧为空/非 3 通道；② 裁剪后面积 < `cfg.min_area`（建议 ≥12×4）；③ 无可辨识水平条状结构；④ 遮挡比 > `cfg.max_occlusion`（建议 0.5）；⑤ 对比度 < `cfg.min_contrast`；⑥ 色相不属于 HP 范围（如 MP 蓝条）；⑦ 计算分母为 0 |
| 失败不伪装 | G1/G4/G5：`valid=False` 且 `ratio is None`，`confidence` 低于 clean 组（序关系断言） |
| 遮挡不虚高 | E1/E3/E4：`ratio ≤ gt + 0.02`；遮挡 ≥50% 时 `confidence ≤0.6`（绝对值待 Q4 标定，先做序关系） |
| ROI 外不误检 | G6：`|ratio − 0.50| ≤ 0.01`；`bbox` 与 ROI 外区域无交集 |
| 空血 ≠ 满血 | A3 + G1 + G4 三处交叉断言 |

### 4.4 性能（真机，非 CI）

| 项 | 阈值 | 说明 |
|---|---|---|
| 单帧耗时（1366，ROI 105×14） | 中位 ≤ 5 ms，p99 ≤ 10 ms | 主循环 60 FPS / `INFERENCE_INTERVAL=0.08`，血条检测每帧都跑 |
| 单帧耗时（1920） | 中位 ≤ 10 ms | 面积 1.98× |
| 相对旧实现 | 不得超 3× | 旧实现（cvtColor + 3×inRange + countNonZero）实测应在 0.2~0.5 ms |

---

## 5. 与 `ui_detector` 的对比：回归什么、独有什么

### 5.1 必须回归（共享部分，防"修好一处弄坏另一处"）

| R# | 回归项 | 判据 | 说明 |
|---|---|---|---|
| R1 | **补药决策一致性** | 对 `ratio ∈ {0, 0.05, 0.30, 0.49, 0.51, 0.71, 0.90, 1.00}` 分别跑新旧实现，输出 `need_heal` 表 | 只做决策级对齐。**已知会不一致**：旧实现分母含边框，等效补药点约 74%；差异必须逐条列出交用户签字，不能默默改玩法 |
| R2 | 分辨率缩放 | 1366 vs 1920，旧 `scale_region` 与新缩放结果 `Δ≤0.02` | 旧实现已支持缩放，新实现不得退化 |
| R3 | 越界/空 ROI | 旧返回 `1.0`（缺陷），新必须 `None` | **行为变更**，需同步改 `main.py:287` 的 `POTION_MIN_VALID` 分支；不在本方案内改 |
| R4 | MP 不得读成 HP | 仅蓝条帧：新 `valid=False`/低置信 | 旧实现靠色相天然区分，新实现要显式覆盖 |
| R5 | 耗时 | 见 §4.4 | — |
| R6 | 无状态性 | 新接口不得依赖 `self.hp_percentage` | 旧实现是有状态的；`main.py` 需自行缓存上次读数 |

### 5.2 新检测独有（旧实现没有对应物，是本次的真正增量）

| N# | 用例 | 为什么旧实现做不到 |
|---|---|---|
| N1 | `confidence/valid/reason/method` 四字段 | 旧实现只有裸 `float`，无"我不确定"的表达能力 |
| N2 | `bbox` 定位准确性（`IoU≥0.8`） | 旧实现 ROI 是写死的常量，没有"检测框"概念 |
| N3 | `roi=None` 自动定位 | 旧实现无此路径 |
| N4 | 遮挡弃权（E1/E3） | 旧实现遮挡后比例虚低，但**置信度照样很高**，主循环无法区分"血少"和"被挡住" |
| N5 | 低对比弃权（D1/D4） | 同上 |
| N6 | 渐变/边框精度（C1~C4） | 旧实现分母错误，结构性偏低 |
| N7 | 空血(0.0) 与"读不到"(None) 分离 | 旧实现把两者混成"0.0"或"1.0"，语义已丢 |
| N8 | 异常输入不抛 | 旧实现 `extract_bar_roi` 在 `x>w` 时 `w` 变负 → 返回 `None` → `1.0`，静默错误 |

**对比结论**：R1 是唯一有"行为变化风险"的回归项，其余是纯增益。验收应把 R1 单列为**需签字项**，而不是并入门禁静默通过。

---

## 6. 新增 `tools/verify_*.py` 结构、夹具位置、CI 白名单

### 6.1 文件落位（建议）

```text
tools/
├── hp_bar_fixtures.py       # BarCase 定义 + 渲染器（纯 numpy/cv2，无 I/O、无断言）
├── verify_hp_bar.py         # 门禁执行器：G0~G3，退出码 0/1
└── fixtures/hp_bar/         # 仅真实截图金样本（≤10 张 PNG，手工采集，不进自动门禁）
```

不要放 `tests/`：仓库无该目录，`tools/verify_*` 是既有约定（[verify_yolo_logic.py](file:///workspace/Auto-main-p9dj7w9n/tools/verify_yolo_logic.py)）。
**不要提交合成图片**：`.gitignore` 不排除 `*.png`，一旦提交会随分辨率调整反复产生二进制 diff。

### 6.2 脚本骨架（沿用现有 `check()/PASS/FAIL` 风格，可 `python -m tools.verify_hp_bar` 直跑）

```python
# tools/verify_hp_bar.py
"""血条检测离线验收：合成夹具 + 契约不变量 + 弃权安全 + 与旧实现决策对比。

不启动游戏、不截图、不按键：
  · 夹具由 hp_bar_fixtures 现场渲染，真值来自绘制参数，不来自像素反算；
  · G0 契约（不抛/不默认满血/不改入参/纯函数）必须全绿才看精度；
  · G2 弃权安全优先级高于 G1 精度：读错但高置信比弃权更危险。

跑法：python -m tools.verify_hp_bar [--only A] [--diag] [--dump]
"""

import argparse
import sys

PASS = FAIL = PEND = 0


def check(name, cond, detail="", pending=False):
    global PASS, FAIL, PEND
    if pending:                      # 接口未定：不计绿也不计红，但必须显式可见
        PEND += 1
        print(f"  [PEND] {name}  {detail}")
        return
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")      # 只跑某组，调试用
    ap.add_argument("--diag", action="store_true")   # 诊断组也输出数值
    ap.add_argument("--dump", action="store_true")   # 落盘到 logs/hp_bar_fixtures/
    args = ap.parse_args()
    # ...按组跑 G0/G1/G2/G3...
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}，待定 {PEND}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
```

关键设计点：

1. `--dump` 把失败用例渲染成 PNG 到 `logs/`（已被 `.gitignore` 排除），真机排障时直接看图。
2. `PENDING` 三级状态：`roi=None`/auto 类用例在 Q1~Q3 定案前不计入绿，避免"假绿"。
3. 缺依赖时 `numpy`/`cv2` 导入失败要**非零退出并打印原因**，不能 `exit(0)` 伪装通过。
4. 不 import `src.main`（会拉 `pywintypes`）；只 import 新的 `src.hp_bar` + `src.ui_detector`（后者只依赖 cv2/numpy，可控）。
5. 每个失败都打印 `实测 / 真值 / 用例名 / 参数`，不接受只有 `assert` 栈。

### 6.3 CI 白名单结论

| 问题 | 结论 |
|---|---|
| 现在能进 CI 吗 | **不能——仓库没有 CI**。无 `.github/workflows`，`main` 分支与工作树均已确认。当前"白名单"无载体，现行验收只能是发版前手工 `python -m tools.verify_hp_bar` |
| 若日后建 CI | `verify_hp_bar`（G0~G3，合成夹具）**可进离线白名单**：纯 CPU、确定性、无窗口、无模型、无按键、应 <2 s |
| 依赖前提 | **不能**用 `requirements.txt` 装 CI 环境：其中 `pywin32`、`mss`、`torch`、`ultralytics` 在 Linux runner 不可用。需单独 `requirements-test.txt`（`numpy` + `opencv-python-headless`），并保持 `src/hp_bar.py` 不 import win32 |
| 不进白名单 | 真实截图回归（`fixtures/hp_bar/`）、性能计时、`roi=None` 自动定位——都是真机/环境相关，只能本地门禁 |
| 建议白名单分组 | 离线（Linux 可跑）：`verify_yolo_logic`、`verify_hp_bar`；真机专属：真实截图、性能、`run.py` 烟测 |

---

## 7. 只能真机验证的清单（Windows 10/11 + 国服客户端）

本沙箱是 Linux 且**无 numpy、无 cv2**（已实测：`import cv2` / `import numpy` 均 `ModuleNotFoundError`），§3 的夹具在此完全无法渲染，因此以下项**必须**在真机做，且不能在 CI 里假装覆盖：

1. **真实血条几何**：`HP_BAR_REGION = 503,750,105×14` 在 1366×768 客户区下是否真的一像素不差；边框宽度、上下内边距各几 px（决定旧实现偏差系数是否真为 ~0.67）。
2. **血条颜色**：不同职业/皮肤下 HP 条是否恒为红；低血量是否变红/闪烁/脉冲（若脉冲，则同一血量相邻帧读数会抖，需评估 H1 抖动阈值是否要按真实动画放宽——**这属于重新标定，不是放宽门禁**）。
3. **颜色与绿色掩码的冲突**：ROI 内是否出现 EXP 条、buff 图标等绿色元素（旧实现把它们算进 HP）。这是 R1 偏差的第二来源，需实测确认是否已发生。
4. **HP/MP 相邻 3 px 是否串色**：144 Hz/不同缩放比下，缩放插值会让相邻条颜色互相渗入。
5. **UI 缩放**：窗口化 1366×768 vs 全屏 1920×1080 vs 笔记本 125%/150% 系统缩放，客户区尺寸是否与 `scale_region` 假设一致（DWM 缩放会导致截图尺寸 ≠ `GetClientRect`）。
6. **遮挡来源**：怪物被击特效、伤害数字、其他玩家名字、任务提示、宠物、地图切换黑屏/淡入淡出。
7. **UI 动画**：喝药回血是一次阶跃还是 0.3~0.5 s 渐变；死亡时血条消失还是变灰；复活/切图瞬间读数。
8. **死亡与"UI 无效"区分**：结合 `POTION_MIN_VALID=0.01`，确认死亡时不会因 `ratio=None` 触发 fail-open 狂喝药。
9. **性能**：每帧新增耗时（1366/1920 各测 1000 帧中位/p99），确认不侵蚀 `MAX_FPS=60` 与 `INFERENCE_INTERVAL=0.08` 预算。
10. **长时间稳定性**：连续 30 min 跑图，统计 `valid=False` 比例；>5% 说明 ROI 或阈值需重标定。
11. **多分辨率回归**：游戏切分辨率后不重启程序，ROI 是否跟随（旧 `scale_region` 每次调用按当前帧算，新实现需一致）。
12. **金样本采集**：从上述真机截图中裁出 HP 条，存 `tools/fixtures/hp_bar/`（≤10 张），仅作人工比对与本地诊断，不进自动门禁。

---

## 8. 执行顺序与门槛

```text
G0 契约不变量   → 必须 100%（不抛/不默认满血/不改入参/纯函数/导入纯净）
      ↓ 全绿才继续
G2 弃权与安全   → 必须 100%（valid=False 条件、遮挡不虚高、ROI 外不误检）
      ↓ 全绿才继续
G1 精度         → A/B/C 组 Δ ≤ 阈值；D 组允许弃权
      ↓
G3 对比回归     → R2/R4/R5/R6 全绿；R1 差异逐条列给用户签字；R3 需 main.py 接线方案
      ↓
真机清单 §7     → 12 项人工确认，出报告
```

**红线**：G0/G2 任一失败即打回，不允许用"精度还行"换取放行；不接受为让用例通过而调 `tol`、调 `expect_valid`、或把断言改为"只要不抛异常就算过"。

---

## 9. 本次实际验证了什么 / 什么没验证

**已验证（静态，可复现）**
- 读通 `ui_detector.py`、`config.py`、`main.py`、`controller.py`、`detector.py`、`verify_yolo_logic.py`、`README.md`、`requirements.txt`、`.gitignore`。
- `grep` 确认 HP 检测调用点仅 `main.py:284`（`detect_both`），无其他消费方。
- 确认仓库无 `.github/`，无任何 CI 配置。
- 确认沙箱 `python3 -c "import cv2"` 与 `import numpy` 均失败（无依赖，无法运行任何需渲染的用例）。
- `requirements.txt` 中 `opencv-python>=5.0.0` 在 PyPI 上有效（最新 5.1.0.95），故未把"依赖装不上"列为阻塞项。

**未验证 / 无法在此环境验证**
- 任何夹具的实际渲染与读数（无 numpy/cv2）——本方案中的所有数值阈值是**设计值**，需在装了 `opencv-python` 的 Windows 机器上按 §8 实测确认后才算冻结。
- 旧实现的实际偏差系数（0.67 是按 1 px 边框 + 1 px 内边距**估算**，真机截图才能定）。
- 游戏内血条颜色/动画/绿色 UI 冲突（§7 全部 12 项）。
- 新接口的 `bbox` 坐标系、`confidence` 标定、`method` 枚举——取决于 Q1~Q6 的答复。
