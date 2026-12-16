# Auto-main 只读功能体检报告（键鼠驱动 / 稳定性 / UI·配置）

- 体检对象：`https://github.com/MikuTyim/Auto-main.git`，本地 HEAD `112ffca Update README.md`（工作区分支 `trae/agent-d05627f7fdb1a2df`）
- 规模：10 个 `.py`，共 1843 行（`src` 8 个 / `tools` 1 个 / `run.py`）
- 方法：全量静态阅读 + 能力关键词矩阵（grep）+ `python -m compileall -q src tools run.py`（通过，无语法错误）
- 环境限制：Linux 沙箱，无 `numpy/cv2/mss/ultralytics/pydirectinput`，**未安装任何依赖**，未运行任何真实窗口/输入用例
- 只读声明：未修改任何源码，未提交；本报告为新增未跟踪文件
- 重要前提：README 描述的是 MSBot-CN 的**目标架构**（WGC / Interception / 小地图导航 / PySide6 / YAML 方案），**本仓库实际只有一个 mss 截屏 + YOLO 打怪的最小原型**。以下结论一律以本仓库代码为准。

## 0. 一句话结论

| 能力面 | 判定 | 一句话 |
|---|---|---|
| 捕获 | **半成品有坑** | 客户区 + 移动跟随没问题，但最小化即静默停摆、无 DPI 声明、无帧时间戳、无失败原因、无遮挡防护 |
| 输入 | **半成品有坑（含 P0）** | pydirectinput/pyautogui 双后端能长按，但**没有任何"抬键必成功"的退出链路**，前后台不校验，后端失效完全静默 |
| 拟人化 | **完全缺失** | 全仓仅一处 `random.uniform(0, 0.03)`；攻击/跳跃是恒定 0.35s / 0.8s 节拍，无任何防封手段 |
| 稳定性 | **半成品有坑（含 P0）** | 帧级 try/except 与窗口重找有，但强杀必卡键、热键退出实际不可达、打包/写盘/预检全缺 |
| UI/配置 | **基本缺失** | 只有 OpenCV 预览窗；51 个 Python 常量，无 YAML、无界面、无热更新，其中 1 个是死键、1 个被硬编码覆盖 |

## 1. 总表（全项，按优先级排序）

> 状态口径：**已实现** = 可用且边界覆盖；**半成品有坑** = 主路径能跑但存在明确失效条件；**完全缺失** = 代码中不存在。
> 优先级：**P0** = 卡键暴走 / 无法停机 / 静默失效；**P1** = 功能确定失效或高概率踩坑；**P2** = 体验、维护、发版。

