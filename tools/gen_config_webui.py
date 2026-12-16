#!/usr/bin/env python3
"""从 src/config.py 生成网页配置面板（字段清单 + 单文件 HTML）。

不修改任何运行时 Python 代码，只做静态解析：
  · 字段名 / 类型 / 默认值 / 所属分组 / 行号：AST 解析 src/config.py；
  · 生效方式：扫描 src/*.py 里 `from .config import X`（导入时绑定，需重启）
    与 `cfg.X`（每次调用读取，可热更新）两种引用方式；
  · 键位下拉选项：解析 keyboard_backend._SCAN_CODES 的键集合；
  · 中文名称/说明/范围/单位/风险：本文件的语义表（不包含默认值，
    默认值一律来自 AST，避免手抄漂移）。

用法：
    python tools/gen_config_webui.py

输出：
    webui/config_schema.json   机器可读字段清单
    webui/config_panel.html    单文件离线面板（中文）
"""

from __future__ import annotations

import ast
import io
import json
import re
import sys
import tokenize
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "src" / "config.py"
SRC_DIR = ROOT / "src"
TEMPLATE_PATH = ROOT / "webui" / "panel_template.html"
OUT_HTML = ROOT / "webui" / "config_panel.html"
OUT_JSON = ROOT / "webui" / "config_schema.json"

INIT_FUNCS = {"init", "__init__", "_setup_logging", "main"}

# ── 分组展示信息（键 = config.py 里的分节标题原文）─────────────────────
# 每组的属性只用于图鉴色卡，不影响任何字段语义。
GROUPS = [
    ("YOLO 模型配置", "识别模型", "model",
     "模型文件、置信度、推理尺寸与设备；决定「看见什么」。", "electric"),
    ("YOLO 类别", "类别映射", "model",
     "与 best.pt 的类名/类别 ID 绑定，只读保护，不参与导出。", "psychic"),
    ("输入后端", "输入后端", "backend",
     "Interception 驱动注入或 SendInput 回退；启动时创建，改后需重启。", "steel"),
    ("游戏键位", "游戏键位", "keys",
     "移动、跳跃、攻击、喝药等按键名；支持键盘后端已收录的键名。", "fighting"),
    ("战斗/移动", "战斗与移动", "combat",
     "攻击/停止半径、同层判断、目标迟滞、跳跃接近与攻击节奏。", "fire"),
    ("群攻 / 单攻", "群攻与单攻", "groupatk",
     "按周边怪数切换群攻键；半径按角色中心统计。", "dragon"),
    ("Buff 技能", "Buff 技能", "buff",
     "Buff 键位与冷却表；同一帧最多补一个，避免互相顶掉。", "fairy"),
    ("拾取", "拾取", "pickup",
     "拾取键、拾取间隔与「不打断攻击」的间隙条件。", "ground"),
    ("拟人化（按键保持 / 攻击跳跃冷却抖动）", "拟人化", "humanize",
     "按键保持时长、冷却随机抖动与分布，降低机械感。", "normal"),
    ("无怪巡逻", "巡逻与爬梯", "patrol",
     "视野无怪时左右巡逻，并按概率走向梯子尝试换层。", "grass"),
    ("同目标超时 / 卡死脱困", "脱困与黑名单", "escape",
     "同一目标打太久或想走走不动时临时拉黑并跳跃脱困。", "ghost"),
    ("安全下跳（ALLOW_BELOW_LAYER_TARGET=True 时生效）", "安全下跳", "downjump",
     "「按住下 → 点跳 → 保持 → 松开」的时序、冷却与超时退避。", "flying"),
    ("玩家本体识别/跟踪", "本体识别", "player",
     "多个 Player 中用画面锚点 + 上一帧位置选出「我」。", "water"),
    ("推理/显示", "推理与显示", "runtime",
     "推理间隔、主循环帧率、调试输出、预览窗与日志。", "ice"),
    ("HP/MP条位置（基于 1366x768；其他分辨率会按比例缩放）", "血蓝条与补药", "potion",
     "血/蓝条 ROI、缩放基准、补药阈值、冷却与无效读数保护。", "poison"),
    ("启动前自检（实机灰度前加固）", "启动自检", "runtime",
     "启动前的模型/窗口/DPI/按键后端/依赖自检，以及是否把告警升级为拒绝启动。", "normal"),
]

GROUP_MAP = {raw: {"title": title, "feature": feature, "desc": desc, "type": type_id}
             for raw, title, feature, desc, type_id in GROUPS}

