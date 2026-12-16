# YOLO 技能学习笔记（源文档：SKILL.md / mxd-kvm-bot-blueprint）

> 读法说明：源文档是一份**纯指令式架构蓝图**（从零搭「双机 KVM 冒险岛机器人」），不是 YOLO 教程。
> 全文 178 行里直接涉及 YOLO 的正文约 10 行（L26、L73–77、L136–142），其余是抓帧/HID/导航/Web/小游戏接管的工程约束。
> 因此下文对「训练与增强」这类文档空白区，如实标"文档无"，不替它补口号。
> 对照对象：本工作区 Auto-main 的 `src/detector.py`、`src/main.py`、`src/hp_bar_detector.py`、`src/config.py`。

---

## 一、按六类归类的原文要点

### 1. 数据与标注

| 原文要点 | 关键参数/数值 | 适用条件 | 出处 |
|---|---|---|---|
| 视觉输入唯一来源是**只读共享内存帧**，不抓本地屏幕 | SHM 名默认 `LocalKVM_Frame_v1`；magic `LKVM`、version 1、64 字节头、双 slot（0/1）、fmt 0=YUY2/1=BGR/2=NV12 | 双机部署（抓帧机 ≠ 游戏机） | L14、L36–37、L97 |
| 采集分辨率与工作网格分离 | 原始抓帧 **1920×1080**，工作网格 **1280×720** | DPI 缩放 1.5× 的 1080p 环境 | L26 |
| 类别切分建议：活怪 / 将死怪 / 掉落物 / 玩家左中右朝向分别建模 | `live mobs`、`dying mobs`、`drops`、`Player L/C/R` | 先决条件是要重训并重标；目的是"将死动画不吸引单体施法"、"朝向已知" | L136 |
| 可选 YOLO 权重路径（ONNX 或 PT） | 无版本/类数说明 | 权重被视为外部已有资产 | L26 |
| 标注工具、标注规范、类别 ID 表、数据集划分、负样本定义 | **文档无** | — | — |

### 2. 训练与增强

**文档 0 处提到训练**：没有 epochs / batch / imgsz / hyp / 数据增强（mosaic、mixup、HSV、翻转）/ 类别平衡 / 训练-验证划分。
唯一沾边的是 L26「optional ONNX/PT YOLO weights path」——它假设权重已经存在。
→ 结论：这一节**不能**作为任何训练参数依据。

### 3. 模型导出

| 原文要点 | 关键参数/数值 | 适用条件 | 出处 |
|---|---|---|---|
| 三档执行后端：CUDA FP16（可选 CUDA Graph）→ ONNX Runtime（DirectML）→ CPU | CUDA Graph 要求**固定矩形输入** | 有 NVIDIA GPU 时才享受第一档；CPU 只作兜底 | L136 |
| 封装文件职责：CUDA FP16 Graph / ONNX DirectML / CPU 推理 + warmup | 无耗时承诺 | — | L73 |
| PT 与 ONNX 权重并存 | 无导出参数 | — | L26 |
| opset、simplify、动态轴、是否内置 NMS、FP16/INT8 量化与精度回归 | **文档无** | — | — |

### 4. 推理与预处理

| 原文要点 | 关键参数/数值 | 适用条件 | 出处 |
|---|---|---|---|
| 视觉/采集入口调 `cv2.setNumThreads(1)`，防 OpenCV 线程池 CPU 尖峰 | 1 线程 | CPU 推理机器上尤其关键 | L39 |
| 慢同步 I/O 不得阻塞主循环 | 60 Hz 采集/定位、30 Hz 主循环；OCR 放子进程/线程；JPEG 编码移出热循环 | 任何实时链路 | L41 |
| 异步 YOLO 关键帧 + 前景 CV 桥接 | 目标 **≥30 FPS** 的平滑目标流 | GPU 语境；文档未给 CPU 预算 | L74、L137 |
| 帧间用全局相机位移 (dx, dy) + 轻量模板/ROI 匹配补 YOLO 漏检 | 无误差阈值 | 镜头会平移的 2D 横版游戏 | L75、L137 |
| 推理前排除小地图与底部 HUD 矩形 | 矩形位置未给具体值 | 小地图/HUD 里没有怪，但会被误检 | L136 |
| 可热配置项 | `target_fps`、`cap_fps_30`、`show_box_labels` | — | L136 |
| 空转控制 | 仅在 UI 租约 **~2.5 s** 内编码预览/小地图 JPEG；高优接管期间**暂停全部**采集、推理、OCR、编码 | Web 控制面开启时 | L42 |
| 预热（warmup） | 无耗时数值 | 任何后端 | L73 |
| 输入尺寸、letterbox 填充方式、坐标反算 | **文档无** | — | — |