| # | 领域 | 检查项 | 状态 | 关键证据 | 优先级 |
|---|---|---|---|---|---|
| 1 | 稳定性 | 强杀/关控制台后抬键 | 完全缺失 | `controller.py:95-98` 只处理 `held_dir`；全仓无 `atexit`/`signal`/`SetConsoleCtrlHandler`（grep 均 0） | **P0** |
| 2 | 稳定性 | 交互式退出键（q / F12 / Ctrl+C） | 半成品有坑 | `main.py:283` 每帧抢前台 → `main.py:330` 的 `waitKey` 拿不到焦点；`main.py:258` 预览窗移到 `1420,40`（1366 宽屏外）；F12 依赖 `pynput`，而 `requirements.txt` 48 行中无 pynput | **P0** |
| 3 | 输入 | 后端不可用/被拦截的可见性 | 半成品有坑 | `controller.py:57-59` `_input is None` 直接 return；`main.py:132` 仅 INFO 打印后端名；`_key_down` 异常只 `print`（`controller.py:62-63`），无计数、无熔断 | **P0** |
| 4 | 输入 | 前后台守卫 | 半成品有坑 | `window_manager.py:74-84` 返回 bool，`main.py:283` **丢弃返回值**；发键前不校验 `GetForegroundWindow`，抢不到前台照发 | **P0** |
| 5 | 拟人化 | 随机延迟/节奏/防封 | 完全缺失 | 唯一随机：`controller.py:224` `random.uniform(0.0,0.03)`（补药）；`ATTACK_DELAY=0.35`、`JUMP_COOLDOWN=0.8` 恒定（`config.py:52-53`） | **P0** |
| 6 | 捕获 | 窗口最小化 / 0 尺寸 | 半成品有坑 | `window_manager.py:64` 仅启动时 `SW_RESTORE`；主循环无 `IsIconic` 判断；`-32000` 系屏外坐标仍满足 `width>0`（`main.py:269`），抓到黑图→YOLO 空→静默停摆；`main.py:364` 每帧清零 `error_count`，永不告警/退出 | **P1** |
| 7 | 输入 | 抬键失败处理 | 半成品有坑 | `controller.py:70-71` `keyUp` 异常被吞，无重试、无硬失败；违反"退出路径不允许 best-effort" | **P1** |
| 8 | 捕获 | 无帧原因诊断 | 半成品有坑 | `window_manager.py:110-111` 所有异常统一 `return None`，无原因串；黑图不算失败；`detector.py:127` 只有 `"empty image"` | **P1** |
| 9 | 捕获 | DPI 适配 | 半成品有坑 | 全仓无 `SetProcessDpiAwareness`（grep 0）；正确性依赖 `mss.mss()` 内部的 DPI 副作用 + `main.py:65` 早于 `main.py:125` 的构造顺序（推断） | **P1** |
| 10 | 捕获 | 多分辨率 | 半成品有坑 | 仅 HP/MP ROI 按 `ui_detector.py:19-32` 比例缩放；`ATTACK_RADIUS=250` 等像素阈值（`config.py:44-46`）不缩放 → 换分辨率行为漂移 | **P1** |
| 11 | 输入 | 主循环阻塞 | 半成品有坑 | `pydirectinput`/`pyautogui` 默认 `PAUSE=0.1s`，代码未覆盖（grep `PAUSE`=0，推断未实测）→ 每次 `press` 约 0.2s，攻击/补药会拖慢 60FPS 主循环 | **P1** |
| 12 | 稳定性 | 日志/截图写盘位置 | 半成品有坑 | `main.py:43` `LOG_DIR="logs"`、`main.py:335` `screenshots/` 均为 cwd 相对路径；`_setup_logging` 在 `init` 内且未 try → 安装到 Program Files 时启动即崩 | **P1** |
| 13 | 稳定性 | 热键线程竞态 | 半成品有坑 | `main.py:147-148` pynput 线程直接调 `release_all()`，主循环下一帧可能再次 `set_direction("right")` | **P1** |
| 14 | 配置 | 配置项真实生效 | 半成品有坑 | `config.py:64` `PLAYER_GRACE_SEC=0.45`，而 `main.py:163` 硬编码 `< 1.0` → 改配置无效 | **P1** |
| 15 | 稳定性 | 环境预检 | 完全缺失 | 无位数/驱动/窗口尺寸/模型存在性预检；模型缺失时 `main.py:121-123` 返回 False，`main.py:251-252` 直接 return，进程 exit 0（失败当成功） | **P1** |
| 16 | 捕获 | 遮挡 / 预览窗位置 | 半成品有坑 | mss 抓屏幕矩形而非窗口渲染，任何窗口覆盖即污染画面；`main.py:258` 硬编码 `1420,40` 在小屏直接出屏 | **P1** |
| 17 | 捕获 | 客户区抓帧 | **已实现** | `window_manager.py:23-26` `GetClientRect`+`ClientToScreen`；异常回退 `GetWindowRect`（`:29-32`，含标题栏，有偏移但仅兜底） | — |
| 18 | 捕获 | 窗口移动跟随 | **已实现** | `main.py:268` 每帧重取 rect | — |
| 19 | 捕获 | 窗口关闭自愈 | **已实现** | `main.py:371-378` 捕 `pywintypes.error` → 抬键 → 重找 → 找不到退出 | — |
| 20 | 输入 | 长按 / 松开 | **已实现** | `controller.py:81-93` 状态机，仅在方向变化时 down/up，不重复发送 | — |
| 21 | 输入 | 暂停 / 停止门控 | 半成品有坑 | 只有 `self.running` 布尔（`main.py:262,265`），无暂停态；暂停=退出 | **P1** |
| 22 | 输入 | 扫描码 / 键位别名 | 半成品有坑 | 依赖 pydirectinput 内部 scan code，无显式映射表；键位硬编码 `config.py:36-41`，技能键不可配、无别名 | **P2** |
| 23 | 输入 | Interception 后端 | 完全缺失 | 全仓无 interception（grep 0），仅 `controller.py:18-27` 两级回退 | **P2** |
| 24 | 稳定性 | 异常恢复（帧级） | **已实现** | `main.py:379-387` 单帧 try/except + `release_all` + 连续 20 次退出 | — |
| 25 | 稳定性 | 死循环 / 写盘 | 半成品有坑 | `main.py:269-271` 尺寸≤0 时 `sleep(0.05) continue` 无限循环且不计错误；日志 FileHandler 无轮转（`main.py:47-54`） | **P2** |
| 26 | 稳定性 | 打包 / 位数 | 完全缺失 | 无 `.spec`/`.bat`/`.ps1`（find 0），requirements 无 pyinstaller，README 第 6 行自述"未打包 exe" | **P2** |
| 27 | UI | 现有 UI 形态 | 半成品有坑 | 只有 `cv2.imshow` 预览窗（`main.py:254-260,328-340`），无 Qt/tkinter（grep 0）；无启停/参数/日志面板 | **P2** |
| 28 | 配置 | 配置载体 / 方案 / 深合并 | 完全缺失 | 51 个模块级常量 `config.py`；无 yaml（grep 0）、无文件读写、无方案切换、无校验、无 argparse | **P2** |
| 29 | 配置 | 运行时修改 | 完全缺失 | 模块常量 + 无 reload，改任何参数必须重启 | **P2** |
| 30 | 配置 | 死键 / 死代码 | 半成品有坑 | `config.py:56` `MOVE_DELAY` 零引用；`Detection.iou`、`UIDetector.need_heal/need_mp`、`GameController.move_toward_target/attack_monster/jump`、`utils.get_nearest_monster/distance`、`YoloDetector.find_player/find_monsters`、`FrameDetections.player` 均只定义不调用 | **P2** |
| 31 | 稳定性 | 截图中文路径 | 半成品有坑 | `main.py:339` `cv2.imwrite` 对非 ASCII 路径静默返回 False | **P2** |

