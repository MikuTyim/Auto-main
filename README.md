# Auto-MapleStory

辅助工具，基于 YOLO 目标检测实现。

> 2026-12-09 优化版：玩家/怪物严格分离、最近怪选择、非阻塞移动攻击、
> 多 Player 本体识别、推理缓存、日志与容错。**未打包 exe**。

## 功能特性

- 自动查找窗口并截图
- YOLO 实时识别 Player / Mushroom / Pig / Slime / Snail / Stump
- **Player 与怪物严格分开**：怪物列表永远不会混入玩家
- 多个 Player 时按「上一帧位置 + 画面锚点」选出自己的角色，避免锁定路人
- 自动选择**最近的可攻击怪物**（同层优先，允许高差时跳跃接近）
- 非阻塞移动：方向键按住/松开由主循环控制，不再每 0.5 秒卡一次
- 进入攻击停止半径自动松键、攻击冷却、上方目标自动起跳
- 推理结果缓存：跳帧时继续使用最近一次检测，不再出现“玩家/目标突然消失”
- 日志：FPS、推理耗时、检测数量、玩家/目标位置、忽略路人数、异常限频
- 异常释放所有按键，窗口丢失自动重找，连续错误过多才退出

## 快速开始

```bash
pip install -r requirements.txt
python run.py
```

运行前把游戏窗口调成窗口模式，标题包含 。
按 `q` 退出，按 `s` 保存一张带检测框的截图到 `screenshots/`。

## 控制页（webui）：双击 start_webui.bat

Windows 上直接双击仓库根目录的 `start_webui.bat`，它会：

1. 自动挑解释器：优先项目 venv（`.venv\Scripts\python.exe` / `venv\Scripts\python.exe`），
   没有就实测 `py -3 -c "import sys"`，再退回 PATH 里的 `python`；
2. 在本控制台**前台**启动 `tools/webui_control_server.py`（只监听 127.0.0.1）；
3. **端口绑定成功之后**才用默认浏览器打开 `http://127.0.0.1:<port>/`（即 `--open`）。

端口只在后端一处决定，bat 里不写死任何端口：

```bat
start_webui.bat                :: 默认端口
start_webui.bat --port 24911   :: 换端口
```

端口被占用时分两种情况，都会退出码 2：

- 已经有本控制后端在跑 → 提示「已有控制后端在运行」并直接给出可用的 URL；
- 被别的程序占用 → 提示改用 `--port`（如 `--port 24911`），**不会打开浏览器**。

### 关窗 ≠ 停脚本

关掉控制台只是关闭控制后端：它最多向已拉起的脚本转发一次停止信号、等 4 秒，
超时就不再阻塞关窗，挂机脚本可能还在跑。要停挂机请用页面上的「停止」按钮，
或游戏内按 F12，并确认日志里出现抬键标记（「已退出；左右/下键已兜底抬起」）。

`start_webui.bat` 的行尾、ASCII、标签与失败分支可以离线自检：

```bash
python -m tools.verify_start_webui
```

## 按键后端（Interception）

默认走 **Interception 1.0.1 驱动注入**（`vendor/interception/`），游戏把按键当成真实键盘；
驱动不可用时自动回退 `pydirectinput` / `pyautogui`（SendInput），并在启动日志里写明原因。

安装驱动（只需一次，**管理员权限 + 安装后重启**）：

```bat
"vendor\interception\command line installer\install-interception.exe" /install
```

`config.py` 的 `INPUT_BACKEND` 可选 `auto`（默认）/ `interception` / `sendinput`。
启动时会打印 DLL 路径、Python/DLL 位数、驱动与键盘设备状态、管理员权限；
卸载驱动用同一个 exe 加 `/uninstall`，同样需要重启。

## 项目结构

```text
Auto-MapleStory/
├── models/best.pt            # YOLO 模型（类别见下）
├── src/
│   ├── config.py             # 全部可调参数（本版重点扩展）
│   ├── detector.py           # YOLO 封装 + 玩家/怪物解析 + 本体选择
│   ├── utils.py              # 同层判断 + 最近目标选择 + 迟滞
│   ├── controller.py         # 非阻塞移动/攻击/跳跃/补药
│   ├── keyboard_backend.py   # Interception / SendInput 按键后端与预检
│   ├── window_manager.py     # 窗口查找、客户区截图
│   ├── ui_detector.py        # HP/MP 条检测（支持分辨率缩放）
│   └── main.py               # 主循环、缓存、日志、可视化
├── tools/verify_yolo_logic.py # 离线自检（无需游戏/不按键）
├── logs/                     # 运行日志（自动创建）
├── screenshots/              # 截图
├── requirements.txt
└── run.py
```

