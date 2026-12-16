# 抓帧 / 输入 / 主视口对齐：设计文档对照 Auto-main 现状审查

- 对照基线：`Auto-main` 当前工作库，HEAD `112ffca`（2026-12-16），分支 `trae/agent-56c2bdbf41472dde`
- 审查范围：只读。未修改任何代码，未提交。
- 代码规模：`src/` 8 个文件共 1439 行，`tools/` 1 个自检 150 行。
- 一句话结论：**Auto-main 是"客户区抓帧 + 单类 YOLO + SendInput 按键"的最小闭环；文档描述的是"四坐标系 + 多线程快照 + 主视口视觉伺服"的完整系统。抓帧骨架方向正确（客户区裁剪、BGR 顺序、非阻塞按键），但文档契约所依赖的三块地基——DPI/分辨率预检、逐帧时间戳、主视口 ROI——在 Auto-main 里全部缺失，属于"要先补地基才能接线"。**

---

## 1. 三份文档中与抓帧/输入/窗口适配相关的关键结论

### 1.1 《00_系统架构与数据流总览》

1. **坐标系必须四域隔离**（文档 §2）：主视口 PX（客户区左上角 `(0,0)`）、小地图内画布 PX、小地图 Canvas PX、物理世界坐标。主视口 PX 明确用于"鼠标点击、人物特征、怪物框渲染、攻击判定盒"。→ 对本仓库的直接含义：**检测框坐标系 = 抓帧图像坐标系 = 游戏客户区坐标系**，三者必须是同一个像素空间，任何一环缩放都会让下游所有像素阈值失真。
2. **抓帧层与输入层是两层，各自可替换**（文档 §1 Layer 1）：`ScreenCapture: DXGI / BitBlt` 与 `InputDriver: Win32 ScanCode / PostMessage / SendInput` 分离，`WindowManager: Win32 HWND / ClientRect` 独立。→ Auto-main 把三者揉在两个文件里，没有后端抽象。
3. **视觉 60 FPS 与战斗决策 30~50 Hz 分频**（文档 §3 时序图）：抓帧每帧都做，重推理按间隔；`CombatFSM` 只读不可变快照（Snapshot Isolation），不持有视觉线程的中间变量。
4. **时效性双重门控**（文档 §3 约定 2）：`obs_age <= 0.50s` 且 `consecutive_full_scan_misses <= 20` 才允许攻击，渲染可放宽但判定必须严。→ 这要求**每帧带时间戳**，否则 `obs_age` 无从计算。
5. **攻击瞬时短路**（文档 §3 约定 3）：走位过程中每 10 ms 检查一次打断条件，命中就**先松方向键**再让出执行权。→ 按键时序的最小粒度是 10 ms 级，且"松键"是一等公民。

### 1.2 《08_梯绳图元提取与主视口视觉对齐设计》

1. **小地图粗定位 + 主视口精对齐两阶段**（文档 §5.1）：小地图只负责把角色送到 `|ΔX_world| < 35 px` 的邻域，之后**完全改用主视口像素级相对量**收敛到 `≤ 2 px`。→ 本仓库没有小地图，等于天生只有"主视口分支"，反而与文档红线"主视口只输出局部相对量、不覆写世界坐标"天然兼容。
2. **头顶安全 ROI 是固定像素矩形**（文档 §5.2）：`[feet_x - 50, feet_y - 120, 100, 70]`，取角色脚底向上 50~120 px 的悬空段，避开头发/披风/武器遮挡。→ 该 ROI 的坐标就是**客户区 PX**，可以直接在当前抓帧图上裁切，无需任何坐标变换。
3. **匹配前提是 1:1 像素**（文档 §3.3/§5.2）：模板是 16×32 / 8×32 的原生切片，`cv2.matchTemplate(..., mask=alpha)` 直接对 ROI 做互相关。→ **抓帧只要被 DPI 虚拟化缩放一次，16×32 模板就不可能匹配**。这是本文档对抓帧层最硬的一条约束。
4. **微步点按是带时长的人为脉冲**（文档 §5.3）：`|ΔX| > 8 px` 用 35 ms，`2~8 px` 用 20 ms，点按后**等 30 ms 再读下一帧**。→ 按键必须是可控 `keyDown → hold → keyUp`，不能用"瞬时 tap"。
5. **三级降级必须无损**（文档 §5.4）：模板缺失 → 回落小地图走位；得分 < 0.65 → 跳过微调；循环硬超时 1.0 s → 直接按 Up。→ 主视口对齐是"增益模块"，不能成为新的失败点。

