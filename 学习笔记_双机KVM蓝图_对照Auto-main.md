# 学习笔记：双机 KVM 蓝图（SKILL.md）→ 对照 Auto-main 实际实现

- 对照基线：本仓库当前代码（`src/` 31 个文件、`tools/verify_*.py` 9 个），行号均为本仓库实读位置。
- 原文：`.attachments/file_3_x0nlehu7yra2-c011c626/file_3_x0nlehu7yra2_SKILL.md`（纯指令版蓝图，不含实现）。
- 性质：只读分析，不改代码。凡原文写了、本仓库没有证据支撑的结论，一律不写成"已实现"。
- 标注约定：**【待验证】** = 需真机或外部环境确认；**【已核实】** = 本轮读代码/跑命令确认。

---

## 0. 一句话结论

原文是一套"**把感知和执行搬到机器边界之外**"的方案：抓帧走只读共享内存，输入走 TCP→硬件 HID，坐标统一到世界坐标并用物理参数做可达性推理，测试靠合成 SHM + mock HID 覆盖传输层。

Auto-main 是另一条路线：**"单机、窗口内、像素即真值"**——`mss` 截客户区、Interception 驱动注入、YOLO 检测框 + 小地图黄点层号、手工拓扑 + 像素半径决策。

两者不是"新旧"关系，而是**优化目标不同**：原文优化"抗检测面与可预测性"，Auto-main 优化"零额外硬件、可离线自检、上线快"。因此可借鉴的是**算法与分层**，不是传输与拓扑。

---

## 1. 架构要点（比原文更凝练）

### 1.1 数据流（两台机器一条环）

```text
[游戏机]  画面 ──► SHM 生产者（64B 头 + 双 slot：magic/version/slot_size/
                  active_slot/width/height/fmt/data_len/seq/timestamp_ns/pid）
                    │
                    │  只读 attach（create=False），绝不 unlink
                    ▼
[控制机]  KvmFrameGrabber（60Hz）
            ├─ 防撕裂：H1/H2 头 48B 全等，或 seq+1 且 slot 翻转
            ├─ pause/resume（threading.Event，不关闭 SHM）
            ├─ 小地图定位 60Hz：模板匹配 → 2^mag 世界坐标 → 黄点误检剔除
            │                  → 1D 输入感知 Kalman + 绳梯吸附
            └─ 主循环 30Hz：YOLO 关键帧 + 帧间光流/模板桥接 → 战斗/巡逻 FSM
                    │
                    ▼
              HID 指令（NDJSON / TCP_NODELAY / 批量原子组合键）
                    │
                    ▼
[游戏机]  HID 网关 → 硬件键盘鼠标（human_priority 可抢占）
```

### 1.2 六个真正起作用的设计决定

| # | 决定 | 为什么关键 |
|---|---|---|
| 1 | **抓帧与执行都不在本机** | 客户端里没有任何 `SendInput`/`mss`/`ReadProcessMemory`，把"是否合成输入/是否读屏"这类检测面移出进程；代价是多一台机器与两个常驻组件 |
| 2 | **seq + 双 slot 防撕裂** | 消费端拿到的是"完整的一帧"，而不是半新半旧的画面；这是后面 60Hz 定位可信的前提 |
| 3 | **世界坐标是唯一真值，像素只做显示** | `scale = 2 ** mag`，`(dx_native + 0.5) * scale - center_x`；技能范围、平台边界、寻路代价全部在世界坐标系里算，跨分辨率/跨镜头不漂 |
| 4 | **物理参数化（gravity/jump_vy0/walk_speed/obs_lag/teleport_dist）** | 有了"按键 → 位移"的可预测模型，才能算"这个平台跳得到吗"、才能做滞后补偿与落点校验；没有物理就只能逐帧试探 |
| 5 | **导航是"图 + 分层 tick FSM"** | platform graph（WALK/JUMP/CLIMB/ROPE/TP/PORTAL）→ Dijkstra → `align → commit → settle → replan`，每段都有超时与重规划；窄台才做微调，宽台不微调 |
| 6 | **接管是"带 TTL 的服务"，不是"一个标志位"** | `start/heartbeat/end` + TTL 500–30000ms + owner socket + 合并 60Hz 移动 + 看门狗兜底抬键；接管期间主动停采集/推理/编码 |

