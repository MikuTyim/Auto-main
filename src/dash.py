"""
职业位移赶路技（二段跳/瞬移）——第八阶段，默认关闭。

为什么单独成模块：
  · 位移技只在“纯赶路”时有意义：打怪、抓梯、下跳、拾取都要按键，抢键会把
    角色带偏甚至直接掉台；把这套判断收在一处，CombatFSM 只在走位分支上调一次，
    不动它的状态机结构；
  · DASH_ENABLED=False 或 KEY_DASH 为空时 step() 不读时钟、不发按键、不改状态，
    直接返回空串——与没接这个模块时的行为完全一致（verify【42】【45】守这条）。

安全边界（数值全部走配置，不在模块里写死）：
  · 剩余距离 ≤ DASH_BRAKE_DISTANCE → 停用（刹车距离，防冲过头）；
  · 剩余距离 < DASH_MIN_DISTANCE → 停用（短距离不值得按，也避免抖动连按）；
  · 有平台安全区间（x_bounds）时：朝前进方向离边界不足 PLATFORM_EDGE_MARGIN，
    或目标已经落在平台安全区间之外，都不按（防掉台，复用同一份边距配置）；
  · 爬梯/换台/下跳/接管/暂停/脱困由调用方通过 blocked 传进来，本模块只认 blocked；
  · 不抢键：上一键还没松开（controller 里仍有待松键）、或距上一次跳跃/攻击太近，
    这一帧直接跳过，宁可少按一下也不和攻击/跳跃/拾取抢键。
"""

from __future__ import annotations

import time

from . import config as cfg