### 5. 后处理与阈值

文档对 **YOLO 后处理完全没有着墨**：0 处 conf、iou、NMS、max_det、类别阈值、agnostic NMS。
有的阈值全部属于 CV/决策侧：

| 原文要点 | 关键参数/数值 | 适用条件 | 出处 |
|---|---|---|---|
| 小地图伪黄点剔除：减静态画布 BGR 背景 + 目标面积/形状打分 | 无具体分值 | 黄色沙地贴图、NPC 任务灯泡会伪装成主角点 | L117 |
| 滚动小地图视角：**3 帧共识**才接受滚动跳变 | 3 帧 | 小地图可滚动的地图 | L115 |
| 模板匹配 alpha 感知：不透明核心 mask + 边框装饰惩罚 | 无阈值 | 带亮色抗锯齿边框的 UI 截图 | L115 |
| 世界坐标反演 `2^mag` | `scale = 2 ** mag`；X：`(dx_native + 0.5) * scale - center_x`；Y：`dy_native * scale - center_y`（再标 `feet_offset`） | 地图 JSON 提供 `centerX/centerY/magnification` | L116 |
| 尺寸取整用半上取整 | `int(math.floor(x + 0.5))`，**禁用 Python `round()`**（银行家舍入在 `1.5×` 1080p DPI 下对 `n % 4 == 3` 的画布产生 1 px 模板偏移与系统性横向偏置） | 只在存在 1.5× 缩放时成立 | L114 |
| 血条读数 | 10 Hz HSV 填充分数；OCR 解耦到 **0.5–1 Hz** 或 **10 s 取 HP/MP 最大值校准**；离群值与"插位数字"剔除；EXP/h 用 **10 分钟**滚动窗 | 状态条 ROI 以归一化 `(nx, ny, nw, nh)` 存储 | L77、L141–142 |
| 决策侧时间常数 | ~**100 ms** 空窗仍保持攻击；跳后 **~150 ms** 抓梯锁；窄台 settle **~80 ms**；崖边余量 **~8.5–11.5 px**；传送后 **~0.39 s** 静默 | 需要真机标定 | L128–129、L149 |

### 6. 评估与回归

| 原文要点 | 关键参数/数值 | 适用条件 | 出处 |
|---|---|---|---|
| 唯一验收门 = 单元测试全过 | `python -m unittest discover -s tests -v` | 测试用合成 SHM + mock HID，**无需真机** | L174–176 |
| 前端语法门 | `node --check web/static/app.js` 退出码 0 | — | L177 |
| 静态隔离扫描 | 零 `SendInput`/`SetCursorPos`/`mss`；零 `SharedMemory(create=True)`/`.unlink()`/`ReadProcessMemory` | 架构不变量，不是模型质量 | L178 |
| 测试覆盖清单（与视觉相关的） | SHM 防撕裂与 pause/resume、`2^mag` 数学与半上取整、override 60 Hz 合流/TTL/断连恢复/零编码休眠 | — | L174 |
| mAP / 每类 Recall / 推理耗时基线 / 阈值敏感性回归 / 真机截图回归集 | **文档无** | — | — |

---

## 二、逐条对照 Auto-main 视觉链路

判定只有三种：**可直接采用** / **与现状冲突** / **文档未覆盖但我们需要**。每条给出本仓库坐标。

### A. 数据与标注

