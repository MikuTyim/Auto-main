# Auto-MapleStory

辅助工具，基于 YOLO 目标检测实现。

> 2026-12-17 更新：默认模型为 `models/best.onnx`（113 类中文模型，主角类名「主角色」）；
> 键位、输入后端、灰度开关等机器相关配置统一放到 `config_custom.yaml`。**未打包 exe**。

## 功能特性

- 自动查找窗口并截图
- YOLO 实时识别 `models/best.onnx` 的 113 类中文类别（含主角类「主角色」与各类怪物，怪物默认通配）
- **Player 与怪物严格分开**：怪物列表永远不会混入玩家
- 多个 Player 时按「上一帧位置 + 画面锚点」选出自己的角色，避免锁定路人
- 自动选择**最近的可攻击怪物**（同层优先，允许高差时跳跃接近）
- 非阻塞移动：方向键按住/松开由主循环控制，不再每 0.5 秒卡一次
- 进入攻击停止半径自动松键、攻击冷却、上方目标自动起跳
- 推理结果缓存：跳帧时继续使用最近一次检测，不再出现“玩家/目标突然消失”
- 日志：FPS、推理耗时、检测数量、玩家/目标位置、忽略路人数、异常限频
- 异常释放所有按键，窗口丢失自动重找，连续错误过多才退出
- 过图自动识图：小地图指纹 + 可选地图名 OCR 兜底，命中后热切拓扑

## 快速开始

```bash
pip install -r requirements.txt
# 确认本地已放置 models\best.onnx（权重文件不进仓库）
python run.py --dry-run --diagnose   # 仅预览：只截图/推理/决策，不发送真实按键
python run.py                        # 正式运行：会按配置发送按键
```

机器相关配置（本机键位、`INPUT_BACKEND`、灰度开关等）写在根目录
`config_custom.yaml`，启动时覆盖 `src/config.py` 的默认值；若该文件不存在则使用
`src/config.py` 默认值。改完 `config_custom.yaml` 需要重启进程。

运行前把游戏窗口调成窗口模式，标题包含「冒险岛怀旧服」（`WINDOW_TITLE`）。
按 `q` 退出，按 `s` 保存一张带检测框的截图到 `screenshots/`（若把攻击键也绑到 `s`，
请在预览窗口失焦/仅用 `--dry-run` 时操作，避免快捷键冲突）。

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

端口被占用时分两种情况：

- 已经有本控制后端在跑 → **直接打开它那一页**并退出码 0，不会重复启动；
- 被别的程序占用 → 提示改用 `--port`（如 `--port 24911`），**不会打开浏览器**，退出码 2。

### 关窗 ≠ 停脚本

关掉控制台只是关闭控制后端：它最多向已拉起的脚本转发一次停止信号、等 4 秒，
超时就不再阻塞关窗，挂机脚本可能还在跑。要停挂机请用页面上的「停止」按钮，
或游戏内按 F12，并确认日志里出现抬键标记（「已退出；左右/下键已兜底抬起」）。

`start_webui.bat` 的行尾、ASCII、标签与失败分支可以离线自检：

```bash
python -m tools.verify_start_webui
```

### 控制台导航与跟随 OCR

- 默认打开控制台 `/`，顶部可前往 `拓扑编辑器`、`配置面板`；配置面板与拓扑编辑器
  都提供返回控制台/配置面板的导航。
- 控制台右侧「跟随 OCR」开关默认关闭，勾选后主循环运行时启用地图名 OCR 兜底：
  过图稳定后先比对小地图指纹，未命中再用 RapidOCR 识别小地图标题区地图名，并按
  拓扑索引键 / 拓扑 `map_name` / `map_data/maps` 的 `mapName` 别名解析后热切拓扑。
- OCR 依赖可选包，本机如未安装会显示不可用原因：

```bash
pip install rapidocr-onnxruntime
```

- 也可以在 `config_custom.yaml` 设 `MAP_OCR_ENABLED: true` 启动即开启；控制台开关
  只改运行态，重启后恢复为配置默认值。

## 按键后端（Interception）

默认走 **Interception 1.0.1 驱动注入**（`vendor/interception/`），游戏把按键当成真实键盘；
驱动不可用时自动回退 `pydirectinput` / `pyautogui`（SendInput），并在启动日志里写明原因。

安装驱动（只需一次，**管理员权限 + 安装后重启**）：

```bat
"vendor\interception\command line installer\install-interception.exe" /install
```

`INPUT_BACKEND`（在 `config_custom.yaml` 或 `config.py` 中）可选
`auto`（默认）/ `interception` / `sendinput`。灰度期间建议显式写
`INPUT_BACKEND: interception`：驱动未就绪时非 dry-run 预检会直接阻断启动，
不会静默回退 SendInput 上号；`auto` 才会在驱动不可用时自动回退。
启动时会打印 DLL 路径、Python/DLL 位数、驱动与键盘设备状态、管理员权限；
卸载驱动用同一个 exe 加 `/uninstall`，同样需要重启。