# ── 功能模块（用于覆盖报告；没有配置项的模块也列出来）──────────────────
FEATURES = [
    {"id": "model", "name": "YOLO 识别", "kind": "config",
     "note": "9 个可调参数 + 6 个只读类别映射。模型与类别映射本轮不改。"},
    {"id": "capture", "name": "抓帧与窗口", "kind": "partial",
     "note": "仅窗口标题可配；截图方式（mss 抓客户区）与预览窗位置写死在 main.py。"},
    {"id": "backend", "name": "输入后端", "kind": "config",
     "note": "Interception / SendInput 选择与 DLL 目录；启动时创建。"},
    {"id": "keys", "name": "游戏键位", "kind": "config",
     "note": "10 个键位；群攻键、抓梯键与 Buff 键默认是占位值，需按国服改。"},
    {"id": "combat", "name": "战斗与移动", "kind": "config",
     "note": "攻击/停止半径、同层与高差、跳跃接近、攻击间隔。"},
    {"id": "groupatk", "name": "群攻与单攻", "kind": "config",
     "note": "按周边怪数选键，半径按角色中心统计。"},
    {"id": "buff", "name": "Buff 技能", "kind": "config",
     "note": "可增删的键位 + 冷却表，默认 5/6 为占位键。"},
    {"id": "pickup", "name": "拾取", "kind": "config",
     "note": "拾取键、最小间隔、攻击间隙条件。"},
    {"id": "humanize", "name": "拟人化", "kind": "config",
     "note": "按键保持与冷却抖动，可整体关闭。"},
    {"id": "patrol", "name": "巡逻与爬梯（导航）", "kind": "config",
     "note": "画面内左右巡逻 + 按概率抓梯；本仓库没有小地图/拓扑寻路。"},
    {"id": "escape", "name": "脱困与黑名单", "kind": "config",
     "note": "同目标超时/卡死判定与临时黑名单。"},
    {"id": "downjump", "name": "安全下跳", "kind": "config",
     "note": "默认关闭（ALLOW_BELOW_LAYER_TARGET=False），开启后才生效。"},
    {"id": "player", "name": "本体识别", "kind": "config",
     "note": "锚点 + 跟踪；模型只有一个 Player 类，需靠参数减少误锁路人。"},
    {"id": "runtime", "name": "推理性能与显示", "kind": "config",
     "note": "推理间隔、帧率上限、调试输出、预览窗、日志。"},
    {"id": "potion", "name": "喝药补蓝", "kind": "config",
     "note": "血/蓝条 HSV 检测 ROI、阈值与补药冷却。"},
    {"id": "startstop", "name": "启动 / 停止", "kind": "code",
     "note": "webui「运行控制」经 tools/webui_control_server.py 启停；"
             "参数固定为 --dry-run / --no-window / --debug-save，无配置项。"},
    {"id": "autologin", "name": "自动上下线", "kind": "missing",
     "note": "本仓库未实现：没有登录、选角、换线或定时上下线代码。"},
    {"id": "pathfind", "name": "地图拓扑寻路 / 小地图定位", "kind": "missing",
     "note": "本仓库无 navigation、map_data、小地图黄点模块；只有画面内巡逻。"},
    {"id": "security", "name": "停机与按键释放", "kind": "code",
     "note": "controller.release_all + keyboard_backend atexit，无配置项；本轮未改动。"},
]

# ── 字段语义表：只写名称/说明/控件/范围，默认值不在这里 ─────────────────
def F(label, desc, **kw):
    return {"label": label, "desc": desc, **kw}