## 2. Top P0 清单（按暴露概率 × 后果排序）

### P0-1 退出路径不完整：强杀必然卡方向键
- 现象：按住方向键期间，任务管理器结束进程 / 点控制台关闭按钮 / 注销 / 断电式崩溃，`keyUp` 永不执行，角色持续奔跑。
- 证据：`controller.py:95-98` 的 `release_all()` 只在 `main.py:391`（`KeyboardInterrupt`/`finally`）和异常分支被调用；全仓 `atexit`=0、`signal`=0、`SetConsoleCtrlHandler`=0。`run.py:5` 只有裸 `main()`，无 `try/finally`。
- 触发条件：任何非 Python 异常退出的结束方式（最常见就是"关控制台窗口"）。
- 最小修补：注册 `atexit` + `signal.SIGINT/SIGTERM` + `win32api.SetConsoleCtrlHandler`（覆盖 `CTRL_CLOSE_EVENT`），并让 held-key 集合独立于 controller 状态。

### P0-2 文档承诺的三个退出键，真机上基本都按不到
- `q`：`main.py:283` 每帧 `ensure_foreground(游戏)`，随后 `main.py:330` 才 `waitKey(1)`；OpenCV 只在自己窗口有焦点时收到按键，且 `main.py:258` 把预览窗放在 `x=1420`——1366 宽屏上直接出屏，鼠标点不到。
- `F12`：`main.py:140` `from pynput import keyboard`，但 `requirements.txt` 48 行里没有 `pynput`，实际走 `main.py:156-157` 只打一条 warning，热键不存在。
- `Ctrl+C`：需要控制台窗口有焦点；游戏中按键不会到控制台。
- 后果：唯一的可用停机手段是"切到控制台按 Ctrl+C"，而这恰恰触发 P0-1 之外最慢的路径；用户很容易直接关窗口 → 卡键。
- 最小修补：预览窗位置改为按 `GetSystemMetrics` 计算；把 `q/s` 判定移到 pynput 全局监听（与 F12 同一条链路）；`requirements.txt` 补 `pynput`，缺失时启动即拒绝运行而非 warn。

### P0-3 输入后端失效完全静默
- `controller.py:26-27` 双后端都失败 → `_input=None`、`backend="none"`；`_key_down/_key_up/_press` 全部 `return`（`:57-59,65-67,73-75`）→ 主循环 60FPS 正常跑、日志正常刷、角色一动不动。
- 运行期同样静默：游戏以管理员权限运行而脚本不是（UIPI 拦截 SendInput），`keyDown` 异常只在 `DEBUG_MODE=True` 时 `print`，不计数、不退出。
- 最小修补：`backend=="none"` 时 `init()` 直接 False 并给出安装指引；按键异常累计 N 次即停机；日志里区分"发送成功/被拦截"。