| # | 文档条目 | Auto-main 现状 | 判定 |
|---|---|---|---|
| A1 | 类别数要与模型 1:1 校验 | 按模型 `names` 反解 ID，`names` 缺失才用兜底 ID：[detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L32-L43)、[detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L139-L148)；`preflight.after_model` 对"解析为空"判 FAIL、对"用了兜底 ID"只 WARN：[preflight.py](file:///workspace/Auto-main-igqgbqcp/src/preflight.py#L471-L495) | **文档未覆盖但我们需要**：没有任何"模型类数 == 配置类数"的硬校验；团队红线写的是 113 类，仓库里是 8 类（[README.md](file:///workspace/Auto-main-igqgbqcp/README.md#L100-L113)），且 `models/` 目录不存在，无法核实 |
| A2 | Player 拆 L/C/R 朝向类 | 单一 `Player` 类：[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L29)；朝向由按键修正，不靠检测：[controller.py](file:///workspace/Auto-main-igqgbqcp/src/controller.py#L270-L281) | **与现状冲突**：拆类要重标+重训，而我们已用"左右键朝目标"解决同一问题，收益为负 |
| A3 | `dying mobs` 独立类 | 将死由怪物血条 CV 判定：`is_dying_ratio` [hp_bar_detector.py](file:///workspace/Auto-main-igqgbqcp/src/hp_bar_detector.py#L481-L487)、阈值 `MONSTER_HP_DYING_RATIO=0.03` [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L188) | **与现状冲突**：现方案零标注成本；文档方案要标"将死动画帧"，且没说标哪几帧 |
| A4 | `drops` 独立类 | 无掉落物检测；拾取键仍是占位 `KEY_PICKUP="z"` [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L56) | **文档未覆盖但我们需要**（若要做拾取） |
| A5 | 小地图/HUD 区域不含目标 | 全帧推理 [main.py](file:///workspace/Auto-main-igqgbqcp/src/main.py#L1632)，未排除 | 见 D2 |

### B. 训练与增强

| # | 文档条目 | Auto-main 现状 | 判定 |
|---|---|---|---|
| B1 | 训练/增强全部参数 | 无训练脚本、无数据集、`models/` 缺失，`*.pt` 被 `.gitignore` 排除 | **文档未覆盖但我们需要**：文档给不出任何可复用数值；若自训，输入分辨率应取真实客户区 **1366×768**，而不是文档的 1280×720 工作网格 |

### C. 模型导出

| # | 文档条目 | Auto-main 现状 | 判定 |
|---|---|---|---|
| C1 | 推理前 warmup | 已有：空图 `imgsz` 方块跑一次 [detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L152-L161)、启动时调用 [main.py](file:///workspace/Auto-main-igqgbqcp/src/main.py#L291)；preflight 以 **30~80 ms** 为正常判据 [preflight.py](file:///workspace/Auto-main-igqgbqcp/src/preflight.py#L508-L513) | **可直接采用**（且我们比文档更具体：文档只说 warmup，不给耗时判据） |
| C2 | CUDA FP16 + CUDA Graph（固定矩形输入） | `USE_HALF=False`（CPU 保持 False）[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L22)、`DEVICE=""` 自动 [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L23)；`detect` 支持任意尺寸 ROI 局部推理 [detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L176-L184) | **与现状冲突**：①真机按 CPU 推理规划；②固定 shape 会直接废掉玩家丢失后的 ROI 局部重试（[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L418-L424)） |
| C3 | ONNX Runtime（DirectML/CPU）兜底 | 走 ultralytics + torch：[detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L21)、[detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L134)；`requirements.txt` 无 `onnxruntime`；`MODEL_PATH` 指向 `models\best.pt` [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L13) | **与现状冲突**：仓库是 PT 路线；但团队背景写的是 `models/best.onnx`（113 类），与代码不一致，且文件都不在 |
| C4 | PT/ONNX 双权重路径共存 | `YOLO(model_path)` 一把梭 [detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L134)，没有按后缀分支 | **文档未覆盖但我们需要**：ONNX 走 ultralytics 时 `half`/`device` 语义不同，`kwargs` 里的 `half=True` 会静默失效或被拒；要支持 ONNX 必须显式分支 |
| C5 | opset / 动态轴 / 是否内置 NMS / 量化精度 | 无 | **文档未覆盖但我们需要**（仅 ONNX 路线需要） |

### D. 推理与预处理

| # | 文档条目 | Auto-main 现状 | 判定 |
|---|---|---|---|
| D1 | `cv2.setNumThreads(1)` | 全仓 **0 处**调用（grep 无命中） | **可直接采用**：CPU 推理 + OpenCV 默认线程池会互抢核心，这是文档里性价比最高的一条 |
| D2 | 推理排除小地图 + 底部 HUD | 全帧推理 [main.py](file:///workspace/Auto-main-igqgbqcp/src/main.py#L1632)；小地图矩形已知 [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L216)；HP/MP 条区域已知 [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L443-L444) | **可直接采用**，但建议用"检测后按框中心落区丢弃"而不是"推理前抹灰"：抹灰会造出不自然的边缘，且裁剪会破坏坐标基准 |
| D3 | 异步关键帧 + 帧间光流/模板桥接 ≥30 FPS | 同步推理 + `INFERENCE_INTERVAL=0.08`（12.5 Hz）节流 + 跳帧复用上次结果 [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L429)、[main.py](file:///workspace/Auto-main-igqgbqcp/src/main.py#L1630-L1642)；已有 `monster_tracker` 平滑 + `PLAYER_GRACE_SEC=0.45` | **与现状冲突（成本层面）**：文档方案要新写相机位移估计 + 轻量跟踪器，是千行级新增；我们只在"目标抖动"投诉出现时才值得做 |
| D4 | 慢 I/O 不阻塞主循环 | 已满足：OCR 未接入（`MAP_OCR_ENABLED=False` [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L408)），HP/MP 是 HSV 同步计算 | **可直接采用**（已是现状） |
| D5 | `target_fps` / `cap_fps_30` / `show_box_labels` 热配置 | 等价物：`INFERENCE_INTERVAL`、`MAX_FPS=60`、`SHOW_WINDOW`、`DEBUG_HUD` [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L429-L437) | **可直接采用**（语义已有，无需照抄命名） |
| D6 | 固定 `imgsz` + letterbox + 坐标反算 | 无手写 letterbox：ultralytics 内部处理，`imgsz=640` 传入 [detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L193)；我们自己的坐标换算只有 ROI 偏移回加 [detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L213-L220) | **文档未覆盖但我们需要**：这正是团队关注点之一，而文档一字未提。转 ONNX 时必须自写 letterbox 反算（`s = min(640/w, 640/h)` 非方形填充），否则框会整体偏移 |
| D7 | 1920×1080 → 1280×720 工作网格 | 真实客户区 **1366×768**：[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L445)、拓扑基准 [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L292) | **与现状冲突**：文档分辨率前提不成立，其 1.5× DPI 相关结论不能直接搬 |

### E. 后处理与阈值

| # | 文档条目 | Auto-main 现状 | 判定 |
|---|---|---|---|
| E1 | conf / iou / NMS / max_det | `CONF_THRESHOLD=0.35`、`MONSTER_CONF_THRESHOLD=0.45`、`PLAYER_CONF_THRESHOLD=0.30`、`IOU_THRESHOLD=0.45`、`MAX_DET=30` [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L16-L21)；推理时取三者最小值 [detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L185-L189) | **文档未覆盖但我们需要**（文档 0 处提及，只能靠真机日志标定） |
| E2 | 两级阈值：推理低阈值 + 按类保留阈值 | 已实现：`player_raw` / `player_kept` 分级统计 [detector.py](file:///workspace/Auto-main-igqgbqcp/src/detector.py#L263-L270)；丢失重试用 `PLAYER_RETRY_CONF=0.12` [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L421)，并有离线用例【23c】 | **文档未覆盖但我们需要**（我们比文档细，可作为对外经验的输出项） |
| E3 | 小地图伪黄点：减静态画布背景 | 现用 HSV 双区间 + 面积上下限 + 静态 UI 拉黑：[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L224-L245)，**没有背景减除** | **可直接采用**：背景减除能补上"纯色沙地面积刚好落在 [4,600]"这一夹缝 |
| E4 | 滚动小地图 3 帧共识 | 未实现（我们假设小地图不滚动） | **可直接采用**（若后续接入可滚动地图） |
| E5 | 模板匹配 alpha 感知 + 边框装饰惩罚 | 仓库无模板资产；`LOGIN_GUARD_TEMPLATE_PATH` 为占位 [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L470-L471) | **文档未覆盖但我们需要**（做模板匹配时必须，否则会被亮边抗锯齿带偏） |
| E6 | 10 Hz HSV + 低频 OCR 校准 + 10 s 最大值定分母 | 玩家条：HSV 四区间（`0-12/168-180/13-25/150-167`）+ 饱和度/亮度下限 + 列法/像素法交叉验证 [hp_bar_detector.py](file:///workspace/Auto-main-igqgbqcp/src/hp_bar_detector.py#L68-L93)、[hp_bar_detector.py](file:///workspace/Auto-main-igqgbqcp/src/hp_bar_detector.py#L305-L424)；怪物条：宽高/宽高比/面积过滤 + 满宽 = ROI 宽 × `MONSTER_HP_WIDTH_SCALE=1.0` [hp_bar_detector.py](file:///workspace/Auto-main-igqgbqcp/src/hp_bar_detector.py#L490-L560) | **可直接采用（校准思路）**：我们的分母是人工占位值，`MONSTER_HP_WIDTH_SCALE=1.0` 与 `HP_BAR_REGION` 内区偏差都是系统性误差，"取 N 秒内最大填充宽度当满宽"正是缺失的那一步；OCR 部分不采用（我们没有 OCR 依赖） |
| E7 | 离群值 / 插位数字剔除 | 只有平滑与丢失容错，没有 OCR 数字 | **文档未覆盖但我们需要**（仅当接 OCR） |
| E8 | 决策时间常数 100 ms / 150 ms / 0.39 s / 8.5–11.5 px | 我们已有一套：`ATTACK_DELAY=0.35`、`JUMP_COOLDOWN=0.8`、`LADDER_LANDING_BUFFER_SEC=0.25`、`DOWN_JUMP_*` [config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L81-L101)、[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L341) | **与现状冲突**：数值体系不同且文档值来自作者机器，直接替换会破坏现有攻击节奏与拟人化抖动 |

### F. 评估与回归

| # | 文档条目 | Auto-main 现状 | 判定 |
|---|---|---|---|
| F1 | 纯离线自检 + 静态隔离扫描 | `tools/verify_yolo_logic.py` 已有 20+ 项，含【1】Player 不进 monsters、【2】选本体、【23c】置信度分级、【23f】丢失状态机；`tools/verify_hp_bar_detector.py` 独立验收血条 | **可直接采用**（思路一致：不依赖真机） |
| F2 | `unittest discover` 作为门禁 | 本仓库无 pytest/unittest，验收是 `python -m tools.verify_xxx` | **与现状冲突**：照抄命令跑不起来，只能借"全绿才交付"的纪律 |
| F3 | 模型质量评估（mAP / 每类 recall / 耗时基线） | 无；`models/` 缺失，连基线都建不了 | **文档未覆盖但我们需要**：当前所有验收都在验"逻辑"，没有一条在验"识别准不准" |
| F4 | 阈值敏感性回归（改 HSV/conf 必须前后对比） | 团队红线有要求，工具层只有【23e】标了"待真机复核" | **文档未覆盖但我们需要**：缺少"同一批真机截图 + 改动前后指标表"的固定夹具 |

---

## 三、文档含糊 / 与实际约束对不上的地方

1. **双机边界与我们的单机链路正面冲突。**
   文档 Step 1 明令运行时**零** Win32 合成输入（`SendInput`/`SetCursorPos`/`keybd_event`）、**零** 本地抓屏（`mss`/`BitBlt`/`PIL.ImageGrab`），输入必须走 loopback TCP HID 网关（L33–35、L39）。
   而我们的抓帧就是 `win32gui`+`mss`（[window_manager.py](file:///workspace/Auto-main-igqgbqcp/src/window_manager.py#L5-L7)），按键是 Interception 本地注入、缺失时回退 SendInput。
   → 文档的"零本地输入"是它的核心不变量，对我们是**不可采用项**，不是待办项；学习时要把这条整体排除，只取 vision/ 内部的方法论。

2. **推理后端假设与我们相反。**
   文档是"CUDA FP16 优先 → DirectML → CPU 兜底"（L136），CUDA Graph 还要求固定矩形输入。我们是 CPU、`USE_HALF=False`、变尺寸 ROI。
   → 文档所有性能数字（≥30 FPS、异步 keyframe）都建立在 GPU 前提上，**没有给出任何 CPU 预算或单帧 ms 目标**；它的 warmup 只说"要做"，不给耗时。若照抄"30 FPS"，在 CPU 上必然落空。

3. **分辨率前提不成立，导致它的取整结论不能直接引用。**
   文档按 1920×1080 采集 / 1280×720 工作网格 / 1.5× DPI 缩放（L26、L114）。我们是 1366×768、100% 缩放。
   → `int(math.floor(x+0.5))` 那条的理由写得很具体（银行家舍入 + `n % 4 == 3` 画布 + 1.5×），但**在 1366×768 不出现 1.5× 缩放**，所以它不是"已验证结论"，只能作为"将来换分辨率时注意"的备忘。文档把特定条件下的推导写成了普遍规则，这是含糊点。

4. **`2^mag` 反演缺前置条件。**
   文档假定地图 JSON 一定带 `centerX`/`centerY`/`magnification`（L110、L116），并说 X 要 `+0.5` 单元格居中、Y 要标 `feet_offset`。但：
   - 我们 `map_data/` 里实际字段是否齐全，文档不负责（它假设 WZ 导出齐全）；
   - "native cell" 与屏幕像素的换算比例文档没给，只说"scale"；
   - `feet_offset` 是每个角色的像素量（L122 给了 ~56 px），换职业/换皮肤就失效。
   → 这条只能当公式骨架，不能当可执行规格。

5. **权重缺失与类别数问题，文档完全没覆盖。**
   文档假设"给一个 ONNX/PT 路径"就能跑（L26）。现实：
   - 仓库 `models/` 目录不存在，`*.pt` 被 `.gitignore` 排除，浅克隆（`git rev-parse --is-shallow-repository` = true）拿不到；
   - 代码写的是 `best.pt` + 8 类 names（[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L26-L36)、[README.md](file:///workspace/Auto-main-igqgbqcp/README.md#L100-L113)），团队背景写的是 `best.onnx` + 113 类；
   - 两边都没有"类数不匹配就拒绝启动"的硬门禁（`preflight` 只 WARN，[preflight.py](file:///workspace/Auto-main-igqgbqcp/src/preflight.py#L486-L495)）。
   → 文档没有任何"权重不存在/类数不符"的降级或校验设计，这是它最大的工程空洞之一。

6. **"将死怪独立类"与"朝向拆类"缺标注定义。**
   L136 只给了类别名，没说：将死动画从第几帧开始算、被打断的动画怎么标、L/C/R 三态在转身中间帧归哪类。
   → 这种"类别名有了、判定边界没有"的写法不可复用；我们改用血条 CV 回避了这个问题。

7. **后处理整块缺失，而它恰恰是识别不准的高发区。**
   文档 0 处 conf/iou/NMS/类别阈值/最大检测数，也没有"阈值改动如何回归"。
   → 对"识别不准""找不到怪"这类问题，文档提供不了任何定位手段；我们的 raw/kept 分级（`player_raw`/`player_kept`）反而是文档没有的资产。

8. **小地图"减静态背景"没说怎么减。**
   L117 只说"Subtract static canvas BGR background"，没给：背景帧怎么取（首帧？多帧中位数？）、地图切换后如何刷新、减法后用什么阈值。含糊到无法直接实现。

9. **OCR 建议与我们显式"不引 OCR 依赖"冲突。**
   文档建议 RapidOCR + 0.5–1 Hz 校准（L23、L142）；我们 `MAP_OCR_ENABLED=False` 且注释写明"不引入 OCR 依赖"（[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L407-L408)）。
   → 10 s 最大值校准这个**不需要 OCR 也能做**（只取 CV 峰值），这部分可以剥离出来用。

10. **物理/时间常数是单机标定值，却被写成规则。**
    `gravity≈2000 px/s²`、`jump_vy0≈-555 px/s`、`max_fall_speed≈670`、`walk_speed=125 px/s`、`obs_lag=0.115 s`、传送 40–500 px（L122）——全部带 `~`，但没给误差带、标定方法与适用分辨率。
    → 只能当量级参考；我们的 `DOWN_JUMP_*`、`JUMP_DY_THRESHOLD=55` 等是另一套体系（[config.py](file:///workspace/Auto-main-igqgbqcp/src/config.py#L81-L101)），混用会互相打架。

11. **"≥30 FPS"与"异步"没有和延迟预算挂钩。**
    文档只说别阻塞主循环（L41）、目标 ≥30 FPS（L137），但不说：关键帧间隔多少 ms、桥接失败怎么回退、目标框滞后多少帧还算可用。我们现状是 12.5 Hz 推理 + 复用上帧，实际目标可见延迟可达 80–160 ms，文档没有任何"延迟/精度"权衡指导。

---

## 四、结论：可复用清单

**建议优先落地（改动小、收益明确，且不触碰现有阈值体系）**
1. `cv2.setNumThreads(1)` 加在视觉/采集入口（文档 L39，我们 0 处调用）——CPU 推理下减少线程争抢。
2. 检测结果按框中心过滤掉小地图与底部 HP/MP 矩形（文档 L136）——用于减少"UI 被当怪"的浪费攻击。
3. 血条分母用"N 秒内最大填充宽度"自校准（文档 L142 的 10 s 最大值思路，剥离 OCR）——直接对应 `MONSTER_HP_WIDTH_SCALE=1.0` 占位与 `HP_BAR_REGION` 内区偏差。
4. 小地图补"静态画布背景减除"（文档 L117，实现细节需自研）——补 HSV + 面积阈值的夹缝。
5. 回归夹具：固定一批真机截图 + 改动前后指标表（文档 F 类完全缺失，但我们的红线要求）。

**明确不采用**
- 双机 SHM 只读抓帧 + loopback TCP HID（与我们 `win32gui`/`mss` + Interception 架构冲突，且文档把它设为不可违反的前提）。
- CUDA FP16 / CUDA Graph 固定矩形输入（CPU 推理 + 变尺寸 ROI）。
- Player L/C/R 拆类、`dying mobs` 独立类（与现有朝向按键、血条 CV 方案冲突，重标成本高）。
- 异步关键帧 + 光流桥接（成本高，除非真机出现明显目标抖动投诉）。
- 文档的物理与决策时间常数（另一套标定体系，混用会破坏现有节奏）。

**文档未覆盖、必须自研补的空白（按团队红线排序）**
1. 类数硬校验：模型 `names` 数 vs `class_map`/`CLASS_*` 配置，不一致直接拒启动（现状只有 WARN）。
2. letterbox 反算：仅 ONNX 路线需要（ultralytics 内部代劳，转 ONNX 后必须自写）。
3. 模型质量评估：每类 recall/mAP + 推理耗时基线（当前验收全是"逻辑正确"，不是"识别准确"）。
4. 权重缺失时的显式失败：`models/` 不存在时应给出明确报错而非堆栈（现由 `init()` 捕获后返回 False，[main.py](file:///workspace/Auto-main-igqgbqcp/src/main.py#L296-L298)）。

**一句话结论**
这份 SKILL.md 的 YOLO 含量约 6%，可复用的只有"工程卫生"（单线程 OpenCV、warmup、UI 区域排除、HSV 峰值校准、离线自检纪律）和"小地图几何"（`2^mag`、半上取整、背景减除、3 帧共识）；它对训练、导出、后处理阈值、模型评估四块是**空白**，且其双机边界与 1080p/GPU 前提与本项目（单机 Windows、CPU、1366×768、缺 `best.pt`）系统性不符——学习时应按"方法论借 30%，架构全部不要"来取舍。
