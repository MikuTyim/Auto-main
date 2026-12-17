"""
外置配置 `config_custom.yaml`（第七阶段）。

仓库没有 PyYAML，这里分两条路：
  · 有 PyYAML：yaml.safe_load，支持完整 YAML；
  · 没有：用内置最小解析（只支持平铺 `KEY: value`、# 注释、简单列表），
    遇到嵌套结构直接报错提示装 PyYAML，不会硬崩，也不会偷偷改 requirements。

校验策略（每个键单独判定，错误信息里带键名）：
  · 未知键 → warning（不应用），拼错键不会静默生效；
  · 类型不符 / 超出范围 → error（跳过该键）；
  · cfg.CUSTOM_CONFIG_STRICT=True 时，只要有一条 error 就整份不应用。
"""

from __future__ import annotations

import os

from . import config as cfg

# 数值范围/类型白名单：没列出的键按 config.py 里默认值的类型做基础校验
_SPEC = {
    # 通用类别映射（第一步）：list[str] 或 "*"/逗号分隔字符串都接受；
    # 默认值类型是 list 与 str 混用，靠 "names" 分支统一校验，不能走类型推断。
    "PLAYER_CLASS_NAMES": ("names",),
    "OTHER_PLAYER_CLASS_NAMES": ("names",),
    "IGNORED_CLASS_NAMES": ("names",),
    "MONSTER_CLASS_NAMES": ("names",),
    "ATTACK_DELAY": ("float", 0.02, 5.0),
    "ATTACK_COOLDOWN_JITTER": ("float", 0.0, 2.0),
    "ATTACK_INTERVAL_JITTER_RATIO": ("float", 0.0, 0.9),
    "HUMANIZE_PM_RATIO": ("float", 0.0, 0.9),
    "DOWN_JUMP_HOLD_JITTER_RATIO": ("float", 0.0, 0.5),
    "PATROL_TURN_PAUSE_SEC": ("float", 0.0, 3.0),
    "BUFF_WINDUP_SEC": ("float", 0.0, 3.0),
    "PICKUP_WINDUP_SEC": ("float", 0.0, 3.0),
    "LADDER_LANDING_BUFFER_SEC": ("float", 0.0, 3.0),
    "IDLE_PATROL_SEC": ("float", 0.1, 60.0),
    "PATROL_SWITCH_SEC": ("list", 0.0, 30.0),
    "GROUP_ATTACK_MONSTER_COUNT": ("int", 1, 30),
    "GROUP_ATTACK_RADIUS": ("int", 20, 2000),
    "PICKUP_INTERVAL": ("float", 0.0, 60.0),
    "PICKUP_ATTACK_GAP": ("float", 0.0, 10.0),
    "MOB_SWITCH_THRESHOLD": ("int", 1, 50),
    "MOB_SWITCH_DEBOUNCE_SEC": ("float", 0.0, 5.0),
    "PLATFORM_BAND_PX": ("int", 10, 500),
    "PLATFORM_Y_TOLERANCE": ("int", 5, 300),
    "PLATFORM_AVOID_SEC": ("float", 0.0, 600.0),
    "TARGET_NO_DAMAGE_SEC": ("float", 0.2, 60.0),
    "TARGET_LOCK_TIMEOUT": ("float", 0.5, 120.0),
    "OVERRIDE_TIMEOUT_SEC": ("float", 5.0, 3600.0),
    "OVERRIDE_IDLE_SLEEP_SEC": ("float", 0.0, 2.0),
    "CROWD_TRIGGER_SEC": ("float", 0.1, 600.0),
    "CROWD_CLEAR_SEC": ("float", 0.1, 600.0),
    "CROWD_ESCALATE_TRIGGERS": ("int", 1, 100),
    "CROWD_ESCALATE_AFTER_SEC": ("float", 1.0, 3600.0),
    "MAP_CHANGE_MIN_DIFF": ("float", 0.5, 255.0),
    "MAP_CHANGE_TIMEOUT": ("float", 1.0, 120.0),
    "CHANNEL_SEQUENCE_TIMEOUT": ("float", 3.0, 600.0),
    "MAP_STABLE_SEC": ("float", 0.0, 60.0),
    "DIAGNOSE_INTERVAL_SEC": ("float", 0.2, 60.0),
    "SCREEN_STUCK_SEC": ("float", 1.0, 3600.0),
    "SCREEN_DIFF_THRESHOLD": ("float", 0.0, 255.0),
    "PLAYER_LOST_SEC": ("float", 0.45, 60.0),
    "PLAYER_RETRY_CONF": ("float", 0.0, 0.12),
    "PLAYER_RETRY_INTERVAL_SEC": ("float", 0.05, 30.0),
    "PLAYER_RETRY_ROI_W": ("float", 0.05, 1.0),
    "PLAYER_RETRY_ROI_H": ("float", 0.05, 1.0),
    "PLAYER_LOST_WARN_INTERVAL_SEC": ("float", 0.5, 300.0),
    "PLAYER_LOST_RECOVER_HOOK": ("choice", ("", "none", "refocus")),
    "MINIMAP_LAYER_BAND_PX": ("float", 0.5, 100.0),
    "MINIMAP_TRUST_AGE_SEC": ("float", 0.0, 60.0),
    "MINIMAP_CANVAS_MIN_MEAN": ("float", 0.0, 255.0),
    "MINIMAP_CANVAS_DARK_RATIO": ("float", 0.0, 1.0),
    "MINIMAP_CANVAS_DARK_LEVEL": ("int", 0, 255),
    "MINIMAP_LOST_TOLERANCE_SEC": ("float", 0.0, 60.0),
    "MINIMAP_MATCH_RADIUS": ("int", 1, 500),
    "MINIMAP_PREFER_TTL_SEC": ("float", 0.0, 10.0),
    "MINIMAP_STATIC_UI_FRAMES": ("int", 2, 600),
    "MINIMAP_STATIC_UI_TOL_PX": ("float", 0.0, 50.0),
    "MINIMAP_UI_BLACKLIST_TTL_SEC": ("float", 0.0, 3600.0),
    # 姿态估计接线（主循环定位输出）：开关用 "bool" 明确类型，数值键给校验范围。
    "POSE_FILTER_ENABLED": ("bool",),
    "POSE_FILTER_Q": ("float", 0.0, 100000.0),
    "POSE_FILTER_GATE_SIGMA": ("float", 0.0, 10.0),
    "POSE_FILTER_COAST_MAX_SEC": ("float", 0.0, 10.0),
    "POSE_FILTER_OBS_SIGMA": ("float", 0.1, 50.0),
    "POSE_FILTER_STOP_EPS_PX": ("float", 0.0, 50.0),
    "POSE_FILTER_STOP_MIN_V": ("float", 0.0, 500.0),
    "POSE_FILTER_JUMP_PX": ("float", 0.0, 500.0),
    "OVERRIDE_SOURCE": ("choice", ("none", "file", "http", "tcp",
                                   "shared", "pipeline")),
    "OVERRIDE_STALE_ACTION": ("choice", ("pause", "resume")),
    "CROWD_ACTION": ("choice", ("pause", "avoid", "alert")),
    "CROWD_ESCALATE_ACTION": ("choice", ("pause", "exit")),
    "PLATFORM_LAYER_SOURCE": ("choice", ("auto", "screen", "minimap")),
    # 面板上是固定下拉框，但代码遇到未知值会静默回退（INPUT_BACKEND→auto、
    # JITTER_DISTRIBUTION→uniform）。外置配置写错一个字母就会“看起来生效、
    # 实际退回默认”，所以在入口就按枚举拒绝，别让错值溜到运行时。
    "INPUT_BACKEND": ("choice", ("auto", "interception", "sendinput")),
    "JITTER_DISTRIBUTION": ("choice", ("uniform", "normal")),
    "MAP_TOPOLOGY_REF_SIZE": ("list", 0, 4096),
    "STUCK_ENGAGED_ATTACK_SEC": ("float", 0.0, 10.0),
    # 第八阶段：三项挂机增强（默认关闭，这里只补范围/取值校验）
    "DASH_COOLDOWN_SEC": ("float", 0.0, 60.0),
    "DASH_MIN_DISTANCE": ("float", 0.0, 2000.0),
    "DASH_BRAKE_DISTANCE": ("float", 0.0, 2000.0),
    "DASH_DOUBLE_GAP_SEC": ("float", 0.0, 2.0),
    "DASH_MAX_CONSECUTIVE": ("int", 1, 20),
    "DASH_CHAIN_RESET_SEC": ("float", 0.0, 30.0),
    "DASH_KEY_GAP_SEC": ("float", 0.0, 2.0),
    "LOGIN_GUARD_MIN_RATIO": ("float", 0.0, 1.0),
    "LOGIN_GUARD_TEMPLATE_THRESHOLD": ("float", 0.0, 1.0),
    "LOGIN_GUARD_CONFIRM_FRAMES": ("int", 1, 120),
    "LOGIN_GUARD_CLEAR_FRAMES": ("int", 1, 120),
    "LOGIN_GUARD_ACTION": ("choice", ("pause", "exit")),
    "LOW_HP_SAFE_THRESHOLD": ("float", 0.01, 1.0),
    "LOW_HP_FAIL_WINDOW_SEC": ("float", 0.0, 600.0),
    "LOW_HP_FAIL_MAX_TRIGGERS": ("int", 1, 100),
    "LOW_HP_FALLBACK_ACTION": ("choice", ("town", "stop")),
    # 第一步闭环：步骤执行器/走廊修正 + 姿态估计（默认全关，这里只补类型与
    # 范围；真正的行为开关仍以 src/config.py 的默认值为准）。
    # 布尔键显式登记是为了让外置配置里的 "true"/"1" 之类写错时能报键名。
    "NAV_STEP_EXECUTOR_ENABLED": ("bool",),
    "NAV_CORRIDOR_ENABLED": ("bool",),
    "NAV_CORRIDOR_MARGIN_PX": ("int", 0, 400),
    "POSE_ESTIMATOR_ENABLED": ("bool",),
    "POSE_SNAP_ENABLED": ("bool",),
    "POSE_IMPULSE_ENABLED": ("bool",),
    "POSE_VISION_ENABLED": ("bool",),
}