### P0-4 前后台守卫只"尝试"不"校验"
- `main.py:283` 调用 `ensure_foreground()` 但丢弃布尔返回值（函数本身在 `window_manager.py:82` 已贴心返回 `GetForegroundWindow()==hwnd`）。
- 触发条件：Windows 前台锁（常见于用户正在操作别的窗口、或游戏被 UAC/覆盖层拦）时 `SetForegroundWindow` 静默失败。
- 后果：方向键/攻击键打进当前真正的前台程序——浏览器滚动、聊天框输入 "eeee"、资源管理器快捷键。
- 最小修补：发键前 `assert is_foreground(hwnd)`，不满足则本帧跳过输入（保持"决策继续、输入暂停"），并在状态行暴露 `blocked_by_focus` 计数。

### P0-5 拟人化与防封：完全缺失
- 全仓唯一的随机量是 `controller.py:224` 的 `random.uniform(0.0, 0.03)`（补药时间）。
- 攻击固定 `ATTACK_DELAY=0.35`（`config.py:52`）、跳跃固定 `JUMP_COOLDOWN=0.8`、方向键切换零延迟（`controller.py:81-93` 立即 down/up）。
- 无起手抖动、无连续动作疲劳/休息、无键按下时长变化、无鼠标、无窗口/进程层伪装、无行为异常停机。
- 判定：**完全缺失**。以"每次按键间隔标准差≈0"的特征跑长时段，是最容易被行为检测命中的形态。
- 最小修补（不引入驱动）：`src/input/humanize.py` 提供 `jitter(base, pct)`、`hold(min,max)`、`burst(n, gap_range)`、`micro_pause(prob=0.02)`，把 `ATTACK_DELAY` 变成 `N(0.35, 0.06)`、方向键按住前插入 20~60ms 随机前摇。

## 3. 分项细节与触发条件

### 3.1 捕获
| 子项 | 结论 | 细节 |
|---|---|---|
| 客户区抓帧 | 已实现 | `GetClientRect` → `ClientToScreen` 双点换算（`window_manager.py:23-26`），与窗口装饰无关；异常回退 `GetWindowRect`（含标题栏，坐标会偏，仅兜底） |
| 窗口移动 | 已实现 | 每帧重算 rect（`main.py:268`），移动窗口后截图跟随；但部分出屏时不裁剪，抓到的黑边直接进 YOLO |
| 最小化 | 半成品有坑 | 仅在 `find_game_window` 里 `SW_RESTORE`（`window_manager.py:64`），主循环不检测 `IsIconic`；最小化后客户区坐标变 `-32000` 系，`width/height` 仍 >0，`main.py:269` 判空失效 → mss 抓屏外黑图 → `detect` 返回空 → `player=None` → 抬方向键后原地空转，**不告警不退出不恢复** |
| 关闭 | 已实现 | `main.py:371` 捕 `pywintypes.error` → 抬键 → 重找窗口 → 无则 break |
| DPI | 半成品有坑 | 无 `SetProcessDpiAwareness`；`mss` 10.x 在运行时自行设置 DPI 感知，且 `main.py:65` 的 `ScreenCapture()` 早于 `main.py:125` 的窗口查询，**恰好**让两者同处物理像素坐标系（推断，需真机验证）。换 WGC/GDI 或调换构造顺序即错位 |
| 多分辨率 | 半成品有坑 | `ui_detector.py:23-24` 宽高**独立**缩放（非等比），只作用于 HP/MP ROI；`ATTACK_RADIUS/STOP_RADIUS/DEADZONE/JUMP_HORIZONTAL_MAX/ANCHOR_RADIUS` 全是 1366×768 下的绝对像素 |
| 帧时间戳 | 完全缺失 | `FrameDetections` 字段见 `detector.py:73-88`：无 `ts`、无 `seq`、无来源；只有 `inference_ms`。端到端延迟（采集→决策→按键）无法度量；`main.py:347-350` 的 FPS 是循环计数，不是采集帧率 |
| 无帧原因 | 半成品有坑 | `window_manager.py:110-111` 统一 `return None`；`main.py:277` 每 100 次才警告一次且全是猜"是否最小化"；黑图/花屏/遮挡三种失败都表现为"YOLO 没检出" |

