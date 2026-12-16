"""
配置模块：所有可调整的参数集中管理。

2026-12-09 优化版：
  · 不再把 YOLO 类别 ID 写死。优先按模型自带 names 解析 Player/怪物，
    同时保留 CLASS_PLAYER / CLASS_MONSTER 作为模型 names 缺失时的兜底。
  · 增加玩家本体锚点（自己的角色通常固定在画面中下方）与目标垂直容差，
    避免把其他玩家/其他平台的怪当成目标。
  · 增加攻击进入/停止半径、目标切换迟滞、推理缓存、日志等参数。
"""

# ----- YOLO 模型配置 -----
MODEL_PATH = r"models\best.pt"          # 模型路径（相对项目根目录）
WINDOW_TITLE = "冒险岛怀旧服"           # 游戏窗口标题

CONF_THRESHOLD = 0.35     # 送进 YOLO 的基础置信度；最终按类别再过滤
MONSTER_CONF_THRESHOLD = 0.45   # 怪物最低置信度
PLAYER_CONF_THRESHOLD = 0.30    # 玩家最低置信度（自己的角色偶尔会被遮挡）
IOU_THRESHOLD = 0.45      # NMS IOU
IMGSZ = 640               # YOLO 输入尺寸
MAX_DET = 30              # 单帧最多检测数
USE_HALF = False          # CUDA 下可设 True 提速；CPU 保持 False
DEVICE = ""               # ""=自动；"cpu"；"0"=第一张 GPU

# ----- YOLO 类别 -----
# 当前 best.pt 的 names：{0: Ground, 1: Ladder, 2: Mushroom, 3: Pig,
#                          4: Player, 5: Slime, 6: Snail, 7: Stump}
# 优先按名字识别；模型 names 变了也不怕，只要名字仍叫 Player/怪物名。
CLASS_PLAYER_NAME = "Player"
CLASS_MONSTER_NAMES = ("Mushroom", "Pig", "Slime", "Snail", "Stump")
# 梯子单独一类：巡逻时用来尝试换层。它不能被算进 monsters，否则会被当目标攻击。
CLASS_LADDER_NAME = "Ladder"
# 兜底 ID（模型 names 缺失或用户手动指定时使用）
CLASS_PLAYER = 4
CLASS_MONSTER = [2, 3, 5, 6, 7]
CLASS_LADDER = 1

# ----- 输入后端 -----
# auto: 优先 Interception（驱动层注入，游戏识别为真实键盘），不可用回退 SendInput；
# interception: 强制用 Interception（失败仍回退，但启动日志会明确报错）；
# sendinput: 只用 pydirectinput/pyautogui（原来的行为）。
INPUT_BACKEND = "auto"
# Interception 库目录（相对项目根目录），按 Python 位数自动选 x64/x86 子目录。
# 驱动安装：管理员运行 "vendor\interception\command line installer\install-interception.exe" /install，
# 安装后必须重启；日常运行按键不需要管理员权限。
INTERCEPTION_LIB_DIR = r"vendor\interception\library"

# ----- 游戏键位 -----
KEY_LEFT = "left"
KEY_RIGHT = "right"
KEY_JUMP = "space"
KEY_ATTACK = "e"
KEY_HEAL = "1"
KEY_MP = "2"

# ----- 战斗/移动 -----
ATTACK_RADIUS = 250       # 进入这个距离才尝试攻击
ATTACK_STOP_RADIUS = 190  # 到这个距离就松方向键，防止贴脸/来回抖
MOVE_DEADZONE = 18        # 水平死区，避免目标在中心附近时左右抽动
TARGET_SWITCH_MARGIN = 30 # 新目标必须比当前目标近这么多才切换（防抖）
SAME_PLATFORM_THRESHOLD = 45  # 用检测框底边判断是否同一层（像素）
TARGET_MAX_VERTICAL = 170     # 异层目标允许的最大高差
ALLOW_ABOVE_LAYER_TARGET = True   # 允许选上方异层目标（控制器会跳跃接近）
ALLOW_BELOW_LAYER_TARGET = False  # 不允许选下方目标（跳下去会掉平台）
ATTACK_DELAY = 0.35       # 攻击间隔
JUMP_COOLDOWN = 0.8       # 跳跃间隔
JUMP_DY_THRESHOLD = 55    # 目标**高于自己**超过此值才考虑跳（低于自己跳会掉平台）
JUMP_HORIZONTAL_MAX = 130 # 目标水平距离在此范围内才起跳
MOVE_DELAY = 0.2          # 兼容旧代码；新控制器不再阻塞等待

# ----- 群攻 / 单攻 -----
# ⚠️ 占位键：KEY_ATTACK_GROUP 默认 "r"，务必按游戏内实际技能键位修改。
KEY_ATTACK_GROUP = "r"
GROUP_ATTACK_MONSTER_COUNT = 3   # 周边怪数 >= 该值用群攻，否则单攻
GROUP_ATTACK_RADIUS = 220        # “周边”统计半径（像素，按角色中心）——不是全屏怪数

# ----- Buff 技能 -----
# ⚠️ 占位键：默认 "5"/"6"，请按游戏内 Buff 技能键位修改；cooldown 为冷却秒数。
# 用列表而不是固定字段，方便以后加第三个/第四个 Buff。
BUFF_SKILLS = [
    {"key": "5", "cooldown": 180.0},
    {"key": "6", "cooldown": 180.0},
]