### 1.3 分层与频率（原文最值得学的部分）

- **60Hz**：SHM 读 + 定位；**30Hz**：主循环（YOLO 关键帧 + CV 桥接）；**10Hz**：血条 HSV；**0.5–1Hz**：OCR（独立进程）；**JPEG 编码**：只在一个 UI 客户端持有约 2.5s lease 时做。
- 慢操作（OCR、TCP 健康检查、编码）一律不阻塞热循环；优先级提升（小游戏接管）时**整条视觉链让路**。
- 这套"按代价分频 + 慢活隔离"是原文里最通用的工程结论，与游戏无关。

---

## 2. 与 Auto-main 逐项对照

先给基线事实（全部本仓库可核实）：

| 维度 | Auto-main 实际实现 | 证据 |
|---|---|---|
| 抓帧 | `mss` 截游戏**客户区**屏幕区域，每循环一次 | `src/window_manager.py:93-111`（`sct.grab` 在 107）、客户区换算 `12-34` |
| 主循环 | 上限 60FPS；YOLO 每 0.08s 一次（=12.5Hz），跳帧复用上次结果 | `src/config.py:460-461`；`src/main.py:1624-1637` |
| 输入 | Interception 驱动注入优先，SendInput 回退；非阻塞按键 + `tick()` 到点松键 | `src/keyboard_backend.py:233-352`、`353-422`、`424`；`src/controller.py:187-203` |
| 坐标 | **屏幕像素**为基准：攻击半径 250px、停止半径 190px、同层 = 脚底 Y 差 ≤45px | `src/config.py:111-118`；`src/controller.py:321-386` |
| 分层 | 小地图黄点 my → 层 key（1000 + floor(my/3)），10Hz 检测 + 5 帧中位数，失效回退屏幕带号 | `src/minimap_tracker.py:558-564`、`508-556`、`634-640`；`src/config.py:258-269` |
| 拓扑 | 手工/半自动录制 JSON：平台 `x_min/x_max` + `y_band` + 三类可执行边 `ladder/drop/jump` | `src/map_topology.py:21-42`、`96-98`；`map_data/topology_example.json` |
| 寻路 | Dijkstra（边代价 = 1 + 失败惩罚），带禁用边 sidecar | `src/map_topology.py:558-596`；`src/combat_fsm.py:840-930` |
| 状态机 | 单层 `CombatFSM` + 一组守卫（丢失/路人/异常/卡死/掉线/低血/接管） | `src/combat_fsm.py:232-366`、`394-451`；`src/main.py:1702-1731` |
| 血条 | 怪物：局部 ROI HSV；自身 HP/MP：固定 ROI HSV（按 1366×768 缩放） | `src/config.py:194-214`、`474-475`；`src/ui_detector.py:36-120` |
| OCR | **没有**（地图名 OCR 只留回调，默认关闭） | `src/config.py:439`；`src/topology_manager.py:250-255` |
| Web | 仅 `start/stop/status` 三个接口 + 静态配置面板 | `tools/webui_control_server.py:73-74`、`678-707` |
| 接管 | 只"听信号 → 抬键冻结"，源 file/shared/http/tcp/pipeline，失联 90s 处置 | `src/override_bridge.py:87-221`、`224-280`；`src/config.py:344-356` |
| 测试 | 9 个 `verify_*.py`，CI 逐个跑并统计 | `.github/workflows/ci.yml:134-181` |

### 2.1 抓帧

| | 原文 | Auto-main |
|---|---|---|
| 机制 | 只读 SHM 双 slot + seq 防撕裂 + pause | `mss.grab(client rect)`，桌面复制 |
| 精度 | 整帧 BGR/YUY2/NV12，原始分辨率 | 整帧 BGR，客户区尺寸（1366×768 基准） |
| 时延 | 一次内存拷贝 + 解包；无窗口合成往返 | 每次抓屏一次 GDI/DWM 往返，毫秒级 **【待验证】** 实测值 |
| 稳定性 | 有 seq，能识别撕裂/生产者重启；可暂停 | **无时间戳、无防撕裂、无暂停语义**；窗口被遮挡时截到的是遮挡物（`mss` 取屏幕区域而非窗口内容）**【待验证】** 遮挡/最小化行为 |
| 依赖 | 游戏机需部署 SHM 生产者 | 仅 `mss`，无额外进程 |
| 部署成本 | 高（生产者形态、版本、随游戏启动） | 低（`pip install mss`） |