### 3.2 输入
- 后端链：`pydirectinput`（DirectInput scan code，走 SendInput）→ `pyautogui` → 无（`controller.py:18-27`）。**无 Interception**，因此没有驱动级注入、没有"绕过 DirectInput 独占"能力，国服 Unity 客户端若走 RawInput/DirectInput 独占，`pyautogui` 回退档会完全无效。
- 长按：已实现且状态机正确（`controller.py:81-93`）；`ensure_facing_target` 特意规避"按住同方向再 tap 会松掉持续移动"的坑（`:117-120`），这是本仓质量最高的一段。
- 连发：无。攻击/跳跃/补药都是单次 `press`，节奏完全由固定冷却决定；没有技能循环、没有蓄力。
- 抬键：见 P0-1/P1-7。`release_all()` 只覆盖方向键（攻击/跳跃/补药是 down+up 成对，理论上无残留），但成对逻辑若在 `down` 与 `up` 之间被强杀，同样会残留。
- 前后台：见 P0-4。
- 门控：只有 `self.running`；`set_direction` 不感知暂停态，F12 线程与主循环无锁。
- 键位：`left/right/space/e/1/2` 硬编码（`config.py:36-41`），无别名、无技能键配置——与 MSBot-CN 的"键位别名"目标差距明显。

### 3.3 拟人化
见 P0-5。补充：`DEBUG_MODE=True`（`config.py:69`）时每个动作 `print` 一次，攻击 3 次/秒 → 控制台 I/O 本身成为节拍抖动源，方向不可控。

### 3.4 稳定性
- 帧级恢复：`main.py:379-387`，抬键 + 限频日志 + 20 次熔断，已实现。
- 但两条失败路径绕过熔断：`main.py:269-271`（rect≤0）与 `main.py:273-279`（capture None）都是 `continue`，不进 `error_count>=20` 判定；前者还是固定 50ms 的无限循环。
- 写盘：`_setup_logging`（`main.py:40-55`）在 `init()` 内、无 try；`os.makedirs("logs")` 在只读安装目录会抛 `PermissionError` 直接崩在启动。截图同理（`main.py:335`）。
- 线程：pynput 监听线程（`main.py:153-155`）持 `daemon=True`，`finally` 里 `stop()`；但其回调与主循环并发操作按键状态，无锁。
- atexit/signal：无。
- 打包位数：无任何构建产物/脚本，`requirements.txt` 无 pyinstaller；torch+ultralytics 的打包体积与 32/64 位一致性、pydirectinput 与游戏位数匹配，全部未验证。

### 3.5 UI / 配置
- UI：只有 `cv2.namedWindow("YOLO-MS")` + 叠加绘制；无参数面板、无日志面板、无启停按钮、无状态指示灯。用户问的"是否只是预览窗"——**是，且只是一个 480×270 的缩小预览**。
- 配置落地：51 个键中 50 个被引用，唯一死键 `MOVE_DELAY`（`config.py:56`）；另有 1 个被硬编码覆盖（`PLAYER_GRACE_SEC`）。语义上 `SHOW_WINDOW=False` 时 `q` 完全不可用（`main.py:328` 整块跳过），此时只剩 Ctrl+C。
- 分辨率/DPI：见 3.1。
- 运行时修改：不存在（模块常量、无 reload、无 IPC）。
- 附带问题：HP/MP 用 HSV 像素占比当百分比（`ui_detector.py:104-113`），满血/空血/背景色都会误判；`POTION_MIN_VALID` 只拦住了"全 0"这一种情况，补药误触发会直接变成高频按键（`HEAL_COOLDOWN=0.3`）。

## 4. 缺失项建议（最小模块 / 接口 / 依赖 / 自检）

