#!/usr/bin/env python3
"""从 src/config.py 生成网页配置面板（字段清单 + 单文件 HTML）。

不修改任何运行时 Python 代码，只做静态解析：
  · 字段名 / 类型 / 默认值 / 所属分组 / 行号：AST 解析 src/config.py；
  · 生效方式：扫描 src/*.py 里 `from .config import X`（导入时绑定）
    与 `cfg.X` / getattr(cfg, ...)（调用时读取）两种引用方式；仓库没有
    热重载入口，两种都按「启动时读取，需重启」展示；
  · 键位下拉选项：解析 keyboard_backend._SCAN_CODES 的键集合；
  · 中文名称/说明/范围/单位/风险：本文件的语义表（不包含默认值，
    默认值一律来自 AST，避免手抄漂移）。

用法：
    python tools/gen_config_webui.py             # 不写 generatedAt，便于验收比对
    python tools/gen_config_webui.py --stamp     # 显式写入生成时间

语义表没登记的键不再让生成器退出，而是降级成 auto 语义（label=键名、
控件按默认值类型推断、范围留空、risk=unknown、rangeNote=未登记，待补）。

输出：
    webui/config_schema.json   机器可读字段清单
    webui/config_panel.html    单文件离线面板（中文）
"""

from __future__ import annotations

import argparse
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

# 分节标题：`# ----- 标题 -----` 与 `# ===== 标题 =====` 两种写法都算。
# 当前 config.py 里两种混用，只认 `-----` 会把「离线标定」后面的 52 个键
# 全吞进同一组。
SECTION_RE = re.compile(
    r"^#\s*(?:-{3,}|={3,})\s*(.+?)\s*(?:-{3,}|={3,})\s*$")

INIT_FUNCS = {"init", "__init__", "_setup_logging", "main"}

# ── 分组展示信息（键 = config.py 里的分节标题原文）─────────────────────
# 每组的属性只用于图鉴色卡，不影响任何字段语义。
# 36 个非空分节：键与 src/config.py 的标题原文完全一致（`-----` 与 `=====` 都算）。
# 解析器不认识的标题会退化成“未登记分组”，这里必须逐条列全，验收会核对数量。
GROUPS = [
    ("YOLO 模型配置", "识别模型", "model",
     "模型文件、置信度、推理尺寸与设备；决定「看见什么」。", "electric"),
    ("YOLO 类别", "类别映射", "model",
     "当前模型的类名/类别 ID 映射（默认 best.onnx 中文模型），只读保护，不参与导出。", "psychic"),
    ("动作键位 / 冷却 / 时序（第五阶段统一收拢）", "动作键位与时序", "keys",
     "移动/跳跃/攻击/喝药/拾取/抓梯/下跳的键位与冷却；键位必须按国服设置对表。", "fighting"),
    ("战斗/移动", "战斗与移动", "combat",
     "攻击/停止半径、同层判断、目标迟滞、跳跃接近与攻击节奏。", "fire"),
    ("拟人化（按键保持 / 攻击跳跃冷却抖动）", "拟人化", "humanize",
     "按键保持时长、冷却随机抖动与分布，降低机械感。", "normal"),
    ("无怪巡逻", "巡逻与爬梯", "patrol",
     "视野无怪时左右巡逻，并按概率走向梯子尝试换层。", "grass"),
    ("同目标超时 / 卡死脱困", "脱困与黑名单", "escape",
     "同一目标打太久或想走走不动时临时拉黑并跳跃脱困。", "ghost"),
    ("路人/抢图保护（第二阶段）", "路人保护", "crowd",
     "检测到其他玩家时暂停/避让/响铃；默认开启，动作可配。", "steel"),
    ("异常监控（第二阶段）", "异常监控", "anomaly",
     "画面卡住、截图失败、推理异常、血蓝读数无效时的告警与停机。", "poison"),
    ("输入后端（第二阶段 + main 的 Interception 后端）", "输入后端", "backend",
     "Interception 驱动注入或 SendInput 回退；启动时创建，改后需重启。", "steel"),
    ("怪物血条 CV 检测（第三阶段）", "怪物血条", "monster_hp",
     "对怪物框做局部 ROI 的血条检测；HSV 与偏移需真机标定。", "water"),
    ("平台/满怪换台（第三阶段）", "满怪换台", "mobswitch",
     "本平台活怪过多时换台；平台用屏幕空间平台带近似。", "ground"),
    ("小地图主角标记与分层基准（第四阶段）", "小地图与分层", "minimap",
     "小地图黄点定位与层基准；ROI/HSV 需真机标定。", "ice"),
    ("打不动拉黑（第三阶段）", "打不动拉黑", "nodamage",
     "锁定后长时间不掉血就临时拉黑，避免卡在无敌/高防目标。", "ghost"),
    ("Buff/拾取门控（第五阶段）", "Buff/拾取门控", "gate",
     "只有踩稳平台且不在爬梯/换台/暂停时才补 Buff 与拾取。", "fairy"),
    ("平台拓扑与换台路径（第五阶段）", "平台拓扑", "topology",
     "内联拓扑或 JSON 路径；拓扑字段见 src/map_topology.py。", "dragon"),
    ("卡死看门狗（第五阶段）", "卡死看门狗", "watchdog",
     "小地图黄点长时间无位移或爬梯连续失败时脱困/暂停。", "fighting"),
    ("离线标定（第五阶段）", "离线标定", "calib",
     "没有真实怪物框时，用画面中心相对区域做离线标定示意。", "normal"),
    ("外部高优接管（第六阶段）", "外部接管", "override",
     "测谎/人工接管时立即抬键冻结挂机；来源可切换。", "psychic"),
    ("半自动拓扑录制（第六阶段）", "拓扑录制", "record",
     "按 F2 录制下跳点，退出时导出；下跳宽度可调。", "ground"),
    ("拟人化抖动（第六阶段）", "拟人化抖动", "humanize",
     "对称比例抖动、前摇与巡逻折返停顿；0=关闭。", "normal"),
    ("换层后的落地缓冲（第六阶段）", "落地缓冲", "patrol",
     "爬梯换层完成后先站稳再攻击，避免落地瞬间误判。", "grass"),
    ("抢图升级（第六阶段）", "抢图升级", "crowd",
     "抢图持续或连续触发达到阈值后升级告警/停机。", "steel"),
    ("换线 / 回城（第七阶段）", "换线与回城", "channel",
     "默认关闭的安全动作序列；键位为空会中止整条序列。", "dragon"),
    ("外置配置 / 多图拓扑（第七阶段）", "外置配置与多图", "custom",
     "config_custom.yaml 与多图拓扑目录；严格模式可拒绝启动。", "ice"),
    ("真机联调诊断（第七阶段）", "联调诊断", "diagnose",
     "--diagnose 日志刷新间隔等联调参数。", "poison"),
    ("过图自动识图与热切拓扑（第八阶段）", "过图识图", "autoswitch",
     "过图后用小地图指纹匹配并热切拓扑；阈值需真机标定。", "psychic"),
    ("玩家本体识别/跟踪", "本体识别", "player",
     "多个 Player 中用画面锚点 + 上一帧位置选出「我」。", "water"),
    ("玩家丢失状态机（P0-1）", "玩家丢失", "playerlost",
     "漏检沿用、低阈值局部重试、判 lost 后抬键暂停。", "flying"),
    ("推理/显示", "推理与显示", "runtime",
     "推理间隔、主循环帧率、调试输出、预览窗与日志。", "ice"),
    ("调试 HUD / 实机标定（第四阶段）", "调试 HUD", "debughud",
     "预览窗绘制 ROI/HP/平台/小地图点，以及调试图保存。", "normal"),
    ("HP/MP条位置（基于 1366x768；其他分辨率会按比例缩放）", "血蓝条与补药", "potion",
     "血/蓝条 ROI、缩放基准、补药阈值、冷却与无效读数保护。", "poison"),
    ("1) 职业位移赶路技（二段跳/瞬移）", "位移赶路技", "dash",
     "二段跳/瞬移赶路；默认关闭，开启前必须真机核对键位。", "flying"),
    ("2) 掉线/回登录界面守护", "登录界面守护", "login_guard",
     "检测到登录界面就暂停或退出；默认关闭。", "water"),
    ("启动前自检（实机灰度前加固）", "启动自检", "preflight",
     "启动前的模型/窗口/DPI/按键后端/依赖自检，以及是否把告警升级为拒绝启动。", "steel"),
    ("3) 无药 / 持续低血兜底", "无药低血兜底", "lowhp",
     "补药后仍低血时回城或停机；默认关闭。", "poison"),
]

GROUP_MAP = {raw: {"title": title, "feature": feature, "desc": desc, "type": type_id}
             for raw, title, feature, desc, type_id in GROUPS}