差异结论：**精度同档，稳定性原文更好，成本 Auto-main 更低**。Auto-main 真正缺的不是"共享内存"，而是**帧时间戳**——没有时间戳，后面的滤波/滞后补偿都只能拿"主循环 now"近似（`src/main.py:1643` 用的是 `wall`）。

### 2.2 输入

| | 原文 | Auto-main |
|---|---|---|
| 机制 | TCP NDJSON → HID 网关（硬件/内核之上） | Interception 键盘驱动注入，失败回退 SendInput |
| 组合键 | 原子事件数组（`down+jump`、`dir+teleport`） | 逐键 `key_down/key_up`，下跳有专门时序 `start_down_jump` |
| 时延 | loopback + 设备轮询，通常 1–3ms **【待验证】** | 驱动注入，通常 1ms 级 **【待验证】** |
| 稳定性 | 不受驱动版本/位数/杀软影响；但多一个网关进程/设备 | 受驱动安装、位数、杀软、管理员权限影响（`src/config.py:186-189`） |
| 前台依赖 | 仍是"发给当前焦点窗口" | 显式 `ensure_foreground`，每帧拉回前台（`src/main.py:1587`） |
| 部署成本 | 高（第二台机/网关设备） | 中（管理员装驱动 + 重启，日常运行不需管理员） |

差异结论：**时延同量级，原文胜在"检测面"与"驱动依赖"，Auto-main 胜在"零硬件"**。原文的 `human_priority` 让位、`release_all` 兜底、批量原子发送值得抄；"TCP 绕一圈"本身在单机上不产生收益（见 §4）。

### 2.3 坐标与定位

| | 原文 | Auto-main |
|---|---|---|
| 基准 | 世界坐标（`2^mag` 反算，+0.5 格心） | **屏幕像素**（检测框中心/脚底） |
| 层判定 | 60Hz 模板匹配 + Kalman + 绳梯吸附 | 10Hz HSV 黄点 + 5 帧中位数 → 3px 一层，最坏滞后约 0.4–0.5s（`src/pose_estimator.py:3-5` 自述） |
| 距离语义 | 世界距离，跨镜头/跨分辨率稳定 | 像素距离，随镜头位置与缩放变化 |
| 技能范围 | 世界坐标 `reach_x/behind_x/reach_y_up/reach_y_down` | 像素常量 `ATTACK_RADIUS/ATTACK_STOP_RADIUS`（`src/config.py:111-112`） |
| 预测 | 有速度与不确定度，可外推、可滞后补偿 | 无速度量；追怪靠逐帧修正 |

差异结论：**这是两者最大的能力差**。Auto-main 的"距离"不是物理量，导致：① 技能范围换职业/换分辨率要重调；② 追怪永远慢一帧；③ 换台只认层号与 x 区间，不能算"跳不跳得到"。而原文的物理参数是**每张图一次性标定**，之后可复用（`physics_profile.json`）。

但要注意：原文的世界坐标依赖 `magnification` 与 `centerX/centerY` 元数据，这些来自客户端 WZ/JSON 导出；**没有导出管线时，世界坐标并不比像素坐标更准**。

### 2.4 视觉

| | 原文 | Auto-main |
|---|---|---|
| 怪物检测 | YOLO 关键帧 + 帧间光流/模板桥接，目标 ≥30FPS | YOLO 12.5Hz，跳帧期间框**停在上一帧**（`src/main.py:1636`） |
| 相机位移 | 帧间估计 `(dx, dy)` | **无** |
| 朝向 | 多信号（HOG/模板/姿态/运动迟滞） | 靠 `ensure_facing_target` 敲一下左右键（`src/controller.py:270-281`）；按住同方向时不能敲，转身有窗口 |
| 怪物状态 | 活/濒死/掉落/玩家 L-C-R 姿态类 | 血条 `hp_ratio` + `is_dying`（`src/config.py:210-212`） |
| 自身状态栏 | 10Hz HSV + 低 Hz OCR 补分母 + EXP/h | 固定 ROI HSV，无 OCR、无 EXP 统计 |
| 依赖 | 需 OCR 进程（RapidOCR 等） | 无 OCR 依赖，镜像更小 |