### 1.3 《README_源码包》

1. **无小地图路线完全靠模板/地标定位**：`assets/templates/`（角色名牌、服饰/全身特征）+ XFeat 权重是硬依赖，缺素材就"不能直接进行定位或游戏测试"。→ 与本仓库"没有模型就不能跑"是同一类失败模式：**素材缺失必须显式报错，不能静默降级**。
2. **按键走独立的"受限按键服务"，需要管理员权限**（GUI 顶部"启动管理员按键服务"后才有完整测试）。→ 高权限输入通道是独立进程/独立权限，主程序崩溃不影响抬键；这正好对应 Auto-main 缺失的"退出必抬键"保障层。
3. **F12 是按键服务急停**，与业务逻辑解耦。→ Auto-main 的 F12 走 `pynput` 全局钩子，属于同一设计意图，但落地更脆（见 §3 P0-4）。
4. **完整测试期间 GUI 预览暂停**，"报告完成后自动打开"。→ 预览与抓帧共用同一屏幕/同一线程会污染采样、压缩带宽；Auto-main 恰好把 `cv2.imshow` 放在主循环里。
5. **运行前提写死**：Windows + Python 3.12，首次启动需游戏已处于对应地图，FFmpeg 另装。→ 环境预检是文档级约定，不是可选优化。

---

## 2. Auto-main 代码落点与实现状态

### 2.1 抓帧链路

