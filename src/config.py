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
MODEL_PATH = r"models\best.onnx"          # 模型路径（相对项目根目录）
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
# 当前 models/best.onnx 是 113 类中文模型（0..111 为怪物/其他类别，最后一类为「主角色」）。
# 旧的 8 类 best.pt（Ground/Ladder/Mushroom/Pig/Player/Slime/Snail/Stump）仍可通过 MODEL_PATH 切换。
# 下面三个 *_NAME 只是“默认提示名”，不再是硬编码依赖：换训练集导出的 pt/onnx 不用改代码。
# 名字表（id→类名）优先级：模型 names（class0.. 占位名算无名字）> 同目录 classes.txt
#   > 同目录 data.yaml > 旧 8 类兜底表。
# 语义分组优先级：配置类名列表 > CLASS_PLAYER_NAME 旧键 > 内置别名（player/主角…）> 兜底 ID。
# 没有名字表（走旧 8 类兜底）时类名列表映射不到 ID，只能靠 classes.txt / data.yaml 补名字。
# 兜底 ID 只在模型没有任何可用类名时使用。
CLASS_PLAYER_NAME = "主角色"
# 旧字段：通配模式下不再参与解析（除主角/路人/忽略/梯子外全部算怪），
# 仅保留兼容，避免老配置文件报“未知键”；改成具体列表请用 MONSTER_CLASS_NAMES。
CLASS_MONSTER_NAMES = ("Mushroom", "Pig", "Slime", "Snail", "Stump")
# 梯子单独一类：只用于预览窗画框/诊断，换层入口由拓扑 ladder 边的 x 决定，也不能算进 monsters。
CLASS_LADDER_NAME = "Ladder"
# 兜底 ID（模型没有任何可用类名时才使用；填了类名列表就以类名为准）
CLASS_PLAYER = 4
CLASS_MONSTER = [2, 3, 5, 6, 7]
CLASS_LADDER = 1

# 通用类别映射（第一步）：解除对上面 8 个固定英文类的依赖。
# 主角类名集合：一个模型把左右朝向拆成多类（Player_L / Player_R）时全部写上，
# 两个 ID 都会并进 frame.players，再由 select_player 按锚点/跟踪选“我”。
# 列表为空时退回“模型元数据里的内置别名（player/主角/玩家…）”。
PLAYER_CLASS_NAMES = ["Player"]
# 路人（其他玩家）别名集合：供 CrowdGuard 区分“路人”与“同模型多主角”。
# 为空时 CrowdGuard 退回“players 里除自己之外的数量”的旧语义（第二步接线）。
OTHER_PLAYER_CLASS_NAMES = []
# 忽略类（宠物、掉落物、地形装饰等负样本）：既不进 players，也不进 monsters。
IGNORED_CLASS_NAMES = []
# 怪物类名："*" 或 None = 通配，除主角/路人/忽略类（以及梯子类）外的框一律算怪；
# 填具体列表时只取列表内的类名。字符串 "*" 与 list 都支持，
# config_custom.yaml 里写成 "*" 或 [类名, ...] 同样有效。
MONSTER_CLASS_NAMES = "*"

# ===== 动作键位 / 冷却 / 时序（第五阶段统一收拢）=====
# ⚠️ 这里全部是“游戏内按键名”，必须按游戏内设置逐条对表；标 [占位] 的默认值
# 只是沿用第一阶段的猜测。冷却/时长单位均为秒（注明像素的除外）。
#   KEY_LEFT / KEY_RIGHT   左右移动
#   KEY_JUMP               跳跃
#   KEY_ATTACK             单体攻击
#   KEY_ATTACK_GROUP       [占位] 群体攻击
#   KEY_HEAL / KEY_MP      红药 / 蓝药
#   KEY_PICKUP             [占位] 拾取
#   KEY_LADDER_GRAB        [占位] 抓梯/抓绳（向上）
#   KEY_DOWN               下方向键（安全下跳用）
# 这里只放公共默认基线；本机实际键位请写在 config_custom.yaml（例如 s / f / ctrl）。
KEY_LEFT = "left"
KEY_RIGHT = "right"
KEY_JUMP = "space"
KEY_ATTACK = "e"
KEY_ATTACK_GROUP = "r"          # [占位] 群攻技能键
KEY_HEAL = "1"
KEY_MP = "2"
KEY_PICKUP = "z"                # [占位] 拾取键
KEY_LADDER_GRAB = "up"          # [占位] 抓梯键
KEY_DOWN = "down"

# 群攻阈值：只看角色周边 GROUP_ATTACK_RADIUS 内的活怪数，不用全屏怪数
GROUP_ATTACK_MONSTER_COUNT = 3
GROUP_ATTACK_RADIUS = 220

# Buff 技能表：key=技能键，cooldown=冷却秒数
# 同一 key 只保留第一条；冷却内不会重复按（单调时钟）
BUFF_SKILLS = [
    {"key": "5", "cooldown": 180.0},   # [占位] 按游戏内 Buff 键改
    {"key": "6", "cooldown": 180.0},   # [占位]
]

# 拾取节奏：只在无目标/攻击间隙且踩稳平台时触发（见 ITEM_REQUIRE_STEADY）
PICKUP_INTERVAL = 1.8       # 两次拾取的最小间隔
PICKUP_ATTACK_GAP = 0.18    # 攻击冷却剩余 >= 该值才算“攻击间隙”

# 抓梯/换层（巡逻与拓扑换台共用同一套参数）
LADDER_TRY_PROB = 0.35          # 巡逻时每次决策尝试爬梯的概率
LADDER_COOLDOWN = 8.0           # 两次抓梯尝试之间的冷却
LADDER_APPROACH_TOLERANCE = 70  # 离梯子水平距离在此范围内才按抓梯键
LADDER_APPROACH_TIMEOUT = 3.0   # 走向梯子的最长时间，超时算一次失败