差异结论：**Auto-main 的感知是"离散快照"，原文是"连续跟踪"**。80ms 的框陈旧在站桩打怪时问题不大，但在追击/跳打/怪物快速位移时会表现为空挥与过冲。原文的"关键帧 + 桥接"是低风险改进方向；朝向检测则是"要不要做"的取舍，因为 Auto-main 当前用按键转身已经能覆盖大部分场景。

### 2.5 FSM 与寻路

| | 原文 | Auto-main |
|---|---|---|
| 分层 | 定位层 / 导航层 / 战斗层 / 接管层，各自 tick | 主循环编排 → `CombatFSM` → `GameController`；守卫横切 |
| 动作阶段 | `align → commit → settle → verify → replan` | 走位/抓梯/下跳/跳跃各自成段，靠超时 + 冷却（`src/combat_fsm.py:883-930`、`943-954`） |
| 容错 | `obs_lag` 补偿、窄台微调、150ms 抓绳锁定 | 70px 抓梯容差（`src/config.py:100`）、单段超时 4s（`308`）、失败惩罚 + 禁用边 |
| 边类型 | 9 类（含 rope/portal/teleport） | 3 类可执行（`src/map_topology.py:96`），`fall/climb_down/rope` 只解析不执行 |
| 跨图 | world graph + 跨图 FSM | 只做"过图检测 + 小地图指纹热切拓扑"（`src/topology_manager.py:586`），**无传送门路由** |

差异结论：Auto-main 的 FSM **不是"状态机弱"，而是"没有物理与边类型"**。它的 `switch` 段已经在做"走到 x → 按抓梯 → 等换层"（`src/combat_fsm.py:894-905`），缺的是：跳跃落点校验、lag 补偿、爬绳/传送门/跨图。

### 2.6 测试与交付门禁

| | 原文 | Auto-main |
|---|---|---|
| 形态 | `unittest discover` + 合成 SHM + mock HID 网关 | 9 个 `tools/verify_*.py`，离线假时钟 / `--dry-run` / `NullDriver` |
| 覆盖重点 | 传输层（防撕裂/pause/重连）、锁序死锁、TTL、静态隔离扫描 | 业务行为（选怪/分层/拓扑/看门狗/Web UI） |
| 门禁 | 全绿 + `node --check` + 零 `SendInput/mss/unlink` 命中 | CI 逐批统计"通过/失败/跳过/待验证"（`ci.yml:134-181`） |

差异结论：原文的"静态隔离扫描"在 Auto-main 上**必然失败**（仓库本身就用 `mss` 和 SendInput 回退），不能照搬；但**"合成输入 + mock 传输"**的思路可以借，用来补 Auto-main 缺的两块：输入时序（下跳/抓梯）与拓扑执行段的边界测试。

### 2.7 部署成本对比

| 项 | 原文 | Auto-main |
|---|---|---|
| 机器 | 2 台 | 1 台 |
| 常驻组件 | SHM 生产者 + HID 网关 + 控制进程 (+OCR 子进程) | 1 个 Python 进程 |
| 系统依赖 | 游戏机侧驱动/硬件 | Interception 内核驱动（管理员 + 重启） |
| 数据依赖 | WZ/JSON 导出 + 物理标定 + 地图指纹 | 模型 + 手工拓扑 + 小地图指纹 |
| 首次上手 | 高（链路多、跨机排障） | 中（驱动 + 标定 + 拓扑录制） |

---

## 3. 可借鉴项：三档

工作量用相对规模表示（S ≈ 单文件、几十行；M ≈ 跨 2–3 模块、需补自检；L ≈ 改数据模型/需真机标定），不给工期。

### A. 能直接用在 Auto-main 的