## 项目结构

```text
Auto-MapleStory/
├── models/best.onnx          # 默认 113 类中文 YOLO 模型（权重不进仓库，需本地放置）
├── config_custom.yaml        # 机器相关外置配置（键位 / 输入后端 / 灰度开关）
├── src/
│   ├── config.py             # 公共默认参数（模型/类别/算法阈值）
│   ├── custom_config.py      # 读取 config_custom.yaml 并覆盖 config.py
│   ├── detector.py           # YOLO 封装 + 玩家/怪物解析 + 本体选择
│   ├── utils.py              # 同层判断 + 最近目标选择 + 迟滞
│   ├── controller.py         # 非阻塞移动/攻击/跳跃/补药
│   ├── keyboard_backend.py   # Interception / SendInput 按键后端与预检
│   ├── window_manager.py     # 窗口查找、客户区截图
│   ├── ui_detector.py        # HP/MP 条检测（支持分辨率缩放）
│   ├── map_topology.py       # 平台拓扑解析/规划/校验
│   └── main.py               # 主循环、缓存、日志、可视化
├── map_data/
│   ├── maps/                 # cn-map-library-v2 地图库 JSON
│   └── topologies/           # map_topology 拓扑 + 指纹
├── tools/
│   ├── convert_map_library.py # 地图库 → 平台拓扑转换工具
│   ├── verify_yolo_logic.py   # 离线自检（无需游戏/不按键）
│   ├── verify_map_ocr.py      # 地图名 OCR / 拓扑别名解析自检
│   ├── verify_keyboard_backend.py
│   └── verify_map_converter.py
├── docs/                     # 灰度清单/体检/审查文档
├── logs/                     # 运行日志（自动创建）
├── screenshots/              # 截图
├── requirements.txt
└── run.py
```

## YOLO 类别

当前默认模型 `models/best.onnx` 是 **113 类中文模型**：`names` 中包含中文类名，
主角类为「主角色」（`CLASS_PLAYER_NAME = "主角色"`），其余类别以模型 `names` 为准。
旧的 8 类 `best.pt`（Ground / Ladder / Mushroom / Pig / Player / Slime / Snail / Stump）
仍可通过 `MODEL_PATH` 切换使用。

`detector.py` **优先按模型 names 解析类别**，再结合 `config.py` 的通用类别映射：

- 主角：`PLAYER_CLASS_NAMES`（配置类名列表）> `CLASS_PLAYER_NAME`（「主角色」）
  > 内置别名（player / 主角 / 玩家…）> 兜底 ID；
- 路人：`OTHER_PLAYER_CLASS_NAMES`；
- 忽略：`IGNORED_CLASS_NAMES`（宠物、掉落物、装饰等）；
- 怪物：`MONSTER_CLASS_NAMES`（默认 `"*"` 通配，除主角/路人/忽略/梯子外都算怪）；
- 梯子：`CLASS_LADDER_NAME`（只用于预览/诊断，不参与怪物目标）。

`CLASS_PLAYER` / `CLASS_MONSTER` 等旧 ID 兜底只在模型完全没有可用类名时生效，
因此换模型时不需要写死类别 ID。

## 关键参数（config.py）

| 参数 | 默认 | 说明 |
|---|---:|---|
| `MODEL_PATH` | `models\best.onnx` | 默认 113 类中文 ONNX 模型（权重需本地放置） |
| `CLASS_PLAYER_NAME` | `主角色` | 主角类名（与默认模型 names 对应） |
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

> 默认模型已单列「主角色」类，但仍可能有漏检/把其他玩家归到同类的情况；
> 本版继续用“配置类名/别名 + 锚点 + 时序跟踪”选本体。若你的角色长期不在
> 画面中下方，改 `PLAYER_ANCHOR_X/Y`；若经常选错，调小
> `PLAYER_ANCHOR_RADIUS` 或用 `OTHER_PLAYER_CLASS_NAMES` 区分路人。

## 机器相关配置（config_custom.yaml）

仓库的 `src/config.py` 只保留公共默认基线；本机键位、输入后端、灰度开关写到根目录
`config_custom.yaml`（启动时由 `src/custom_config.py` 覆盖，文件不存在则用默认值）：

```yaml
# 本机实际键位（覆盖 config.py 默认 e / r / z）
KEY_ATTACK: s
KEY_ATTACK_GROUP: f
KEY_PICKUP: ctrl

# 灰度期间显式指定输入后端（驱动未就绪时非 dry-run 预检会阻断启动）
INPUT_BACKEND: interception
# 灰度关闭高风险功能
MAP_AUTO_SWITCH_ENABLED: false
CHANNEL_ACTION_ENABLED: false
LOGIN_GUARD_ENABLED: false
LOW_HP_FALLBACK_ENABLED: false
OVERRIDE_SOURCE: none
DASH_ENABLED: false
CROWD_GUARD_ENABLED: false
```