# ── 功能模块（用于覆盖报告；没有配置项的模块也列出来）──────────────────
FEATURES = [
    {"id": "model", "name": "YOLO 识别", "kind": "config",
     "note": "可调参数 + 只读类别映射。模型与类别映射本轮不改。"},
    {"id": "capture", "name": "抓帧与窗口", "kind": "partial",
     "note": "仅窗口标题可配；截图方式与预览窗位置写死在 main.py。"},
    {"id": "backend", "name": "输入后端", "kind": "config",
     "note": "Interception / SendInput 选择、DLL 目录与自定义驱动名。"},
    {"id": "keys", "name": "动作键位", "kind": "config",
     "note": "移动/跳跃/攻击/喝药/拾取/抓梯/下跳键位；默认值有占位项，需按国服改。"},
    {"id": "combat", "name": "战斗与移动", "kind": "config",
     "note": "攻击/停止半径、同层与高差、跳跃接近、攻击间隔。"},
    {"id": "groupatk", "name": "群攻与单攻", "kind": "config",
     "note": "按周边怪数选键，半径按角色中心统计。"},
    {"id": "buff", "name": "Buff 技能", "kind": "config",
     "note": "可增删的键位 + 冷却表，默认 5/6 为占位键。"},
    {"id": "pickup", "name": "拾取", "kind": "config",
     "note": "拾取键、最小间隔、攻击间隙条件。"},
    {"id": "humanize", "name": "拟人化", "kind": "config",
     "note": "按键保持、冷却抖动、比例抖动与前摇。"},
    {"id": "patrol", "name": "巡逻与爬梯（导航）", "kind": "config",
     "note": "画面内左右巡逻 + 按概率抓梯 + 换层落地缓冲。"},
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
    {"id": "crowd", "name": "路人/抢图保护", "kind": "config",
     "note": "检测到其他玩家时暂停/避让/响铃，并可按次数或时长升级。"},
    {"id": "anomaly", "name": "异常监控", "kind": "config",
     "note": "画面卡住、截图失败、推理异常与血蓝读数无效的告警/停机。"},
    {"id": "monster_hp", "name": "怪物血条", "kind": "config",
     "note": "对已检出怪物框做局部 ROI 的血条比例检测，需真机标定 HSV。"},
    {"id": "mobswitch", "name": "满怪换台", "kind": "config",
     "note": "本平台活怪过多时换台；平台用屏幕空间平台带近似。"},
    {"id": "minimap", "name": "小地图与分层", "kind": "config",
     "note": "小地图黄点定位、静态 UI 拉黑与层基准来源。"},
    {"id": "nodamage", "name": "打不动拉黑", "kind": "config",
     "note": "锁定后长时间不掉血就临时拉黑。"},
    {"id": "gate", "name": "Buff/拾取门控", "kind": "config",
     "note": "只在踩稳平台且不在爬梯/换台/暂停时补 Buff 与拾取。"},
    {"id": "topology", "name": "平台拓扑", "kind": "config",
     "note": "内联拓扑或 JSON 路径，以及边界防掉台与单段超时。"},
    {"id": "watchdog", "name": "卡死看门狗", "kind": "config",
     "note": "小地图黄点无位移或爬梯连续失败时脱困/暂停。"},
    {"id": "calib", "name": "离线标定", "kind": "config",
     "note": "没有真实怪物框时用画面中心相对区域做示意。"},
    {"id": "override", "name": "外部接管", "kind": "config",
     "note": "测谎/人工接管时抬键冻结挂机；file/http/tcp/shared/pipeline 来源。"},
    {"id": "record", "name": "拓扑录制", "kind": "config",
     "note": "按 F2 录制下跳点，退出时导出。"},
    {"id": "channel", "name": "换线/回城", "kind": "config",
     "note": "默认关闭的安全动作序列；键位为空会中止整条序列。"},
    {"id": "custom", "name": "外置配置与多图", "kind": "config",
     "note": "config_custom.yaml 与多图拓扑目录；严格模式可拒绝启动。"},
    {"id": "diagnose", "name": "联调诊断", "kind": "config",
     "note": "--diagnose 日志刷新间隔。"},
    {"id": "autoswitch", "name": "过图识图", "kind": "config",
     "note": "过图后用小地图指纹匹配并热切拓扑。"},
    {"id": "playerlost", "name": "玩家丢失", "kind": "config",
     "note": "漏检沿用、低阈值局部重试、判 lost 后抬键暂停。"},
    {"id": "debughud", "name": "调试 HUD", "kind": "config",
     "note": "预览窗绘制 ROI/HP/平台/小地图点，以及调试图保存。"},
    {"id": "dash", "name": "位移赶路技", "kind": "config",
     "note": "二段跳/瞬移赶路；默认关闭，开启前必须真机核对键位。"},
    {"id": "login_guard", "name": "登录界面守护", "kind": "config",
     "note": "检测到登录界面就暂停或退出；默认关闭。"},
    {"id": "preflight", "name": "启动自检", "kind": "config",
     "note": "启动前自检的严格模式开关。"},
    {"id": "lowhp", "name": "无药低血兜底", "kind": "config",
     "note": "补药后仍低血时回城或停机；默认关闭。"},
]

# ── 字段语义表：只写名称/说明/控件/范围，默认值不在这里 ─────────────────
# 全局热键（MAP_HOTKEY_*）由 main._install_stop_hotkey 用 pynput 监听：
# getattr(pynput.keyboard.Key, 配置值) 取不到就直接跳过绑定，既不报错也不生效。
# pynput 的 Key 只有功能键/方向键等命名键（f1~f12、esc、enter、space…），
# 字母/数字是 KeyCode 而不是 Key 属性，所以这里只放真正能被绑定的子集，
# 避免面板给出一选就静默失效的键名。
HOTKEY_OPTIONS = [
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
    "esc", "enter", "space", "tab", "backspace", "delete", "insert",
    "home", "end", "left", "right", "up", "down", "ctrl", "alt", "shift",
]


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
                           lock="类别映射与当前模型绑定，本轮约束禁止修改。"),
    "CLASS_MONSTER_NAMES": F("怪物类名列表（遗留）", "旧版兜底类名集合；当前通配规则只看 PLAYER/OTHER/IGNORED/LADDER 类名，"
                                                "其余框一律算怪物，本键不再参与 ID 解析。",
                             lock="类别映射与当前模型绑定，本轮约束禁止修改。"),
    "CLASS_LADDER_NAME": F("梯子类名", "梯子单独识别，用于巡逻换层，不会进入怪物列表。",
                           lock="类别映射与当前模型绑定，本轮约束禁止修改。"),
    "CLASS_PLAYER": F("玩家兜底 ID", "模型 names 缺失时使用的玩家类别 ID。",
                      lock="类别映射与当前模型绑定，本轮约束禁止修改。"),
    "CLASS_MONSTER": F("怪物兜底 ID 列表", "模型 names 缺失时使用的怪物类别 ID 集合。",
                       lock="类别映射与当前模型绑定，本轮约束禁止修改。"),
    "CLASS_LADDER": F("梯子兜底 ID", "模型 names 缺失时使用的梯子类别 ID。",
                      lock="类别映射与当前模型绑定，本轮约束禁止修改。"),
    # 通用类别映射（第一步）：列表型值本面板不编辑（text 控件只收单行字符串，
    # 硬塞会把列表写成字符串），统一按只读展示，真实修改走 config_custom.yaml。
    "PLAYER_CLASS_NAMES": F(
        "主角类名集合",
        "模型里代表自己角色的类名；左右朝向拆成多类（Player_L / Player_R）时全部写上，"
        "两个 ID 都会并进 players。留空则按模型元数据与内置别名推断。"
        "列表值请写 config_custom.yaml。",
        control="readonly",
        risk={"level": "high", "text": "填错会选不到本体或把路人当自己，触发抬键暂停。"}),
    "OTHER_PLAYER_CLASS_NAMES": F(
        "路人类名集合",
        "只代表其他玩家的类名；为空时路人保护退回「players 里除自己之外的数量」的旧语义。"
        "列表值请写 config_custom.yaml。",
        control="readonly",
        risk={"level": "medium", "text": "漏填会让路人被当成同模型主角，抢图判定失效。"}),
    "IGNORED_CLASS_NAMES": F(
        "忽略类名集合",
        "宠物、掉落物、地形装饰等负样本类名：既不进 players 也不进 monsters。"
        "列表值请写 config_custom.yaml。",
        control="readonly",
        risk={"level": "medium", "text": "需要忽略的类不填，会被通配当成怪物去攻击。"}),
    "MONSTER_CLASS_NAMES": F(
        "怪物类名",
        "默认 \"*\"：除主角/路人/忽略/梯子外的框全部算怪物；也可以填具体类名列表，"
        "只取列表内的。YAML 里写 \"*\" 或 [类名, ...] 都有效。",
        control="readonly",
        risk={"level": "high", "text": "通配时地面/装饰类也会算怪；必要时把地形类加进 IGNORED_CLASS_NAMES。"}),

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
                                     feature="groupatk", min=1, max=20, step=1, unit="只"),
    "GROUP_ATTACK_RADIUS": F("周边统计半径", "「周边」按角色中心统计，不是全屏怪数。",
                              feature="groupatk", min=0, max=1000, step=1, unit="px"),

    # Buff
    "BUFF_SKILLS": F("Buff 技能表", "每项包含按键与冷却秒数；重复按键只保留第一条，每帧最多补一个 Buff。",
                     control="bufflist", feature="buff",
                     risk={"level": "medium", "text": "默认 5/6 是占位键，未改成实际 Buff 键会空放。"}),

    # 拾取
    "KEY_PICKUP": F("拾取键", "游戏内的拾取/捡物键。", control="key", feature="keys"),
    "PICKUP_INTERVAL": F("拾取最小间隔", "两次拾取之间的最小间隔，避免一路狂按。",
                         feature="pickup", min=0.2, max=10, step=0.01, unit="秒"),
    "PICKUP_ATTACK_GAP": F("拾取攻击间隙", "只在攻击冷却剩余 ≥ 该值的间隙拾取，避免打断攻击。",
                           feature="pickup", min=0, max=2, step=0.01, unit="秒"),

    # 拟人化
    "HUMANIZE_ENABLED": F("拟人化总开关", "关闭后按键保持固定为下限，且攻击/跳跃不再叠加随机冷却。"),
    "KEY_HOLD_SEC": F("按键保持时长", "一次按键从按下到松开的随机范围；非阻塞实现，到点由主循环收尾。",
                      control="range", min=0, max=1, step=0.005, unit="秒"),
    "JITTER_DISTRIBUTION": F("抖动分布", "uniform=均匀分布；normal=正态分布（截断在 0~抖动上限）。",
                             control="select", options=["uniform", "normal"]),
    "ATTACK_COOLDOWN_JITTER": F("攻击冷却抖动（遗留）", "早期实现的额外冷却抖动；当前攻击间隔抖动改由 "
                                                      "ATTACK_INTERVAL_JITTER_RATIO 控制，本键不再被读取。",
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
                         feature="patrol", min=0, max=1, step=0.01),
    "LADDER_COOLDOWN": F("抓梯冷却", "两次抓梯尝试之间的冷却。",
                         feature="patrol", min=0, max=60, step=0.1, unit="秒"),
    "LADDER_APPROACH_TOLERANCE": F("抓梯水平容差", "离梯子水平距离在此范围内才按抓梯键。",
                                   feature="patrol", min=0, max=400, step=1, unit="px"),
    "LADDER_APPROACH_TIMEOUT": F("走向梯子超时", "走向梯子的最长时间，超时就放弃本次换层。",
                                 feature="patrol", min=0, max=30, step=0.1, unit="秒"),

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
                            feature="downjump", min=0, max=1, step=0.01, unit="秒"),
    "DOWN_JUMP_TOTAL_SEC": F("下跳总时长", "整个下跳时序的总时长，下键保持到此时刻。",
                             feature="downjump", min=0, max=3, step=0.01, unit="秒"),
    "DOWN_JUMP_TIMEOUT": F("下跳超时保护", "超过该时间仍未完成就松键并退避，避免一直按着下键。",
                           feature="downjump", min=0, max=5, step=0.01, unit="秒"),
    "DOWN_JUMP_COOLDOWN": F("下跳冷却", "两次下跳之间的最小间隔。",
                            feature="downjump", min=0, max=10, step=0.01, unit="秒"),
    "DOWN_JUMP_BACKOFF": F("下跳失败退避", "下跳失败/超时后的额外冷却。",
                           feature="downjump", min=0, max=10, step=0.01, unit="秒"),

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


# ── P2 语义补全 ────────────────────────────────────────────────────────
# S：能从 src/custom_config.py 的 _SPEC 机械推导的条目。范围一律收窄成
#    _SPEC 的真子集（不取等覆盖），既保留校验上限，又避免把内部校验值
#    原样当成 UI 推荐范围。
# U：推不出范围的条目。明确标 risk=unknown，并用 rangeNote 写清为什么
#    推不出（结构体、真机标定值、路径/键名、预留项等），禁止编造范围。
def S(label, desc, **kw):
    return {"label": label, "desc": desc, "source": "spec", **kw}