## YOLO 类别

当前 `models/best.pt` 的 names：

```text
0 Ground
1 Ladder
2 Mushroom   ← 怪物
3 Pig        ← 怪物
4 Player     ← 玩家（自己的角色和其他玩家都是这个类）
5 Slime      ← 怪物
6 Snail      ← 怪物
7 Stump      ← 怪物
```

`detector.py` **优先按 names 解析类别**，`config.py` 的 `CLASS_PLAYER` /
`CLASS_MONSTER` 只在模型 names 缺失时兜底。只要模型里仍叫 `Player`、`Mushroom`…
就不会因为类别 ID 顺序变化而把玩家当怪。

## 关键参数（config.py）

| 参数 | 默认 | 说明 |
|---|---:|---|
| `CONF_THRESHOLD` | 0.35 | 送进 YOLO 的基础置信度 |
| `MONSTER_CONF_THRESHOLD` | 0.45 | 怪物最终置信度门槛 |
| `PLAYER_CONF_THRESHOLD` | 0.30 | 玩家最终门槛（被遮挡时稍低） |
| `INFERENCE_INTERVAL` | 0.08 | 推理间隔秒；跳帧复用上次结果 |
| `MAX_FPS` | 60 | 主循环上限 |
| `PLAYER_ANCHOR_X/Y` | 0.50/0.58 | 自己的角色在画面中的大致锚点 |
| `PLAYER_ANCHOR_RADIUS` | 420 | 距离锚点超过此值的 Player 不作为本体候选 |
| `PLAYER_TRACK_MAX_DIST` | 260 | 与上一帧本体位置的最大跳变 |
| `PLAYER_GRACE_SEC` | 0.45 | 本体短暂漏检时沿用的时间 |
| `SAME_PLATFORM_THRESHOLD` | 45 | 脚底 y 差小于此值算同层 |
| `TARGET_MAX_VERTICAL` | 170 | 异层目标允许的最大高差 |
| `ALLOW_ABOVE_LAYER_TARGET` | True | 允许打上方怪（控制器跳跃接近） |
| `ALLOW_BELOW_LAYER_TARGET` | False | 默认不打下方怪（避免跳下平台） |
| `TARGET_SWITCH_MARGIN` | 30 | 新目标必须近这么多才切换（防抖） |
| `ATTACK_RADIUS` | 250 | 进入此距离尝试攻击 |
| `ATTACK_STOP_RADIUS` | 190 | 进入此距离松方向键 |
| `MOVE_DEADZONE` | 18 | 水平死区，防左右抖 |
| `ATTACK_DELAY` | 0.35 | 攻击间隔秒 |
| `JUMP_COOLDOWN` | 0.8 | 跳跃间隔秒 |
| `JUMP_DY_THRESHOLD` | 55 | 目标在**上方**超过此高差才起跳 |
| `SHOW_WINDOW` | True | 是否显示预览窗口 |
| `LOG_DIR` | logs | 日志目录 |
| `POTION_MIN_VALID` | 0.01 | HP/MP 低于此值视为 UI 无效，不狂按补药 |

> 自己的角色不是由 YOLO 单独分类出来的：模型只有一个 `Player` 类，
> 所以本版用“锚点 + 时序跟踪”在多 Player 中选本体。若你的角色长期不在
> 画面中下方，改 `PLAYER_ANCHOR_X/Y`；若经常选错，调小
> `PLAYER_ANCHOR_RADIUS` 或检查模型是否把 NPC 也标成 Player。

## 识别/决策流程

1. 截取游戏客户区；
2. 每 `INFERENCE_INTERVAL` 跑一次 YOLO（跳帧时复用 `last_frame_dets`）；
3. `YoloDetector._parse` 将框拆成 `players` / `monsters`：
   - Player 只进 `players`；
   - Ground/Ladder 忽略；
   - 其他配置怪物名进 `monsters`；