# 安全下跳时序：先按住“下”，再点跳，保持总时长后松开
DOWN_JUMP_HOLD_SEC = 0.12    # 按住下多久再点跳
DOWN_JUMP_TOTAL_SEC = 0.40   # 整个时序总时长（到点松开下键）
DOWN_JUMP_TIMEOUT = 1.2      # 超时保护：超过就松键并退避
DOWN_JUMP_COOLDOWN = 1.5     # 两次下跳之间的冷却
DOWN_JUMP_BACKOFF = 1.0      # 下跳失败/超时后的额外退避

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

# ----- 群攻 / Buff / 拾取 -----
# 键位、Buff 表、拾取节奏与相关冷却已统一收拢到文件上方
# “动作键位 / 冷却 / 时序（第五阶段统一收拢）”区块，此处不再重复定义。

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
# 抓梯键/接近容差/超时等见上方“动作键位 / 冷却 / 时序”区块

# ----- 同目标超时 / 卡死脱困 -----
TARGET_LOCK_TIMEOUT = 8.0    # 锁定同一只怪超过该秒数还没打死 → 临时拉黑
TARGET_STUCK_TIMEOUT = 2.0   # 想走却走不动超过该秒数 → 判定卡死
TARGET_STUCK_MOVE_PX = 14    # 玩家位移小于该像素视为“没动”
TARGET_BLACKLIST_SEC = 12.0  # 拉黑有效期：过期自动恢复，不能永久漏怪
TARGET_BLACKLIST_RADIUS = 50.0  # 判定“同一只怪”/黑名单命中的像素半径

# ----- 安全下跳（ALLOW_BELOW_LAYER_TARGET=True 或拓扑 drop 边时生效）-----
# 键位与时序见上方“动作键位 / 冷却 / 时序”区块。

# ----- 路人/抢图保护（第二阶段）-----
# 依据：main 里的 ignored_players 只是“其他 Player 数量”，没有任何保护动作。
CROWD_GUARD_ENABLED = True
CROWD_TRIGGER_SEC = 8.0          # 其他 Player 持续出现超过该秒数触发保护
CROWD_CLEAR_SEC = 3.0            # 其他 Player 消失持续该秒数才解除
CROWD_PRESENCE_GRACE_SEC = 0.6   # YOLO 漏检宽限：间隔小于该值不算“离开”
CROWD_MIN_PLAYERS = 1            # 同帧其他 Player 数达到该值才算“有路人”
# pause=暂停打怪原地待机；avoid=暂停并向远离路人方向走；alert=只响铃继续打怪
CROWD_ACTION = "pause"
CROWD_BEEP_ENABLED = True        # 是否声音提醒（Windows 用 winsound，其它平台终端响铃）
CROWD_BEEP_INTERVAL = 5.0        # 保护期间重复响铃的间隔
CROWD_AVOID_MIN_DX = 48          # 避让时与路人水平差小于该值就按画面空间选方向

# ----- 异常监控（第二阶段）-----
ANOMALY_ENABLED = True
# HP 与 MP 同时低于该值才视为“读数无效”，避免单条血条正常时误判
HP_MP_INVALID_THRESHOLD = 0.005
HP_MP_INVALID_SEC = 3.0          # 连续无效超过该秒数报警（疑似死亡/血条 UI 失效）
SCREEN_STUCK_SEC = 20.0          # 画面长时间无变化报警（卡死/掉线/读图）
SCREEN_DIFF_THRESHOLD = 1.5      # 16x9 灰度签名的平均绝对差阈值（0~255，越小越敏感）
CAPTURE_FAIL_ALERT_COUNT = 50    # 连续截图失败多少帧报警
CAPTURE_FAIL_STOP_COUNT = 600    # 连续截图失败多少帧安全停止
INFER_ERROR_ALERT_COUNT = 10     # 连续推理异常多少帧报警
ANOMALY_BEEP_ENABLED = True      # 异常是否声音提醒
ANOMALY_BEEP_INTERVAL = 5.0      # 异常提醒的响铃最小间隔
STOP_ON_ANOMALY = False          # False=抬键并暂停、恢复后继续；True=直接安全退出

# ----- 输入后端（第二阶段 + main 的 Interception 后端）-----
# 生产路径统一走 keyboard_backend（Interception 驱动注入优先，缺失自动回退 SendInput）：
# auto: 优先 Interception，不可用回退 SendInput；interception: 强制优先；
# sendinput: 只用 pydirectinput/pyautogui（原来的行为）。
INPUT_BACKEND = "auto"
# Interception 库目录（相对项目根目录），按 Python 位数自动选 x64/x86 子目录。
# 驱动安装：管理员运行 "vendor\interception\command line installer\install-interception.exe" /install，
# 安装后必须重启；日常运行按键不需要管理员权限。
INTERCEPTION_LIB_DIR = r"vendor\interception\library"
# 兼容 key_driver 抽象：auto 现在由 keyboard_backend 解析（不再只走 pydirectinput）；
# 也可以填 key_driver.register_driver() 注册的自定义驱动名（自检/扩展用）。
INPUT_DRIVER = "auto"