| 缺口 | 最小模块 | 关键接口 | 依赖 | 自检脚本（离线、可 monkeypatch） |
|---|---|---|---|---|
| 抬键不可失败 | `src/input/safety.py` | `register_held(key)` / `release_all(strict=True)` / `install_exit_hooks()`；钩子：`atexit` + `SIGINT/SIGTERM` + `SetConsoleCtrlHandler(CTRL_CLOSE/LOGOFF/SHUTDOWN)` | `pywin32` | `tools/verify_release_on_exit.py`：伪造 CtrlClose 事件与 SIGTERM，断言每个注册键都收到 `keyUp`，且 `keyUp` 失败会 raise |
| 后端矩阵与可见性 | `src/input/backend.py` | `class InputBackend: available() / down(k) / up(k) / press(k) / preflight()`；实现 `InterceptionBackend`→`SendInputBackend`→`PyDirectInputBackend`→`PyAutoGUIBackend` | 可选 `interception-python`；`pydirectinput` | `tools/verify_input_backend_matrix.py`：模拟导入失败序列，断言选择顺序、`none` 时 `preflight()` 返回 False 且 `init()` 拒绝启动 |
| 前后台门控 | `src/input/focus_guard.py` | `is_game_foreground(hwnd) -> bool`、`blocked` 计数 | `pywin32` | `tools/verify_focus_guard.py`：mock `GetForegroundWindow` 返回他窗，断言本帧零按键且计数 +1 |
| 帧元数据与失败原因 | `src/capture/frame.py` | `@dataclass Frame: img, ts_mono, ts_wall, seq, source, reason`；`reason ∈ {"ok","minimized","zero_size","grab_error","off_screen","black"}` | `mss` | `tools/verify_frame_reason.py`：构造 6 种窗口状态，断言 reason 分类正确、连续 N 次非 ok 触发恢复 |
| 最小化自愈 | `src/capture/window_state.py` | `ensure_visible(hwnd)`：`IsIconic`→`SW_RESTORE`，坐标越界→夹回虚拟屏 | `pywin32` | 同上脚本内断言恢复调用次数 |
| DPI/分辨率 | `src/utils/dpi.py` | `enable_dpi_awareness()`（进程启动最早期调用）、`scale_metrics(rect)` | `pywin32` | `tools/verify_dpi_rect.py`：注入 96/120/144 三档，断言客户端 rect 与抓帧尺寸一致 |
| 拟人化 | `src/input/humanize.py` | `jitter(base, pct)` / `hold_ratio()` / `micro_pause(p)` / `burst()` | 无 | `tools/verify_humanize_stats.py`：跑 10k 次采样，断言均值偏移 <5%、标准差在区间内、无恒定值 |
| 环境预检 | `src/utils/env_precheck.py` | `check() -> list[Issue]`：Python 位数、驱动、窗口客户区≥阈值、模型存在、目录可写 | `pywin32` | `tools/verify_env_precheck.py`：逐项 mock 失败，断言退出码非 0 且提示可读 |
| 配置层 | `config/config_default.yaml` + `src/config_store.py` | `load()/merge_scheme(name)/save()/watch()`；深合并 + 键名校验 | `PyYAML` | `tools/verify_config_effective.py`：静态扫描 `config_default.yaml` 每个键在 `src/` 中有引用（直接抓出 `MOVE_DELAY`、`PLAYER_GRACE_SEC` 这类问题） |
| 真 UI | `src/ui/main_window.py`（PySide6） | 启停/暂停按钮、参数表单、日志尾随、热键注册 | `PySide6` | `tools/verify_ui_signals.py`：无头模式下断言按钮→引擎状态机迁移 |

> 说明：以上均为**建议**，本次未新建任何模块。若只做一件事，优先 `src/input/safety.py`——它是红线，且与其余模块解耦。

## 5. 现有自检的覆盖度问题

- 全仓只有 `tools/verify_yolo_logic.py`（150 行，覆盖 detector 解析、本体选择、目标选择、controller 非长按逻辑）。
- 它**不覆盖**本报告 31 项中的捕获、输入后端、退出链路、热键、配置、打包——即约 80% 的体检范围没有回归网。
- 本次在沙箱内执行 `python -m tools.verify_yolo_logic` 直接 `ModuleNotFoundError: No module named 'numpy'`（`verify_yolo_logic.py:19`），因此 README 宣称的"通过 15，失败 0"在本环境**无法复现**，只能作为文档声明引用。
- 该脚本的 controller 用例（`:119-136`）把 `_key_down/_key_up/_press` 全替换成 lambda，所以它能验证"按了哪个键"，但**验证不了**"真的抬起来了"——这正是 P0-1 长期未被发现的原因。

## 6. 与 MSBot-CN 目标架构的差距（避免误读文档）

| 目标能力 | 本仓现状 |
|---|---|
| WGC 抓帧 + GDI 回退 | 只有 `mss` 全屏矩形抓取 |
| Interception 驱动 + SendInput 回退 | 只有 pydirectinput + pyautogui |
| 小地图黄点定位 + 地图 JSON 拓扑寻路 | 无（`map_data` 不存在） |
| ONNX 113 类模型 | 无 `models/`，README 指向 `models/best.pt`，仓库内不存在且被 `.gitignore` 忽略 |
| PySide6 界面 + 194 键 YAML 深合并 | 51 个 Python 常量 + OpenCV 预览窗 |
| F1~F4/F12 热键、宏录制、取色器 | 仅 F12（依赖缺失）与 `q/s`（焦点不可达） |
| release_all 退出链路 | 存在但只覆盖正常退出路径，强杀必卡键 |
| 打包/发版 | 无任何构建脚本 |