def _coerce_scalar(text):
    raw = str(text).strip()
    if raw == "" or raw.lower() in ("null", "~"):
        return None
    lowered = raw.lower()
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[1:-1]
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_coerce_scalar(part) for part in inner.split(",")]
    return raw


def parse_simple_yaml(text):
    """无 PyYAML 时的最小解析：平铺 key: value，忽略 # 注释。"""
    data = {}
    errors = []
    for lineno, raw_line in enumerate(str(text).splitlines(), 1):
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line[0] in " \t":
            errors.append(f"第{lineno}行: 内置解析不支持嵌套结构，请先安装 PyYAML")
            continue
        if ":" not in line:
            errors.append(f"第{lineno}行: 缺少 ':'")
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        if not key:
            errors.append(f"第{lineno}行: 键名为空")
            continue
        data[key] = _coerce_scalar(value)
    return data, errors


def load_config_file(path=None):
    """读配置文件；返回 dict(data/errors/warnings/used)。"""
    path = str(path if path is not None else cfg.CUSTOM_CONFIG_PATH)
    report = {"data": {}, "errors": [], "warnings": [], "used": "none",
              "source": path}
    if not path or not os.path.isfile(path):
        report["warnings"].append(f"未找到 {path or '(空路径)'}，使用 config.py 默认值")
        return report
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except Exception as e:                                       # noqa: BLE001
        report["errors"].append(f"读取 {path} 失败: {e}")
        return report

    try:
        import yaml  # noqa: F401
    except Exception:                                            # noqa: BLE001
        yaml = None
    if yaml is not None:
        try:
            data = yaml.safe_load(text) or {}
        except Exception as e:                                   # noqa: BLE001
            report["errors"].append(f"YAML 解析失败: {e}")
            return report
        if not isinstance(data, dict):
            report["errors"].append("YAML 顶层必须是键值映射")
            return report
        report["used"] = "pyyaml"
    else:
        report["warnings"].append(
            "未安装 PyYAML，改用内置最小解析（仅平铺 key: value；"
            "复杂结构请 pip install pyyaml）")
        data, errors = parse_simple_yaml(text)
        report["errors"].extend(errors)
        report["used"] = "builtin"
    report["data"] = data
    return report