# ----- 怪物血条 CV 检测（第三阶段）-----
# 只对已检出的怪物框做局部 ROI，不扫全屏；偏移/高度需按分辨率真机标定。
MONSTER_HP_ENABLED = True
MONSTER_HP_OFFSET_Y = 18        # ROI 底边：怪物框顶边 y1 再往上这么多像素
MONSTER_HP_HEIGHT = 8           # ROI 高度（像素）
MONSTER_HP_EXPAND_X = 10        # ROI 左右各扩（像素）
# 血条主色 HSV 区间（暖色段 + 红色另一侧色环），不同皮肤/画质需真机标定
MONSTER_HP_HSV_LOW = (0, 120, 90)
MONSTER_HP_HSV_HIGH = (12, 255, 255)
MONSTER_HP_HSV_LOW2 = (160, 120, 90)
MONSTER_HP_HSV_HIGH2 = (180, 255, 255)
MONSTER_HP_MIN_HEIGHT = 1       # 轮廓高度下限
MONSTER_HP_MAX_HEIGHT = 10      # 轮廓高度上限（太高多半是技能特效）
MONSTER_HP_MIN_ASPECT = 2.0     # 宽/高 下限，剔除伤害数字
MONSTER_HP_MIN_AREA = 8         # 轮廓最小面积
MONSTER_HP_WIDTH_SCALE = 1.0    # 血条满宽 = ROI 宽 × 该值；占位，需真机标定
MONSTER_HP_DYING_RATIO = 0.03   # hp_ratio ≤ 该值判为将死
MONSTER_HP_SMOOTH_FRAMES = 3    # 血条比例平滑帧数（2~3），防伤害数字短暂遮挡误判
MONSTER_HP_LOST_DYING_SEC = 0.5 # 低血后血条消失，在该时间窗内仍判将死
MONSTER_TRACK_DIST = 60         # 跨帧匹配同一只怪的中心距离（像素）
MONSTER_TRACK_TTL = 1.0         # 目标消失后保留 track 的时长（秒）

# ----- 平台/满怪换台（第三阶段）-----
# 仓库没有平台图/世界坐标：platform_id 用屏幕空间平台带近似，
# “本平台”用 |脚底Y差| ≤ PLATFORM_Y_TOLERANCE + x 区间过滤。
MOB_SWITCH_ENABLED = True
MOB_SWITCH_THRESHOLD = 4        # 本平台活怪数达到该值才考虑换台
MOB_SWITCH_DEBOUNCE_SEC = 0.25  # 达标需连续保持时长（0.2~0.3s，防单帧闪烁）
PLATFORM_Y_TOLERANCE = 45       # 本平台脚底 Y 容差（沿用同层启发式）
PLATFORM_X_HALF_WIDTH = 0       # 0=整屏宽；>0=以角色为中心 ±该值（像素）
PLATFORM_BAND_PX = 90           # 屏幕空间平台带高度，用于 platform_id
PLATFORM_AVOID_SEC = 20.0       # 原平台避让冷却（15~30s，防来回乒乓）
PLATFORM_SWITCH_COOLDOWN_SEC = 20.0  # 换台后全局冷却，避免新平台满怪立刻再切
PLATFORM_SWITCH_TIMEOUT = 6.0   # 单次换台动作超时；超时后恢复正常战斗
PLATFORM_STEADY_DELTA_PX = 6    # 玩家脚底每帧位移小于该值才算“踩稳”
PLATFORM_AIRBORNE_SETTLE_SEC = 0.6  # 跳跃后需等待的稳定时间
PLATFORM_LADDER_SETTLE_SEC = 0.8    # 抓梯后禁止切台的时间