# ----- 拾取 -----
KEY_PICKUP = "z"          # 拾取键（游戏内拾取/捡物键）
PICKUP_INTERVAL = 1.8     # 两次拾取的最小间隔，避免一路狂按
PICKUP_ATTACK_GAP = 0.18  # 只在“攻击冷却剩余 >= 该值”的间隙拾取，不打断攻击

# ----- 拟人化（按键保持 / 攻击跳跃冷却抖动）-----
HUMANIZE_ENABLED = True
# 按键按下保持时间范围（秒）；非阻塞实现：到点由 controller.tick 松键
KEY_HOLD_SEC = (0.045, 0.085)
# 抖动分布："uniform"=均匀；"normal"=正态（截断在 [0, spread]，不会短于基础冷却）
JITTER_DISTRIBUTION = "uniform"
ATTACK_COOLDOWN_JITTER = 0.10   # 攻击冷却在 ATTACK_DELAY 之上额外随机 0~该值
JUMP_COOLDOWN_JITTER = 0.12     # 跳跃冷却在 JUMP_COOLDOWN 之上额外随机 0~该值

# ----- 无怪巡逻 -----
IDLE_PATROL_SEC = 1.5        # 视野内无目标超过该时间就左右巡逻，不再原地待机
PATROL_SWITCH_SEC = (1.2, 2.6)  # 单方向巡逻持续时间的随机范围
PATROL_EDGE_MARGIN = 90      # 距离画面左右边缘小于该像素就折返，避免撞墙
# ⚠️ 占位键：抓梯用“上”方向键；国服默认就是 ↑，如改键请同步修改。
KEY_LADDER_GRAB = "up"
LADDER_TRY_PROB = 0.35       # 每次巡逻决策尝试爬梯的概率（避免每次都钻梯子）
LADDER_COOLDOWN = 8.0        # 两次抓梯尝试之间的冷却
LADDER_APPROACH_TOLERANCE = 70   # 离梯子水平距离在此范围内才按抓梯键
LADDER_APPROACH_TIMEOUT = 3.0    # 走向梯子的最长时间，超时就放弃换层

# ----- 同目标超时 / 卡死脱困 -----
TARGET_LOCK_TIMEOUT = 8.0    # 锁定同一只怪超过该秒数还没打死 → 临时拉黑
TARGET_STUCK_TIMEOUT = 2.0   # 想走却走不动超过该秒数 → 判定卡死
TARGET_STUCK_MOVE_PX = 14    # 玩家位移小于该像素视为“没动”
TARGET_BLACKLIST_SEC = 12.0  # 拉黑有效期：过期自动恢复，不能永久漏怪
TARGET_BLACKLIST_RADIUS = 50.0  # 判定“同一只怪”/黑名单命中的像素半径

# ----- 安全下跳（ALLOW_BELOW_LAYER_TARGET=True 时生效）-----
KEY_DOWN = "down"            # 下方向键
DOWN_JUMP_HOLD_SEC = 0.12    # 先按住“下”多久再点跳
DOWN_JUMP_TOTAL_SEC = 0.40   # 整个下跳时序的总时长（下键保持到此时刻）
DOWN_JUMP_TIMEOUT = 1.2      # 超时保护：超过该时间仍未完成就松键并退避
DOWN_JUMP_COOLDOWN = 1.5     # 两次下跳之间的冷却
DOWN_JUMP_BACKOFF = 1.0      # 下跳失败/超时后的额外退避

# ----- 玩家本体识别/跟踪 -----
# 自己的角色在画面中的大致位置（0~1 相对坐标）。用来从多个 Player 中选“我”。
PLAYER_ANCHOR_X = 0.50
PLAYER_ANCHOR_Y = 0.58
PLAYER_ANCHOR_RADIUS = 420    # 距离锚点超过此值的 Player 不作为本体候选
PLAYER_TRACK_MAX_DIST = 260   # 与上一帧本体位置超过此值则丢弃跟踪
PLAYER_GRACE_SEC = 0.45       # 短时间漏检时沿用上一帧玩家位置

# ----- 推理/显示 -----
INFERENCE_INTERVAL = 0.08  # 推理最小间隔（秒）；目标响应约 12.5Hz
MAX_FPS = 60               # 主循环上限，避免空转吃满 CPU
DEBUG_MODE = True          # 控制台调试输出
SHOW_WINDOW = True         # 是否显示 YOLO 预览窗口
LOG_DIR = "logs"
LOG_LEVEL = "INFO"

# ----- HP/MP条位置（基于 1366x768；其他分辨率会按比例缩放）-----
HP_BAR_REGION = {"x": 503, "y": 750, "width": 105, "height": 14}
MP_BAR_REGION = {"x": 611, "y": 750, "width": 105, "height": 14}
BAR_BASE_SIZE = (1366, 768)   # HP/MP 坐标基于此客户区尺寸，其他分辨率自动按比例缩放
HP_THRESHOLD = 0.5
MP_THRESHOLD = 0.5
HEAL_COOLDOWN = 0.3
POTION_MIN_VALID = 0.01   # HP/MP 读数低于此值视为“UI 无效/已死亡”，不狂按补药