FIELDS = {
    # YOLO 模型配置
    "MODEL_PATH": F("模型路径", "YOLO 权重文件路径；相对路径按项目根目录解析，打包后优先读取 exe 同目录的 models。",
                    control="path", apply="restart",
                    apply_note="模型只在启动阶段加载一次，改后需重启进程。"),
    "WINDOW_TITLE": F("游戏窗口标题", "用于查找并激活游戏窗口；精确匹配失败时按标题包含关键词枚举，兼容标题带区服/版本号。",
                      control="text", feature="capture", apply="restart",
                      apply_note="窗口在启动时查找，只有窗口丢失后才会重新查找。"),
    "CONF_THRESHOLD": F("基础置信度", "送进 YOLO 的最低置信度；实际取基础/玩家/怪物三者最小值，之后按类别门槛再过滤。",
                        min=0, max=1, step=0.01),
    "MONSTER_CONF_THRESHOLD": F("怪物置信度门槛", "怪物检测框的最终置信度下限，低于该值不会进入目标候选。",
                                min=0, max=1, step=0.01),
    "PLAYER_CONF_THRESHOLD": F("玩家置信度门槛", "玩家检测框的最终置信度下限；自己的角色偶尔被遮挡，可略低于怪物门槛。",
                               min=0, max=1, step=0.01),
    "IOU_THRESHOLD": F("NMS IOU 阈值", "非极大值抑制的 IOU 阈值，越小去重越激进。",
                       min=0, max=1, step=0.01),
    "IMGSZ": F("推理输入尺寸", "YOLO 输入边长（会按 32 对齐）；越小越快，但小目标更易漏检。",
               min=320, max=1280, step=32, unit="px"),
    "MAX_DET": F("单帧最大检测数", "一张画面最多保留的检测框数量，防止极端画面拖慢后处理。",
                 min=1, max=300, step=1, unit="个"),
    "USE_HALF": F("半精度推理", "CUDA 下半精度可提速；CPU 上开启会报错或变慢。",
                  risk={"level": "high", "text": "CPU 环境请保持关闭，否则推理可能直接失败。"}),
    "DEVICE": F("推理设备", "留空=自动选择；cpu=强制 CPU；0=第一张 GPU。",
                control="text", allowEmpty=True, suggestions=["", "cpu", "0"],
                placeholder="留空自动 / cpu / 0"),

    # YOLO 类别（只读）
    "CLASS_PLAYER_NAME": F("玩家类名", "模型 names 中代表玩家的类名，优先于兜底 ID 使用。",
                           lock="类别映射与 best.pt 绑定，本轮约束禁止修改。"),
    "CLASS_MONSTER_NAMES": F("怪物类名列表", "模型 names 中被视为怪物的类名集合。",
                             lock="类别映射与 best.pt 绑定，本轮约束禁止修改。"),
    "CLASS_LADDER_NAME": F("梯子类名", "梯子单独识别，用于巡逻换层，不会进入怪物列表。",
                           lock="类别映射与 best.pt 绑定，本轮约束禁止修改。"),
    "CLASS_PLAYER": F("玩家兜底 ID", "模型 names 缺失时使用的玩家类别 ID。",
                      lock="类别映射与 best.pt 绑定，本轮约束禁止修改。"),
    "CLASS_MONSTER": F("怪物兜底 ID 列表", "模型 names 缺失时使用的怪物类别 ID 集合。",
                       lock="类别映射与 best.pt 绑定，本轮约束禁止修改。"),
    "CLASS_LADDER": F("梯子兜底 ID", "模型 names 缺失时使用的梯子类别 ID。",
                      lock="类别映射与 best.pt 绑定，本轮约束禁止修改。"),

    # 输入后端
    "INPUT_BACKEND": F("按键后端", "auto=优先 Interception，不可用回退 SendInput；interception=强制尝试但失败仍回退；sendinput=只用 SendInput。",
                       control="select", options=["auto", "interception", "sendinput"],
                       risk={"level": "medium", "text": "改错会落到 SendInput，部分 Unity 客户端会丢弃合成按键。"},
                       apply="restart", apply_note="按键后端在控制器构造时创建一次，改后需重启。"),
    "INTERCEPTION_LIB_DIR": F("Interception 库目录", "Interception DLL 所在目录，按 Python 位数自动选择 x64 / x86 子目录。",
                              control="path", apply="restart",
                              apply_note="DLL 在后端创建时加载一次，改后需重启。"),

    # 游戏键位
    "KEY_LEFT": F("左移键", "按住向左移动的方向键。", control="key", feature="keys",
                  risk={"level": "medium", "text": "键位错误会导致误操作，请按国服实际键位设置。"}),
    "KEY_RIGHT": F("右移键", "按住向右移动的方向键。", control="key", feature="keys",
                   risk={"level": "medium", "text": "键位错误会导致误操作，请按国服实际键位设置。"}),
    "KEY_JUMP": F("跳跃键", "跳跃与下跳时序里使用的跳跃键。", control="key", feature="keys",
                  risk={"level": "medium", "text": "键位错误会导致误操作，请按国服实际键位设置。"}),
    "KEY_ATTACK": F("普攻键", "普通攻击键；周边怪数达到阈值时改用群攻键。", control="key", feature="keys",
                    risk={"level": "medium", "text": "键位错误会导致误操作，请按国服实际键位设置。"}),
    "KEY_HEAL": F("回血药键", "HP 低于阈值时按下的补血键。", control="key", feature="keys",
                  risk={"level": "medium", "text": "键位错误会导致误操作，请按国服实际键位设置。"}),
    "KEY_MP": F("回蓝药键", "MP 低于阈值时按下的补蓝键。", control="key", feature="keys",
                risk={"level": "medium", "text": "键位错误会导致误操作，请按国服实际键位设置。"}),

    # 战斗/移动
    "ATTACK_RADIUS": F("攻击半径", "目标进入该距离才尝试攻击（画面像素）。",
                       min=0, max=800, step=1, unit="px"),
    "ATTACK_STOP_RADIUS": F("停止移动半径", "进入该距离就松开方向键，防止贴脸抖动；应小于攻击半径。",
                            min=0, max=800, step=1, unit="px"),
    "MOVE_DEADZONE": F("水平死区", "目标在角色中心附近时不再左右微调，避免抽动。",
                       min=0, max=200, step=1, unit="px"),
    "TARGET_SWITCH_MARGIN": F("目标切换迟滞", "新目标必须比当前目标近这么多才切换，防止两只怪之间来回抖。",
                              min=0, max=300, step=1, unit="px"),
    "SAME_PLATFORM_THRESHOLD": F("同层判定阈值", "用检测框底边（脚底）的 y 差判断是否同一层。",
                                 min=0, max=300, step=1, unit="px"),
    "TARGET_MAX_VERTICAL": F("异层最大高差", "异层目标的允许高差，超过则不选。",
                             min=0, max=600, step=1, unit="px"),
    "ALLOW_ABOVE_LAYER_TARGET": F("允许打上方怪", "允许选择上方异层目标，控制器会跳跃接近。"),
    "ALLOW_BELOW_LAYER_TARGET": F("允许打下方怪", "允许选择下方异层目标，并启用「按住下 + 点跳」的安全下跳时序。",
                                  risk={"level": "high", "text": "开启后角色可能跳下平台、拉到更多怪，建议先小范围验证。"}),
    "ATTACK_DELAY": F("攻击间隔", "两次攻击之间的基础冷却；拟人化开启时再叠加随机抖动。",
                      min=0.05, max=5, step=0.01, unit="秒"),
    "JUMP_COOLDOWN": F("跳跃间隔", "两次跳跃之间的基础冷却，同样会叠加抖动。",
                       min=0.1, max=10, step=0.01, unit="秒"),
    "JUMP_DY_THRESHOLD": F("起跳高差阈值", "目标高于自己超过该值才考虑跳跃；低于自己跳会掉平台。",
                           min=0, max=600, step=1, unit="px"),
    "JUMP_HORIZONTAL_MAX": F("起跳水平距离", "目标水平距离在此范围内才起跳。",
                             min=0, max=600, step=1, unit="px"),
    "MOVE_DELAY": F("旧版移动延时", "兼容旧接口的遗留参数；新控制器为非阻塞移动，不再使用。",
                    min=0, max=2, step=0.01, unit="秒"),

    # 群攻/单攻
    "KEY_ATTACK_GROUP": F("群攻技能键", "周边怪数达到阈值时改按这个键。默认 r 是占位键，需按实际技能键修改。",
                          control="key", feature="keys",
                          risk={"level": "medium", "text": "默认 r 只是占位键，未改可能放不出群攻。"}),
    "GROUP_ATTACK_MONSTER_COUNT": F("群攻触发怪数", "玩家周边半径内的怪数 ≥ 该值改用群攻键，否则单攻。",
                                     min=1, max=20, step=1, unit="只"),
    "GROUP_ATTACK_RADIUS": F("周边统计半径", "「周边」按角色中心统计，不是全屏怪数。",
                              min=0, max=1000, step=1, unit="px"),

    # Buff
    "BUFF_SKILLS": F("Buff 技能表", "每项包含按键与冷却秒数；重复按键只保留第一条，每帧最多补一个 Buff。",
                     control="bufflist",
                     risk={"level": "medium", "text": "默认 5/6 是占位键，未改成实际 Buff 键会空放。"}),

    # 拾取
    "KEY_PICKUP": F("拾取键", "游戏内的拾取/捡物键。", control="key", feature="keys"),
    "PICKUP_INTERVAL": F("拾取最小间隔", "两次拾取之间的最小间隔，避免一路狂按。",
                         min=0.2, max=10, step=0.01, unit="秒"),
    "PICKUP_ATTACK_GAP": F("拾取攻击间隙", "只在攻击冷却剩余 ≥ 该值的间隙拾取，避免打断攻击。",
                           min=0, max=2, step=0.01, unit="秒"),

    # 拟人化
    "HUMANIZE_ENABLED": F("拟人化总开关", "关闭后按键保持固定为下限，且攻击/跳跃不再叠加随机冷却。"),
    "KEY_HOLD_SEC": F("按键保持时长", "一次按键从按下到松开的随机范围；非阻塞实现，到点由主循环收尾。",
                      control="range", min=0, max=1, step=0.005, unit="秒"),
    "JITTER_DISTRIBUTION": F("抖动分布", "uniform=均匀分布；normal=正态分布（截断在 0~抖动上限）。",
                             control="select", options=["uniform", "normal"]),
    "ATTACK_COOLDOWN_JITTER": F("攻击冷却抖动", "在攻击间隔之上额外随机 0~该值，只增加不减少。",
                                min=0, max=2, step=0.01, unit="秒"),
    "JUMP_COOLDOWN_JITTER": F("跳跃冷却抖动", "在跳跃间隔之上额外随机 0~该值。",
                              min=0, max=2, step=0.01, unit="秒"),

    # 无怪巡逻
    "IDLE_PATROL_SEC": F("无怪转巡逻延时", "视野内无目标超过该时间就左右巡逻，不再原地待机。",
                         min=0, max=30, step=0.1, unit="秒"),
    "PATROL_SWITCH_SEC": F("巡逻换向时长", "单方向巡逻持续时间的随机范围。",
                           control="range", min=0, max=30, step=0.1, unit="秒"),
    "PATROL_EDGE_MARGIN": F("贴边折返距离", "距画面左右边缘小于该值就折返，避免撞墙。",
                            min=0, max=400, step=1, unit="px"),
    "KEY_LADDER_GRAB": F("抓梯键", "靠近梯子后按下的键；国服默认是上方向键。", control="key", feature="keys"),
    "LADDER_TRY_PROB": F("抓梯尝试概率", "每次巡逻决策尝试爬梯的概率，避免每次都钻梯子。",
                         min=0, max=1, step=0.01),
    "LADDER_COOLDOWN": F("抓梯冷却", "两次抓梯尝试之间的冷却。",
                         min=0, max=60, step=0.1, unit="秒"),
    "LADDER_APPROACH_TOLERANCE": F("抓梯水平容差", "离梯子水平距离在此范围内才按抓梯键。",
                                   min=0, max=400, step=1, unit="px"),
    "LADDER_APPROACH_TIMEOUT": F("走向梯子超时", "走向梯子的最长时间，超时就放弃本次换层。",
                                 min=0, max=30, step=0.1, unit="秒"),

    # 脱困
    "TARGET_LOCK_TIMEOUT": F("同目标锁定超时", "锁定同一只怪超过该秒数还没打死就临时拉黑。",
                             min=0, max=120, step=0.5, unit="秒"),
    "TARGET_STUCK_TIMEOUT": F("卡死判定时间", "想走却走不动超过该秒数就判定卡死并脱困。",
                              min=0, max=30, step=0.1, unit="秒"),
    "TARGET_STUCK_MOVE_PX": F("卡死位移阈值", "玩家位移小于该像素视为「没动」。",
                              min=0, max=200, step=1, unit="px"),
    "TARGET_BLACKLIST_SEC": F("黑名单有效期", "拉黑到期后自动恢复，不能永久漏怪。",
                              min=0, max=300, step=0.5, unit="秒"),
    "TARGET_BLACKLIST_RADIUS": F("黑名单命中半径", "判定「同一只怪」与黑名单命中的像素半径。",
                                 min=0, max=300, step=1, unit="px"),

    # 安全下跳
    "KEY_DOWN": F("下方向键", "安全下跳时先按住的键。", control="key", feature="keys"),
    "DOWN_JUMP_HOLD_SEC": F("下跳按住时长", "先按住「下」多久再点跳。",
                            min=0, max=1, step=0.01, unit="秒"),
    "DOWN_JUMP_TOTAL_SEC": F("下跳总时长", "整个下跳时序的总时长，下键保持到此时刻。",
                             min=0, max=3, step=0.01, unit="秒"),
    "DOWN_JUMP_TIMEOUT": F("下跳超时保护", "超过该时间仍未完成就松键并退避，避免一直按着下键。",
                           min=0, max=5, step=0.01, unit="秒"),
    "DOWN_JUMP_COOLDOWN": F("下跳冷却", "两次下跳之间的最小间隔。",
                            min=0, max=10, step=0.01, unit="秒"),
    "DOWN_JUMP_BACKOFF": F("下跳失败退避", "下跳失败/超时后的额外冷却。",
                           min=0, max=10, step=0.01, unit="秒"),

    # 本体识别
    "PLAYER_ANCHOR_X": F("本体锚点 X", "自己的角色在画面中的大致横向位置（0~1 相对坐标）。",
                         min=0, max=1, step=0.01,
                         risk={"level": "medium", "text": "锚点偏离实际站位会锁到路人，建议先用预览窗确认。"}),
    "PLAYER_ANCHOR_Y": F("本体锚点 Y", "自己的角色在画面中的大致纵向位置（0~1 相对坐标）。",
                         min=0, max=1, step=0.01,
                         risk={"level": "medium", "text": "锚点偏离实际站位会锁到路人，建议先用预览窗确认。"}),
    "PLAYER_ANCHOR_RADIUS": F("锚点候选半径", "距离锚点超过该值的 Player 不作为本体候选。",
                              min=0, max=1000, step=1, unit="px"),
    "PLAYER_TRACK_MAX_DIST": F("本体跟踪最大跳变", "与上一帧本体位置超过该值则丢弃跟踪。",
                               min=0, max=800, step=1, unit="px"),
    "PLAYER_GRACE_SEC": F("本体漏检沿用时长", "短暂漏检时沿用上一帧玩家位置的时间。",
                          min=0, max=2, step=0.01, unit="秒"),

    # 推理/显示
    "INFERENCE_INTERVAL": F("推理间隔", "两次 YOLO 推理的最小间隔；跳帧时复用最近一次结果。",
                            min=0.01, max=2, step=0.01, unit="秒"),
    "MAX_FPS": F("主循环帧率上限", "限制空转，避免吃满 CPU。",
                 min=1, max=240, step=1, unit="FPS"),
    "DEBUG_MODE": F("调试输出", "在控制台打印攻击/跳跃/补药等动作。"),
    "SHOW_WINDOW": F("显示预览窗口", "是否显示 YOLO 检测预览窗；关闭后只能看日志。",
                     apply="restart", apply_note="预览窗在启动时创建，改后需重启。"),
    "LOG_DIR": F("日志目录", "运行日志输出目录，启动时创建。",
                 control="path", apply="restart", apply_note="日志句柄在启动时创建，改后需重启。"),
    "LOG_LEVEL": F("日志级别", "DEBUG / INFO / WARNING / ERROR / CRITICAL；启动时读取。",
                   control="select", options=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
                   apply="restart", apply_note="日志级别在启动时设置一次，改后需重启。"),

    # 启动前自检
    "PREFLIGHT_STRICT": F("自检严格模式", "关闭时自检的 WARN 只告警；开启后 WARN 升级为 FAIL，"
                                     "客户区/DPI 读不到、预热偏慢等也会拒绝启动。",
                          risk={"level": "medium",
                                "text": "非 Windows 或游戏未启动时无法读取窗口/DPI，开启后会被拦，"
                                        "确认环境后再开。"},
                          apply="restart",
                          apply_note="启动自检在进程启动阶段读一次，改后需重启。"),

    # HP/MP
    "HP_BAR_REGION": F("HP 条区域", "基准分辨率下的 HP 条 ROI（x / y / 宽 / 高），其他分辨率按比例缩放。",
                       control="region",
                       risk={"level": "medium", "text": "坐标偏了会误判满血或 0%，导致不补药或狂按。"}),
    "MP_BAR_REGION": F("MP 条区域", "基准分辨率下的 MP 条 ROI（x / y / 宽 / 高），其他分辨率按比例缩放。",
                       control="region",
                       risk={"level": "medium", "text": "坐标偏了会误判满蓝或 0%，导致不补蓝或狂按。"}),
    "BAR_BASE_SIZE": F("坐标基准分辨率", "HP/MP 坐标基于此客户区尺寸，其他分辨率自动按比例缩放。",
                       control="size", min=320, max=3840, step=1, unit="px"),
    "HP_THRESHOLD": F("补血阈值", "HP 百分比低于该值时按补血键。",
                      min=0, max=1, step=0.01,
                      risk={"level": "medium", "text": "阈值过低容易来不及补血。"}),
    "MP_THRESHOLD": F("补蓝阈值", "MP 百分比低于该值时按补蓝键。",
                      min=0, max=1, step=0.01),
    "HEAL_COOLDOWN": F("补药冷却", "两次补药动作之间的最小间隔。",
                       min=0, max=5, step=0.01, unit="秒"),
    "POTION_MIN_VALID": F("有效读数下限", "HP/MP 读数低于该值视为 UI 无效/角色死亡，不狂按补药。",
                          min=0, max=0.5, step=0.001),
}