# ----- 小地图主角标记与分层基准（第四阶段）-----
# 屏幕绝对 Y 会随镜头滚屏漂移、爬梯时变化不明显；小地图是固定 UI，
# 主角标记的 my 更适合做“角色在第几层”的稳定基准。
MINIMAP_ENABLED = True
# 小地图面板外框 (x, y, w, h)，相对整帧 0~1；按 1366×768 真机截图：
# 面板约占 x 4..150 / y 2..190，需真机标定
MINIMAP_ROI = (0.003, 0.003, 0.108, 0.245)
# 外框内缩 (左, 上, 右, 下)，相对外框自身宽高，分辨率无关。
# 上方 0.32 用来剥掉标题栏：标题栏里的「★新地图」橙色徽标（约 102..122, 6..17）
# 和地图名文字都是高饱和色，不内缩就会被当成角色点（P0-3 误检根因）。
MINIMAP_ROI_INSET = (0.03, 0.32, 0.03, 0.02)
# 主角标记 HSV 区间（OpenCV H:0~179）；国服客户端的主角点是黄色，需真机标定。
MINIMAP_SELF_HSV_LOW = (18, 120, 150)
MINIMAP_SELF_HSV_HIGH = (38, 255, 255)
# 可选第二区间，默认 None=只用上面一个区间。
# 用途：色相跨 H=0/179 两端的标记（例如红色）拆成两个区间取并集。
# 红色标定示例（仅备用，未启用）：
#   MINIMAP_SELF_HSV_LOW = (172, 170, 170)
#   MINIMAP_SELF_HSV_HIGH = (179, 255, 255)
#   MINIMAP_SELF_HSV_LOW2 = (0, 170, 170)
#   MINIMAP_SELF_HSV_HIGH2 = (8, 255, 255)
# 注意：仓库附带的六张真机调试图里有会移动的红色小方点，但国服主角点确认为
# 黄色，红色只作备用标定示例；黄色方案在这六帧上的有效性见
# tools/verify_yolo_logic.py 的【23e】（当前标为待真机复核）。
MINIMAP_SELF_HSV_LOW2 = None
MINIMAP_SELF_HSV_HIGH2 = None
MINIMAP_MIN_AREA = 4            # 连通域最小面积（像素），滤掉噪点
MINIMAP_MAX_AREA = 600          # 连通域最大面积，滤掉大片地形色块
MINIMAP_SMOOTH_FRAMES = 5       # 标记位置中位数平滑帧数
MINIMAP_LOST_TOLERANCE_SEC = 1.0  # 短暂丢失沿用最后位置的时长；超过才判定失效回退屏幕 Y
MINIMAP_MATCH_RADIUS = 20       # 多候选时优先选离上一帧最近的点（ROI 内像素）
MINIMAP_PREFER_TTL_SEC = 0.5    # “就近优先”只看 0.5s 内的上一帧位置，过期按面积选
MINIMAP_STATIC_UI_FRAMES = 8    # 连续 K 帧几乎不动的候选点判为 UI 并拉黑
MINIMAP_STATIC_UI_TOL_PX = 2.0  # 判定“不动”的位置容差（ROI 内像素）
MINIMAP_UI_BLACKLIST_TTL_SEC = 20.0  # UI 拉黑有效期；过期后允许重新识别（角色站桩用）
MINIMAP_LAYER_BAND_PX = 3.0     # 小地图 my 每多少像素算一层；需真机标定
MINIMAP_LAYER_KEY_OFFSET = 1000  # 小地图层 key 偏移，避免和屏幕带号（0~几十）撞车
MINIMAP_INTERVAL_SEC = 0.1      # 标记检测节流（秒），10Hz 足够跟层
# 层基准信任窗口（秒）：距离“最近一次真实检出”不超过该值就继续用小地图层。
# 为什么必须 > MINIMAP_INTERVAL_SEC：检测被节流到 10Hz，而主循环约 60fps，
# 若按“本帧是否检出”判定，约 5/6 的帧会回退屏幕带号，layer_band 每秒翻转
# 近 10 次（P0）。默认 0.25 ≈ 0.1×2.5，允许丢 1~2 个检测周期仍不翻 source；
# 调大更稳但会延长“小地图已失效仍按旧层走”的时间，需真机标定。
MINIMAP_TRUST_AGE_SEC = 0.25
# 画布存在性校验（P1）：小地图被关/过图动画/弹窗时 ROI 里是世界画面，黄色
# 物块会被 HSV 当成主角点。ROI 平均亮度低于 MINIMAP_CANVAS_MIN_MEAN，或
# 灰度低于 MINIMAP_CANVAS_DARK_LEVEL 的像素占比低于 MINIMAP_CANVAS_DARK_RATIO
# 时判 valid=False/error="no_canvas"。
# 默认值刻意保守：国服小地图画布可能是浅色的（六张真机 fixture 的 ROI 平均
# 亮度约 114、暗像素占比约 0.09），阈值调高会把正常小地图判死；置 0 可关闭
# 对应判据。需真机标定，见 tools/verify_yolo_logic.py【23j】。
MINIMAP_CANVAS_MIN_MEAN = 10.0     # ROI 平均灰度下限（0~255）；只拒“几乎全黑”
MINIMAP_CANVAS_DARK_RATIO = 0.02   # 暗像素占比下限；只拒“几乎没有暗像素”的画面
MINIMAP_CANVAS_DARK_LEVEL = 60     # 灰度低于该值算“暗像素”
# auto=小地图可用就用、失效自动回退屏幕；screen=强制屏幕 Y；
# minimap=强制只用小地图，失效时 band()=(None,"minimap") 且报 error=minimap_required
PLATFORM_LAYER_SOURCE = "auto"
# 状态估计消费点（第一步，默认全关）：CombatFSM 可注入 PoseEstimator，
# 但只有 POSE_ESTIMATOR_ENABLED=True 才会用它算 band()；关闭时 band() 仍走
# LayerResolver，逐字段等价。其余三个开关分别控制吸附/短按冲量/视觉弱观测，
# 都必须是“真机核对过才敢开”的增强，默认关=一次都不跑。
POSE_ESTIMATOR_ENABLED = False   # True=用 4 状态 Kalman 估计器替代 LayerResolver
POSE_SNAP_ENABLED = False        # True=允许按拓扑平台/绳梯做位置吸附
POSE_IMPULSE_ENABLED = False     # True=把短按方向的冲量并入速度估计
POSE_VISION_ENABLED = False      # True=接 YOLO 相机位移弱观测（权重恒为 0）

# 姿态估计接线（主循环定位输出）：用 4 状态匀速卡尔曼替换“5 帧中位数”。
# 5 帧中位数在 10Hz 检出下最坏滞后约 0.3s（主循环 60fps 反复读同一个旧点）；
# 开启后每帧用速度外推，把滞后压到一个检出周期（0.1s）以内。
# 与上面 FSM 的 POSE_ESTIMATOR_ENABLED 互不重叠：这里只改 main 喂给 FSM 的
# 位置 (x,y)，不改 band()；关闭时 update() 原样返回中位数，行为与改造前一致。
POSE_FILTER_ENABLED = True        # 总开关；False=完全回退 5 帧中位数
POSE_FILTER_Q = 8.0               # 过程噪声（px²/s³），越大越信观测
POSE_FILTER_GATE_SIGMA = 3.0      # 新息门限；超限判离群，连续 4 帧后按观测重置
POSE_FILTER_COAST_MAX_SEC = 0.5   # 无观测外推上限；超过即回退中位数
POSE_FILTER_OBS_SIGMA = 1.5       # 单帧小地图点观测标准差（px），平滑强度
POSE_FILTER_STOP_EPS_PX = 1.0     # 相邻两次检出位移≤该值且仍有速度 → 判真停
POSE_FILTER_STOP_MIN_V = 5.0      # 急停判定用的最小估计速度（px/s）
POSE_FILTER_JUMP_PX = 40.0        # 相邻两次检出位移≥该值 → 判瞬移/重生并重置

# ----- 打不动拉黑（第三阶段）-----
# 只对“确实显血”的目标生效：未显血用约定值 1.0，不代表真的没掉血。
TARGET_NO_DAMAGE_SEC = 2.5      # 持续锁定超过该时长
TARGET_NO_DAMAGE_DROP = 0.01    # hp_ratio 下降小于该值视为“完全没掉血”
TARGET_NO_DAMAGE_BLACKLIST_SEC = 10.0  # 无掉血拉黑时长