def _check_class_names(key, value):
    """类名列表校验：list[str]、逗号分隔字符串或 "*" 都接受。

    YAML 里同一个键既可能写成 `MONSTER_CLASS_NAMES: "*"`，也可能写成
    `MONSTER_CLASS_NAMES: [绿水灵, 蓝蘑菇]`；两种都必须生效，不能因为
    类型不同就把整份外置配置判错。
    """
    if isinstance(value, str):
        text = value.strip()
        if text == "*":
            return True, "*", ""
        if not text:
            return True, [], ""
        return True, [part.strip() for part in text.split(",") if part.strip()], ""
    if isinstance(value, (list, tuple)):
        items = []
        for item in value:
            if not isinstance(item, str):
                return False, None, f"{key} 的类名必须是字符串，收到 {item!r}"
            if item.strip():
                items.append(item.strip())
        return True, items, ""
    return False, None, (f"{key} 需要类名列表或 \"*\"，收到 {type(value).__name__}")


def _check_value(key, value, default):
    """返回 (ok, casted_value, error_text)。"""
    spec = _SPEC.get(key)
    if spec is not None:
        kind = spec[0]
        if kind == "names":
            return _check_class_names(key, value)
        if kind == "choice":
            allowed = spec[1]
            if not isinstance(value, str) or value.lower() not in allowed:
                return False, None, f"{key} 只能是 {allowed}，收到 {value!r}"
            return True, value.lower(), ""
        if kind == "bool":
            # 布尔键不允许写成 0/1：外置配置里看错一个字符就会把安全开关
            # 打开/关闭，必须与原值类型严格一致。
            if not isinstance(value, bool):
                return False, None, f"{key} 需要 true/false，收到 {value!r}"
            return True, value, ""
        if kind == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                return False, None, f"{key} 需要整数，收到 {type(value).__name__}"
            low, high = spec[1], spec[2]
            if not (low <= value <= high):
                return False, None, f"{key} 超出范围 [{low}, {high}]，收到 {value}"
            return True, int(value), ""
        if kind == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False, None, f"{key} 需要数字，收到 {type(value).__name__}"
            low, high = spec[1], spec[2]
            if not (low <= float(value) <= high):
                return False, None, f"{key} 超出范围 [{low}, {high}]，收到 {value}"
            return True, float(value), ""
        if kind == "list":
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                return False, None, f"{key} 需要长度为 2 的列表"
            low, high = float(value[0]), float(value[1])
            if low < 0 or high < low:
                return False, None, f"{key} 区间非法: {value}"
            return True, (low, high), ""

    if isinstance(default, bool):
        if not isinstance(value, bool):
            return False, None, f"{key} 需要 true/false，收到 {value!r}"
        return True, value, ""
    if isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int):
            return False, None, f"{key} 需要整数，收到 {value!r}"
        return True, value, ""
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, None, f"{key} 需要数字，收到 {value!r}"
        return True, float(value), ""
    if isinstance(default, str):
        if not isinstance(value, str):
            return False, None, f"{key} 需要字符串，收到 {value!r}"
        return True, value, ""
    if isinstance(default, (list, tuple, dict)):
        if not isinstance(value, type(default)) and not (
                isinstance(default, tuple) and isinstance(value, list)):
            return False, None, f"{key} 需要 {type(default).__name__}，收到 {value!r}"
        if isinstance(default, tuple) and isinstance(value, list):
            return True, tuple(value), ""
        return True, value, ""
    return True, value, ""