# ── 解析 src/config.py ──────────────────────────────────────────────────
def _strip_emoji(text: str) -> str:
    return text.replace("⚠️", "注意：").replace("⚠", "注意：").strip()


def parse_config():
    source = CONFIG_PATH.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source)

    comments = {}
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            comments[tok.start[0]] = (tok.start[1], tok.string)

    headers = []
    for idx, text in enumerate(lines, start=1):
        m = re.match(r"^#\s*-{3,}\s*(.+?)\s*-{3,}\s*$", text)
        if m:
            headers.append((idx, m.group(1).strip()))

    def group_of(lineno):
        name = None
        for line_no, title in headers:
            if line_no < lineno:
                name = title
            else:
                break
        return name

    def leading_block(lineno):
        """同一字段上方紧邻的注释块（遇到分节标题即停止）。"""
        block = []
        idx = lineno - 2
        while idx >= 0:
            text = lines[idx].strip()
            if not text:
                if block:
                    break
                idx -= 1
                continue
            if text.startswith("#"):
                content = text.lstrip("#").strip()
                if re.match(r"^-{3,}", content):
                    break
                block.insert(0, _strip_emoji(content))
                idx -= 1
                continue
            break
        return "\n".join(block).strip()

    out = []
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.targets[0], ast.Name):
            continue
        name = node.targets[0].id
        if name.startswith("_"):
            continue
        try:
            value = ast.literal_eval(node.value)
        except Exception:                                        # noqa: BLE001
            continue
        inline = ""
        if node.end_lineno in comments:
            col, text = comments[node.end_lineno]
            if col >= (node.end_col_offset or 0):
                inline = _strip_emoji(re.sub(r"^#\s*", "", text))
        out.append({
            "key": name,
            "type": type(value).__name__,
            "default": _jsonable(value),
            "raw": repr(value),
            "group": group_of(node.lineno),
            "line": node.lineno,
            "inline": inline,
            "block": leading_block(node.lineno),
        })
    return out