# ----- Buff/拾取门控（第五阶段）-----
# True：只有踩稳平台、且不在爬梯/换台/暂停期间才补 Buff 与拾取，避免抢键。
ITEM_REQUIRE_STEADY = True

# ----- 平台拓扑与换台路径（第五阶段）-----
# 二选一：内联 dict（调试用）或独立 JSON 路径；都为空的自动降级纯分层模式。
# JSON 字段说明见 src/map_topology.py 模块文档与 map_data/topology_example.json。
MAP_TOPOLOGY = {}
MAP_TOPOLOGY_PATH = ""
PLATFORM_EDGE_GUARD_ENABLED = True  # 小地图有效时按平台边界防掉台
PLATFORM_EDGE_MARGIN = 40       # 距平台 x_min/x_max 的安全边距（像素）
PLATFORM_EDGE_MIN_WIDTH = 80    # 平台窄到 2*边距都放不下时不留边距
TOPOLOGY_STEP_TIMEOUT = 4.0     # 单段路径（走到梯子/下跳点）超时（秒）
TOPOLOGY_STEP_RETRY_SEC = 6.0   # 受阻目标平台的暂时避让时长
# 规划层状态（第一步：失败惩罚 / 禁用边）——归在本分节下，不单开新分组：
# 失败边惩罚参与“代价 = 1 + 惩罚”的 Dijkstra 选路；惩罚只存内存，
# 换图/换线必须清空（见 MapTopology.clear_edge_penalties）；两个开关默认关。
NAV_EDGE_PENALTY_ENABLED = False  # True=看历史失败；False=只按边数最短
NAV_EDGE_PENALTY_CAP = 7        # 惩罚阶梯 2^n-1（1/3/7）的封顶值
# 禁用边 sidecar：固定与拓扑 JSON 同目录，只写文件名；不写回地图 JSON。
NAV_STATE_ENABLED = False       # True=读写 nav_state.json；False=都不读不写
NAV_STATE_FILENAME = "nav_state.json"   # sidecar 文件名（不允许带路径）
NAV_STATE_RELOAD_SEC = 1.0      # 规划时最多每该秒数检查一次 sidecar 变化；0=每次
# 第一步闭环：步骤执行器。关闭（默认）时 _execute_step 走原实现，行为逐字段
# 不变；打开后改走 motion_control（方向/跳跃/抓梯）+ step_executor（非阻塞
# 离散状态机 + 回执），两条路径在同一输入下动作文本与按键序列一致。
NAV_STEP_EXECUTOR_ENABLED = False
# 走廊修正与异常恢复：只在“走向连接点”阶段生效。关闭时不做任何额外判定，
# 走位行为与改造前逐字段一致；打开后偏出走廊会纠正方向，长时间无位移会小跳脱困。
NAV_CORRIDOR_ENABLED = False
NAV_CORRIDOR_MARGIN_PX = 60     # 走廊左右放宽（像素）；超出即视为偏移，需真机标定
# 位置感知寻路 + 真实时间代价（Phase A，默认关）：
# 打开后 plan() 的状态从“平台节点”升级为“平台 + 平台内落点 X”，代价从
# “1 + 失败惩罚”升级为“走位秒 + 动作秒 + 惩罚秒”，能避免“爬梯更近却绕去
# 另一平台下跳”的低估。关闭时与改造前逐字段等价（见 verify_nav_planning）。
NAV_POSITION_AWARE_ENABLED = False
NAV_WALK_SPEED_PX = 180.0       # 平台内走位速度（像素/秒）
NAV_LADDER_COST_SEC = 1.5       # 单段抓梯动作代价（秒）
NAV_DROP_COST_SEC = 0.45        # 单段下跳动作代价（秒）
NAV_JUMP_COST_SEC = 0.6         # 单段跳跃动作代价（秒）
NAV_EDGE_PENALTY_SECONDS = 1.0  # 失败惩罚每级折算的秒数（位置感知时用）
# 跨图传送门宏观寻路（Phase B，默认关）：运行时按需加载 map_data/maps 的
# portals 构图，不整库预读；实际跨图走位执行要等阶段 C 世界坐标反演。
NAV_WORLD_ROUTE_ENABLED = False
# 刷新点模型运行时接线（Phase B，默认关）：换图时从地图库 footholds/mobs 建
# 平台刷新模型，逐帧喂当前平台观测，预测值用于换台目标平台的优先级排序。
NAV_SPAWN_MODEL_ENABLED = False
NAV_SPAWN_DEFAULT_RESPAWN_SEC = 7.0  # mobTime<=0 时的默认重生秒数
NAV_SPAWN_USE_MOB_TIME = True        # True=mobTime>0 按 WZ 秒数
NAV_SPAWN_RESPAWN_SCALE = 1.0        # 重生周期整体缩放（真机校准用）
NAV_SPAWN_UNSEEN_FILL = 1.0          # 未观察平台按 capacity * 该值估计
NAV_SPAWN_INCLUDE_HIDDEN = False     # 是否把 hidden=True 刷新点计入
# 拓扑坐标参考分辨率（窗口客户区宽, 高）。parse_topology 用它校验 y_band 是否
# 落在当前分层坐标系、edge.x 是否在窗口内；窗口不是 1366×768 时必须先改这里，
# 否则校验会把“按别的分辨率标定的拓扑”判成不可用（这是刻意的 fail-closed：
# 坐标系不一致时按 x/y 走位只会走错平台）。
MAP_TOPOLOGY_REF_SIZE = (1366, 768)