def _check_steps(key, value):
    if not isinstance(value, (list, tuple)):
        return False, None, f"{key} 需要步骤列表"
    steps = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            return False, None, f"{key}[{index}] 必须是字典"
        unknown = set(item) - {"name", "keys", "wait", "expect"}
        if unknown:
            return False, None, f"{key}[{index}] 有未知字段 {sorted(unknown)}"
        keys = item.get("keys") or []
        if not isinstance(keys, (list, tuple)) or any(
                not isinstance(k, str) for k in keys):
            return False, None, f"{key}[{index}].keys 必须是字符串列表"
        try:
            wait = float(item.get("wait", 0.0))
        except (TypeError, ValueError):
            return False, None, f"{key}[{index}].wait 必须是数字"
        if wait < 0:
            return False, None, f"{key}[{index}].wait 不能为负"
        expect = str(item.get("expect", "none")).lower()
        if expect not in ("none", "map"):
            return False, None, f"{key}[{index}].expect 只能是 none/map"
        steps.append({"name": str(item.get("name", f"step{index}")),
                      "keys": [str(k) for k in keys],
                      "wait": wait, "expect": expect})
    return True, steps, ""


def apply_custom_config(path=None, strict=None, module=None, data=None):
    """加载并应用外置配置；返回带 applied/errors/warnings 的报告。

    data 不为 None 时直接校验这份 dict（供自检/外部信号使用，跳过文件读取）。
    """
    module = module if module is not None else cfg
    strict = bool(module.CUSTOM_CONFIG_STRICT if strict is None else strict)
    if data is None:
        loaded = load_config_file(path)
    else:
        loaded = {"data": dict(data), "errors": [], "warnings": [],
                  "used": "inline", "source": "inline"}
    report = {"applied": [], "errors": list(loaded["errors"]),
              "warnings": list(loaded["warnings"]),
              "used": loaded["used"], "source": loaded["source"]}

    planned = []
    for key, value in loaded["data"].items():
        if not hasattr(module, key):
            report["warnings"].append(f"未知配置键 {key}（已忽略，检查拼写）")
            continue
        if key in ("CHANNEL_SWITCH_STEPS", "TOWN_RETURN_STEPS"):
            ok, casted, error = _check_steps(key, value)
        else:
            ok, casted, error = _check_value(key, value, getattr(module, key))
        if not ok:
            report["errors"].append(error)
            continue
        planned.append((key, casted))

    if strict and report["errors"]:
        report["warnings"].append("严格模式：存在错误，整份外置配置未应用")
        return report

    for key, casted in planned:
        setattr(module, key, casted)
        report["applied"].append(key)
    return report


def report_text(report):
    """把报告压成一行摘要，方便启动日志/诊断输出。"""
    parts = [f"来源={report.get('source')}({report.get('used')})",
             f"已应用={len(report.get('applied') or [])}"]
    if report.get("errors"):
        parts.append("错误=" + "; ".join(report["errors"][:3]))
    if report.get("warnings"):
        parts.append("提示=" + "; ".join(report["warnings"][:3]))
    return " | ".join(parts)