def _jsonable(value):
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    return value


# ── 扫描引用：判断生效方式 ──────────────────────────────────────────────
def scan_refs(config_names):
    refs = {name: [] for name in config_names}
    for path in sorted(SRC_DIR.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        stack = []

        class Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):                    # noqa: N802
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, node):                       # noqa: N802
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            def visit_ImportFrom(self, node):                     # noqa: N802
                if node.module in (".config", "src.config", "config"):
                    for alias in node.names:
                        if alias.name in refs:
                            refs[alias.name].append({
                                "file": path.name, "line": node.lineno,
                                "func": stack[-1] if stack else "", "kind": "import",
                            })
                self.generic_visit(node)

            def visit_Attribute(self, node):                      # noqa: N802
                if isinstance(node.value, ast.Name) and node.value.id in ("cfg", "config"):
                    if node.attr in refs and path.name != "config.py":
                        refs[node.attr].append({
                            "file": path.name, "line": node.lineno,
                            "func": stack[-1] if stack else "", "kind": "attr",
                        })
                self.generic_visit(node)

        Visitor().visit(tree)
    return refs


def classify_apply(entry, refs, meta):
    if "apply" in meta:
        return meta["apply"], meta.get("apply_note", "启动阶段读取，改后需重启。")
    items = refs.get(entry["key"], [])
    if not items:
        return "unused", "当前代码未引用该常量。"
    attrs = [r for r in items if r["kind"] == "attr"]
    imports = [r for r in items if r["kind"] == "import"]
    if attrs and imports:
        return "restart", (
            "同时存在两种读取方式：部分调用点用 cfg.X 实时读取，"
            "部分模块在导入时绑定；要完全生效仍需重启进程。")
    if attrs:
        if any(r["func"] and r["func"] not in INIT_FUNCS for r in attrs):
            return "hot", "所有引用都通过 cfg.X 在调用时读取，更新配置值后可在运行中生效。"
        return "restart", "只在启动/初始化阶段通过 cfg.X 读取一次，改后需重启进程。"
    return "restart", "代码在模块导入时绑定该常量，修改后需重启进程。"