4. `select_player` 从 `players` 选本体：
   - 优先上一帧位置 260px 内；
   - 否则取画面锚点 420px 内最近者；
   - 都不满足返回 None（宁可不打，不锁路人）；
5. `select_nearest_monster` 只在 `monsters` 中选：
   - 脚底同层优先；
   - 上方异层高差 ≤170 也纳入（分数带惩罚，控制器会跳）；
   - 下方异层默认不选，避免跳下平台；
   - 当前目标仍可用且差距 ≤30 时保持，减少切换抖动；
6. 控制器：
   - 距离 >190 按住方向键；
   - 距离 ≤190 松键；
   - 距离 ≤250 且冷却结束→转向+攻击；
   - 目标在上方且高差≥55、水平≤130→跳跃；
7. 异常/无目标/无本体→释放方向键。

## 验证功能

### 1）离线逻辑自检（不需要游戏，不按键）

```bash
python -m tools.verify_yolo_logic
```

覆盖：

- Player 不会进入 monster 列表；
- 多 Player 时按锚点/上一帧位置选本体；
- 最近同层怪选择、异层高差过滤、当前目标迟滞；
- 控制器远距离按住/近距离松键/攻击/释放。

本机结果：**通过 15，失败 0**。

### 1.1）按键后端自检（不需要驱动/不按键）

```bash
python -m tools.verify_keyboard_backend
```

覆盖：DLL 位数/导出/安装器是否随包、键名别名与扫描码、Interception
加载与 SendInput 回退、按键失败可见、退出必抬键。

本机结果：**通过 70，失败 0**。

### 2）模型类别检查

```bash
python -c "from ultralytics import YOLO; print(YOLO(r'models/best.pt').names)"
```

应看到包含 `Player` 和至少一种怪物名。

### 3）真实画面推理（不移动角色）

```bash
python -c "import os; from src.window_manager import *; from src.detector import YoloDetector; h=find_game_window(); r=get_window_rect(h); img=ScreenCapture().capture(r); d=YoloDetector('models/best.pt'); d.warmup(); f=d.detect(img); print('ms',f.inference_ms,'players',[x.name for x in f.players],'monsters',[x.name for x in f.monsters]); p=d.select_player(f); print('me',p.center if p else None)"
```

本机实测：

- 首次 warmup 约 2.2s（只发生一次，启动时完成）；
- 预热后单帧约 **40~70ms**；
- 游戏画面里同时存在 2~3 个 Player 时，能按锚点选中本体，
  其余 Player 只显示为 `OTHER`，不会成为目标。

### 4）完整主循环（安全烟测）

```bash
python run.py
```

正常应看到：

```text
🔥 YOLO 预热完成: 2xxxms（之后每帧应约 30~80ms）
[状态] fps=18~25 推理=4xms 帧=... 玩家=(x,y) 目标=Pig d=... 操作=移动接近/攻击
```

本机无按键烟测：50~100 帧、0 异常、约 18~21 FPS、推理 40~50ms。

### 5）日志位置

每次运行生成 `logs/auto_maple_YYYYMMDD_HHMMSS.log`，包含：

- 模型/类别/预热耗时；
- 每 2 秒状态：fps、推理 ms、玩家坐标、目标名+距离、忽略路人数、动作；
- YOLO 推理异常（2 秒限频）；
- 窗口/处理异常堆栈、退出时按键释放。

## 已知限制 / 调参建议

- 模型只有一个 `Player` 类，无法 100% 区分自己和其他玩家；本版靠锚点+跟踪，
  如果误选，先调 `PLAYER_ANCHOR_X/Y/RADIUS`。
- 不处理完整上下平台寻路；默认只打同层和**上方**异层（≤170px，自动跳），
  下方异层忽略，避免掉平台。需要打下方怪时把 `ALLOW_BELOW_LAYER_TARGET=True`。
- 攻击距离是画面像素，技能实际范围不同就调 `ATTACK_RADIUS` /
  `ATTACK_STOP_RADIUS`。
- 如果 CPU 推理明显超过 100ms：把 `IMGSZ` 降到 512、`INFERENCE_INTERVAL`
  提到 0.12；有 CUDA 时设 `DEVICE="0"`、`USE_HALF=True`。
- `pydirectinput` 不可用时自动回退 `pyautogui`（启动日志会打印输入后端）。
  当前按键默认走 Interception，只有驱动不可用才会落到这条 SendInput 回退链。