| 文档能力 | Auto-main 落点 | 状态 |
|---|---|---|
| 客户区裁剪（而非整窗） | [window_manager.py](file:///workspace/Auto-main-4o84c9o4/src/window_manager.py#L12-L34)：`GetClientRect` + `ClientToScreen` 两次 | **已实现**（方向正确） |
| 抓帧取图 | [window_manager.py](file:///workspace/Auto-main-4o84c9o4/src/window_manager.py#L87-L111)：`mss.mss()` + `sct.grab(rect)` + `img[:, :, :3].copy()` | **已实现**（BGR 顺序正确） |
| 抓帧后端抽象（DXGI/WGC ↔ BitBlt 回退） | 只有 mss（Windows 下是 GDI `BitBlt`），无后端参数、无切换、无能力探测 | **缺失** |
| 窗口失效重找 | [main.py](file:///workspace/Auto-main-4o84c9o4/src/main.py#L371-L378)：捕获 `pywintypes.error` → `release_all` → 重新 `find_game_window` | **半成品**（只覆盖 Win32 异常，不覆盖 rect=0/最小化） |
| 零尺寸/无帧原因 | [main.py](file:///workspace/Auto-main-4o84c9o4/src/main.py#L268-L279)：`width<=0` 静默 `sleep(0.05)`；`img is None` 每 100 次才 warn | **半成品**（无原因枚举，无窗口失效判定） |
| 矩形缓存 / 原子性 | [main.py](file:///workspace/Auto-main-4o84c9o4/src/main.py#L268)：**每帧**重取 rect，两次 `ClientToScreen` | **缺失**（无缓存、无一致性校验） |
| 帧尺寸校验 | 无 `img.shape` 与 `rect` 比对 | **缺失** |
| 逐帧时间戳 / 帧序号 | `FrameDetections` 字段只有 `width/height/inference_ms/error`（[detector.py](file:///workspace/Auto-main-4o84c9o4/src/detector.py#L73-L88)） | **缺失** |
| DPI 感知 / 分辨率预检 | 全仓库无 `SetProcessDpiAware`、无 `GetDpiForWindow`、无 1366×768 断言 | **缺失** |

关键细节：`get_window_rect` 的 `except` 分支会**静默**退化为 `GetWindowRect`（[L27-L34](file:///workspace/Auto-main-4o84c9o4/src/window_manager.py#L27-L34)），此时返回的 `left/top` 是**窗口**左上角而非客户区左上角，坐标原点整体平移了标题栏+边框高度，但所有下游阈值（HP/MP 条、玩家锚点、攻击半径）照旧使用——**无任何日志**。

### 2.2 输入链路

| 文档能力 | Auto-main 落点 | 状态 |
|---|---|---|
| 输入后端 | [controller.py](file:///workspace/Auto-main-4o84c9o4/src/controller.py#L18-L27)：`pydirectinput` → `pyautogui` → `none` 三级 | **半成品**（都是 SendInput 家族，无 Interception/扫描码直发；`none` 时静默 no-op） |
| 按住/松开（非阻塞） | [controller.py](file:///workspace/Auto-main-4o84c9o4/src/controller.py#L81-L93)：`set_direction` 去重后 `keyDown/keyUp` | **已实现**（且去重正确，不会重复发键） |
| 方向微脉冲 | [controller.py](file:///workspace/Auto-main-4o84c9o4/src/controller.py#L110-L124)：`ensure_facing_target` 做 20 ms tap | **半成品**（时长硬编码、无帧反馈、无位移标定） |
| 键位别名 | [config.py](file:///workspace/Auto-main-4o84c9o4/src/config.py#L36-L41)：`"left"/"right"/"space"/"e"/"1"/"2"` 直接下传库 | **缺失**（无别名表、无扫描码、无大小写归一） |
| 抬键退出 | `release_all` [L95-L98](file:///workspace/Auto-main-4o84c9o4/src/controller.py#L95-L98)；`finally` [main.py L390-L402](file:///workspace/Auto-main-4o84c9o4/src/main.py#L390-L402)；F12 [L137-L157](file:///workspace/Auto-main-4o84c9o4/src/main.py#L137-L157) | **半成品**（见 §3 P0-4） |
| 前台校验 | [window_manager.py](file:///workspace/Auto-main-4o84c9o4/src/window_manager.py#L74-L84) `ensure_foreground`，在主循环 [L283](file:///workspace/Auto-main-4o84c9o4/src/main.py#L283) 调用，**返回值被丢弃** | **半成品**（失败不告知、发键前不再校验） |
| 冷却/节流 | `ATTACK_DELAY/JUMP_COOLDOWN/HEAL_COOLDOWN`，用 `time.time()` [controller.py L134](file:///workspace/Auto-main-4o84c9o4/src/controller.py#L134) | **已实现**（但时钟源与主循环不一致，见 P1-8） |

### 2.3 主视口 ROI / 坐标契约

| 文档能力 | Auto-main 落点 | 状态 |
|---|---|---|
| 主视口 = 客户区 `(0,0)` | 抓帧即客户区，检测框直接是客户区 PX | **已实现**（无二次换算，唯一正确的地基） |
| 主角在画面中的基准位置 | [config.py](file:///workspace/Auto-main-4o84c9o4/src/config.py#L60-L64)：`PLAYER_ANCHOR_X/Y = (0.50, 0.58)` 归一化 + `PLAYER_ANCHOR_RADIUS = 420` **绝对像素** | **半成品**（归一化与绝对像素混用） |
| 头顶安全 ROI | 无。`ui_detector.scale_region` 只用于 HP/MP 条（[ui_detector.py](file:///workspace/Auto-main-4o84c9o4/src/ui_detector.py#L19-L32)） | **缺失** |
| `feet` 基准 | `Detection.bottom_center` = `bbox.y2`（[detector.py](file:///workspace/Auto-main-4o84c9o4/src/detector.py#L53-L59)） | **半成品**（只有相对用途，不能当绝对脚底） |
| 梯绳图元/模板库 | 无 `assets/`、无模板、无 catalog | **缺失** |
| 梯绳检测 | 模型 names 含 `1: Ladder`，但 `class_filter = player_ids | monster_ids`（[detector.py](file:///workspace/Auto-main-4o84c9o4/src/detector.py#L106-L108)）**在推理阶段就过滤掉了** | **缺失**（连模型已有的 Ladder 类都收不到） |
| ΔX 纯函数 | 无 | **缺失** |
| 对齐降级门控 | 无（因为没有对齐） | **缺失** |

---

## 3. 契约风险（按 P0 / P1 / P2）

### P0 — 接线前必须解决，否则文档指标不可达

**P0-1　无 DPI 感知、无分辨率预检，"1:1 像素"前提不成立。**
全仓库没有 `SetProcessDpiAwarenessContext` / `SetProcessDPIAware`。DPI 未感知进程里 `GetClientRect` / `ClientToScreen` 返回的是**虚拟化（缩放后）坐标**，而 `mss` 的 `BitBlt` 取到的是另一套像素；两者在 125% / 150% 缩放下不再一致。文档 08 要求 16×32 模板匹配到 `≤2 px`、文档 00 要求 `obs_age` 与攻击盒精确到像素——**只要缩放不是 100%，这些指标全部失效，且表现为"匹配分数低/坐标轻微偏移"这种极难归因的软故障**。README 只在文字里要求"1366×768、缩放 100%"，代码里没有任何校验。

**P0-2　没有帧时间戳，`obs_age` 与"决策→按键延迟"无法度量。**
`now = time.perf_counter()` 是在 `capture()` **之后**取的（[main.py L281](file:///workspace/Auto-main-4o84c9o4/src/main.py#L281)），而它同时被当作"帧时刻"用于推理节流。真正的事实是：
- 抓帧时刻 `t_capture` 没有被记录；
- `last_frame_dets` 复用（[L296-L306](file:///workspace/Auto-main-4o84c9o4/src/main.py#L296-L306)）时，使用的是**旧帧**的检测结果配**新帧**的 `now`，新鲜度只能隐式估计为 `INFERENCE_INTERVAL(80ms) + 推理耗时(40~70ms)`，没有上界断言；
- 文档要求 `obs_age <= 0.50s`、文档 08 要求脉冲后 `30 ms` 读新帧——两个预算都无法验证。

**P0-3　抓帧与窗口矩形非原子，且无"无帧原因"。**
每帧重新取 rect（[L268](file:///workspace/Auto-main-4o84c9o4/src/main.py#L268)）再抓图，中间没有任何校验：窗口在两次调用之间被拖动/缩放时，`img` 的尺寸可能≠`rect`，检测框坐标系与本帧像素不再对应，但下游照常使用。更严重的是：
- `rect` 为 0 → `sleep(0.05)` 后 `continue`（[L269-L271](file:///workspace/Auto-main-4o84c9o4/src/main.py#L269-L271)），**无日志、无计数、不重找窗口**：游戏被最小化后机器人会永久静默空转，用户只能看到"程序活着但不动"；
- `GetWindowRect` 回退分支静默改变坐标原点（见 §2.1）；
- 抓帧失败只累加 `error_count`，每 100 次才 warn 一次（[L273-L279](file:///workspace/Auto-main-4o84c9o4/src/main.py#L273-L279)），且原因只有一句"检查窗口是否最小化"。

**P0-4　退出链路不满足"任何路径必抬键"。**
现状四条路径：`finally` 的 `release_all`（覆盖正常退出/Ctrl+C/**未捕获异常**）、`pywintypes.error` 分支、通用异常分支、F12 监听。缺口：
- `release_all` 只松 `held_dir` 对应的那一个方向键（[controller.py L95-L98](file:///workspace/Auto-main-4o84c9o4/src/controller.py#L95-L98)），没有"当前已按下键集合"，一旦出现"某键 down 后异常未配对 up"（例如 `ensure_facing_target` 在 `_key_down` 与 `_key_up` 之间的 `sleep(0.02)` 抛异常）就漏抬；
- **F12 依赖 `pynput`，但 `requirements.txt` 里没有 `pynput`**——干净环境安装后 F12 全局急停只会打一行 warning（[L156-L157](file:///workspace/Auto-main-4o84c9o4/src/main.py#L156-L157)），最关键的刹车静默失效；
- 无 `atexit`、无 `signal` 处理器；进程被 `TerminateProcess`/任务管理器结束或非主线程崩溃时不会走 `finally`。

### P1 — 会造成"看起来能用但精度/稳定性不达标"

**P1-1　预览窗硬编码位置 + 抢焦点 + 依赖焦点收键。**
`cv2.moveWindow(window_name, 1420, 40)`（[main.py L258](file:///workspace/Auto-main-4o84c9o4/src/main.py#L258)）假设游戏在 (0,0) 且屏幕 ≥1900 宽。若游戏窗口被用户移到右侧或屏幕只有 1366 宽：预览窗压在游戏客户区上 → **预览窗本身会被抓进帧**，YOLO 可能把它当画面元素；或者预览窗跑到屏幕外，`cv2.waitKey` 因窗口无焦点收不到 `q`——而 `q` 恰恰要靠点击预览窗获得焦点，**点击预览窗又会让游戏失去前台**，与"按键必须发给游戏"直接冲突。这是个结构性互斥：当前用 `ensure_foreground` 每帧抢回来打补丁，但抢回来之后用户点不动预览窗，`q` 又失效。

**P1-2　`ensure_foreground` 失败不告知。**
[L283](file:///workspace/Auto-main-4o84c9o4/src/main.py#L283) 丢弃返回值。`SetForegroundWindow` 在前台锁下会失败，此时后续 `_key_down/press` 会把按键发给**别的窗口**（可能是浏览器/编辑器），既没打到怪，也可能在别处输入字符。文档 00 要求"输入与 UI 线程隔离 + 明确状态"，这里连失败都没有。

**P1-3　决策→按键的端到端延迟未测量，伺服环路预算不成立。**
一帧内顺序是：抓帧 → `ensure_foreground` → HP/MP 检测 → 推理（40~70 ms）→ 选目标 → `update_combat` → 发键。也就是说**按键依据的画面可能已经过去 100 ms 以上**。文档 08 的微步循环假设"点按 20 ms → 等 30 ms → 读新帧"，实际读到的"新帧"若来自 YOLO 缓存则可能是 80 ms 前的；若来自新抓帧则需保证抓帧在 `update` 之后立即发生。

**P1-4　`feet` 用 bbox 底边，做不了 2 px 精度。**
`bottom_center` 是检测框下沿，包含阴影/武器/披风/技能特效，与真实"脚底踏足点"有系统偏差且随动作抖动。文档 08 用 `feet_x/feet_y` 同时作为 ROI 基准和 ΔX 基准——本仓库的 `bottom_center` 只能支撑"同层判断"这种 ±45 px 的粗判定（[utils.py L40-L46](file:///workspace/Auto-main-4o84c9o4/src/utils.py#L40-L46)），**不能直接复用为对齐基准**。另外 2D 横版里相机跟随，角色屏幕 x 在大地图上近似恒定 ≈ 帧中心，但相机在地图边缘会被夹住，此时角色会偏离中心——所以"直接取帧中心 x"和"取检测框 x"都不完备，必须实测定标。

**P1-5　绝对像素阈值与归一化锚点混用，分辨率一变就漂。**
`PLAYER_ANCHOR_X/Y` 是 0~1 归一化，`PLAYER_ANCHOR_RADIUS=420` 与 `PLAYER_TRACK_MAX_DIST=260` 是**绝对像素**（[config.py L60-L64](file:///workspace/Auto-main-4o84c9o4/src/config.py#L60-L64)，[detector.py L198-L219](file:///workspace/Auto-main-4o84c9o4/src/detector.py#L198-L219)）。同一份配置在 1366×768 与 1920×1080 下的"候选区"占比差 1.7 倍。接入主视口对齐后，若相机贴边导致本体漂出 420 px 锚点半径，`select_player` 返回 `None` → 主循环**释放方向键 + 目标清空**（[L312-L317](file:///workspace/Auto-main-4o84c9o4/src/main.py#L312-L317)）→ 伺服循环直接断流。

**P1-6　文档 08 自身存在参数不一致，接线前必须定稿。**
- ROI 尺寸：流程图写 `100x50`，公式写 `[feet_x-50, feet_y-120, 100, 70]`（高 50 还是 70）；
- 匹配阈值：正文 `0.70`、降级门控 `0.65`、验收指标 `≥0.85`；
- 文档 00 说"人物头顶上方 50~120 px"，08 的公式实际是 `feet_y-120 ~ feet_y-50`，一致；但流程图那句"截取 100x50"与之矛盾。
如果这几点不确定成配置项，实现出来的对齐器无法验收。

**P1-7　`_press` 的瞬时 tap 可能被游戏吞掉。**
`pydirectinput.press(key)` 是 `keyDown → interval(0) → keyUp`（[controller.py L73-L79](file:///workspace/Auto-main-4o84c9o4/src/controller.py#L73-L79)）。若游戏按帧轮询键盘状态，`keyDown/keyUp` 落在同一帧间隙内就等于"没按"。文档 08 明确要求 20~35 ms 的可控脉冲，**必须改成显式 hold**，且同一套 API 才能被脉冲逻辑复用。

**P1-8　时钟源混用。**
主循环/推理用 `perf_counter`（单调），战斗冷却用 `time.time()`（墙钟，受 NTP/夏令时/用户改表影响）。系统对时跳变 1 秒 → 攻击冷却被瞬间满足或卡死 1 秒。帧时间戳一旦落地，应统一到 `perf_counter`。

### P2 — 性能/可维护性/观测性

1. `capture()` 每帧 `[:, :, :3].copy()`（[window_manager.py L109](file:///workspace/Auto-main-4o84c9o4/src/window_manager.py#L109)）：mss 已经返回新数组，这次全帧拷贝（1366×768×3 ≈ 3 MB）是纯浪费。
2. 每帧两次 `ClientToScreen`（[L24-L25](file:///workspace/Auto-main-4o84c9o4/src/window_manager.py#L24-L25)）：rect 只会在移动/缩放时变化，可缓存并用窗口尺寸事件或低频轮询刷新。
3. `cv2.imshow/waitKey` 在主循环内（[L328-L340](file:///workspace/Auto-main-4o84c9o4/src/main.py#L328-L340)），与抓帧同线程；文档 00 要求 GUI 独立线程/独立数据流。打开预览时的 FPS 抖动会直接污染抓帧节拍。
4. 缓存帧复用时 `last_inference_ms` 被赋值两次（[L300](file:///workspace/Auto-main-4o84c9o4/src/main.py#L300) 与 [L306](file:///workspace/Auto-main-4o84c9o4/src/main.py#L306)），日志里显示的是旧帧耗时。
5. 缓存 `FrameDetections` 自带宽高；若中途分辨率变化，`select_player` 会用旧尺寸算锚点（[detector.py L196-L198](file:///workspace/Auto-main-4o84c9o4/src/detector.py#L196-L198)）。
6. 窗口部分移出屏幕/跨屏负坐标时 mss 的 `BitBlt` 会静默产出黑边而不是报错（[L103-L111](file:///workspace/Auto-main-4o84c9o4/src/window_manager.py#L103-L111) 只判零尺寸）。
7. `find_game_window` 命中多个含标题的窗口时取 `candidates[0]`（[L59-L60](file:///workspace/Auto-main-4o84c9o4/src/window_manager.py#L59-L60)），没有类名白名单（只黑名单 shell/progman/workerw）。
8. `requirements.txt` 把 `opencv-python` 钉在 `>=5.0.0`，而 `cv2.matchTemplate` 的 `mask` 参数对 `TM_CCOEFF_NORMED` 的支持随版本/构建而异；接对齐器前应固定一个验证过的版本并加启动自检。

---

## 4. 后续接线与改动建议（含自检点）

> 原则：**先补观测，再接算法**。文档 08 的对齐器只有 1 秒预算，任何"看不见的时间/坐标"都会变成现场调不出来的抖动。

### 4.1 抓帧层（第一步，解锁 P0-1/2/3）

1. **DPI 与分辨率预检（启动即失败，不静默）**
   - 进程启动第一时间设 per-monitor DPI aware（`SetProcessDpiAwarenessContext(-4)`，失败再退 `SetProcessDPIAware()`）；
   - 预检三件事：`GetDpiForWindow(hwnd) == 96`、客户区尺寸 == 配置基准、抓帧返回尺寸 == 客户区尺寸；
   - 任一不满足 → 明确报错并**拒绝进入主循环**（红色日志 + 指向 `HP_BAR_REGION/BAR_BASE_SIZE` 的提示），而不是继续跑出"分数偏低"。
2. **帧元数据随帧传递**：抓帧返回 `(img, meta)`，`meta = {seq, t_capture(perf_counter), rect, dpi, backend, reason}`。`FrameDetections` 增加 `frame_seq` 与 `t_frame`；复用缓存前断言 `now - t_frame <= stale_limit`（建议 0.10~0.15 s，比文档 0.50 s 严，因为这是控制闭环而非渲染）。
3. **抓帧原子化 + 尺寸校验**：一次取 rect 后立即抓图，校验 `img.shape[1::-1] == (rect.w, rect.h)`；不一致则丢弃本帧并记录 `reason="size_mismatch"`。rect 缓存，仅在尺寸变化或 Win32 异常时刷新。
4. **无帧原因枚举**：`zero_rect / minimized / size_mismatch / empty / backend_error`，主循环按 2 s 限频打印并累计计数；连续 N 次（如 10 次）→ `release_all` + 重新 `find_game_window()`，避免"活着但不动"。
5. **删除每帧 `.copy()`**，并把 `imshow/waitKey` 移出抓帧路径（独立预览线程或干脆只在调试模式开）。

### 4.2 输入层（解锁 P0-4 / P1-7 / P1-8）

6. **维护已按下键集合**：`self._pressed: set`，`_key_down` 加入、`_key_up` 移除，`release_all` 遍历集合全部 `keyUp`；这比"只松 held_dir"强一个数量级，且不改变现有语义。
7. **三层退出兜底**：`try/finally`（已有）+ `atexit.register(release_all)` + `signal.signal(SIGINT/SIGTERM, ...)`；F12 改用 `win32api.RegisterHotKey` 或 `GetAsyncKeyState` 低频轮询，**去掉对 `pynput` 的隐式依赖**（或至少在 `requirements.txt` 补上，并在缺失时把 warning 升级为前提错误）。
8. **显式脉冲 API**：`pulse(key, hold_ms)` = `keyDown → sleep(hold_ms/1000) → keyUp`，供 `pulse_horizontal` 直接用；`_press` 保留给攻击/跳跃但同样给 10~20 ms 的 hold，避免同帧吞键。
9. **发键前的前台校验内聚**：把 `ensure_foreground` 下沉到"发键函数内部、`keyDown` 前 5 ms 内"，失败返回 `False` 并限频告警，主循环据此跳过本次决策（宁可不按，也不要按到别的窗口）。
10. **统一时钟到 `perf_counter`**，冷却改用它；`time.time()` 只用于日志时间戳。

### 4.3 主视口 ROI / 对齐器（解锁 P1-4 / P1-5 / P1-6）

11. **ROI 纯函数化**（新增 `src/vision/view_roi.py` 一类小文件，不碰现有大文件）：
    ```
    clip_roi(img, cx, y_from_top_offset, w, h) -> (roi, origin_x, origin_y, valid)
    ```
    内部做边界裁剪（角色贴屏幕左右边缘、顶部时要缩 ROI 而不是返回空），返回 `valid=False` 时降级。**只输出相对量**，绝不回写任何全局坐标——与文档红线一致。
12. **`feet` 与 ΔX 的基准先标定再实现**：先用真机静止帧确认"YOLO 框底边 y2 与真实脚底的固定偏移"，以及"相机贴边时本体屏幕 x 的漂移范围"；在此之前 ΔX 只做**符号**使用（决定按左还是按右），不做绝对收敛判据。
13. **对齐器走抓帧路径，不走 YOLO 缓存**：伺服循环每一轮必须用**当轮新抓帧**（`seq` 变化）计算 ΔX，并断言 `t_now - t_frame <= 33 ms`；否则 30 ms settle 假设失效。
14. **阈值/ROI 参数进配置**：`LADDER_MATCH_THRESHOLD`、`LADDER_ROI_W/H/OFFSETS`、`PULSE_HOLD_MS`、`ALIGN_TIMEOUT_S=1.0`、`ALIGN_GAIN`。把文档里 0.65/0.70/0.85 的分歧显式化（建议：进循环门槛 0.65，收敛判据 0.70，验收看 ≥0.85）。
15. **梯绳来源二选一**：要么放开 `class_filter` 收 `Ladder` 类（改动一行但依赖模型质量，且会拖慢推理），要么走文档 08 的模板路线。**不要两者混用**，否则阈值语义混乱。若选模板，`assets/ladder_templates/` 缺失必须在启动预检里显式告警并关闭对齐（文档 §5.4 降级 1）。

### 4.4 新增离线自检点（Linux 可跑，不依赖真机/不按键）

| 自检 | 断言的契约 |
|---|---|
| `verify_frame_meta_contract` | `seq` 严格递增；`t_capture` 单调；`img.shape` 与 `rect` 一致；不一致时 `reason=="size_mismatch"` 且不进入决策 |
| `verify_no_frame_reason` | `rect=0`、`minimized`、空图三种输入分别产出明确 reason，且连续 10 次触发重找窗口 |
| `verify_roi_clip` | 角色贴左/右/上边缘时 ROI 被裁剪且 `origin` 正确；完全出界 `valid=False`；ΔX 只依赖相对量 |
| `verify_pulse_timing` | 注入假 sleep，断言 `down→up` 间隔 ≥ hold_ms，且每轮脉冲前后 `seq` 递增 |
| `verify_release_all` | 构造"方向键+攻击键都按下"的场景，`release_all` 后按下集合为空；模拟 `_key_up` 抛异常仍能清空集合 |
| `verify_dpi_precheck` | 96 dpi + 1366×768 → 通过；120 dpi 或尺寸不符 → 明确拒绝（返回码/异常），不静默继续 |
| `verify_stale_dets` | 缓存帧 age 超限时不再参与攻击判定，且不产生"幽灵目标" |
| `verify_foreground_fail` | `ensure_foreground` 返回 `False` 时本轮不发任何键 |

> 现有 [verify_yolo_logic.py](file:///workspace/Auto-main-4o84c9o4/tools/verify_yolo_logic.py) 覆盖的是 Parse/选本体/选目标/控制器非阻塞，**完全不覆盖抓帧时序、坐标契约、退出抬键**——这也是当前最容易出事故的三块。

---

## 5. 必须在 Windows 真机验证的部分

1. **DPI 一致性（最高优先级）**：分别在 100% / 125% / 150% 下比对 `GetClientRect` 尺寸、`mss` 抓帧尺寸、截图内容边缘（用游戏 UI 的固定元素对齐）。若 125% 下抓帧被缩放，则文档 08 的模板匹配路线在非 100% 环境不可用，必须在预检里硬拦。
2. **窗口几何鲁棒性**：拖动到第二显示器、负坐标、只露一半、最小化、最大化、改分辨率。重点确认当前 `GetWindowRect` 回退分支是否被触发（打点确认），以及触发时的坐标偏移量。
3. **相机行为标定**：站在地图最左/最右/中间，记录角色 bbox 中心 x 与帧宽的比例漂移范围；这决定 `PLAYER_ANCHOR_RADIUS` 是否可用、ΔX 的基准取"检测框 x"还是"帧中心 + 偏移"。
4. **bbox 底边 ≠ 脚底**：静止/走路/跳跃/攻击四种姿态下，`bbox.y2` 与真实踏足点的固定偏移（像素）与抖动幅度；决定文档 08 的 `feet_y-120` ROI 是否会裁到角色身体。
5. **按键最小可识别时长**：在游戏内用 5/10/15/20/25/35 ms 的 hold 做 `pulse`，统计被识别的比例；同时测"松键后角色惯性滑行像素"——这直接决定 `settle=30ms` 是否够、`ALIGN_GAIN` 取多少。
6. **模板匹配实测**：真实客户端截帧上跑 `cv2.matchTemplate(..., mask=alpha)`，在梯子旁/有怪遮挡/技能白光下统计得分分布，确认 0.65/0.70/0.85 三档中哪档可用；同时确认当前 pinned 的 OpenCV 版本是否支持 mask 版 `TM_CCOEFF_NORMED`。
7. **抓帧延迟与开销**：从 `t_capture` 到 `img` 可用的耗时、`mss.grab` 在 1366×768 的耗时、开/关 `imshow` 对 FPS 与帧间隔抖动的影响（对应文档 00 的"GUI 独立线程"是否需要提前做）。
8. **F12 急停可达性**：游戏前台（DirectInput/独占）时 F12 是否能收到；干净虚拟环境装完 `requirements.txt`（无 pynput）后 F12 的实际行为；拔电源式 `kill` 进程后方向键是否卡住。
9. **HP/MP ROI 复核**：不同客户区高度/窗口装饰下 `y=750, h=14` 是否仍落在血条内；`BAR_BASE_SIZE` 比例缩放是否在非 1366 宽下仍准确。
10. **1 秒对齐预算**：按实测按键响应延迟，评估"抓帧→匹配→脉冲→等帧"一轮的真实耗时，确认 1.0 s 内能否完成文档要求的 1~2 次微步收敛。

---

## 附：审查边界声明

- 全程只读：未修改 `src/`、`tools/`、`config`、`requirements.txt`，未提交、未切分支（当前仍在 `trae/agent-56c2bdbf41472dde`）。
- 沙箱为 Linux，`win32gui` / `mss` / `ultralytics` / `cv2` 不可用，因此**未执行**任何运行时验证；本文所有"缺失/半成品"判断均基于静态代码阅读与依赖声明核对。
- 未运行 `python -m tools.verify_yolo_logic`（该脚本会 import `ultralytics`，Linux 沙箱不可用），因此不陈述其通过状态。
