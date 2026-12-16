"""启动前自检（实机灰度前加固）。

分两段，调用时机不同：
  · static()      在 main() 里日志 setup 之后、构造 AutoMapleStory 之前；
  · after_model() 在模型 load 之后、正式主循环之前（内部完成 warmup）。

为什么要在启动前拦住：
  · 客户区不是 1366×768 / DPI 不是 96 时，所有 ROI、HP/MP 条坐标、平台像素
    全部错位，现有代码没有 DPI 感知，跑起来只会得到“看起来在动但什么都不对”；
  · 非 dry-run 时如果 Interception 不可用而回退 SendInput，Unity 客户端会把
    合成输入丢掉，表现为“角色不动”，很难从日志看出根因；
  · 功能开关之间的依赖（低血回城依赖换线序列、登录守护依赖 ROI/模板）配错时
    对应功能会静默失效，必须在启动时说明“怎么修”。

顶层只 import 标准库与纯数据/纯解析模块；win32 相关（窗口/DPI/按键驱动）
全部延迟导入，保证 Linux 沙箱也能跑本模块的自检。

结果等级：
  · FAIL  拒绝启动（main 返回非 0），并打印中文修复建议；
  · WARN  默认只告警；cfg.PREFLIGHT_STRICT=True 时升级为 FAIL；
  · OK    通过。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from . import config as cfg

LEVEL_OK = "OK"
LEVEL_WARN = "WARN"
LEVEL_FAIL = "FAIL"
_RANK = {LEVEL_OK: 0, LEVEL_WARN: 1, LEVEL_FAIL: 2}

EXPECTED_CLIENT_SIZE = (1366, 768)
EXPECTED_DPI = 96
WARMUP_WARN_MS = 500.0
FP_SUFFIX = ".fp.json"


@dataclass
class Check:
    name: str
    level: str
    detail: str = ""
    fix: str = ""

    def line(self):
        text = f"{self.level} {self.name}：{self.detail}" if self.detail \
            else f"{self.level} {self.name}"
        if self.level == LEVEL_FAIL and self.fix:
            text += f" → 修复：{self.fix}"
        elif self.level == LEVEL_WARN and self.fix:
            text += f" → 建议：{self.fix}"
        return text


class Report:
    """一次自检的结果集合；strict() 只把 WARN 升级成 FAIL，不改变其他语义。"""

    def __init__(self, checks=None, warm_ms=None):
        self.checks = list(checks or [])
        self.warm_ms = warm_ms

    def add(self, level, name, detail="", fix=""):
        self.checks.append(Check(name, level, detail, fix))
        return self

    @property
    def has_fail(self):
        return any(c.level == LEVEL_FAIL for c in self.checks)

    @property
    def has_warn(self):
        return any(c.level == LEVEL_WARN for c in self.checks)

    @property
    def status(self):
        if self.has_fail:
            return LEVEL_FAIL
        if self.has_warn:
            return LEVEL_WARN
        return LEVEL_OK

    def fail_lines(self):
        return [c.line() for c in self.checks if c.level == LEVEL_FAIL]

    def warn_lines(self):
        return [c.line() for c in self.checks if c.level == LEVEL_WARN]

    def lines(self):
        return [c.line() for c in self.checks]

    def strict(self):
        """WARN 升级为 FAIL（strict 模式只做这一件事）。"""
        self.checks = [
            Check(c.name, LEVEL_FAIL, c.detail, c.fix)
            if c.level == LEVEL_WARN else c
            for c in self.checks]
        return self

    def merge(self, other):
        if other is not None:
            self.checks.extend(other.checks)
            if other.warm_ms is not None:
                self.warm_ms = other.warm_ms
        return self


def outcome(report, skip=False):
    """按 skip 汇总是否拒绝启动；main 直接消费，避免两处各写一套判定。"""
    report = report or Report()
    return {
        "status": report.status,
        "blocked": bool(report.has_fail and not skip),
        "skip": bool(skip),
        "fail_lines": report.fail_lines(),
        "warn_lines": report.warn_lines(),
    }


# ── 路径/环境探测（win32 延迟导入）──────────────────────────────────
def project_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_path(path, root=None):
    text = str(path or "")
    if not text:
        return ""
    if os.path.isabs(text):
        return text
    return os.path.join(root or project_root(), text)


def resolve_model_path(root=None):
    """与 main 加载模型时使用同一口径，避免自检查一个文件、运行读另一个。"""
    root = root or project_root()
    path = resolve_path(cfg.MODEL_PATH, root)
    if getattr(sys, "frozen", False):
        # 打包后优先用 exe 同目录的 models/best.pt，方便替换模型
        external = (cfg.MODEL_PATH if os.path.isabs(cfg.MODEL_PATH)
                    else os.path.join(os.path.dirname(sys.executable),
                                      cfg.MODEL_PATH))
        if os.path.isfile(external):
            path = external
    return path


def query_window_rect():
    """游戏客户区尺寸；非 Windows / 窗口没开时返回 None。"""
    if sys.platform != "win32":
        return None
    try:
        from .window_manager import find_game_window, get_window_rect
        hwnd = find_game_window()
        if not hwnd:
            return None
        return get_window_rect(hwnd)
    except Exception:                                            # noqa: BLE001
        return None


def query_dpi():
    """系统 DPI（96=100% 缩放）；非 Windows 或取不到时返回 None。"""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        user32 = ctypes.windll.user32
        try:
            return int(user32.GetDpiForSystem())
        except Exception:                                        # noqa: BLE001
            pass
        hdc = user32.GetDC(0)
        try:
            gdi32 = ctypes.windll.gdi32
            dpi = int(gdi32.GetDeviceCaps(hdc, 88))   # LOGPIXELSX
        finally:
            user32.ReleaseDC(0, hdc)
        return dpi or None
    except Exception:                                            # noqa: BLE001
        return None


def _safe_input_precheck():
    try:
        from .keyboard_backend import precheck_input
        return precheck_input()
    except Exception:                                            # noqa: BLE001
        return None


# ── static：模型/拓扑/窗口/后端/配置/依赖矩阵 ───────────────────────
def static(config_report=None, dry_run=False, strict=None, root=None,
           model_path=None, topology_dir=None, window_rect=None, dpi=None,
           input_precheck=None, query_env=True):
    """启动前静态自检；所有外部探测都可注入，便于离线自检与排障复现。"""
    report = Report()
    strict = bool(cfg.PREFLIGHT_STRICT if strict is None else strict)
    root = root or project_root()

    _check_model(report, model_path or resolve_model_path(root))
    _check_topology(report, topology_dir if topology_dir is not None
                    else resolve_path(cfg.MAP_TOPOLOGY_DIR, root))
    rect = window_rect if window_rect is not None else (
        query_window_rect() if query_env else None)
    _check_client_size(report, rect)
    dpi_value = dpi if dpi is not None else (query_dpi() if query_env else None)
    _check_dpi(report, dpi_value)
    pre = input_precheck if input_precheck is not None else (
        _safe_input_precheck() if query_env else None)
    _check_backend(report, pre, dry_run=dry_run)
    _check_config(report, config_report)
    _check_dependencies(report)

    if strict:
        report.strict()
    return report


def _check_model(report, path):
    if not path:
        report.add(LEVEL_FAIL, "模型文件", "MODEL_PATH 为空",
                   "在 config.py / config_custom.yaml 填写 models/best.pt")
        return
    if not os.path.isfile(path):
        report.add(LEVEL_FAIL, "模型文件", f"不存在: {path}",
                   "把训练好的 best.pt 放到 models/ 下，或改 MODEL_PATH")
        return
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        report.add(LEVEL_FAIL, "模型文件", f"{path} 读不到: {exc}",
                   "检查文件权限/是否被杀软隔离")
        return
    if size <= 0:
        report.add(LEVEL_FAIL, "模型文件", f"{path} 是空文件",
                   "重新复制模型文件，0 字节模型无法推理")
        return
    report.add(LEVEL_OK, "模型文件", f"{path}（{size} 字节）")


def _check_topology(report, directory):
    from .map_topology import load_topology      # 顶层只放标准库/纯配置
    if not directory:
        report.add(LEVEL_WARN, "拓扑目录", "MAP_TOPOLOGY_DIR 为空（单拓扑模式）")
        return
    if not os.path.isdir(directory):
        report.add(LEVEL_WARN, "拓扑目录", f"不存在/不可读: {directory}",
                   "没有多图拓扑时保持纯分层模式即可；需要时创建目录并放 *.json")
        return
    try:
        names = sorted(os.listdir(directory))
    except OSError as exc:
        report.add(LEVEL_FAIL, "拓扑目录", f"读取失败: {exc}",
                   "检查目录权限；换线/自动识图依赖该目录")
        return
    # 不能用 manager.names 计数：外部地图 JSON 也会被索引成候选名，
    # 这里要逐个真正 load()，才算“可用的拓扑”。
    files = [name for name in names
             if name.lower().endswith(".json")
             and not name.lower().endswith(FP_SUFFIX)]
    if not files:
        report.add(LEVEL_WARN, "拓扑目录", f"{directory} 里没有拓扑 JSON",
                   "需要多图时用 map_data/topologies/example_map.json 复制标定")
        return
    for name in files:
        path = os.path.join(directory, name)
        topo = load_topology(path=path, data={})
        if getattr(topo, "sample", False):
            # 示例拓扑不可用于挂机：只告警不拒绝启动（默认 PREFLIGHT_STRICT=False
            # 时仍能进纯分层模式），但绝不能显示成“可用拓扑”。
            report.add(LEVEL_WARN, f"拓扑文件 {name}",
                       "这是示例拓扑（sample=true），不可用于挂机",
                       "复制成自己的地图名并真机标定 y_band/x 后再用")
        elif not topo.active:
            reason = topo.error_text() or "没有 platforms 字段（不是本项目的拓扑 JSON）"
            report.add(LEVEL_FAIL, f"拓扑文件 {name}", reason,
                       "修正字段（platforms/edges）或把非拓扑 JSON 移出该目录")
        else:
            report.add(LEVEL_OK, f"拓扑文件 {name}",
                       f"节点={len(topo.platforms)} 边={len(topo.edges)}")


def _check_client_size(report, rect):
    if not rect:
        report.add(LEVEL_WARN, "客户区尺寸",
                   f"无法读取游戏窗口客户区（应为 {EXPECTED_CLIENT_SIZE[0]}×"
                   f"{EXPECTED_CLIENT_SIZE[1]}）",
                   "真机启动游戏并确认窗口标题；自检在非 Windows 上只能告警")
        return
    try:
        width = int(rect.get("width"))
        height = int(rect.get("height"))
    except Exception:                                            # noqa: BLE001
        report.add(LEVEL_FAIL, "客户区尺寸", f"返回值非法: {rect!r}",
                   "检查 window_manager.get_window_rect")
        return
    if (width, height) != EXPECTED_CLIENT_SIZE:
        report.add(LEVEL_FAIL, "客户区尺寸",
                   f"{width}×{height} ≠ {EXPECTED_CLIENT_SIZE[0]}×"
                   f"{EXPECTED_CLIENT_SIZE[1]}",
                   f"把游戏客户区改成 {EXPECTED_CLIENT_SIZE[0]}×"
                   f"{EXPECTED_CLIENT_SIZE[1]}；所有 ROI/HP 条坐标按该尺寸标定")
        return
    report.add(LEVEL_OK, "客户区尺寸", f"{width}×{height}")


def _check_dpi(report, dpi):
    if dpi is None:
        report.add(LEVEL_WARN, "系统 DPI",
                   "无法读取（现有代码没有 DPI 感知）",
                   "真机确认系统缩放为 100%（DPI=96）")
        return
    try:
        value = int(dpi)
    except (TypeError, ValueError):
        report.add(LEVEL_FAIL, "系统 DPI", f"返回值非法: {dpi!r}",
                   "真机把系统缩放改成 100%")
        return
    if value != EXPECTED_DPI:
        report.add(LEVEL_FAIL, "系统 DPI",
                   f"{value} ≠ {EXPECTED_DPI}（缩放约 {value / 96.0 * 100:.0f}%）",
                   "把 Windows 显示缩放改成 100% 并重新登录；"
                   "ROI/HP 条坐标对 DPI 敏感，程序没有 DPI 感知")
        return
    report.add(LEVEL_OK, "系统 DPI", f"{value}（100%）")


def _check_backend(report, pre, dry_run=False):
    if pre is None:
        report.add(LEVEL_WARN, "按键后端", "未取得 precheck_input() 结果",
                   "真机启动时确认 Interception 驱动已安装并重启")
        return
    mode = str(getattr(pre, "mode", "") or "").lower()
    ready = bool(getattr(pre, "ready", False))
    detail = str(getattr(pre, "detail", "") or "")
    if mode == "sendinput":
        report.add(LEVEL_OK, "按键后端",
                   "显式 SendInput（配置指定，不尝试 Interception）")
        return
    if dry_run:
        report.add(LEVEL_OK, "按键后端",
                   f"dry-run 不校验（配置={mode or 'auto'}，驱动就绪={ready}）")
        return
    if ready:
        report.add(LEVEL_OK, "按键后端", f"Interception 就绪（配置={mode}）")
        return
    report.add(LEVEL_FAIL, "按键后端",
               f"非 dry-run，但 Interception 不可用会回退 SendInput"
               f"（{detail or '驱动未就绪'}）",
               "以管理员运行 vendor\\interception\\command line installer\\"
               "install-interception.exe /install 并重启；确实要用 SendInput 时"
               "把 INPUT_BACKEND 显式设为 sendinput")
    return


def _check_config(report, config_report):
    if config_report is None:
        report.add(LEVEL_WARN, "配置校验", "没有可消费的 apply_custom_config 报告",
                   "main 必须把 apply_custom_config() 的 report 传进来")
        return
    errors = list(config_report.get("errors") or [])
    warnings = list(config_report.get("warnings") or [])
    if errors:
        # 一条错误一行，修复建议里带键名，避免“知道有错但不知道改哪”
        for error in errors:
            report.add(LEVEL_FAIL, "配置校验", str(error),
                       "修正 config_custom.yaml 对应键；不允许的键会静默保持默认值")
        return
    if str(config_report.get("used") or "") == "none":
        # 外置配置本身是可选的；缺失不是告警，否则 strict 模式会把默认启动拦掉
        report.add(LEVEL_OK, "配置校验", "未提供外置配置，使用 config.py 默认值")
        return
    if warnings:
        report.add(LEVEL_WARN, "配置校验", "; ".join(str(w) for w in warnings[:3]),
                   "按提示检查拼写/未安装 PyYAML")
        return
    report.add(LEVEL_OK, "配置校验", "无错误")


def _check_dependencies(report):
    """功能依赖矩阵 + 键位占位符按开关条件化判定。"""
    low_hp_action = str(cfg.LOW_HP_FALLBACK_ACTION or "town").strip().lower()

    if cfg.LOW_HP_FALLBACK_ENABLED:
        if low_hp_action == "town" and not cfg.CHANNEL_ACTION_ENABLED:
            report.add(
                LEVEL_FAIL, "依赖:低血兜底",
                "LOW_HP_FALLBACK_ACTION=town 但 CHANNEL_ACTION_ENABLED=False",
                "把 CHANNEL_ACTION_ENABLED 设为 True 并核对 TOWN_RETURN_STEPS 键序，"
                "或把 LOW_HP_FALLBACK_ACTION 改成 stop")
        elif low_hp_action == "town":
            report.add(LEVEL_OK, "依赖:低血兜底",
                       "town 回城依赖的换线/回城序列已启用")
        else:
            report.add(LEVEL_OK, "依赖:低血兜底", "策略=stop（不依赖回城序列）")

    if cfg.LOGIN_GUARD_ENABLED:
        roi = getattr(cfg, "LOGIN_GUARD_ROI", None)
        template = str(getattr(cfg, "LOGIN_GUARD_TEMPLATE_PATH", "") or "").strip()
        if not roi and not template:
            report.add(
                LEVEL_FAIL, "依赖:登录守护",
                "LOGIN_GUARD_ENABLED=True 但 ROI 与模板都未配置",
                "填 LOGIN_GUARD_ROI（相对坐标）或 LOGIN_GUARD_TEMPLATE_PATH，"
                "否则守护会静默禁用")
        else:
            report.add(LEVEL_OK, "依赖:登录守护",
                       "模板=" + (template or "未用") + f" ROI={roi}")

    channel_key = str(getattr(cfg, "KEY_CHANNEL_SELECT", "") or "").strip()
    town_key = str(getattr(cfg, "KEY_TOWN_SCROLL", "") or "").strip()
    if cfg.CHANNEL_ACTION_ENABLED:
        if not channel_key:
            report.add(LEVEL_FAIL, "键位:换线",
                       "CHANNEL_ACTION_ENABLED=True 但 KEY_CHANNEL_SELECT 为空",
                       "按游戏内设置填 KEY_CHANNEL_SELECT；空键会让整条序列中止")
        else:
            report.add(LEVEL_OK, "键位:换线", "KEY_CHANNEL_SELECT 已填写")
        if not town_key:
            level = (LEVEL_FAIL if (cfg.LOW_HP_FALLBACK_ENABLED
                                    and low_hp_action == "town")
                     else LEVEL_WARN)
            report.add(level, "键位:回城",
                       "KEY_TOWN_SCROLL 为空"
                       + ("，低血兜底会走回城" if level == LEVEL_FAIL else ""),
                       "按游戏内设置填 KEY_TOWN_SCROLL")
        else:
            report.add(LEVEL_OK, "键位:回城", "KEY_TOWN_SCROLL 已填写")
    else:
        # 条件化：换线没开时占位为空是正常状态，不告警
        report.add(LEVEL_OK, "键位:换线/回城",
                   "CHANNEL_ACTION_ENABLED=False，KEY_CHANNEL_SELECT/"
                   "KEY_TOWN_SCROLL 允许留空")

    if getattr(cfg, "DASH_ENABLED", False) and not str(
            getattr(cfg, "KEY_DASH", "") or "").strip():
        report.add(LEVEL_WARN, "键位:位移技",
                   "DASH_ENABLED=True 但 KEY_DASH 为空",
                   "填 KEY_DASH，否则位移赶路技不会生效")


# ── after_model：类别解析 / 名字来源 / warmup 耗时 ───────────────────
def _class_source(detector):
    """名字来源；兼容没有 class_name_source 的旧/假 detector。

    names 为空即“模型没有可用类名”，按旧 8 类兜底口径告警。
    """
    source = str(getattr(detector, "class_name_source", "") or "")
    if source:
        return source
    return "model" if (getattr(detector, "names", {}) or {}) else "legacy"


def after_model(detector, warmup=True, strict=None, warm_limit_ms=WARMUP_WARN_MS):
    """模型加载后的自检；warmup=True 时顺手完成预热并返回耗时。"""
    report = Report()
    strict = bool(cfg.PREFLIGHT_STRICT if strict is None else strict)
    if detector is None:
        report.add(LEVEL_FAIL, "模型实例", "detector 为 None",
                   "检查 YoloDetector 构造是否成功")
        return report.strict() if strict else report

    player_ids = sorted(getattr(detector, "player_ids", ()) or ())
    monster_ids = sorted(getattr(detector, "monster_ids", ()) or ())
    ladder_ids = sorted(getattr(detector, "ladder_ids", ()) or ())
    other_ids = sorted(getattr(detector, "other_player_ids", ()) or ())
    ignored_ids = sorted(getattr(detector, "ignored_ids", ()) or ())
    source = _class_source(detector)
    wildcard = bool(getattr(detector, "wildcard_monsters", False))

    # 新语义：至少要能解析出“主角类别 + 一个怪物类别”，否则打不了怪；
    # 梯子缺失只是换层不可用，不能当成错误。
    if player_ids:
        report.add(LEVEL_OK, "类别:主角", f"ids={player_ids}")
    else:
        report.add(LEVEL_FAIL, "类别:主角", "解析结果为空",
                   "在 config_custom.yaml 的 PLAYER_CLASS_NAMES 填模型里代表自己"
                   "角色的类名（左右朝向拆成多类时全部写上）；模型没有类名时"
                   "在模型同目录放 classes.txt 或 data.yaml")
    if monster_ids:
        report.add(LEVEL_OK, "类别:怪物",
                   f"ids={monster_ids}" + ("（通配 *）" if wildcard else ""))
    else:
        report.add(LEVEL_FAIL, "类别:怪物", "解析结果为空",
                   "MONSTER_CLASS_NAMES 填 \"*\" 或具体怪物类名；模型至少要有一个"
                   "可攻击的怪物类，否则启动后只会原地巡逻")
    if ladder_ids:
        report.add(LEVEL_OK, "类别:梯子", f"ids={ladder_ids}")
    else:
        report.add(LEVEL_WARN, "类别:梯子", "解析结果为空（模型没有梯子类，属正常状态）",
                   "换层入口由拓扑 ladder 边驱动，不需要梯子类；只有预览窗要画梯子框/做诊断时才加")
    if source == "legacy":
        # 兜底只 WARN 不 FAIL：旧 8 类模型仍能跑，但必须让用户知道是猜的
        report.add(LEVEL_WARN, "类别来源",
                   f"模型没有可用类名，已用旧 8 类兜底 ID（主角={player_ids} "
                   f"怪物={monster_ids} 梯子={ladder_ids}）",
                   "这类模型只能靠模型同目录的 classes.txt / data.yaml 提供类名；"
                   "没有名字表时 PLAYER_CLASS_NAMES / MONSTER_CLASS_NAMES 也映射不到 ID")
    else:
        label = {"model": "模型元数据", "classes.txt": "classes.txt",
                 "data.yaml": "data.yaml"}.get(source, source)
        count = len(getattr(detector, "names", {}) or {})
        report.add(LEVEL_OK, "类别来源", f"{label}（{count} 类）")
    if other_ids or ignored_ids:
        report.add(LEVEL_OK, "类别:路人/忽略",
                   f"路人={other_ids} 忽略={ignored_ids}")

    if warmup:
        try:
            warm_ms = float(detector.warmup())
        except Exception as exc:                                 # noqa: BLE001
            warm_ms = -1.0
            report.add(LEVEL_WARN, "模型预热", f"调用异常: {exc}",
                       "检查模型文件/推理设备；预热失败首帧会很慢")
        report.warm_ms = warm_ms
        if warm_ms < 0:
            report.add(LEVEL_WARN, "模型预热", "预热失败（返回负值）",
                       "检查模型文件与 DEVICE 配置，必要时先跑 --calib-image")
        elif warm_ms > float(warm_limit_ms):
            report.add(LEVEL_WARN, "模型预热",
                       f"{warm_ms:.0f}ms > {float(warm_limit_ms):.0f}ms",
                       "确认是否误用 CPU/未装 CUDA；实机上应约 30~80ms")
        else:
            report.add(LEVEL_OK, "模型预热", f"{warm_ms:.0f}ms")

    if strict:
        report.strict()
    return report


# ── 命令行入口（只跑 static；after_model 需要真实模型）──────────────
def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m src.preflight",
        description="启动前静态自检（不启动游戏、不加载模型）")
    parser.add_argument("--dry-run", action="store_true",
                        help="按 dry-run 口径检查按键后端")
    parser.add_argument("--strict", action="store_true",
                        help="把 WARN 升级为 FAIL")
    parser.add_argument("--custom-config", default="", metavar="YAML",
                        help="外置配置路径（默认 CUSTOM_CONFIG_PATH）")
    args = parser.parse_args(argv)

    from .custom_config import apply_custom_config
    config_report = apply_custom_config(
        args.custom_config or cfg.CUSTOM_CONFIG_PATH, strict=False)
    report = static(config_report=config_report, dry_run=args.dry_run,
                    strict=args.strict)
    for line in report.lines():
        print(line)
    print("-" * 60)
    print(f"自检结果：{report.status}（FAIL={len(report.fail_lines())}，"
          f"WARN={len(report.warn_lines())}）")
    return 0 if not report.has_fail else 3


if __name__ == "__main__":
    sys.exit(main())