| 项 | 理由 | 工作量 |
|---|---|---|
| **A1. 接线 `pose_estimator`（已实现、未接入）** | 模块已有 4 状态 Kalman + 短按冲量 + 平台/绳吸附 + 3σ 门控，且自带 541 行离线自检（`tools/verify_pose_estimator.py`）。但 `src/main.py`/`combat_fsm.py` **没有 import 它**（【已核实】grep 无引用），现在仍用 5 帧中位数。接到 `LayerResolver` 外层即可显著降滞后 | S–M |
| **A2. 帧间相机位移 + ROI 模板桥接** | 复用 `minimap_tracker` 的 ROI 思路：YOLO 帧之间用稀疏光流估 `(dx,dy)`，平移上一帧框；纯 OpenCV，无需新依赖。收益是追怪/跳打不再"用 80ms 前的框" | M |
| **A3. 抓帧加时间戳 + 单调帧号** | 原文 `seq/timestamp_ns` 的最小版：抓完立刻记 `t_capture`，传给定位/FSM；让 `obs_lag` 补偿有依据。改动只在 `ScreenCapture.capture` 与主循环 | S |
| **A4. 输入侧"接管让位 + 批量原子键序"** | `human_priority` 语义可映射到现有 `OverrideBridge`：接管/human 期间 `controller` 内部直接丢弃常规动作（现在靠主循环 `continue`，`src/main.py:1556-1559`）；下跳/抓梯改成一次原子序列，减少抢键窗口 | S–M |
| **A5. 窄台/宽台分级微调** | 原文"只在窄→窄做微调"是纯策略，现有 `PLATFORM_EDGE_MARGIN` 已能算出平台宽度（`src/combat_fsm.py:990-994`），加一个宽度阈值即可 | S |
| **A6. 静态 UI 拉黑 + 画布校验的"负样本"思路** | 已实现；可把原文"减去静态背景 + 形状评分"补进来，降低黄点误检（现在只有面积 + 位移黑名单） | S |

### B. 需要改架构才能用的

| 项 | 理由 | 工作量 |
|---|---|---|
| **B1. 世界坐标 + 物理参数** | 要引入每图 `magnification/center` 与 `gravity/jump_vy0/walk_speed` 标定，并替换所有像素半径（`config.py:111-118`、技能范围、拓扑 x）。收益大（跨分辨率、可预测跳跃），但会动 `combat_fsm`/`map_topology`/`config` 三处公共口径 | L |
| **B2. WZ/JSON 地图数据管线（footholds/ropes/portals/mobs）** | Auto-main 现在每张图靠录制（`src/topology_recorder.py`），新增图成本按图计。接入导出数据能把"标定"变成"导入"，但需要外部导出工具与数据版本管理，且涉及客户端资源解析的合规问题 | L |
| **B3. 边类型扩展 + 跨图 world graph** | 现只有 `ladder/drop/jump` 可执行（`map_topology.py:96`）。加 rope/portal/teleport 需要真机键位与时序标定，且 `combat_fsm._execute_step` 必须同步扩展；跨图还要"传送门到达判定" | L |
| **B4. 导航 FSM 拆成 plan/commit/settle/replan** | 现有 `switch` 段是单层顺序执行（`combat_fsm.py:883-930`）。拆分收益是"落点校验 + 失败可解释"，但 `verify_yolo_logic.py`（5823 行）大量直接读 `fsm._path/_path_goal/state`，重构会一次性打断大量断言（仓库既有文档已提示过这点） | L |
| **B5. Web 实时遥测 + 帧流** | 现有后端只有 start/stop/status（`tools/webui_control_server.py:678-707`）。要加 live 拓扑/帧预览，建议按仓库 `docs/方案_寻路引擎升级与可视化控制台` 的"子进程写 telemetry.json + 页面轮询"落地，而不是新开端口/线程 | M–L |
| **B6. 接管服务化（TTL/心跳/看门狗）** | 现有 `OverrideBridge` 只是"信号桥"（`src/override_bridge.py:224-280`），没有入站控制、没有 owner/TTL。要服务化必须新增一个 loopback 监听端口，安全边界要重新设计（见 §4） | M |

### C. 只能双机（或硬件）方案用的

| 项 | 理由 | 工作量 |
|---|---|---|
| **C1. 只读 SHM 抓帧** | 单机上 SHM 的生产者仍然要"从哪里拿画面"：要么注入客户端（最危险），要么另起一个桌面复制进程（等于把 `mss` 包一层）。**没有第二台机/独立采集卡时，它不解决任何现有问题**，只多一层 | L（且收益≈0） |
| **C2. TCP→硬件 HID 网关** | 只有"硬件 HID 设备 + 第二台机"才成立。单机用 Interception 已能达到"游戏认为是真实按键"；换硬件只是换检测面与驱动依赖，不改变"自动化"本质 | L（含采购/固件） |
| **C3. 小游戏 TCP 高优接管（60Hz 鼠标）** | 原文的价值在"另一个进程/人接管同一台游戏机"。单机也能实现，但会与挂机抢键，且必须解决"谁来点、点错怎么办"；没有外部小游戏求解器时，这套服务是空转 | M–L |
| **C4. 双机隔离 / 跨机健康检查** | 只有双机才有意义 | — |