# ----- 卡死看门狗（第五阶段）-----
STUCK_WATCHDOG_ENABLED = True
STUCK_NO_MOVE_SEC = 5.5         # 小地图黄点几乎无位移超过该秒数判卡死
STUCK_MIN_MOVE_PX = 6.0         # 小于该位移视为“没动”（小地图像素）
STUCK_LADDER_FAIL_LIMIT = 3     # 爬梯/换台连续失败多少次触发脱困
STUCK_ESCAPE_MAX = 3            # 窗口内脱困次数达到该值转为安全暂停
STUCK_ESCAPE_WINDOW_SEC = 30.0  # 统计“连续脱困”的时间窗口
STUCK_ESCAPE_MOVE_SEC = 0.35    # 反向微移持续时间（非阻塞，按 now 计时）
STUCK_PAUSE_SEC = 15.0          # 连续脱困无效后的安全暂停时长
# 最近踢过一脚（攻击）的宽限秒数：站桩打怪时小地图黄点本来就不动，
# 该窗口内出过手就不能把“无位移”记成卡死。0=只认“有目标且在停止半径内”。
STUCK_ENGAGED_ATTACK_SEC = 2.0

# ----- 离线标定（第五阶段）-----
# --calib-image 没给 --calib-box 时，用画面中心这块相对区域当怪物框示意
CALIB_DEFAULT_BOX = (0.45, 0.40, 0.55, 0.62)

# ===== 外部高优接管（第六阶段）=====
# 测谎/人工接管时立刻抬键并冻结挂机；来源可切换，默认 none=不接管。
OVERRIDE_ENABLED = True
OVERRIDE_SOURCE = "none"          # none / file / http / tcp / pipeline
OVERRIDE_FILE_PATH = "override_signal.json"   # file 源：JSON 或 1/0、true/false
OVERRIDE_SHARED_STATE_PATH = "override_state.json"  # shared 源：共享目录状态文件
OVERRIDE_HTTP_URL = ""            # http 源：返回 {"in_minigame": true} 的地址
OVERRIDE_TCP_HOST = "127.0.0.1"   # tcp 源
OVERRIDE_TCP_PORT = 8765
OVERRIDE_HTTP_TIMEOUT = 0.4       # 单次网络读取超时，别把主循环卡住
# [保留项] 当前 OverrideBridge 由主循环每帧调用 update() 轮询，尚未按该间隔节流；
# 改这个值目前不会生效，留作后续做“按间隔轮询”的配置位。
OVERRIDE_POLL_INTERVAL_SEC = 0.5  # 预留：轮询间隔
OVERRIDE_TIMEOUT_SEC = 90.0       # 已在接管中但信号失联多久算异常
OVERRIDE_STALE_ACTION = "pause"   # pause=保持安全暂停（默认）；resume=当作结束恢复挂机
OVERRIDE_IDLE_SLEEP_SEC = 0.15    # 接管期间每帧休眠，降低空转 CPU

# ===== 半自动拓扑录制（第六阶段）=====
RECORD_DROP_HALF_WIDTH = 40.0     # 按 F2 标下跳时，以当前 x 为中心左右各扩多少像素
RECORD_SAVE_ON_EXIT = True        # 退出/停止时自动导出录制结果

# ===== 拟人化抖动（第六阶段）=====
HUMANIZE_PM_RATIO = 0.12          # 对称抖动比例：结果 ∈ [base*(1-r), base*(1+r)]
ATTACK_INTERVAL_JITTER_RATIO = 0.12  # 攻击间隔对称抖动；ATTACK_DELAY 仍是硬下限
DOWN_JUMP_HOLD_JITTER_RATIO = 0.12   # 下跳“按住下”的时长抖动（只允许变短）
PATROL_TURN_PAUSE_SEC = 0.15      # 巡逻折返前停顿（再叠加 ±比例抖动）
BUFF_WINDUP_SEC = 0.0             # 补 Buff 前摇；0=立即按（为兼容旧行为默认关）
PICKUP_WINDUP_SEC = 0.0           # 拾取前摇；0=立即按

# ===== 换层后的落地缓冲（第六阶段）=====
LADDER_LANDING_BUFFER_SEC = 0.25  # 爬梯换层完成后先站稳再攻击（叠加 ±比例抖动）

# ===== 抢图升级（第六阶段）=====
CROWD_ESCALATE_TRIGGERS = 3       # 连续触发次数达到该值就升级告警
CROWD_ESCALATE_AFTER_SEC = 90.0   # 或被抢图持续该秒数后升级
CROWD_ESCALATE_ACTION = "pause"   # pause=强告警并暂停；exit=按策略停机

# ===== 换线 / 回城（第七阶段）=====
# 默认关闭：没有真机核对过键序之前，绝不允许自动按菜单/回城键。
CHANNEL_ACTION_ENABLED = False
KEY_MENU = "esc"              # 打开系统菜单
KEY_CHANNEL_SELECT = ""       # 占位：进入“换线”子菜单的按键（按游戏内设置填）
KEY_CONFIRM = "enter"         # 确认
KEY_TOWN_SCROLL = ""          # 占位：回城卷轴快捷键（按游戏内设置填）
# 安全序列：每步 = 按哪些键 + 至少等多久 + 是否要求“过图”
#   keys   : 配置里的键名（KEY_MENU 等），最终取 cfg 的值；空值会中止整条序列
#   wait   : 该步最短等待（秒）
#   expect : "map" 表示必须检测到画面变化才继续；"none" 只等时间
CHANNEL_SWITCH_STEPS = [
    {"name": "打开菜单", "keys": ["KEY_MENU"], "wait": 0.8, "expect": "none"},
    {"name": "选择换线", "keys": ["KEY_CHANNEL_SELECT"], "wait": 0.8,
     "expect": "none"},
    {"name": "确认换线", "keys": ["KEY_CONFIRM"], "wait": 2.0, "expect": "map"},
    {"name": "过图稳定", "keys": [], "wait": 3.0, "expect": "none"},
]
TOWN_RETURN_STEPS = [
    {"name": "使用回城卷轴", "keys": ["KEY_TOWN_SCROLL"], "wait": 2.0,
     "expect": "map"},
    {"name": "过图稳定", "keys": [], "wait": 3.0, "expect": "none"},
]
MAP_CHANGE_MIN_DIFF = 6.0     # 过图判定：帧签名差 >= 该值才算换图（比卡画面阈值大）
MAP_CHANGE_TIMEOUT = 12.0     # 等过图的最长时间，超时按失败处理
CHANNEL_SEQUENCE_TIMEOUT = 40.0   # 整条序列总超时
MAP_STABLE_SEC = 3.0          # 过图后稳定等待（换线序列与第八阶段自动识图共用）