def U(label, desc, range_note, **kw):
    meta = {
        "label": label,
        "desc": desc,
        "source": "table",
        "rangeNote": range_note,
        "risk": {"level": "unknown", "text": "范围未登记，改动前请先真机验证。"},
    }
    meta.update(kw)
    return meta


FIELDS.update({
    # 动作键位 / 冷却 / 时序：键位本身在旧表里已登记，这里只补按键名的间接引用。

    # 路人/抢图保护（第二阶段）
    "CROWD_GUARD_ENABLED": S("路人保护开关", "检测到其他玩家时触发保护；关闭后完全不判定也不按键。"),
    "CROWD_TRIGGER_SEC": S("触发持续时间", "其他 Player 连续出现超过该时长才触发保护。",
                           min=0.5, max=300, step=0.1, unit="秒"),
    "CROWD_CLEAR_SEC": S("解除持续时间", "其他 Player 消失持续该时长才解除保护。",
                         min=0.2, max=120, step=0.1, unit="秒"),
    "CROWD_PRESENCE_GRACE_SEC": U(
        "漏检宽限", "两次检测间隔小于该值不算「离开」，用来扛 YOLO 漏帧。",
        "_SPEC 未登记；该值取决于推理频率与画面抖动，代码没有范围校验，需真机标定。",
        step=0.01, unit="秒"),
    "CROWD_MIN_PLAYERS": U(
        "触发人数下限", "同帧其他 Player 数达到该值才算「有路人」。",
        "_SPEC 未登记；与地图拥挤程度相关，代码不做上限校验。",
        step=1, unit="人"),
    "CROWD_ACTION": S("保护动作", "pause=暂停打怪原地待机；avoid=暂停并向远离路人方向走；alert=只响铃继续打怪。",
                      control="select", options=["pause", "avoid", "alert"]),
    "CROWD_BEEP_ENABLED": S("保护响铃", "保护期间是否声音提醒；Windows 用 winsound，其它平台终端响铃。"),
    "CROWD_BEEP_INTERVAL": U(
        "响铃间隔", "保护期间重复响铃的间隔。",
        "_SPEC 未登记；响铃频率是体验参数，代码不校验上下限。",
        step=0.1, unit="秒"),
    "CROWD_AVOID_MIN_DX": U(
        "避让水平差阈值", "避让时与路人水平差小于该值就按画面空间选方向。",
        "_SPEC 未登记；与角色/怪物框宽度相关，需按分辨率标定。",
        step=1, unit="px"),

    # 异常监控（第二阶段）
    "ANOMALY_ENABLED": S("异常监控开关", "关闭后画面卡住/截图失败/推理异常都不再告警与停机。"),
    "HP_MP_INVALID_THRESHOLD": U(
        "血蓝无效阈值", "HP 与 MP 同时低于该值才视为读数无效，避免单条血条正常时误判。",
        "_SPEC 未登记；与血条检测下限耦合，需真机标定。",
        step=0.001),
    "HP_MP_INVALID_SEC": U(
        "无效持续时长", "连续无效超过该秒数报警（疑似死亡/血条 UI 失效）。",
        "_SPEC 未登记；取决于补药与读条节奏，代码不做范围校验。",
        step=0.1, unit="秒"),
    "SCREEN_STUCK_SEC": S("画面卡住时长", "画面长时间无变化报警（卡死/掉线/读图）。",
                          min=2, max=600, step=0.5, unit="秒"),
    "SCREEN_DIFF_THRESHOLD": S("画面差异阈值", "16x9 灰度签名的平均绝对差阈值（0~255，越小越敏感）。",
                               min=0, max=64, step=0.1),
    "CAPTURE_FAIL_ALERT_COUNT": U(
        "截图失败报警帧数", "连续截图失败多少帧报警。",
        "_SPEC 未登记；与抓帧帧率相关，代码不做范围校验。",
        step=1, unit="帧"),
    "CAPTURE_FAIL_STOP_COUNT": U(
        "截图失败停机帧数", "连续截图失败多少帧安全停止；必须大于报警帧数。",
        "_SPEC 未登记；与抓帧帧率相关，代码不做范围校验。",
        step=1, unit="帧"),
    "INFER_ERROR_ALERT_COUNT": U(
        "推理异常报警帧数", "连续推理异常多少帧报警。",
        "_SPEC 未登记；与推理频率相关，代码不做范围校验。",
        step=1, unit="帧"),
    "ANOMALY_BEEP_ENABLED": S("异常响铃", "异常是否声音提醒。"),
    "ANOMALY_BEEP_INTERVAL": U(
        "异常响铃间隔", "异常提醒的响铃最小间隔。",
        "_SPEC 未登记；响铃频率是体验参数，代码不校验上下限。",
        step=0.1, unit="秒"),
    "STOP_ON_ANOMALY": S("异常直接停机", "False=抬键并暂停、恢复后继续；True=直接安全退出。",
                          risk={"level": "high", "text": "直接停机会中断挂机，确认退出链路后再开。"}),

    # 输入后端
    "INPUT_DRIVER": U(
        "输入驱动名（未接线）",
        "auto=交给 keyboard_backend；自定义驱动只能由自检/扩展通过 "
        "key_driver.register_driver() 注册后用 GameController(driver=...) 注入。"
        "生产主循环不读取本键，实际后端由 INPUT_BACKEND 决定。",
        "_SPEC 未登记；当前代码未读取该常量，填任何值都不会改变生产按键路径。",
        control="text", allowEmpty=True),

    # 怪物血条 CV 检测（第三阶段）
    "MONSTER_HP_ENABLED": S("血条检测开关", "只对已检出的怪物框做局部 ROI，不扫全屏。"),
    "MONSTER_HP_OFFSET_Y": U(
        "血条 ROI 上偏移", "怪物框顶边再往上多少像素作为 ROI 底边。",
        "_SPEC 未登记；与分辨率/角色缩放相关，需真机标定。",
        step=1, unit="px"),
    "MONSTER_HP_HEIGHT": U(
        "血条 ROI 高度", "ROI 高度（像素）。",
        "_SPEC 未登记；与血条实际像素高度相关，需真机标定。",
        step=1, unit="px"),
    "MONSTER_HP_EXPAND_X": U(
        "血条 ROI 横向外扩", "ROI 左右各扩多少像素。",
        "_SPEC 未登记；与怪物框宽度相关，需真机标定。",
        step=1, unit="px"),
    "MONSTER_HP_HSV_LOW": U(
        "血条 HSV 下限", "血条主色 HSV 下限（OpenCV H:0~179）。",
        "_SPEC 未登记；HSV 区间必须按客户端画质/皮肤真机取色，不能凭默认值推断。",
        control="readonly"),
    "MONSTER_HP_HSV_HIGH": U(
        "血条 HSV 上限", "血条主色 HSV 上限（OpenCV H:0~179）。",
        "_SPEC 未登记；HSV 区间必须按客户端画质/皮肤真机取色，不能凭默认值推断。",
        control="readonly"),
    "MONSTER_HP_HSV_LOW2": U(
        "血条第二 HSV 下限", "红色另一侧色环的 HSV 下限，与主区间取并集。",
        "_SPEC 未登记； HSV 区间需真机取色，无法用数值范围表达。",
        control="readonly"),
    "MONSTER_HP_HSV_HIGH2": U(
        "血条第二 HSV 上限", "红色另一侧色环的 HSV 上限，与主区间取并集。",
        "_SPEC 未登记； HSV 区间需真机取色，无法用数值范围表达。",
        control="readonly"),
    "MONSTER_HP_MIN_HEIGHT": U(
        "轮廓高度下限", "轮廓高度下限（像素）。",
        "_SPEC 未登记；与 ROI 高度耦合，需真机标定。",
        step=1, unit="px"),
    "MONSTER_HP_MAX_HEIGHT": U(
        "轮廓高度上限", "轮廓高度上限（太高多半是技能特效）。",
        "_SPEC 未登记；与 ROI 高度耦合，需真机标定。",
        step=1, unit="px"),
    "MONSTER_HP_MIN_ASPECT": U(
        "宽高比下限", "宽/高 下限，剔除伤害数字。",
        "_SPEC 未登记；与血条形状相关，需真机标定。",
        step=0.1),
    "MONSTER_HP_MIN_AREA": U(
        "轮廓最小面积", "轮廓最小面积（像素）。",
        "_SPEC 未登记；与分辨率相关，需真机标定。",
        step=1, unit="px²"),
    "MONSTER_HP_WIDTH_SCALE": U(
        "血条满宽系数", "血条满宽 = ROI 宽 × 该值；占位，需真机标定。",
        "代码不做上限校验，需真机标定；规格表也未登记上限。",
        min=0, max=None, step=0.01),
    "MONSTER_HP_DYING_RATIO": U(
        "将死判定比例", "hp_ratio ≤ 该值判为将死。",
        "_SPEC 未登记；与血条检测误差相关，需真机标定。",
        step=0.001),
    "MONSTER_HP_SMOOTH_FRAMES": U(
        "血条平滑帧数", "血条比例平滑帧数（2~3），防伤害数字短暂遮挡误判。",
        "_SPEC 未登记；代码只按帧数平滑，未校验上下限。",
        step=1, unit="帧"),
    "MONSTER_HP_LOST_DYING_SEC": U(
        "血条消失沿用时长", "低血后血条消失，在该时间窗内仍判将死。",
        "_SPEC 未登记；与推理帧率相关，需真机标定。",
        step=0.05, unit="秒"),
    "MONSTER_TRACK_DIST": U(
        "跨帧匹配距离", "跨帧匹配同一只怪的中心距离（像素）。",
        "_SPEC 未登记；与怪物移动速度/分辨率相关，需真机标定。",
        step=1, unit="px"),
    "MONSTER_TRACK_TTL": U(
        "轨迹保留时长", "目标消失后保留 track 的时长（秒）。",
        "_SPEC 未登记；与推理帧率相关，代码不做范围校验。",
        step=0.1, unit="秒"),

    # 平台/满怪换台（第三阶段）
    "MOB_SWITCH_ENABLED": S("满怪换台开关", "本平台活怪数达到阈值时考虑换台。"),
    "MOB_SWITCH_THRESHOLD": S("满怪阈值", "本平台活怪数达到该值才考虑换台。",
                              min=1, max=20, step=1, unit="只"),
    "MOB_SWITCH_DEBOUNCE_SEC": S("达标保持时长", "达标需连续保持该时长，防单帧闪烁。",
                                 min=0, max=3, step=0.01, unit="秒"),
    "PLATFORM_Y_TOLERANCE": S("本平台脚底 Y 容差", "沿用同层启发式判断是否同一平台。",
                              min=5, max=200, step=1, unit="px"),
    "PLATFORM_X_HALF_WIDTH": U(
        "平台横向半宽", "0=整屏宽；>0=以角色为中心 ±该值（像素）。",
        "_SPEC 未登记；0 是「整屏宽」哨兵值，无法给出统一上下限。",
        step=1, unit="px"),
    "PLATFORM_BAND_PX": S("平台带高度", "屏幕空间平台带高度，用于 platform_id。",
                          min=10, max=300, step=1, unit="px"),
    "PLATFORM_AVOID_SEC": S("原平台避让冷却", "防止在两张平台之间来回乒乓。",
                            min=0, max=300, step=1, unit="秒"),
    "PLATFORM_SWITCH_COOLDOWN_SEC": U(
        "换台全局冷却", "换台后全局冷却，避免新平台满怪立刻再切。",
        "_SPEC 未登记；与地图节奏相关，代码不做范围校验。",
        step=1, unit="秒"),
    "PLATFORM_SWITCH_TIMEOUT": U(
        "换台动作超时", "单次换台动作超时；超时后恢复正常战斗。",
        "_SPEC 未登记；与地图大小/梯子长度相关，需真机标定。",
        step=0.5, unit="秒"),
    "PLATFORM_STEADY_DELTA_PX": U(
        "踩稳位移阈值", "玩家脚底每帧位移小于该值才算「踩稳」。",
        "_SPEC 未登记；与帧率/分辨率相关，需真机标定。",
        step=1, unit="px"),
    "PLATFORM_AIRBORNE_SETTLE_SEC": U(
        "跳跃后稳定时间", "跳跃后需等待的稳定时间。",
        "_SPEC 未登记；与角色跳跃时长相关，需真机标定。",
        step=0.05, unit="秒"),
    "PLATFORM_LADDER_SETTLE_SEC": U(
        "抓梯后禁切台时间", "抓梯后禁止切台的时间。",
        "_SPEC 未登记；与爬梯动画时长相关，需真机标定。",
        step=0.05, unit="秒"),

    # 小地图主角标记与分层基准（第四阶段）
    "MINIMAP_ENABLED": S("小地图识别开关", "关闭后层基准回退到屏幕 Y。"),
    "MINIMAP_ROI": U(
        "小地图 ROI", "小地图面板外框 (x,y,w,h)，相对整帧 0~1。",
        "_SPEC 未登记；必须按客户端分辨率/UI 缩放真机标定，代码不校验结构合法性。",
        control="readonly"),
    "MINIMAP_ROI_INSET": U(
        "小地图 ROI 内缩", "外框内缩 (左,上,右,下)，相对外框自身宽高；上内缩用来剥标题栏。",
        "_SPEC 未登记；四元相对比例，需真机标定，无法用数值区间表达。",
        control="readonly"),
    "MINIMAP_SELF_HSV_LOW": U(
        "主角点 HSV 下限", "主角点主色 HSV 下限（OpenCV H:0~179）。",
        "_SPEC 未登记；国服主角点为黄色，HSV 必须真机取色。",
        control="readonly"),
    "MINIMAP_SELF_HSV_HIGH": U(
        "主角点 HSV 上限", "主角点主色 HSV 上限（OpenCV H:0~179）。",
        "_SPEC 未登记；国服主角点为黄色，HSV 必须真机取色。",
        control="readonly"),
    "MINIMAP_SELF_HSV_LOW2": U(
        "可选第二 HSV 下限", "None=只用主区间；用于色相跨 0/179 两端的标记。",
        "_SPEC 未登记；None 与 HSV 三元组两种形态，无法用单一范围表达。",
        control="readonly"),
    "MINIMAP_SELF_HSV_HIGH2": U(
        "可选第二 HSV 上限", "None=只用主区间；用于色相跨 0/179 两端的标记。",
        "_SPEC 未登记；None 与 HSV 三元组两种形态，无法用单一范围表达。",
        control="readonly"),
    "MINIMAP_MIN_AREA": U(
        "连通域最小面积", "连通域最小面积（像素），滤掉噪点。",
        "_SPEC 未登记；与分辨率/小地图缩放相关，需真机标定。",
        step=1, unit="px²"),
    "MINIMAP_MAX_AREA": U(
        "连通域最大面积", "连通域最大面积，滤掉大片地形色块。",
        "_SPEC 未登记；与分辨率/小地图缩放相关，需真机标定。",
        step=1, unit="px²"),
    "MINIMAP_SMOOTH_FRAMES": U(
        "标记平滑帧数", "标记位置中位数平滑帧数。",
        "_SPEC 未登记；与检测帧率相关，代码不做范围校验。",
        step=1, unit="帧"),
    "MINIMAP_LOST_TOLERANCE_SEC": S("丢失沿用时长", "短暂丢失沿用最后位置的时长；超过才判定失效回退屏幕 Y。",
                                    min=0, max=30, step=0.1, unit="秒"),
    "MINIMAP_MATCH_RADIUS": S("就近匹配半径", "多候选时优先选离上一帧最近的点（ROI 内像素）。",
                              min=1, max=200, step=1, unit="px"),
    "MINIMAP_PREFER_TTL_SEC": S("就近优先有效期", "「就近优先」只看该时间内的上一帧位置。",
                                min=0, max=5, step=0.05, unit="秒"),
    "MINIMAP_STATIC_UI_FRAMES": S("静态 UI 判定帧数", "连续 K 帧几乎不动的候选点判为 UI 并拉黑。",
                                  min=2, max=120, step=1, unit="帧"),
    "MINIMAP_STATIC_UI_TOL_PX": S("静态 UI 位置容差", "判定「不动」的位置容差（ROI 内像素）。",
                                  min=0, max=20, step=0.5, unit="px"),
    "MINIMAP_UI_BLACKLIST_TTL_SEC": S("UI 拉黑有效期", "过期后允许重新识别（角色站桩用）。",
                                      min=0, max=600, step=1, unit="秒"),
    "MINIMAP_LAYER_BAND_PX": S("层带高度", "小地图 my 每多少像素算一层；需真机标定。",
                               min=0.5, max=20, step=0.5, unit="px"),
    "MINIMAP_LAYER_KEY_OFFSET": U(
        "层 key 偏移", "小地图层 key 偏移，避免和屏幕带号（0~几十）撞车。",
        "_SPEC 未登记；只是命名空间偏移，代码不校验取值。",
        step=1),
    "MINIMAP_INTERVAL_SEC": U(
        "标记检测节流", "标记检测节流（秒），10Hz 足够跟层。",
        "_SPEC 未登记；与主循环帧率相关，代码不做范围校验。",
        step=0.01, unit="秒"),
    # P0-5 新增：层基准信任窗口 + 画布存在性校验三阈值（_SPEC 有校验上限，
    # UI 一律收窄成真子集，不取等覆盖）。
    "MINIMAP_TRUST_AGE_SEC": S(
        "层基准信任窗口", "距最近一次真实检出不超过该时长就继续用小地图层；须大于检测节流，否则层基准每帧翻转。",
        min=0, max=5, step=0.05, unit="秒"),
    "MINIMAP_CANVAS_MIN_MEAN": S(
        "画布平均亮度下限", "小地图 ROI 平均灰度低于该值判画布不存在（no_canvas）；0=关闭该判据。",
        min=0, max=128, step=1),
    "MINIMAP_CANVAS_DARK_RATIO": S(
        "画布暗像素占比下限", "灰度低于暗像素阈值（MINIMAP_CANVAS_DARK_LEVEL）的像素占比低于该值判画布不存在；0=关闭该判据。",
        min=0, max=0.5, step=0.01),
    "MINIMAP_CANVAS_DARK_LEVEL": S(
        "暗像素灰度阈值", "灰度低于该值的像素算「暗像素」，参与画布暗像素占比统计。",
        min=0, max=128, step=1),
    "PLATFORM_LAYER_SOURCE": S("层基准来源", "auto=小地图可用就用、失效自动回退屏幕；screen=强制屏幕 Y；"
                                            "minimap=强制只用小地图，不可信时暂停等待（不回退屏幕带号）。",
                               control="select", options=["auto", "screen", "minimap"]),
    # 状态估计消费点（第一步）：默认全关，关闭时 band() 仍走 LayerResolver。
    "POSE_ESTIMATOR_ENABLED": F(
        "姿态估计器", "打开后用 PoseEstimator（Kalman + 短按冲量 + 吸附）替代 LayerResolver 算层基准。",
        risk={"level": "high", "text": "默认关闭；未真机核对前打开可能翻错层，导致走位/换台用错平台。"}),
    "POSE_SNAP_ENABLED": F(
        "拓扑吸附", "允许按拓扑平台/绳梯对估计位置做吸附；仅在姿态估计器打开时生效。",
        risk={"level": "medium", "text": "吸附层错会把角色判到相邻平台。"}),
    "POSE_IMPULSE_ENABLED": F(
        "短按冲量", "把方向短按的冲量并入速度估计；仅在姿态估计器打开时生效。",
        risk={"level": "low", "text": "只影响本帧速度估计，不直接改按键。"}),
    "POSE_VISION_ENABLED": F(
        "视觉弱观测", "接入 YOLO 相机位移弱观测（位置权重恒为 0，仅写诊断量）。",
        risk={"level": "low", "text": "默认关闭；只影响诊断，不改变走位。"}),
    # 主循环定位输出：用 4 状态卡尔曼替换 5 帧中位数；关闭态与改造前一致。
    "POSE_FILTER_ENABLED": F(
        "定位滤波开关",
        "开启后 main 每帧用匀速卡尔曼预测小地图位置，把 5 帧中位数的定位滞后压到一个检出周期内；"
        "关闭时完全回退中位数。",
        risk={"level": "medium", "text": "开启后位置会外推；真机需确认抖动/急停在可接受范围。"}),
    "POSE_FILTER_Q": S(
        "过程噪声 Q", "匀速模型的过程噪声（px²/s³）；越大越信观测，越小越平滑但急停反应慢。",
        min=1, max=1000, step=1, unit="px²/s³"),
    "POSE_FILTER_GATE_SIGMA": S(
        "新息门限", "单帧观测与预测的马氏距离超过该倍数判离群；连续 4 帧后按观测重置。",
        min=0, max=8, step=0.5, unit="σ"),
    "POSE_FILTER_COAST_MAX_SEC": S(
        "无观测外推上限", "超过该时长没有真实检出就停止外推并回退中位数，避免拿旧速度硬撑。",
        min=0, max=3, step=0.05, unit="秒"),
    "POSE_FILTER_OBS_SIGMA": S(
        "观测标准差", "单帧小地图点的观测标准差（px），越大越平滑、越不信单帧检出。",
        min=0.2, max=10, step=0.1, unit="px"),
    "POSE_FILTER_STOP_EPS_PX": S(
        "急停判定位移", "相邻两次真实检出位移不超过该值、且估计器仍有速度时判真停并清速度。",
        min=0, max=10, step=0.1, unit="px"),
    "POSE_FILTER_STOP_MIN_V": S(
        "急停判定速度", "估计速度达到该值才做急停判定；0=关闭急停清速度（会出现一个检出周期的超调）。",
        min=0, max=100, step=0.5, unit="px/s"),
    "POSE_FILTER_JUMP_PX": S(
        "瞬移/重生判定", "相邻两次检出位移达到该值判瞬移/重生，立即按观测重置（1 帧收敛）。",
        min=1, max=200, step=1, unit="px"),

    # 打不动拉黑（第三阶段）
    "TARGET_NO_DAMAGE_SEC": S("无掉血判定时长", "持续锁定超过该时长才检查是否掉血。",
                              min=0.2, max=30, step=0.1, unit="秒"),
    "TARGET_NO_DAMAGE_DROP": U(
        "掉血判定阈值", "hp_ratio 下降小于该值视为「完全没掉血」。",
        "_SPEC 未登记；与血条检测精度相关，需真机标定。",
        step=0.001),
    "TARGET_NO_DAMAGE_BLACKLIST_SEC": U(
        "无掉血拉黑时长", "无掉血拉黑时长。",
        "_SPEC 未登记；与地图刷新/目标密度相关，代码不做范围校验。",
        step=0.5, unit="秒"),

    # Buff/拾取门控（第五阶段）
    "ITEM_REQUIRE_STEADY": S("Buff/拾取需踩稳", "只有踩稳平台、且不在爬梯/换台/暂停期间才补 Buff 与拾取，避免抢键。"),

    # 平台拓扑与换台路径（第五阶段）
    "MAP_TOPOLOGY": U(
        "内联平台拓扑", "内联 dict（调试用）；结构见 src/map_topology.py 与 map_data/topology_example.json。",
        "拓扑是平台/边的嵌套结构，无法用数值区间表达；字段结构见 src/map_topology.py 与 map_data/topology_example.json。",
        control="readonly"),
    "MAP_TOPOLOGY_PATH": U(
        "拓扑 JSON 路径", "独立 JSON 路径；与内联 MAP_TOPOLOGY 二选一，都为空时降级纯分层模式。",
        "_SPEC 未登记；是文件路径，不存在数值范围。",
        control="path", allowEmpty=True),
    "PLATFORM_EDGE_GUARD_ENABLED": S("平台边界防掉台", "小地图有效时按平台边界防掉台。"),
    "PLATFORM_EDGE_MARGIN": U(
        "平台安全边距", "距平台 x_min/x_max 的安全边距（像素）。",
        "_SPEC 未登记；与平台宽度/分辨率相关，需真机标定。",
        step=1, unit="px"),
    "PLATFORM_EDGE_MIN_WIDTH": U(
        "平台最小有效宽度", "平台窄到 2*边距都放不下时不留边距。",
        "_SPEC 未登记；与地图平台尺寸相关，需真机标定。",
        step=1, unit="px"),
    "TOPOLOGY_STEP_TIMEOUT": U(
        "单段路径超时", "单段路径（走到梯子/下跳点）超时（秒）。",
        "_SPEC 未登记；与地图尺寸/角色移速相关，需真机标定。",
        step=0.5, unit="秒"),
    "TOPOLOGY_STEP_RETRY_SEC": U(
        "受阻平台避让时长", "受阻目标平台的暂时避让时长。",
        "_SPEC 未登记；与地图切换节奏相关，代码不做范围校验。",
        step=0.5, unit="秒"),
    "NAV_EDGE_PENALTY_ENABLED": F(
        "失败边惩罚", "规划时把失败过的边按 1/3/7 阶梯加价，避免反复撞同一条走不通的边。",
        risk={"level": "low", "text": "只影响选路偏好；关闭后按边数最短规划。"}),
    "NAV_EDGE_PENALTY_CAP": F(
        "失败边惩罚上限", "惩罚阶梯 2^n-1（1/3/7…）的封顶值；达到上限后不再增加。",
        min=1, max=63, step=2,
        risk={"level": "low", "text": "只影响选路偏好，不会把边变成不可走。"}),
    "NAV_STATE_ENABLED": F(
        "导航状态 sidecar", "读写拓扑同目录的 nav_state.json（禁用边）；关闭后既不读也不写。",
        risk={"level": "medium",
              "text": "关闭后已拉黑的边不再生效，可能重新撞上走不通的连接点。"}),
    "NAV_STATE_FILENAME": F(
        "导航状态文件名", "禁用边 sidecar 文件名，固定与拓扑 JSON 同目录；带路径会被拍平成文件名。",
        control="text"),
    "NAV_STATE_RELOAD_SEC": F(
        "导航状态热重载间隔", "规划时最多每该秒数检查一次 nav_state.json 是否变化；0=每次规划都检查。",
        min=0, max=60, step=0.5, unit="秒"),
    "NAV_STEP_EXECUTOR_ENABLED": F(
        "步骤执行器", "打开后换台步骤改走 motion_control + step_executor（非阻塞状态机 + 回执）；"
        "关闭走原路径，两者同输入下结果一致。",
        risk={"level": "medium", "text": "新路径默认关闭；切换前请先用自检确认 A/B 等价。"}),
    "NAV_CORRIDOR_ENABLED": F(
        "走廊修正与恢复", "走向连接点时检测横向偏移并纠正，长时间无位移则小跳脱困；仅新执行器路径生效。",
        risk={"level": "low", "text": "默认关闭；关闭时不额外按键，与改造前行为一致。"}),
    "NAV_CORRIDOR_MARGIN_PX": F(
        "走廊放宽", "走廊以路径起点与连接点为准向左右各放宽该像素；超出视为偏移。",
        min=0, max=400, step=5, unit="px"),
    "NAV_POSITION_AWARE_ENABLED": F(
        "位置感知寻路", "打开后寻路状态升级为「平台+落点X」，代价从边数改为走位/动作秒数；"
        "关闭时与旧算法逐字段一致。",
        risk={"level": "low", "text": "默认关闭；切换前请先用自检确认 A/B 等价。"}),
    "NAV_WALK_SPEED_PX": F(
        "平台内走位速度", "位置感知寻路估算平台内走位耗时的横向速度；需按真机移动速度标定。",
        min=30, max=600, step=10, unit="px/s"),
    "NAV_LADDER_COST_SEC": F(
        "抓梯动作耗时", "位置感知寻路中单段抓梯的固定耗时。",
        min=0.1, max=10, step=0.1, unit="秒"),
    "NAV_DROP_COST_SEC": F(
        "下跳动作耗时", "位置感知寻路中单段下跳的固定耗时。",
        min=0.05, max=5, step=0.05, unit="秒"),
    "NAV_JUMP_COST_SEC": F(
        "跳跃动作耗时", "位置感知寻路中单段跳跃的固定耗时。",
        min=0.05, max=5, step=0.05, unit="秒"),
    "NAV_EDGE_PENALTY_SECONDS": F(
        "失败惩罚折算秒数", "位置感知寻路中每级失败惩罚（1/3/7）折算的秒数。",
        min=0, max=30, step=0.5, unit="秒"),
    "NAV_WORLD_ROUTE_ENABLED": F(
        "跨图宏观寻路", "运行时按需加载 map_data/maps 的可见跨图门构图，供跨图路线规划；"
        "默认关闭，跨图执行还需等世界坐标反演。",
        risk={"level": "low", "text": "默认关闭；开启只读地图库 JSON，不会自动走图。"}),
    "NAV_SPAWN_MODEL_ENABLED": F(
        "刷新点怪物预测", "换图时用地图库 footholds/mobs 建平台刷新模型，预测离屏平台怪数并"
        "参与换台目标排序；默认关闭。",
        risk={"level": "medium",
              "text": "预测不是服务端真相，抢怪/额外刷新会让预测偏乐观；先真机观察。"}),
    "NAV_SPAWN_DEFAULT_RESPAWN_SEC": F(
        "默认重生秒数", "mobTime 为 0/空时使用的刷新周期。",
        min=0.5, max=120, step=0.5, unit="秒"),
    "NAV_SPAWN_USE_MOB_TIME": F(
        "采用 WZ 刷新时间", "True=mobTime>0 时按地图库记录的秒数；False=全部用默认重生秒数。",
        risk={"level": "low", "text": "WZ mobTime 可能被服务端改写，可配合缩放校准。"}),
    "NAV_SPAWN_RESPAWN_SCALE": F(
        "重生周期缩放", "刷新周期整体缩放系数（实测校准用，1.0=原值）。",
        min=0.05, max=5.0, step=0.05),
    "NAV_SPAWN_UNSEEN_FILL": F(
        "未见平台先验占比", "从未观察过的平台按容量乘该值估计（0=保守，1=满容量）。",
        min=0, max=1, step=0.05),
    "NAV_SPAWN_INCLUDE_HIDDEN": F(
        "计入隐藏刷新点", "是否把 hidden=True 的刷新点也计入容量与预测。",
        risk={"level": "low", "text": "隐藏怪通常不出现在画面，开启会让预测偏高。"}),
    "MAP_TOPOLOGY_REF_SIZE": F(
        "拓扑参考分辨率", "拓扑 JSON 的坐标参考（窗口客户区宽, 高）；"
        "y_band 与 edge.x 的校验都按它，窗口不是 1366×768 时必须同步改。",
        control="size", min=1, max=4096, step=1, unit="px"),

    # 卡死看门狗（第五阶段）
    "STUCK_WATCHDOG_ENABLED": S("卡死看门狗开关", "小地图黄点长时间无位移或爬梯连续失败时脱困/暂停。"),
    "STUCK_NO_MOVE_SEC": U(
        "无位移判定时长", "小地图黄点几乎无位移超过该秒数判卡死。",
        "_SPEC 未登记；与角色移速/小地图缩放相关，需真机标定。",
        step=0.5, unit="秒"),
    "STUCK_MIN_MOVE_PX": U(
        "最小位移阈值", "小于该位移视为「没动」（小地图像素）。",
        "_SPEC 未登记；与分辨率/小地图缩放相关，需真机标定。",
        step=0.5, unit="px"),
    "STUCK_LADDER_FAIL_LIMIT": U(
        "爬梯失败次数上限", "爬梯/换台连续失败多少次触发脱困。",
        "_SPEC 未登记；与地图梯子分布相关，代码不做范围校验。",
        step=1, unit="次"),
    "STUCK_ESCAPE_MAX": U(
        "窗口内脱困次数上限", "窗口内脱困次数达到该值转为安全暂停。",
        "_SPEC 未登记；与容错策略相关，代码不做范围校验。",
        step=1, unit="次"),
    "STUCK_ESCAPE_WINDOW_SEC": U(
        "脱困统计窗口", "统计「连续脱困」的时间窗口。",
        "_SPEC 未登记；与容错策略相关，代码不做范围校验。",
        step=1, unit="秒"),
    "STUCK_ESCAPE_MOVE_SEC": U(
        "反向微移时长", "反向微移持续时间（非阻塞，按 now 计时）。",
        "_SPEC 未登记；与角色移速相关，需真机标定。",
        step=0.05, unit="秒"),
    "STUCK_PAUSE_SEC": U(
        "安全暂停时长", "连续脱困无效后的安全暂停时长。",
        "_SPEC 未登记；与容错策略相关，代码不做范围校验。",
        step=1, unit="秒"),
    "STUCK_ENGAGED_ATTACK_SEC": F(
        "战斗期无位移宽限", "最近出过手的该秒数内，小地图不动不算卡死"
        "（站桩打怪的正常现象）；0=只认「有目标且在停止半径内」。",
        min=0, max=10, step=0.1, unit="秒"),

    # 离线标定（第五阶段）
    "CALIB_DEFAULT_BOX": U(
        "离线标定默认框", "--calib-image 没给 --calib-box 时，用画面中心这块相对区域当怪物框示意。",
        "四个 0~1 相对坐标的组合，需与截图分辨率匹配，代码不校验结构。",
        control="readonly"),

    # 外部高优接管（第六阶段）
    "OVERRIDE_ENABLED": S("外部接管开关", "测谎/人工接管时立刻抬键并冻结挂机；来源 none=不接管。"),
    "OVERRIDE_SOURCE": S("接管来源", "none / file / http / tcp / shared / pipeline。",
                         control="select", options=["none", "file", "http", "tcp", "shared", "pipeline"]),
    "OVERRIDE_FILE_PATH": U(
        "file 源路径", "file 源：JSON 或 1/0、true/false。",
        "_SPEC 未登记；是文件路径，不存在数值范围。",
        control="path"),
    "OVERRIDE_SHARED_STATE_PATH": U(
        "shared 源状态文件", "shared 源：共享目录状态文件路径。",
        "_SPEC 未登记；是文件路径，不存在数值范围。",
        control="path"),
    "OVERRIDE_HTTP_URL": U(
        "http 源地址", "http 源：返回 {\"in_minigame\": true} 的地址；空=未配置。",
        "_SPEC 未登记；是 URL，不存在数值范围。",
        control="text", allowEmpty=True),
    "OVERRIDE_TCP_HOST": U(
        "tcp 源主机", "tcp 源连接的主机名或 IP。",
        "_SPEC 未登记；是主机地址，不存在数值范围。",
        control="text"),
    "OVERRIDE_TCP_PORT": U(
        "tcp 源端口", "tcp 源连接端口。",
        "_SPEC 未登记；端口合法区间由操作系统决定，这里不写死 1~65535，需按实际部署填写。",
        step=1),
    "OVERRIDE_HTTP_TIMEOUT": U(
        "http 读取超时", "单次网络读取超时，别把主循环卡住。",
        "_SPEC 未登记；与网络环境/接管端响应相关，代码不做范围校验。",
        step=0.05, unit="秒"),
    "OVERRIDE_POLL_INTERVAL_SEC": U(
        "预留轮询间隔", "[保留项] 当前 OverrideBridge 每帧 update() 轮询，尚未按该间隔节流；改这个值目前不会生效。",
        "预留项，当前代码未按该间隔轮询，无法判断合理范围。",
        step=0.05, unit="秒"),
    "OVERRIDE_TIMEOUT_SEC": S("接管失联超时", "已在接管中但信号失联多久算异常。",
                              min=5, max=900, step=1, unit="秒"),
    "OVERRIDE_STALE_ACTION": S("失联处理", "pause=保持安全暂停（默认）；resume=当作结束恢复挂机。",
                               control="select", options=["pause", "resume"]),
    "OVERRIDE_IDLE_SLEEP_SEC": S("接管期休眠", "接管期间每帧休眠，降低空转 CPU。",
                                 min=0, max=1, step=0.01, unit="秒"),

    # 半自动拓扑录制（第六阶段）
    "RECORD_DROP_HALF_WIDTH": U(
        "录制下跳半宽", "按 F2 标下跳时，以当前 x 为中心左右各扩多少像素。",
        "_SPEC 未登记；与平台宽度/角色站位相关，需真机标定。",
        step=1, unit="px"),
    "RECORD_SAVE_ON_EXIT": S("退出自动导出", "退出/停止时自动导出录制结果。"),

    # 拟人化抖动（第六阶段）
    "HUMANIZE_PM_RATIO": S("对称抖动比例", "结果 ∈ [base*(1-r), base*(1+r)]。",
                           min=0, max=0.5, step=0.01),
    "ATTACK_INTERVAL_JITTER_RATIO": S("攻击间隔抖动比例", "ATTACK_DELAY 仍是硬下限。",
                                      min=0, max=0.5, step=0.01),
    "DOWN_JUMP_HOLD_JITTER_RATIO": S("下跳按住抖动比例", "只允许把「按住下」的时长抖短。",
                                     min=0, max=0.3, step=0.01),
    "PATROL_TURN_PAUSE_SEC": S("巡逻折返停顿", "折返前停顿（再叠加 ±比例抖动）。",
                               min=0, max=1.5, step=0.01, unit="秒"),
    "BUFF_WINDUP_SEC": S("补 Buff 前摇", "0=立即按（为兼容旧行为默认关）。",
                         min=0, max=1, step=0.01, unit="秒"),
    "PICKUP_WINDUP_SEC": S("拾取前摇", "0=立即按。",
                           min=0, max=1, step=0.01, unit="秒"),

    # 换层后的落地缓冲（第六阶段）
    "LADDER_LANDING_BUFFER_SEC": S("落地缓冲时长", "爬梯换层完成后先站稳再攻击（叠加 ±比例抖动）。",
                                   min=0, max=1.5, step=0.01, unit="秒"),

    # 抢图升级（第六阶段）
    "CROWD_ESCALATE_TRIGGERS": S("升级触发次数", "连续触发次数达到该值就升级告警。",
                                 min=1, max=20, step=1, unit="次"),
    "CROWD_ESCALATE_AFTER_SEC": S("升级持续时长", "或被抢图持续该秒数后升级。",
                                  min=10, max=600, step=1, unit="秒"),
    "CROWD_ESCALATE_ACTION": S("升级动作", "pause=强告警并暂停；exit=按策略停机。",
                               control="select", options=["pause", "exit"]),

    # 换线 / 回城（第七阶段）
    "CHANNEL_ACTION_ENABLED": S("换线/回城开关", "默认关闭：没有真机核对过键序之前，绝不允许自动按菜单/回城键。",
                                risk={"level": "high", "text": "键序未核对就开启可能误触菜单/回城，先小号验证。"}),
    "KEY_MENU": U(
        "菜单键", "打开系统菜单。",
        "_SPEC 未登记；键位必须按国服游戏内设置逐条对表，无法推断。",
        control="key"),
    "KEY_CHANNEL_SELECT": U(
        "进入换线键", "占位：进入「换线」子菜单的按键（按游戏内设置填）；空值会中止整条序列。",
        "_SPEC 未登记；默认空值表示未配置，键位必须按国服设置对表。",
        control="key", allowEmpty=True),
    "KEY_CONFIRM": U(
        "确认键", "换线/回城序列里的确认键。",
        "_SPEC 未登记；键位必须按国服游戏内设置逐条对表，无法推断。",
        control="key"),
    "KEY_TOWN_SCROLL": U(
        "回城卷轴键", "占位：回城卷轴快捷键（按游戏内设置填）；空值会中止整条序列。",
        "_SPEC 未登记；默认空值表示未配置，键位必须按国服设置对表。",
        control="key", allowEmpty=True),
    "CHANNEL_SWITCH_STEPS": S(
        "换线步骤表",
        "每步 = 按键列表 + 最短等待 + 是否要求过图；keys 里写配置键名（如 KEY_MENU），运行时取 cfg 值，"
        "空键位会中止整条序列。当前面板只读展示，改动请改 src/config.py。",
        control="readonly"),
    "TOWN_RETURN_STEPS": S(
        "回城步骤表",
        "每步 = 按键列表 + 最短等待 + 是否要求过图；keys 里写配置键名（如 KEY_TOWN_SCROLL），"
        "空键位会中止整条序列。当前面板只读展示，改动请改 src/config.py。",
        control="readonly"),
    "MAP_CHANGE_MIN_DIFF": S("过图判定阈值", "帧签名差 ≥ 该值才算换图（比卡画面阈值大）。",
                             min=0.5, max=64, step=0.1),
    "MAP_CHANGE_TIMEOUT": S("等过图超时", "等过图的最长时间，超时按失败处理。",
                            min=1, max=60, step=0.5, unit="秒"),
    "CHANNEL_SEQUENCE_TIMEOUT": S("序列总超时", "整条换线/回城序列的总超时。",
                                  min=3, max=180, step=1, unit="秒"),
    "MAP_STABLE_SEC": S("过图后稳定等待", "换线序列与自动识图共用。",
                        min=0, max=20, step=0.1, unit="秒"),

    # 外置配置 / 多图拓扑（第七阶段）
    "CUSTOM_CONFIG_PATH": U(
        "外置配置路径", "不存在就静默回退 config.py。",
        "_SPEC 未登记；是文件路径，不存在数值范围。",
        control="path"),
    "CUSTOM_CONFIG_STRICT": S("外置配置严格模式", "True=校验失败直接拒绝启动。",
                              risk={"level": "medium", "text": "严格模式会把未知键/类型不符升级为拒绝启动。"}),
    "MAP_TOPOLOGY_DIR": U(
        "多图拓扑目录", "多图拓扑目录（*.json，按文件名索引）。",
        "_SPEC 未登记；是目录路径，不存在数值范围。",
        control="path"),
    "MAP_TOPOLOGY_NAME": U(
        "默认拓扑名", "启动时默认加载的拓扑名（空=用 MAP_TOPOLOGY*）。",
        "_SPEC 未登记；是拓扑名，取决于目录内容。",
        control="text", allowEmpty=True),
    "MAP_HOTKEY_RELOAD": U(
        "重载拓扑热键", "热键：重载当前地图拓扑并重置寻路。只能选 pynput 能绑定的命名键；"
                     "字母/数字键不会被热键监听绑定。",
        "_SPEC 未登记；热键由 main 的 pynput 监听解析，只支持 Key 命名键（f1~f12/方向键等），不含字母数字。",
        control="select", options=list(HOTKEY_OPTIONS)),
    "MAP_HOTKEY_NEXT": U(
        "下一张图热键", "热键：切换到拓扑目录里的下一张图。只能选 pynput 能绑定的命名键；"
                     "字母/数字键不会被热键监听绑定。",
        "_SPEC 未登记；热键由 main 的 pynput 监听解析，只支持 Key 命名键（f1~f12/方向键等），不含字母数字。",
        control="select", options=list(HOTKEY_OPTIONS)),

    # 真机联调诊断（第七阶段）
    "DIAGNOSE_INTERVAL_SEC": S("诊断日志间隔", "--diagnose 日志刷新间隔。",
                               min=0.2, max=30, step=0.1, unit="秒"),

    # 过图自动识图与热切拓扑（第八阶段）
    "MAP_AUTO_SWITCH_ENABLED": S("过图自动识图", "过图后对小地图取指纹并热切拓扑；爬梯/路人保护/接管/异常暂停期间不判定。"),
    "MAP_FP_SIZE": U(
        "指纹尺寸", "(宽,高)：对 MINIMAP_ROI 裁剪后按块取中位数降采样成的小灰度图。",
        "二元整数尺寸，代码按块降采样；需与 MINIMAP_ROI 一起真机标定。",
        control="readonly"),
    "MAP_FP_DIR": U(
        "指纹目录", "空=与 MAP_TOPOLOGY_DIR 同目录，文件名 <地图名>.fp.json。",
        "_SPEC 未登记；是目录路径，不存在数值范围。",
        control="path", allowEmpty=True),
    "MAP_FP_MIN_SCORE": U(
        "指纹最小相似度", "最高分低于该值判为未命中，不加载任何拓扑。",
        "_SPEC 未登记；相似度阈值与截图质量相关，需真机标定。",
        step=0.01),
    "MAP_FP_MARGIN": U(
        "最佳/次佳分差", "多张图像素布局接近时宁可不切，也不猜。",
        "_SPEC 未登记；与指纹库规模相关，需真机标定。",
        step=0.001),
    "MAP_STABLE_DIFF": U(
        "静帧判定阈值", "相邻两帧签名差 < 该值算静帧。",
        "_SPEC 未登记；与画面噪点/压缩相关，需真机标定。",
        step=0.1),
    "MAP_CHANGE_SETTLE_MAX_SEC": U(
        "等稳定上限", "过图后等稳定的上限；超时说明画面一直在动，放弃本次识图。",
        "_SPEC 未登记；与读图时长相关，需真机标定。",
        step=1, unit="秒"),
    "MAP_SWITCH_COOLDOWN_SEC": U(
        "自动切图冷却", "两次自动切图的最小间隔，避免读图动画引起二次突变。",
        "_SPEC 未登记；与读图动画时长相关，需真机标定。",
        step=0.5, unit="秒"),
    "MAP_OCR_ENABLED": S("地图名 OCR", "默认关闭；开启后用内置 RapidOCR（可选依赖）识别小地图标题区地图名，作为过图自动切图的兜底；控制台「跟随 OCR」开关可运行时启停。"),
    "MAP_IMAGE_MATCH_ENABLED": F(
        "小地图原图判图", "指纹未命中时用 map_data/minimaps/<mapId>.png 与小地图 ROI 做条带掩模 NCC 匹配；"
        "图面相同的图由 OCR 兜底。",
        risk={"level": "medium",
              "text": "默认关闭；原图库缺失或画面差异大时只会增加耗时并降级为未命中。"}),
    "MAP_MINIMAPS_DIR": F(
        "小地图原图目录", "存放 <mapId>.png 小地图原图（Alpha 合成黑底）的目录，供判图与提取工具使用。",
        control="path"),
    "MAP_IMAGE_MATCH_MIN_SCORE": F(
        "原图判图最小分", "最佳掩模 NCC 低于该值判为未命中，不切图。",
        min=0.3, max=0.99, step=0.01),
    "MAP_IMAGE_MATCH_MARGIN": F(
        "原图判图分差", "最佳与次佳候选的分差下限；图面相同的图分差不足时保守不切。",
        min=0.01, max=0.5, step=0.01),
    "MAP_IMAGE_MATCH_TOP_K": F(
        "原图粗筛候选数", "地形直方图粗筛后进入掩模 NCC 精比的候选地图数量。",
        min=1, max=50, step=1, unit="张"),
    "MAP_IMAGE_MATCH_FULL_SEARCH": F(
        "原图全库粗检", "粗筛候选未命中时再对全库做一次低成本粗检（较慢，适合低频兜底）。",
        risk={"level": "low", "text": "开启后未命中帧会更慢；默认关闭。"}),

    # 玩家丢失状态机（P0-1）
    "PLAYER_LOST_SEC": S("判 lost 阈值", "超过该时长仍找不到本体就判 lost。",
                         min=0.45, max=20, step=0.05, unit="秒"),
    "PLAYER_RETRY_CONF": S("局部重试置信度", "局部重试使用的玩家置信度（必须 ≤0.12）。",
                           min=0.01, max=0.12, step=0.01),
    "PLAYER_RETRY_INTERVAL_SEC": S("局部重试间隔", "不能每帧都跑。",
                                   min=0.05, max=5, step=0.05, unit="秒"),
    "PLAYER_RETRY_ROI_W": S("局部重试 ROI 宽度", "以最后位置为中心，占画面比例。",
                            min=0.05, max=0.6, step=0.01),
    "PLAYER_RETRY_ROI_H": S("局部重试 ROI 高度", "以最后位置为中心，占画面比例。",
                            min=0.05, max=0.6, step=0.01),
    "PLAYER_LOST_WARN_INTERVAL_SEC": S("未配置钩子告警间隔", "没有恢复钩子时 WARNING 的间隔。",
                                       min=0.5, max=60, step=0.5, unit="秒"),
    "PLAYER_LOST_RECOVER_HOOK": S("恢复钩子", "空/none=未配置；目前支持 refocus。",
                                  control="select", options=["", "none", "refocus"], allowEmpty=True),

    # 调试 HUD / 实机标定（第四阶段）
    "DEBUG_HUD": S("调试 HUD", "预览画面绘制血条 ROI、hp_ratio、platform、小地图黄点。"),
    "DEBUG_SAVE_DIR": U(
        "调试图目录", "定期保存调试图的目录。",
        "_SPEC 未登记；是目录路径，不存在数值范围。",
        control="path"),
    "DEBUG_SAVE_INTERVAL_SEC": U(
        "调试图保存间隔", ">0 时每隔该秒数保存一张调试图；0=不自动保存。",
        "_SPEC 未登记；0 是关闭哨兵值，保存频率取决于磁盘与调试需要。",
        step=0.1, unit="秒"),
    "CALIB_LOG_INTERVAL_SEC": U(
        "标定日志间隔", "周期性打印标定指标（帧差/HP/MP/触发原因）的间隔。",
        "_SPEC 未登记；与日志量/调试节奏相关，代码不做范围校验。",
        step=0.5, unit="秒"),

    # 1) 职业位移赶路技（二段跳/瞬移）
    "DASH_ENABLED": S("位移技开关", "默认关闭，开启前必须真机核对键位。",
                       risk={"level": "high", "text": "键位/职业不匹配时可能空放或乱跳，先真机核对。"}),
    "KEY_DASH": U(
        "位移技键", "[占位] 位移技按键；空值=即使打开开关也不生效。",
        "_SPEC 未登记；默认空值表示未配置，键位必须按国服设置对表。",
        control="key", allowEmpty=True),
    "DASH_COOLDOWN_SEC": S("位移技冷却", "两次位移技之间的最短间隔。",
                           min=0, max=10, step=0.1, unit="秒"),
    "DASH_MIN_DISTANCE": S("起手最小距离", "剩余距离超过该值才值得起手。",
                           min=0, max=1000, step=10, unit="px"),
    "DASH_BRAKE_DISTANCE": S("刹车距离", "距目标小于该值就停用，防冲过头。",
                             min=0, max=1000, step=10, unit="px"),
    "DASH_ALLOW_DOUBLE": S("允许二段跳", "第一段后补按第二下。"),
    "DASH_DOUBLE_GAP_SEC": S("二段跳间隔", "二段跳第二下的间隔。",
                             min=0, max=1, step=0.01, unit="秒"),
    "DASH_MAX_CONSECUTIVE": S("连按上限", "同一串赶路最多连按几下。",
                              min=1, max=10, step=1, unit="次"),
    "DASH_CHAIN_RESET_SEC": S("连按重置时长", "距上一次位移技超过该秒数才算「新的一串」。",
                              min=0, max=20, step=0.5, unit="秒"),
    "DASH_KEY_GAP_SEC": S("按键最小间隔", "距上一次跳跃/攻击不足该秒数就不按（不抢键）。",
                          min=0, max=1, step=0.01, unit="秒"),

    # 2) 掉线/回登录界面守护
    "LOGIN_GUARD_ENABLED": S("登录守护开关", "默认关闭：未真机标定 ROI/HSV 前不启用。"),
    "LOGIN_GUARD_ROI": U(
        "登录界面 ROI", "(x,y,w,h) 相对坐标 0~1；None=未配置→静默禁用。",
        "None 与四元组两种形态，必须按登录界面真机标定，代码不校验结构。",
        control="readonly"),
    "LOGIN_GUARD_TEMPLATE_PATH": U(
        "登录界面模板路径", "给了就优先用模板匹配（需 cv2）。",
        "_SPEC 未登记；是文件路径，不存在数值范围。",
        control="path", allowEmpty=True),
    "LOGIN_GUARD_TEMPLATE_THRESHOLD": S("模板匹配阈值", "模板匹配相似度阈值。",
                                        min=0.5, max=1, step=0.01),
    "LOGIN_GUARD_HSV_LOW": U(
        "登录界面 HSV 下限", "ROI 内命中该 HSV 区间的像素占比达到阈值即算一帧命中。",
        "_SPEC 未登记；默认按登录界面亮白底猜的占位值，必须真机标定。",
        control="readonly"),
    "LOGIN_GUARD_HSV_HIGH": U(
        "登录界面 HSV 上限", "ROI 内命中该 HSV 区间的像素占比达到阈值即算一帧命中。",
        "_SPEC 未登记；默认按登录界面亮白底猜的占位值，必须真机标定。",
        control="readonly"),
    "LOGIN_GUARD_MIN_RATIO": S("命中像素占比", "ROI 内命中 HSV 的像素占比达到该值算一帧命中。",
                               min=0.01, max=1, step=0.01),
    "LOGIN_GUARD_CONFIRM_FRAMES": S("确认命中帧数", "连续命中多少帧才确认（防单帧误判）。",
                                    min=1, max=60, step=1, unit="帧"),
    "LOGIN_GUARD_CLEAR_FRAMES": S("解除命中帧数", "连续未命中多少帧才认为已回到游戏。",
                                  min=1, max=60, step=1, unit="帧"),
    "LOGIN_GUARD_ACTION": S("登录界面动作", "pause=抬键冻结挂机等待；exit=安全退出。",
                            control="select", options=["pause", "exit"]),

    # 3) 无药 / 持续低血兜底
    "LOW_HP_FALLBACK_ENABLED": S("无药低血兜底开关", "默认关闭；补药后仍低血才触发。"),
    "LOW_HP_SAFE_THRESHOLD": S("兜底低血阈值", "补药后仍低于该值才算「补不回来」。",
                               min=0.01, max=0.9, step=0.01),
    "LOW_HP_FAIL_WINDOW_SEC": S("补血无效窗口", "统计「补血无效」的时间窗口。",
                                min=0, max=120, step=0.5, unit="秒"),
    "LOW_HP_FAIL_MAX_TRIGGERS": S("窗口内触发上限", "窗口内补血仍低血达到该次数就兜底。",
                                  min=1, max=20, step=1, unit="次"),
    "LOW_HP_FALLBACK_ACTION": S("兜底动作", "town=走 TOWN_RETURN_STEPS 回城；stop=直接停机告警。",
                                control="select", options=["town", "stop"]),
})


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
        m = SECTION_RE.match(text)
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
                if re.match(r"^(?:-{3,}|={3,})", content):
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
def _step_table_refs(config_names):
    """步骤表里的 keys 写的是配置键名，运行时才 getattr(cfg, key_name)。

    这类间接引用在 AST 里看不到 `cfg.KEY_*`，不补进来会把 KEY_MENU /
    KEY_CONFIRM / KEY_CHANNEL_SELECT / KEY_TOWN_SCROLL 误判成“代码未引用”。
    """
    tree = ast.parse(CONFIG_PATH.read_text(encoding="utf-8"))
    found = []
    for node in tree.body:
        if not (isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Name)):
            continue
        if node.targets[0].id not in ("CHANNEL_SWITCH_STEPS", "TOWN_RETURN_STEPS"):
            continue
        try:
            steps = ast.literal_eval(node.value)
        except Exception:                                        # noqa: BLE001
            continue
        for step in steps or []:
            for key_name in (step.get("keys") if isinstance(step, dict) else None) or []:
                if key_name in config_names:
                    found.append((key_name, node.lineno))
    return found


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
                            # 多行 from .config import (...) 时，node.lineno 指向
                            # "from" 那行，跳过去看不到具体键名；alias.lineno
                            # 才是键名所在行（3.10+ 才有，老版本回退到语句行）。
                            refs[alias.name].append({
                                "file": path.name,
                                "line": getattr(alias, "lineno", node.lineno),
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

            def visit_Call(self, node):                           # noqa: N802
                # getattr(cfg, "NAME", ...) 也是运行时读取，字面量同样要算引用。
                if (isinstance(node.func, ast.Name) and node.func.id == "getattr"
                        and len(node.args) >= 2
                        and isinstance(node.args[0], ast.Name)
                        and node.args[0].id in ("cfg", "config")
                        and isinstance(node.args[1], ast.Constant)
                        and isinstance(node.args[1].value, str)
                        and node.args[1].value in refs
                        and path.name != "config.py"):
                    refs[node.args[1].value].append({
                        "file": path.name, "line": node.lineno,
                        "func": stack[-1] if stack else "", "kind": "attr",
                    })
                self.generic_visit(node)

        Visitor().visit(tree)

    # 步骤表间接引用（配置键名写在 CHANNEL_SWITCH_STEPS / TOWN_RETURN_STEPS 里）。
    for key_name, lineno in _step_table_refs(config_names):
        refs[key_name].append({
            "file": "config.py（步骤表）", "line": lineno,
            "func": "line_switch._enter_step", "kind": "indirect",
        })
    return refs


def classify_apply(entry, refs, meta):
    if "apply" in meta:
        return meta["apply"], meta.get("apply_note", "启动阶段读取，改后需重启。")
    items = refs.get(entry["key"], [])
    if not items:
        return "unused", "当前代码未引用该常量。"
    attrs = [r for r in items if r["kind"] in ("attr", "indirect")]
    imports = [r for r in items if r["kind"] == "import"]
    if attrs and imports:
        return "restart", (
            "同时存在两种读取方式：部分调用点用 cfg.X 实时读取，"
            "部分模块在导入时绑定；要完全生效仍需重启进程。")
    if attrs:
        if any(r["func"] and r["func"] not in INIT_FUNCS for r in attrs):
            # 调用时读取，但仓库没有热重载入口，所以仍然必须重启才生效。
            return "hot", ("通过 cfg.X 在调用时读取；当前没有热重载入口，"
                           "改后仍需重启进程。")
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


CONTROL_WHITELIST = {
    "switch", "number", "range", "size", "region",
    "text", "path", "select", "key", "bufflist", "readonly",
}


def _auto_meta(entry):
    """语义表没登记的键：降级展示，不再让生成器退出。

    默认值仍来自 AST；控件按默认值类型推断，范围留空（不编造），
    风险统一标 unknown，rangeNote 明确写“未登记，待补”。
    """
    control = {"bool": "switch", "int": "number", "float": "number",
               "str": "text"}.get(entry["type"], "readonly")
    return {
        "label": entry["key"],
        "desc": entry["inline"] or entry["block"] or "未登记的配置项，先按默认值使用。",
        "control": control,
        "source": "auto",
        "min": None,
        "max": None,
        "step": None,
        "allowEmpty": entry["default"] == "",
        "risk": {"level": "unknown", "text": "语义未登记，改动前请先确认代码用途。"},
        "rangeNote": "未登记，待补。",
    }


def build_schema(stamp=False):
    entries = parse_config()
    names = [e["key"] for e in entries]
    extra = [n for n in FIELDS if n not in names]
    if extra:
        raise SystemExit(f"字段语义表包含 config.py 中不存在的键：{extra}")

    refs = scan_refs(set(names))
    key_options = scan_key_options()

    fields = []
    for entry in entries:
        meta = FIELDS.get(entry["key"])
        meta = _auto_meta(entry) if meta is None else dict(meta)
        group = GROUP_MAP.get(entry["group"])
        if group is None:
            # 新分节还没登记展示信息时退化成“未登记分组”，不阻断生成。
            group = {"title": entry["group"] or "未分组", "feature": "model",
                     "desc": "未登记分组，待补。"}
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
        if control not in CONTROL_WHITELIST:
            raise SystemExit(f"{entry['key']} 使用了模板不支持的控件 {control!r}")
        if meta.get("options") and control not in ("select", "key"):
            control = "select"

        if control == "key":
            options = list(key_options)
            if meta.get("allowEmpty") and "" not in options:
                options = [""] + options
        elif control == "select":
            options = list(meta.get("options") or [])
            if meta.get("allowEmpty") and "" not in options:
                options = [""] + options
        elif control == "bufflist":
            options = list(key_options)
        else:
            options = None

        min_v, max_v = meta.get("min"), meta.get("max")
        if control in ("range", "size") and min_v is None:
            raise SystemExit(f"{entry['key']} 是 {control} 控件但缺少 min 范围标注")
        if control in ("number", "range", "size") \
                and meta.get("source") == "spec" and min_v is None:
            raise SystemExit(f"{entry['key']} 标记为 spec 但缺少 min 范围标注")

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
            "options": options,
            "min": min_v,
            "max": max_v,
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
            "rangeNote": meta.get("rangeNote", ""),
            "source": meta.get("source", "table"),
            "apply": {"mode": apply_mode, "note": apply_note},
            "refs": ref_short,
            "refCount": len(ref_list),
            "line": entry["line"],
        })

    # 下拉默认值必须在可选项里；空字符串键位（allowEmpty）是明确例外。
    for f in fields:
        if f["control"] in ("select", "key") and f["options"]:
            if f["default"] not in f["options"] and not (
                    f["allowEmpty"] and f["default"] == ""):
                raise SystemExit(
                    f'{f["key"]} 默认值 {f["default"]!r} 不在可选项 {f["options"]!r} 中')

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
        # 只在显式 --stamp 时写时间，避免验收比对出现假 diff。
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S") if stamp else "",
        "fieldCount": len(fields),
        "lockedCount": len([f for f in fields if f["locked"]]),
        "hotCount": len([f for f in fields if f["apply"]["mode"] == "hot"]),
        "unusedCount": len([f for f in fields if f["apply"]["mode"] == "unused"]),
        "sourceCounts": {name: len([f for f in fields if f["source"] == name])
                         for name in ("spec", "table", "auto")},
        "riskUnknownCount": len([f for f in fields
                                 if (f.get("risk") or {}).get("level") == "unknown"]),
        "keyOptionSource": "keyboard_backend._SCAN_CODES",
        "keyOptions": key_options,
        "groups": groups,
        "features": features,
        "fields": fields,
        "constraints": [
            "当前没有热重载入口：所有配置改动都需重启进程生效。",
            "不改模型文件与类别映射（CLASS_* 字段只读，不参与导出）。",
            "不动按键释放链路（controller.release_all / keyboard_backend atexit）。",
            "控制后端 tools/webui_control_server.py 只监听 127.0.0.1，接口只有 "
            "start/stop/command/status/telemetry/topology/maps/nav_state。",
        ],
    }
    return schema