---

## 4. 不建议照搬的部分与合规风险

### 4.1 KVM 双机

- **适配性**：用户当前是单机客户端场景，双机不会提升识别精度，只会把"一个进程的排障"变成"两台机器 + 两个常驻组件的排障"。
- **风险**：硬件隔离常被误解为"合规/免检测"。实际上它只降低"客户端侧合成输入/读屏"的检测面；**行为特征（固定节奏、24h 在线、路径重复）仍在服务端可见**。是否被判定为外挂取决于运营方策略，与是否双机无关 **【待验证】** 国服怀旧服的具体反作弊与处罚口径。
- 结论：**不建议为当前场景引入双机**。

### 4.2 loopback HID

- 若"loopback TCP"最终仍落到本机软件注入（SendInput/驱动），那只是把 Auto-main 已有的链路绕一圈，**没有收益，还多一个可被本机任意进程连接的控制面**。
- 若是 KMBox 类硬件：需要采购、固件、USB 直通/远程方案，且**设备本身可能被识别** **【待验证】**；对单机用户是纯成本。
- 原文强调"零 SendInput/零 mss"，这在它的架构里成立；**照搬到 Auto-main 会直接让现有 CI 与实现冲突**（仓库本身就用 `mss`，并有 SendInput 回退，见 `src/keyboard_backend.py:353-422`）。

### 4.3 只读 SHM 的"零内存读取"说法

- 原文的不变量只约束**客户端代码**（`create=False`、不 `unlink`、不 import `ReadProcessMemory`）。但 SHM 的**生产者**必然存在于游戏机：如果是注入 DLL/驱动去拿帧，那正是最容易被检测的环节；如果是外部桌面复制，则与 `mss` 同类。
- 结论：这条不变量**只证明"消费端干净"，不证明"整条链路不碰游戏进程"**；在单机上照搬会把风险从前台挪到后台，**不建议**。

### 4.4 TCP 接管小游戏

- **安全边界**：原文的 override server 监听 loopback、明文 NDJSON、无认证（只有 owner socket 语义）。本机任意进程都能 `start` 并驱动鼠标键盘——这既是**账号风险**（误点 NPC/商店/交易），也是**本机安全风险**（恶意脚本可借它操作游戏）。
- **业务风险**：小游戏/测谎往往正是反外挂重点；自动通关的收益远小于封号成本。
- **适配性**：Auto-main 现在的 `OverrideBridge` 是"只停不动"（`src/override_bridge.py:224-280`），风险可控；**不要**在没有明确白名单、TTL、看门狗、人工确认的前提下升级成"可动鼠标"的服务。
- 建议：若确实要做，至少满足——仅 loopback、随机 token、TTL 上限、`finally` 释放、独立看门狗、操作前二次确认。

### 4.5 其它不建议照搬的细节

| 项 | 原因 |
|---|---|
| 静态隔离扫描（禁 `mss`/SendInput/`SharedMemory(create=True)`） | Auto-main 架构与之冲突，会永久红灯；可改成"只扫新增模块" |
| OCR 子进程 + EXP/h | 收益低、依赖重；Auto-main 目前连 OCR 都没有（`config.py:439`），先做帧间桥接更划算 |
| 60Hz 全链路 | Auto-main 的 YOLO 是 12.5Hz，把定位提到 60Hz 但检测仍是 12.5Hz，收益被检测频率卡住；应先补桥接（A2）再提频 |
| 世界坐标直接替换像素 | 没有 `magnification/footholds` 数据时，"世界坐标"只是把像素乘一个常数，**不会更准**，还会让现有拓扑全部失效 |

### 4.6 合规结论（如实说）

两条路线都**违反游戏用户协议**（第三方自动化工具）。原文的硬件隔离、只读 SHM、零内存读取，降低的是"被客户端检测"的概率，**不改变自动化事实**，也不构成授权。建议：

1. 明确使用边界（仅自建/单机测试环境，不商用、不分发）；
2. 不在有真实资产/多人交易的账号上做无人值守长跑；
3. 任何"接管/点击"能力上线前，先定义人工确认与一键停止；
4. 保留 `release_all` 退出链路（`src/main.py:524-533`、`1829`）不被破坏——这是现有代码里最值得守的红线。