# ===== 外置配置 / 多图拓扑（第七阶段）=====
CUSTOM_CONFIG_PATH = "config_custom.yaml"   # 不存在就静默回退 config.py
CUSTOM_CONFIG_STRICT = False  # True=校验失败直接拒绝启动
MAP_TOPOLOGY_DIR = "map_data/topologies"    # 多图拓扑目录（*.json，按文件名索引）
MAP_TOPOLOGY_NAME = ""        # 启动时默认加载的拓扑名（空=用 MAP_TOPOLOGY*）
MAP_HOTKEY_RELOAD = "f5"      # 热键：重载当前地图拓扑并重置寻路
MAP_HOTKEY_NEXT = "f6"        # 热键：切换到拓扑目录里的下一张图

# ===== 真机联调诊断（第七阶段）=====
DIAGNOSE_INTERVAL_SEC = 2.0   # --diagnose 日志刷新间隔

# ===== 过图自动识图与热切拓扑（第八阶段）=====
# 流程：帧签名差 >= MAP_CHANGE_MIN_DIFF（复用第七阶段换线的过图判据）→ 画面
# 连续稳定 MAP_STABLE_SEC → 对小地图取指纹 → 与 <name>.fp.json 比对 → 命中
# 才 load(name) 热切拓扑。爬梯/路人保护/接管/异常暂停期间一律不判定。
MAP_AUTO_SWITCH_ENABLED = True
# 指纹尺寸（宽, 高）：对 MINIMAP_ROI 裁剪后按块取中位数降采样成的小灰度图。
# 块中位数是为了让主角黄点、伤害数字这类小块高亮不影响整张指纹。
MAP_FP_SIZE = (16, 12)
# 指纹目录；空=与 MAP_TOPOLOGY_DIR 同目录，文件名 <地图名>.fp.json
MAP_FP_DIR = ""
# 最小相似度：最高分低于该值判为未命中，不加载任何拓扑
MAP_FP_MIN_SCORE = 0.85
# 最佳与次佳的最小分差：多张图像素布局接近时宁可不切，也不猜
MAP_FP_MARGIN = 0.03
# “稳定帧”判据：相邻两帧签名差 < 该值算静帧（比 MAP_CHANGE_MIN_DIFF 敏感）
MAP_STABLE_DIFF = 1.2
# 过图后等稳定的上限；超时说明画面一直在动（读图循环/掉线），放弃本次识图
MAP_CHANGE_SETTLE_MAX_SEC = 20.0
# 两次自动切图的最小间隔：读图动画可能引起二次突变，避免来回抖动
MAP_SWITCH_COOLDOWN_SEC = 6.0
# 地图名区域 OCR：默认关闭；开启后使用内置 RapidOCR（可选依赖，按需导入）在指纹
# 未命中时识别小地图标题区地图名，并按拓扑索引/map_name/地图库别名兜底切图。
# 控制台「跟随 OCR」开关可在运行时启停，无需重启进程。
MAP_OCR_ENABLED = False
# 小地图原图 masked-NCC 判图（Phase B）：默认关闭；开启后指纹未命中时用
# map_data/minimaps/<mapId>.png 与当前小地图 ROI 做条带掩模相关匹配。
MAP_IMAGE_MATCH_ENABLED = False
MAP_MINIMAPS_DIR = "map_data/minimaps"   # 小地图原图目录（<mapId>.png）
MAP_IMAGE_MATCH_MIN_SCORE = 0.78         # 命中最低掩模 NCC
MAP_IMAGE_MATCH_MARGIN = 0.08            # 最佳与次佳最小分差
MAP_IMAGE_MATCH_TOP_K = 12               # 地形直方图粗筛候选数
MAP_IMAGE_MATCH_FULL_SEARCH = False      # 未命中时全库粗检（慢，低频用）

# ----- 玩家本体识别/跟踪 -----
# 自己的角色在画面中的大致位置（0~1 相对坐标）。用来从多个 Player 中选“我”。
PLAYER_ANCHOR_X = 0.50
PLAYER_ANCHOR_Y = 0.58
PLAYER_ANCHOR_RADIUS = 420    # 距离锚点超过此值的 Player 不作为本体候选
PLAYER_TRACK_MAX_DIST = 260   # 与上一帧本体位置超过此值则丢弃跟踪
PLAYER_GRACE_SEC = 0.45       # 短时间漏检时沿用上一帧玩家位置