`verify_yolo_logic` 等离线自检中的键位断言从 `cfg.KEY_*` 读取，不写死本机键位；
主角来源断言兼容 `config`（配置类名命中）与 `alias`（内置别名回退）。

## 识别/决策流程

1. 截取游戏客户区；
2. 每 `INFERENCE_INTERVAL` 跑一次 YOLO（跳帧时复用 `last_frame_dets`）；
3. `YoloDetector._parse` 按模型 names + 通用类别映射把框拆成 `players` / `monsters`：
   - 主角类（`PLAYER_CLASS_NAMES` / `CLASS_PLAYER_NAME` / 内置别名）进 `players`；
   - 忽略类、梯子类不参与怪物目标；
   - `MONSTER_CLASS_NAMES="*"` 时其余类别进 `monsters`（填具体列表时只取列表内类别）；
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

本机结果：**通过 851，失败 0，待验证 1**。

### 1.1）按键后端自检（不需要驱动/不按键）

```bash
python -m tools.verify_keyboard_backend
```

覆盖：DLL 位数/导出/安装器是否随包、键名别名与扫描码、Interception
加载与 SendInput 回退、按键失败可见、退出必抬键、运行时外置配置实时生效。

本机结果：**通过 98，失败 0**。

### 1.2）地图库转换自检（不需要游戏/不按键）

```bash
python -m tools.verify_map_converter
```

覆盖：`cn-map-library-v2` 地图库转拓扑的平台合并、`y_band`/x 投影、
梯绳边与 `exec` 标记、校验不过不落盘。本机结果：**通过 38，失败 0**。

### 2）模型类别检查

```bash
python -c "from ultralytics import YOLO; print(YOLO(r'models/best.onnx').names)"
```

应看到 `names` 为 113 类中文类别且包含「主角色」；若切回旧 `best.pt`，则检查
是否包含 `Player` 和至少一种怪物名。

### 3）真实画面推理（不移动角色）

```bash
python -c "import os; from src.window_manager import *; from src.detector import YoloDetector; h=find_game_window(); r=get_window_rect(h); img=ScreenCapture().capture(r); d=YoloDetector('models/best.onnx'); d.warmup(); f=d.detect(img); print('ms',f.inference_ms,'players',[x.name for x in f.players],'monsters',[x.name for x in f.monsters]); p=d.select_player(f); print('me',p.center if p else None)"
```

本机实测（CPU + ONNX）：

- 首次冷启动预热约 12.8s，有模型缓存后约 2.1s（启动时完成一次）；
- 预热后单帧推理约 **90~120ms**，主循环约 **8 FPS**；
- 若切换到 8 类 `best.pt`，同机约 40~70ms；提速也可降低 `IMGSZ` 或启用 GPU/DirectML；
- 模型能按「主角色」类与锚点/跟踪选出本体，其他路人不会成为目标。

### 4）完整主循环（仅预览安全烟测）

```bash
python run.py --dry-run --diagnose
```

`--dry-run` 使用空输入驱动：只截图/推理/决策/写日志，**不发送真实按键**。
正常应看到：

```text
实际后端: none（dry-run）
event=session ... result=ok ... release_ok=1 backend=none dry=1
```

本机无按键烟测：83 帧、0 异常、约 7.9 FPS、推理约 95ms；退出时
`release_all` 成功（`release_ok=1`）。

### 5）日志位置

每次运行写 `logs/run.log`（以及按日期滚动的 `logs/run_YYYYMMDD.log`）和心跳
`logs/heartbeat.log`，包含：

- 模型/类别/预热耗时；
- 每 2 秒状态：fps、推理 ms、玩家坐标、目标名+距离、忽略路人数、动作；
- YOLO 推理异常（2 秒限频）；
- 窗口/处理异常堆栈、退出时按键释放。

## 已知限制 / 调参建议

- 默认中文模型虽单列「主角色」，但仍可能漏检或把其他玩家归到同类；本版靠
  配置类名/别名 + 锚点+跟踪，如果误选，先调 `PLAYER_ANCHOR_X/Y/RADIUS`，
  或用 `OTHER_PLAYER_CLASS_NAMES` 单独配置路人类。
- 不处理完整上下平台寻路；默认只打同层和**上方**异层（≤170px，自动跳），
  下方异层忽略，避免掉平台。需要打下方怪时把 `ALLOW_BELOW_LAYER_TARGET=True`。
- 攻击距离是画面像素，技能实际范围不同就调 `ATTACK_RADIUS` /
  `ATTACK_STOP_RADIUS`。
- 默认 ONNX 在 CPU 上约 90~120ms/帧；如果明显超过 100ms 影响操作：把 `IMGSZ` 降到 512、
  `INFERENCE_INTERVAL` 提到 0.12，或切回旧 8 类 `best.pt`；有 CUDA 时设
  `DEVICE="0"`、`USE_HALF=True`。
- `pydirectinput` 不可用时自动回退 `pyautogui`（启动日志会打印输入后端）。
  当前按键默认走 Interception，只有驱动不可用才会落到这条 SendInput 回退链。