class DashSkill:
    """位移赶路技的“该不该按、能不能按”。按键仍走 GameController 的既有接口。"""

    def __init__(self, controller, clock=None):
        self.controller = controller
        self.clock = clock or getattr(controller, "clock", time.time)
        self.uses = 0                 # 真正起手的次数（二段跳的第二下不重复计）
        self.presses = 0              # 实际按键次数（含二段跳第二下）
        self.skipped = 0              # 被安全条件挡下的次数
        self.consecutive = 0          # 当前这一串连按了几下
        self.last_use = float("-inf")
        self.last_reason = ""
        self._double_at = 0.0         # 二段跳第二下的到点时刻；0=无待补

    # ── 状态 ────────────────────────────────────────────────────────
    @property
    def enabled(self):
        """开关 + 键位都配好才算启用；任一缺失都静默禁用。"""
        return (bool(cfg.DASH_ENABLED)
                and bool(str(cfg.KEY_DASH or "").strip()))

    def reset(self):
        """暂停/接管/换图后清瞬态：不让上次的二段跳在恢复瞬间补出来。"""
        if not self.enabled:
            return                # 关闭态什么都不改，保证零行为差异
        self.consecutive = 0
        self._double_at = 0.0

    def cooldown_left(self, now):
        if not self.enabled:
            return 0.0
        return max(0.0, float(self.last_use)
                   + float(cfg.DASH_COOLDOWN_SEC) - float(now))

    def describe(self):
        return (f"键={str(cfg.KEY_DASH or '(空)')} 冷却={float(cfg.DASH_COOLDOWN_SEC):.1f}s "
                f"最小距离={float(cfg.DASH_MIN_DISTANCE):.0f}px "
                f"刹车={float(cfg.DASH_BRAKE_DISTANCE):.0f}px "
                f"二段跳={'开' if bool(cfg.DASH_ALLOW_DOUBLE) else '关'} "
                f"连续上限={int(cfg.DASH_MAX_CONSECUTIVE)}")

    # ── 判定 ────────────────────────────────────────────────────────
    def allow(self, now, distance, direction=None, player_x=None, bounds=None,
              blocked=""):
        """返回 (能否起手, 原因)。now/distance 由调用方给，方便假时钟测边界。"""
        if not self.enabled:
            return False, "未启用"
        if blocked:
            return False, str(blocked)
        if self.controller.down_jump_active():
            # 安全下跳是“按住下 + 点跳”的组合时序，中间插位移技必掉台
            return False, "下跳时序中"
        if player_x is None:
            return False, "玩家坐标缺失"
        try:
            dist = float(distance)
        except (TypeError, ValueError):
            return False, "距离无效"
        # 先判刹车：刹车距离比最小距离更近，优先报“刹车”更符合现场判断
        if dist <= float(cfg.DASH_BRAKE_DISTANCE):
            return False, f"进入刹车距离（{dist:.0f}px）"
        if dist < float(cfg.DASH_MIN_DISTANCE):
            return False, f"距离不足（{dist:.0f}px < {float(cfg.DASH_MIN_DISTANCE):.0f}px）"
        if bounds is not None and direction in ("left", "right"):
            left, right = float(bounds[0]), float(bounds[1])
            margin = float(cfg.PLATFORM_EDGE_MARGIN)
            px = float(player_x)
            gap = (right - px) if direction == "right" else (px - left)
            if gap < margin:
                return False, f"贴平台边界（余量 {gap:.0f}px < {margin:.0f}px）"
            # 目标已经在安全区间外（例如梯子 x 落在平台外侧）：再冲就一定掉台
            if dist > gap:
                return False, "目标超出平台安全区间"
        # 连续使用上限：停顿超过 DASH_CHAIN_RESET_SEC 才算新的一串
        if (now - float(self.last_use)) >= float(cfg.DASH_CHAIN_RESET_SEC):
            self.consecutive = 0
        if self.consecutive >= int(cfg.DASH_MAX_CONSECUTIVE):
            return False, f"连续使用已达上限 {int(cfg.DASH_MAX_CONSECUTIVE)}"
        left_s = float(self.last_use) + float(cfg.DASH_COOLDOWN_SEC) - float(now)
        if left_s > 0.0:
            return False, f"冷却中 {left_s:.2f}s"
        # 不抢键：controller 里还有没松开的键（攻击/跳跃/拾取都是 press→tick 松）
        if getattr(self.controller, "_pending_up", None):
            return False, "上一键尚未松开（不抢键）"
        gap_key = float(cfg.DASH_KEY_GAP_SEC)
        last_jump = float(getattr(self.controller, "last_jump_time", 0.0) or 0.0)
        if last_jump > 0.0 and (float(now) - last_jump) < gap_key:
            return False, "刚跳过（不抢键）"
        last_attack = float(getattr(self.controller, "last_attack_time", 0.0) or 0.0)
        if last_attack > 0.0 and (float(now) - last_attack) < gap_key:
            return False, "刚攻击过（不抢键）"
        return True, ""

    # ── 执行 ────────────────────────────────────────────────────────
    def step(self, now, distance, direction=None, player_x=None, bounds=None,
             blocked=""):
        """赶路分支每帧调一次；返回要拼进动作文本的片段（关闭时恒为空串）。"""
        if not self.enabled:
            return ""
        now = float(now)
        parts = []
        double_text = self._maybe_double(now, blocked)
        if double_text:
            parts.append(double_text)
        ok, reason = self.allow(now, distance, direction, player_x, bounds,
                                blocked)
        if not ok:
            self.last_reason = reason
            if reason not in ("冷却中", "未启用"):
                self.skipped += 1
            return "/".join(parts)
        key = str(cfg.KEY_DASH).strip()
        self.controller.press_key(key)
        self.uses += 1
        self.presses += 1
        self.consecutive += 1
        self.last_use = now
        self.last_reason = ""
        if bool(cfg.DASH_ALLOW_DOUBLE):
            self._double_at = now + max(0.0, float(cfg.DASH_DOUBLE_GAP_SEC))
        parts.append("位移技")
        return "/".join(parts)

    def _maybe_double(self, now, blocked):
        """二段跳第二下：到点、没被拦、按键已松开才补；关闭时不进这里。"""
        if not self._double_at:
            return ""
        if not bool(cfg.DASH_ALLOW_DOUBLE):
            self._double_at = 0.0
            return ""
        if now < self._double_at:
            return ""
        if blocked or getattr(self.controller, "_pending_up", None):
            return ""             # 等下一帧，别和还没松开的键叠在一起
        self._double_at = 0.0
        self.controller.press_key(str(cfg.KEY_DASH).strip())
        self.presses += 1
        return "位移技二段"