---

## 5. 结论：下一步值得做的 3 件事

| # | 事项 | 一句话收益 | 起点 | 规模 |
|---|---|---|---|---|
| 1 | **把 `pose_estimator` 接进主循环**（替换 5 帧中位数） | 层判定与走位滞后从约 0.4s 降到约 0.1s，减少爬梯/换台误判，且离线自检已现成 | `src/pose_estimator.py:161`、`src/main.py:1643`、`src/minimap_tracker.py:651` | S–M |
| 2 | **帧间相机位移 + 目标框桥接** | YOLO 12.5Hz 之间目标位置不再"停 80ms"，追怪/跳打少空挥、少过冲 | `src/main.py:1624-1637`、`src/detector.py` | M |
| 3 | **抓帧时间戳 + 输入原子键序** | 让 `obs_lag` 补偿与下跳/抓梯时序有真实时间基准，减少"按了但没生效"的抢键窗口 | `src/window_manager.py:93-111`、`src/controller.py:187-203`、`419-463` | S–M |

> 这三件事都**不需要双机、不需要世界坐标、不需要改拓扑数据模型**，且都能用现有 `tools/verify_*.py` 风格补离线自检。世界坐标/地图导出/跨图路由（B1–B3）建议等这三件落地、真机指标稳定后再评估。

---

## 附录 A：证据索引（文件:行号）

| 主题 | 位置 |
|---|---|
| 客户区抓帧 / 窗口前台 | `src/window_manager.py:12-34`、`74-84`、`93-111`；`src/main.py:1561-1566`、`1587` |
| 主循环 / 频率 | `src/main.py:1503-1808`；`src/config.py:460-461` |
| 推理跳帧复用 | `src/main.py:1624-1637` |
| 小地图 ROI/HSV/连通域/节流 | `src/minimap_tracker.py:67-115`、`209-259`、`422-434`、`508-556` |
| 层 key / 信任窗口 / 回退 | `src/minimap_tracker.py:558-564`、`692-731`；`src/config.py:261-288` |
| 中位数平滑 | `src/minimap_tracker.py:634-640`；`src/config.py:260` |
| 输入后端 | `src/keyboard_backend.py:233-352`、`353-422`、`424`、`516` |
| 非阻塞按键 / 冷却 / 下跳 | `src/controller.py:187-203`、`295-318`、`419-437`、`439-463` |
| 战斗决策 | `src/controller.py:321-386`；`src/combat_fsm.py:232-366` |
| 换台执行 / 边界 / 卡死 | `src/combat_fsm.py:840-930`、`973-994`；`src/stuck_watchdog.py:29-52` |
| 拓扑 schema / 可执行边 / Dijkstra | `src/map_topology.py:21-42`、`96-98`、`558-596` |
| 地图指纹 / 自动切图 | `src/topology_manager.py:73-120`、`586`；`src/config.py:425-439` |
| 接管信号 | `src/override_bridge.py:87-221`、`224-280`；`src/config.py:344-356` |
| Web 控制 | `tools/webui_control_server.py:73-74`、`678-707` |
| 离线自检 / CI | `tools/verify_*.py`（9 个）；`.github/workflows/ci.yml:134-181` |
| 姿态滤波器（未接线） | `src/pose_estimator.py:1-30`、`161`；`tools/verify_pose_estimator.py` |

## 附录 B：待验证清单

1. `mss` 在窗口被遮挡/最小化/远程桌面下的实际取帧行为与失败表现。
2. Interception 注入的实际端到端时延（按键 → 游戏动作），与 TCP HID 的对比。
3. 国服怀旧服的反作弊/处罚口径，及"双机 + 硬件 HID"是否真的降低风险。
4. 每张新图的人工标定成本（决定 B2 地图导出管线的性价比）。
5. `pose_estimator` 接到主循环后，10Hz → 更高定位频率的 CPU 占用（Python 连通域在 150×190 ROI 上的开销）。
6. 帧间光流桥接在冒险岛这种"镜头跟随 + 大面积静态背景"场景下的漂移率。
7. 若引入世界坐标，`magnification/centerX/centerY` 在所有目标地图上是否都能取到。