def scan_key_options():
    source = (SRC_DIR / "keyboard_backend.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id == "_SCAN_CODES":
            keys = [k.value for k in node.value.keys if isinstance(k, ast.Constant)]
            return keys
    raise RuntimeError("未找到 keyboard_backend._SCAN_CODES")


def build_schema():
    entries = parse_config()
    names = [e["key"] for e in entries]
    missing = [n for n in names if n not in FIELDS]
    extra = [n for n in FIELDS if n not in names]
    if missing:
        raise SystemExit(f"字段语义表缺少以下配置项（请补充描述）：{missing}")
    if extra:
        raise SystemExit(f"字段语义表包含 config.py 中不存在的键：{extra}")

    refs = scan_refs(set(names))
    key_options = scan_key_options()

    fields = []
    for entry in entries:
        meta = FIELDS[entry["key"]]
        group = GROUP_MAP.get(entry["group"], {"title": entry["group"] or "未分组",
                                               "feature": "model", "desc": ""})
        apply_mode, apply_note = classify_apply(entry, refs, meta)
        locked = "lock" in meta
        control = meta.get("control")
        if locked:
            control = "readonly"
        elif not control:
            if entry["type"] == "bool":
                control = "switch"
            elif entry["type"] in ("int", "float"):
                control = "number"
            elif entry["type"] == "str":
                control = "text"
            else:
                control = "readonly"
        if meta.get("options") and control not in ("select", "key"):
            control = "select"
        if control in ("key", "select") and not meta.get("options"):
            meta = dict(meta, options=key_options if control == "key" else [])
        if control == "bufflist" and not meta.get("options"):
            meta = dict(meta, options=key_options)
        if control in ("number", "range", "size") and meta.get("min") is None:
            raise SystemExit(f"{entry['key']} 是数值控件但缺少 min/max 范围标注")
        if locked and control not in ("readonly",):
            control = "readonly"

        feature = meta.get("feature") or group["feature"]
        desc = meta.get("desc") or entry["inline"] or entry["block"]
        ref_list = refs.get(entry["key"], [])
        ref_short = [f'{r["file"]}:{r["line"]}' for r in ref_list[:4]]
        fields.append({
            "key": entry["key"],
            "label": meta.get("label") or entry["key"],
            "type": entry["type"],
            "default": entry["default"],
            "group": entry["group"],
            "groupTitle": group["title"],
            "feature": feature,
            "featureName": next((f["name"] for f in FEATURES if f["id"] == feature), feature),
            "control": control,
            "options": meta.get("options"),
            "min": meta.get("min"),
            "max": meta.get("max"),
            "step": meta.get("step"),
            "unit": meta.get("unit", ""),
            "allowEmpty": bool(meta.get("allowEmpty")),
            "suggestions": meta.get("suggestions"),
            "placeholder": meta.get("placeholder", ""),
            "desc": desc,
            "inline": entry["inline"],
            "locked": locked,
            "lockReason": meta.get("lock", ""),
            "risk": meta.get("risk"),
            "apply": {"mode": apply_mode, "note": apply_note},
            "refs": ref_short,
            "refCount": len(ref_list),
            "line": entry["line"],
        })

    # 校验：键位默认值必须出现在可选项里，避免下拉框显示空白
    for f in fields:
        if f["control"] in ("select", "key") and f["options"]:
            if f["default"] not in f["options"]:
                raise SystemExit(f'{f["key"]} 默认值 {f["default"]!r} 不在可选项 {f["options"]!r} 中')

    for group in GROUPS:
        raw, title, feature, desc, type_id = group
        members = [f for f in fields if f["group"] == raw]
        if not members:
            raise SystemExit(f"分组 {raw!r} 没有解析到字段")

    features = []
    for item in FEATURES:
        members = [f for f in fields if f["feature"] == item["id"]]
        editable = [f for f in members if not f["locked"]]
        rec = dict(item)
        rec["fieldCount"] = len(members)
        rec["editableCount"] = len(editable)
        rec["hotCount"] = len([f for f in members if f["apply"]["mode"] == "hot"])
        features.append(rec)

    groups = []
    for raw, title, feature, desc, type_id in GROUPS:
        members = [f for f in fields if f["group"] == raw]
        groups.append({
            "raw": raw,
            "title": title,
            "desc": desc,
            "feature": feature,
            "type": type_id,
            "fieldCount": len(members),
            "lockedCount": len([f for f in members if f["locked"]]),
            "keys": [f["key"] for f in members],
        })

    schema = {
        "source": "src/config.py",
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "fieldCount": len(fields),
        "lockedCount": len([f for f in fields if f["locked"]]),
        "hotCount": len([f for f in fields if f["apply"]["mode"] == "hot"]),
        "unusedCount": len([f for f in fields if f["apply"]["mode"] == "unused"]),
        "keyOptionSource": "keyboard_backend._SCAN_CODES",
        "keyOptions": key_options,
        "groups": groups,
        "features": features,
        "fields": fields,
        "constraints": [
            "不改 models/best.pt 与类别映射（CLASS_* 字段只读，不参与导出）。",
            "不动按键释放链路（controller.release_all / keyboard_backend atexit）。",
            "控制后端 tools/webui_control_server.py 只监听 127.0.0.1，只暴露 start/stop/status。",
            "本轮只新增网页 UI 与本地控制后端，不修改 src/ 运行时。",
        ],
    }
    return schema


def render_html(schema):
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    payload = json.dumps(schema, ensure_ascii=False, indent=None, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")
    html = template.replace("__SCHEMA_JSON__", payload)
    html = html.replace("__BUILD_TIME__", schema["generatedAt"])
    if "__SCHEMA_JSON__" in html or "__BUILD_TIME__" in html:
        raise SystemExit("模板占位符替换失败")
    OUT_HTML.parent.mkdir(parents=True, exist_ok=True)
    OUT_HTML.write_text(html, encoding="utf-8")
    OUT_JSON.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    schema = build_schema()
    render_html(schema)
    print(f"字段总数: {schema['fieldCount']}（只读 {schema['lockedCount']}，"
          f"可热更新 {schema['hotCount']}，未引用 {schema['unusedCount']}）")
    for g in schema["groups"]:
        print(f"  - {g['title']:<12} {g['fieldCount']:>2} 项"
              f"{'（含只读）' if g['lockedCount'] else ''}")
    print(f"输出: {OUT_HTML.relative_to(ROOT)}")
    print(f"输出: {OUT_JSON.relative_to(ROOT)}")


if __name__ == "__main__":
    sys.exit(main())