# ----- 玩家丢失状态机（P0-1）-----
# 0.45s 内沿用上一帧；0.45~2s 低阈值局部重试；超过 2s 判 lost（抬键+暂停+恢复钩子）
PLAYER_LOST_SEC = 2.0             # 判 lost 的阈值（秒）
PLAYER_RETRY_CONF = 0.12          # 局部重试使用的玩家置信度（必须 ≤0.12）
PLAYER_RETRY_INTERVAL_SEC = 0.5   # 局部重试节流间隔（秒），不能每帧都跑
PLAYER_RETRY_ROI_W = 0.25         # 局部重试 ROI 宽度占画面比例（以最后位置为中心）
PLAYER_RETRY_ROI_H = 0.25         # 局部重试 ROI 高度占画面比例
PLAYER_LOST_WARN_INTERVAL_SEC = 5.0   # 未配置恢复钩子时的 WARNING 间隔（秒）
PLAYER_LOST_RECOVER_HOOK = ""     # 恢复钩子：空/"none"=未配置；目前支持 "refocus"

# ----- 推理/显示 -----
INFERENCE_INTERVAL = 0.08  # 推理最小间隔（秒）；目标响应约 12.5Hz
MAX_FPS = 60               # 主循环上限，避免空转吃满 CPU
DEBUG_MODE = True          # 控制台调试输出
SHOW_WINDOW = True         # 是否显示 YOLO 预览窗口
LOG_DIR = "logs"
LOG_LEVEL = "INFO"

# ----- 调试 HUD / 实机标定（第四阶段）-----
DEBUG_HUD = True                # 预览画面绘制血条 ROI、hp_ratio、platform、小地图黄点
DEBUG_SAVE_DIR = "debug_frames"  # 定期保存调试图的目录
DEBUG_SAVE_INTERVAL_SEC = 0.0   # >0 时每隔该秒数保存一张调试图；0=不自动保存
CALIB_LOG_INTERVAL_SEC = 5.0    # 周期性打印标定指标（帧差/HP/MP/触发原因）的间隔

# ----- HP/MP条位置（基于 1366x768；其他分辨率会按比例缩放）-----
HP_BAR_REGION = {"x": 503, "y": 750, "width": 105, "height": 14}
MP_BAR_REGION = {"x": 611, "y": 750, "width": 105, "height": 14}
BAR_BASE_SIZE = (1366, 768)   # HP/MP 坐标基于此客户区尺寸，其他分辨率自动按比例缩放
HP_THRESHOLD = 0.5
MP_THRESHOLD = 0.5
HEAL_COOLDOWN = 0.3
POTION_MIN_VALID = 0.01   # HP/MP 读数低于此值视为“UI 无效/已死亡”，不狂按补药

# ===== 挂机实战增强（第八阶段：三项默认关闭）=====
# 三项都是“真机核对前不许打开”的增强，关闭时连一次判定/一次按键都不做，
# 行为与第七阶段完全一致（tools/verify_yolo_logic.py【42】~【45】守这条）。

# ----- 1) 职业位移赶路技（二段跳/瞬移）-----
DASH_ENABLED = False
KEY_DASH = ""                  # [占位] 位移技按键；空值=即使打开开关也不生效
DASH_COOLDOWN_SEC = 1.6        # 两次位移技之间的最短间隔
DASH_MIN_DISTANCE = 220        # 剩余距离（像素）超过该值才值得起手
DASH_BRAKE_DISTANCE = 140      # 距目标小于该值就停用（刹车，防冲过头）
DASH_ALLOW_DOUBLE = False      # 是否允许二段跳（第一段后补按第二下）
DASH_DOUBLE_GAP_SEC = 0.18     # 二段跳第二下的间隔
DASH_MAX_CONSECUTIVE = 3       # 同一串赶路最多连按几下
DASH_CHAIN_RESET_SEC = 4.0     # 距上一次位移技超过该秒数才算“新的一串”
DASH_KEY_GAP_SEC = 0.10        # 距上一次跳跃/攻击不足该秒数就不按（不抢键）

# ----- 2) 掉线/回登录界面守护 -----
LOGIN_GUARD_ENABLED = False
LOGIN_GUARD_ROI = None         # (x, y, w, h) 相对坐标 0~1；None=未配置→静默禁用
LOGIN_GUARD_TEMPLATE_PATH = ""      # 模板图路径；给了就优先用模板匹配（需 cv2）
LOGIN_GUARD_TEMPLATE_THRESHOLD = 0.80   # 模板匹配相似度阈值
# 颜色特征（无模板时用）：ROI 内命中该 HSV 区间的像素占比达到阈值即算一帧命中
# 默认按“登录界面亮白底”猜的占位值，必须真机标定后再打开开关
LOGIN_GUARD_HSV_LOW = (0, 0, 200)
LOGIN_GUARD_HSV_HIGH = (180, 45, 255)
LOGIN_GUARD_MIN_RATIO = 0.55
LOGIN_GUARD_CONFIRM_FRAMES = 5     # 连续命中多少帧才确认（防单帧误判）
LOGIN_GUARD_CLEAR_FRAMES = 3       # 连续未命中多少帧才认为已回到游戏
LOGIN_GUARD_ACTION = "pause"       # pause=抬键冻结挂机等待；exit=安全退出

# ----- 启动前自检（实机灰度前加固）-----
# False=WARN 只告警；True=WARN 也升级为 FAIL 拒绝启动。
# 必须做成配置键：webui 启动参数白名单只放行 dry-run/no-window/debug-save。
PREFLIGHT_STRICT = False

# ----- 3) 无药 / 持续低血兜底 -----
LOW_HP_FALLBACK_ENABLED = False
LOW_HP_SAFE_THRESHOLD = 0.30   # 补药后仍低于该值才算“补不回来”
LOW_HP_FAIL_WINDOW_SEC = 8.0   # 统计“补血无效”的时间窗口
LOW_HP_FAIL_MAX_TRIGGERS = 3   # 窗口内补血仍低血达到该次数就兜底
LOW_HP_FALLBACK_ACTION = "town"  # town=走 TOWN_RETURN_STEPS 回城；stop=直接停机告警