def render_html(schema):
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    payload = json.dumps(schema, ensure_ascii=False, indent=None, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")
    html = template.replace("__SCHEMA_JSON__", payload)
    build_time = schema["generatedAt"] or "未标记（使用 --stamp 记录生成时间）"
    html = html.replace("__BUILD_TIME__", build_time)
    if "__SCHEMA_JSON__" in html or "__BUILD_TIME__" in html:
        raise SystemExit("模板占位符替换失败")
    OUT_HTML.parent.mkdir(parents=True, exist_ok=True)
    OUT_HTML.write_text(html, encoding="utf-8")
    OUT_JSON.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="从 src/config.py 生成网页配置面板")
    parser.add_argument("--stamp", action="store_true",
                        help="把当前时间写入 generatedAt（默认不写，避免验收比对假 diff）")
    args = parser.parse_args(argv)

    schema = build_schema(stamp=args.stamp)
    render_html(schema)
    print(f"字段总数: {schema['fieldCount']}（只读 {schema['lockedCount']}，"
          f"未引用 {schema['unusedCount']}，来源 "
          f"spec={schema['sourceCounts']['spec']} "
          f"table={schema['sourceCounts']['table']} "
          f"auto={schema['sourceCounts']['auto']}，"
          f"risk=unknown {schema['riskUnknownCount']}）")
    for g in schema["groups"]:
        print(f"  - {g['title']:<12} {g['fieldCount']:>2} 项"
              f"{'（含只读）' if g['lockedCount'] else ''}")
    print(f"输出: {OUT_HTML.relative_to(ROOT)}")
    print(f"输出: {OUT_JSON.relative_to(ROOT)}")


if __name__ == "__main__":
    sys.exit(main())
