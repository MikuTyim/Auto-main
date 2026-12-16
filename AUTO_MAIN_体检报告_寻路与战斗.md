# Auto-main 寻路/巡逻 + 战斗/技能 · 只读功能体检报告

- 仓库：`https://github.com/MikuTyim/Auto-main.git`
- 检出：`/workspace/Auto-main-w15zeoco`，HEAD `112ffca Update README.md`
- 体检日期：2026-12-16
- 判定基线：**Auto-main 实际代码**（`src/` 8 个文件，共 1589 行：`main.py 410`、`controller.py 226`、`detector.py 238`、`ui_detector.py 222`、`utils.py 147`、`window_manager.py 111`、`config.py 81`、`__init__.py 4`）。
  MSBot-CN 的「地图 JSON 拓扑 + A* + executor + combat_fsm」是团队目标架构，**不作为本仓库已实现来记账**。

---

## 0. 证据方法与局限（先说清楚可信度）

| 手段 | 结果 |
|---|---|
| `python3 -m compileall -q src tools` | **通过**，全部文件语法有效 |
| 依赖可用性 | 沙箱内 `numpy` / `cv2` / `ultralytics` / `pywin32` / `mss` **均未安装**；未按约束安装任何依赖 |
| 静态阅读 | 全部 8 个源文件 + `tools/verify_yolo_logic.py` 逐行读完 |
| 行为验证 | 对 `numpy`/`ultralytics` 打桩（`sys.modules` 注入，**不落盘、不改仓库**），直接驱动 `controller.py` + `utils.py` 纯逻辑，实测动作序列（见 §6 附录） |
| 未验证 | `main.py` 主循环、`detector._parse`（需 ultralytics）、截图/按键（需 Windows）；这三块只做静态判定 |
| 数据缺口 | 仓库 `.gitignore:26-28` 忽略 `*.pt`，`models/best.pt` **不在仓库**。类别清单只能引用 `README.md:51-64` 与 `config.py:26-27` 注释，无法核实模型真实 `names` |

> 关键前提（贯穿全文）：本仓库**没有角色世界坐标**，只有屏幕像素。`PLAYER_ANCHOR_X/Y = 0.50/0.58`（`config.py:60-61`）假定角色永远在画面中下方。所以「闭环」实际是**屏幕空间闭环**，不是地图空间闭环——这是后面几乎所有缺失项的同一个根因。

---

## 1. 结论摘要

一句话：**Auto-main 是一个「同屏最近怪贴身攻击器」原型，寻路与巡逻层为零，战斗层只有单键平A。** 按下方总表 27 个核对条目：已实现 1、半成品有坑 9、完全缺失 17。

| 能力域 | 判定 | 一句话 |
|---|---|---|
| 同层移动 | 半成品有坑 | 只有 `dx` 符号驱动的开关键控，无平台边界、无卡墙处理 |
| 跨平台 | 基本缺失 | 只有「跳一下」，无下跳、无爬绳、无落点校验、无失败换边 |
| 卡死脱困 | 完全缺失 | 没有任何停滞判据；唯一的救命手段是 F12 人肉急停 |
| 巡逻 | 完全缺失 | 视野内没怪就原地待机，且永不主动离开 |
| 战斗 | 半成品有坑 | 有选敌/转向/平A/补药；无群攻、无 Buff、无拾取、无命中校验 |
| 目标新鲜度 | 半成品有坑 | 跳帧复用有了，但目标零 TTL、无 track id、掉帧即弃 |
| 仇恨 | 完全缺失 | 无任何 aggro 概念 |

**运营后果**：把它放到多层地图上，实际行为是「打完屏幕上这几只 → 站住不动 → 怪刷在视野外就永久挂机」。掉下平台一次即永久待机（下方目标被 `ALLOW_BELOW_LAYER_TARGET=False` 显式屏蔽）。因此当前版本不具备练级闭环能力。

---

## 2. 总表（按 P0 → P1 → P2）

### P0 · 阻断「能练级」的核心缺失

| # | 能力项 | 状态 | 关键证据（文件:行） | 备注 |
|---|---|---|---|---|
| P0-0 | 角色世界坐标 / 地图拓扑 | **完全缺失** | 全局无世界坐标；`config.py:60-61` 用固定锚点代替；无 `map_data`、无 A* | 根因项，卡住下面全部 |
| P0-1 | 巡逻：随机/覆盖路线 | **完全缺失** | `main.py:318-320` 无怪 → `set_direction(None)` 待机 | 视野外刷新永不被发现 |
| P0-2 | 巡逻：到达刷新/换台决策 | **完全缺失** | 无航点、无台概念、无计时 | 同上 |
| P0-3 | 卡死脱困：判据/计时/逃生 | **完全缺失** | 全仓库无位移停滞检测；仅 `main.py:384` 连续 20 次异常退出 | 卡墙 = 无限按方向键 |
| P0-4 | 爬绳 / 脱绳 | **完全缺失** | `config.py:36-41` 无上/下键位；`detector.py:176-181` 把 `Ladder`(id=1) 丢弃 | 模型已能识别绳，白扔 |
| P0-5 | 平台边界保护 | **完全缺失** | 控制器输入只有 `dx`（`controller.py:144-150`）；`Ground`(id=0) 被丢弃（`detector.py:176-181`） | 追怪直接走下平台 |
| P0-6 | 防空挥 / MISS 校验 | **完全缺失** | `controller.py:167-173` 只看距离就按 E，无命中回执 | 对尸体、越层怪持续挥空 |

### P1 · 半成品的主要坑

| # | 能力项 | 状态 | 关键证据 | 坑 |
|---|---|---|---|---|
| P1-1 | 下跳 | **完全缺失** | `config.py:51` `ALLOW_BELOW_LAYER_TARGET=False` | 掉层后无法上来，且下方怪永不选 → 死锁 |
| P1-2 | 落点校验 | **完全缺失** | `controller.py:154-164` 按空格后不看结果 | 跳跃纯开环 |
| P1-3 | 失败重试与换边 | **完全缺失** | 同上，无失败计数 | 不可达目标 → 每 0.8s 原地起跳，永不换目标（附录 C 实测） |
| P1-4 | 上跳抢占攻击 | 半成品有坑 | `controller.py:154-164` 在攻击分支（167）之前 `return` | 目标高 100px → 跳/打交替，永远跳一半 |
| P1-5 | 前后攻盒选敌 | 半成品有坑 | `utils.py:49-67` 仅 `dx+dy` 加权，无「是否在身前」判定 | 身后怪也选、也转身打 |
| P1-6 | 自动转向 | 半成品有坑 | `controller.py:110-124` `keyDown→sleep(0.02)→keyUp` 后同帧 `press(e)` | 20ms tap 可能不生效；未确认朝向就出手 |
| P1-7 | 目标丢失 / TTL | 半成品有坑 | `main.py:163` 用 1.0s 判定沿用，`main.py:172` 又用 0.45s；目标零 TTL | 0.45~1.0s 之间可能错锁路人 |
| P1-8 | 残影 / 尸体 | **完全缺失** | `detector.py:30-38` `Detection` 无 `track_id`、无 TTL | 死亡动画被当活怪继续打 |
| P1-9 | 跳帧复用（已实现但会被打穿） | 已实现 | `main.py:295-306`；错误路径 `detector.py:146-151` 返回空帧并覆盖缓存 | 一次推理异常就清空目标 |
| P1-10 | 单/群攻按怪数切换 | **完全缺失** | `config.py:39` 只有 `KEY_ATTACK="e"` | 群怪也单体 |
| P1-11 | 死亡检测 / 复活 | **完全缺失** | `main.py:287-293` 只打印「UI 无效/角色死亡？」告警 | 死亡后永久空转 |
| P1-12 | 按键后端静默降级 | 半成品有坑 | `controller.py:18-27` `pydirectinput` 失败即退 `pyautogui`，异常全被吞（`57-79`） | MS 是 DirectInput，pyautogui 按键常无效 → “在跑但不打” |

### P2 · 增强

| # | 能力项 | 状态 | 关键证据 | 备注 |
|---|---|---|---|---|
| P2-1 | Buff 定时 | **完全缺失** | 无 Buff 键位、无计时器（`config.py:36-41`） | — |
| P2-2 | 拾取 | **完全缺失** | 无 loot 键；YOLO 类别无 item（`README.md:55-64`） | — |
| P2-3 | 驻留 | **完全缺失** | 无驻留逻辑 | — |
| P2-4 | 仇恨 / 反击目标 | **完全缺失** | 纯视觉最近优先（`utils.py:80-114`） | 视觉方案下可用「受击方向」近似 |
| P2-5 | 选敌代价模型 | 半成品有坑 | `utils.py:67` 异层 `dy*2.2+100` 固定惩罚 | 未计入跳跃耗时/失败风险 |
| P2-6 | 到点容差 | 半成品有坑 | `config.py:46` `MOVE_DEADZONE=18` | 有死区但无「航点到达」概念 |
| P2-7 | 焦点抢占 | 半成品有坑 | `main.py:283` 每帧 `ensure_foreground` | 60Hz 抢前台，用户无法操作桌面 |
| P2-8 | 自检覆盖 | 半成品有坑 | `tools/verify_yolo_logic.py` 15 条断言，只覆盖解析/选敌/按键 | 无一条覆盖巡逻、爬绳、卡死、命中 |

计数：**已实现 1 / 半成品有坑 9 / 完全缺失 17**（本表共 27 行；§4 按六大能力域归并后为 25 条）。

---

## 3. Top P0 清单

### P0-0 没有世界坐标，一切寻路都是空中楼阁
**现象**：`main.py` 全程只用检测框的屏幕像素；`PLAYER_ANCHOR_X/Y`（`config.py:60-61`）把「我」硬编码在画面 (50%, 58%)。相机一滚动，屏幕坐标与世界坐标就不是线性对应（同屏 1366px 覆盖多远取决于缩放）。
**后果**：平台边界、航点、爬绳、卡死判据全都无法可靠实现——这不是「少写一个 if」，而是缺一层状态。
**最小修复**：新增 `src/navigation/world_state.py`
```python
class WorldState:                     # 单例，主循环每帧 update(img, dets)
    player_world: tuple[float, float]  # 世界像素坐标（由小地图黄点或相机位移积分得到）
    cam_offset: tuple[float, float]    # 世界->屏幕偏移，供 executor 反算 dx
    def to_screen(self, wx, wy): ...
```
**依赖**：小地图黄点定位（视觉组，`vision/minimap.py`）；无小地图时的降级方案是帧间模板匹配求相机位移。
**自检**：`tools/verify_world_state.py`——喂两帧合成图（已知位移 37px），断言 `player_world` 变化 = 37±1。

---

### P0-1 / P0-2 巡逻层为零：视野外无怪 = 永久挂机
**现象**：`main.py:318-320`
```python
elif target is None:
    self.controller.set_direction(None)
    action = f"待机（附近无怪，怪物{len(dets.monsters)}）"
```
**触发条件**：屏幕内怪物数 = 0，持续任意时长（已实测：`update_combat` 无目标直接 `set_direction(None)`，`controller.py:129-132`）。
**后果**：YOLO 只看得见客户区（1366×768，`config_default` 无任何越屏预测）。刷怪点在视野外 → 机器人战立不动直到人肉干预。练级收益 ≈ 0。
**最小修复**：新增 `src/navigation/patrol.py`
```python
class PatrolController:
    def __init__(self, span_px=900, dwell_s=2.5, timeout_s=12.0, rng=random.Random())
    def tick(self, now, monster_count, player_x) -> str | None
        # 返回 "left"/"right"/None + 内部状态机 IDLE_WAIT->SCAN->WALK->DWELL->SWITCH
```
状态机：无怪 `IDLE_WAIT 0.5s` → `SCAN`（原地左右各转一次，靠转身扩视野）→ `WALK` 横移到 `±span_px` → `DWELL dwell_s` → 超时 `SWITCH`（反向/换台）。台（segment）先按「屏幕内地面高度聚类」近似，不需要地图 JSON。
**依赖**：无（纯时序 + 现有 `set_direction`）；P0-0 落地后可换成航点。
**自检**：`tools/verify_patrol.py`——注入「30 帧无怪」序列，断言 `held_dir` 在 0.5s 后变为 non-None、12s 后方向取反、出现怪物时立刻退出巡逻。

---

### P0-3 卡死脱困完全缺失
**现象**：全仓库搜不到位移停滞判断。唯二刹车是 F12 全局热键（`main.py:137-157`）和连续 20 次异常（`main.py:384`）。
**触发条件**：撞墙（一直按住 → 角色贴墙不动）、被怪顶住、绳顶/台阶边、窗口失焦导致按键丢。任一种都会让 `held_dir` 长期保持同一方向，帧率/日志全部正常，没有任何异常——**静默失效**。
**红线相关**：当前也**不存在误触发**问题（因为压根没有判据）；但将来加判据必须遵守「`none none none` 待机/仅预览不得触发脱困」「战斗期间不判卡死」。
**最小修复**：新增 `src/engine/watchdog.py`
```python
class StuckWatchdog:
    def __init__(self, window_s=2.5, eps_px=6, combat_grace_s=8.0)
    def feed(self, now, player_world, in_combat: bool) -> StuckEvent | None
        # 仅在「有移动意图(held_dir!=None) 且 非战斗」时计时；位移<eps 累计 window_s -> 触发
    # 逃生序列：反向 0.35s -> 跳 -> 反向 0.5s -> 上报换台
```
**依赖**：P0-0 的 `player_world`（用屏幕坐标会被相机滚动污染）。
**自检**：`tools/verify_watchdog.py`——① 静止 2.6s 且 `held_dir="right"` → 触发 1 次；② `held_dir=None` 静止 10s → 不触发（红线）；③ `in_combat=True` 静止 10s → 不触发（红线）；④ 每帧移动 7px → 永不触发。

---

### P0-4 爬绳/脱绳缺失，而模型已经认得绳
**现象**：`config.py:36-41` 键位只有 `left/right/space/e/1/2`，**没有 up/down**。`detector._parse`（`detector.py:173-181`）只把 `player_ids={4}` / `monster_ids={2,3,5,6,7}` 分流，`Ladder`(id=1) 与 `Ground`(id=0) 只进 `dets` 列表画灰框，业务层拿不到。
**触发条件**：任何需要上下层的地图（本仓库面向的多层图全部命中）。
**后果**：配合 `ALLOW_BELOW_LAYER_TARGET=False`（`config.py:51`），角色一旦在低层，上层怪永不被选，且无法爬绳 → 永久低层滞留。
**最小修复**：新增 `src/navigation/ladder.py`
```python
@dataclass
class LadderSeg: x: float; y_top: float; y_bot: float; conf: float
def scan_ladders(dets) -> list[LadderSeg]        # 复用模型已有 id=1，无需重训
class LadderExecutor:
    def grab(self, seg, player_screen) -> bool   # 贴近 -> 按 up
    def release(self, direction) -> bool         # 跳 + 反向，防粘连
```
同时 `config.py` 增 `KEY_UP="up" / KEY_DOWN="down"`。
**依赖**：模型 `Ladder` 类（已有，需真机确认召回率）；`detector.py` 需要新增 `ladders` 字段（**跨层接口变更，须先与视觉组对齐**）。
**自检**：`tools/verify_ladder.py`——合成 `Detection(cls=1)` 序列，断言 ① `scan_ladders` 正确合并同列碎框；② 角色在绳左/右 60px 内选择正确方向；③ `release` 产生 `space`+反向键。

---

### P0-5 平台边界保护缺失 → 追怪坠落 → 与 P0-1 复合死锁
**现象**：`controller.py:144-150` 的决策输入只有 `dx`，没有任何「前方是否还有地面」的输入；`Ground`(id=0) 检测被丢弃（`detector.py:176-181`）。
**触发条件**：目标在同层但靠近平台边缘（`dx` 指向边缘外），或上方目标促使持续向边缘移动。附录 H 实测：`dx=300` 时无条件 `held_dir="right"`。
**后果**：角色走出平台坠落。掉到低层后：下方目标不选（`utils.py:62-63`）+ 不会爬绳（P0-4）+ 不会巡逻（P0-1）→ **永久待机**。这是最典型的「跑一晚上零经验」故障。
**最小修复**：新增 `src/navigation/edge.py`，用已有 cv2 做脚下探地，不引入新依赖：
```python
def walkable_ahead(img, player_bottom_center, direction, probe_px=56) -> bool
    # 在脚底下方 8~48px 的窄带内统计非背景像素；连续空洞 => 前面是悬崖
```
`controller.update_combat` 增加 `allow_walk: bool` 参数（默认 True），边界为 False 时改用「原地攻击」或「停步等目标靠近」。
**自检**：`tools/verify_edge.py`——构造两张合成图（有地面/悬崖），断言 `walkable_ahead` 分别 True/False；再断言 `update_combat(allow_walk=False)` 不产生 `down(right)`。

---

### P0-6 无命中校验 + 单技能：打不动、也不知道打没打中
**现象**：`controller.py:167-173` 只要 `dist <= ATTACK_RADIUS(250)` 且冷却到就 `press("e")`。全仓库没有怪物 HP 条识别、没有受击特效检测、没有伤害数字 OCR。附录 F 实测：**目标在身后 160px 也照样转身出手**。
**触发条件**：① 目标在上一层（`dy=-100` 时 `dist=100`，直接进入攻击分支）；② 目标是尸体/死亡动画；③ 目标被地形遮挡。
**后果**：对空挥、对尸体挥，技能命中率无人知晓，也不会因此换目标——「看起来在打，实际零伤害」。
**最小修复**：新增 `src/combat/hit_verify.py`
```python
class HitVerifier:
    def on_attack(self, now, target_box)
    def tick(self, now, dets) -> Literal["hit","miss","pending"]
        # 500ms 内目标框消失/位移>12px/出现受击色块 => hit；否则 miss
    # 连续 3 次 miss => 标记该目标 unreachable，加入 5s 黑名单
```
并给 `select_nearest_monster` 增加 `blacklist` 参数。群攻先用「3m 内怪数 >= 3 时切 `KEY_ATTACK_AOE`」的最简策略，不引入 FSM。
**自检**：`tools/verify_hit_verify.py`——纯时序注入：命中序列全 `hit`；无变化序列第 3 次转 `miss` 并把目标拉黑。

---

## 4. 逐项核对详情

### 4.1 同层移动

| 子项 | 判定 | 证据 |
|---|---|---|
| 目标 X 闭环 | 半成品有坑 | `controller.py:144-150` |
| 平台边界保护 | **完全缺失** | 无输入、`Ground` 被丢弃 |
| 到点容差 | 半成品有坑 | `config.py:46` + `controller.py:101-108` |
| 卡墙处理 | **完全缺失** | 全仓库无 |

**已实现的部分**：`controller.py:144-150` 是一个非阻塞的 bang-bang 控制：
```python
if dist <= ATTACK_STOP_RADIUS or abs(dx) <= MOVE_DEADZONE:
    self.set_direction(None)
elif dx > 0: self.set_direction("right")
else:        self.set_direction("left")
```
`set_direction`（`controller.py:81-94`）带同向去重，不会每帧重复 `keyDown`，这点是对的。

**坑 1（无速度闭环）**：只有 ±1 档，没有「近了降速」。`ATTACK_STOP_RADIUS=190` / `MOVE_DEADZONE=18` 两档之间靠 60FPS 反复切键，实测日志里就是左右小抖动。
**坑 2（无边界）**：见 P0-5，最致命。
**坑 3（无卡墙）**：撞墙时 `dx` 依然非 0，代码会一直按住，永远不会意识到「按了 2.5 秒没动」。
**坑 4（转身上限）**：`ensure_facing_target`（`controller.py:110-124`）用 `keyDown → sleep(0.02) → keyUp`。20ms 在 60FPS 下只有 1~2 帧，DirectInput 游戏经常丢；且它先 `set_direction(None)`（`controller.py:120`），会打断正在持续的方向键，下一帧才恢复 → 追怪时周期性顿挫。
**触发条件汇总**：目标靠近平台边缘 / 目标在身后 / 角色贴墙。

### 4.2 跨平台

| 子项 | 判定 | 证据 |
|---|---|---|
| 上跳 | 半成品有坑 | `controller.py:154-164` |
| 下跳 | **完全缺失** | `config.py:51` |
| 爬绳/脱绳 | **完全缺失** | `config.py:36-41`、`detector.py:176-181` |
| 落点校验 | **完全缺失** | 无 |
| 失败重试与换边 | **完全缺失** | 无 |

**上跳逻辑**（`controller.py:154-164`）：
```python
can_jump = (dy <= -JUMP_DY_THRESHOLD            # 目标在上方 >=55px
            and abs(dx) <= JUMP_HORIZONTAL_MAX  # 水平 <=130px
            and (now - self.last_jump_time) >= JUMP_COOLDOWN)
if can_jump: self._press(KEY_JUMP); return ...
```
坑：
1. **抢占攻击**：该分支在攻击分支之前 `return`（`controller.py:164`）。附录 B/C 实测：目标静止在正上方 100px，动作序列是 `跳 → 打 → 冷却 → 跳 → 打 …`，永远无法稳定输出。触发条件：任何 `55px ≤ |dy|` 且 `|dx| ≤ 130` 的可攻击目标。
2. **无失败判定**：跳完不检查 `dy` 是否变小。目标其实在另一张台（跳不到）→ 每 0.8s 起跳一次，无限循环，且**永不换目标**（选敌只看距离，不看失败历史）。附录 C 已复现。
3. **无落点校验**：起跳后不知道会落在哪；没有任何「落地后重新评估」的钩子。
4. **无下跳**：`dy > 0`（目标在下）时 `can_jump` 恒 False，而选敌阶段已经用 `ALLOW_BELOW_LAYER_TARGET=False`（`utils.py:61-63`）把它们全部判 `inf`，附录 G/静态可证。所以「下平台」这条路被彻底封死。
5. **无爬绳**：模型输出 `Ladder`（`README.md:56`）但 `detector.py:176-181` 不收集，`config.py` 也没有 `up/down` 键位。要爬绳必须同时补「识别收集」+「键位」+「贴绳定位」三件事。

**建议顺序**：先做边界（P0-5，纯 cv2，最便宜）→ 再做卡死（P0-3）→ 再做爬绳（P0-4，需要视觉组配合输出 `ladders` 字段）→ 最后才谈 A*（依赖世界坐标）。

### 4.3 卡死脱困

| 子项 | 判定 |
|---|---|
| 判据 | **完全缺失** |
| 计时 | **完全缺失** |
| 逃生动作 | **完全缺失** |
| 战斗/待机误触发 | 不适用（无判据即无触发），但也无保护 |

代码里与「脱困」最接近的只有两处，都不是脱困：
- `main.py:137-157`：F12 全局热键 → 人肉急停；
- `main.py:379-387`：单帧异常 20 次后退出进程。

`NONE` 指令语义方面：当前没有 `NavFrame`，也没有卡死判据，所以团队红线「`none none none` 不得触发脱困」「战斗期间不判卡死」暂时无冲突；**但引入 watchdog 时必须内建这两个闸门**，否则会在「怪打完了、站着等刷新」时误触发。

另外两个相关的静默失效点：
- **死亡不识别**：`main.py:287-293` 只在 HP/MP 双 0 时打一行 warning，不停止、不复活、不换线。
- **推理异常清空状态**：`detector.py:146-151` 异常时返回空 `FrameDetections`，`main.py:298` 直接覆盖 `last_frame_dets` → 下一帧 `dets.monsters` 为空 → 目标被清 → 松键。若异常持续（显存不足/OOM），表现就是「站着不动」。

### 4.4 巡逻

整体 **完全缺失**。证据：
- 无 `waypoint` / `patrol` / `route` 任何标识符（`src/` 全量 grep 为空）；
- 无地图数据目录（仓库只有 `src/`、`tools/`）；
- `main.py:318-320` 无目标 = 松键待机，是唯一的「没怪时」分支。

四个子项（随机/覆盖路线、驻留、到达刷新、换台决策）全部无实现。这不只是「少个功能」：它使 P0-4/P0-5 的后果放大成**不可恢复**——因为机器人自己不会走回来。

### 4.5 战斗

| 子项 | 判定 | 证据 |
|---|---|---|
| 前后攻盒选敌 | 半成品有坑 | `utils.py:49-67` |
| 自动转向 | 半成品有坑 | `controller.py:110-124` |
| 单/群攻按怪数切换 | **完全缺失** | `config.py:39` |
| Buff 定时 | **完全缺失** | 无 |
| 拾取 | **完全缺失** | 无 |
| 防空挥/MISS | **完全缺失** | 无 |

**选敌打分**（`utils.py:67`）：`dx + dy*(0.6 if 同层 else 2.2) + (0 if 同层 else 100)`。
- 没有「前方/后方」概念：附录 F 实测身后 160px 的目标被选中并出手。
- 异层固定惩罚 100+2.2·dy，未计入跳跃耗时与失败风险；`dy=170`（`TARGET_MAX_VERTICAL` 边界）仍可入选（附录 G 实测 169/170 选中、171 过滤）。
- 迟滞（`utils.py:104-109`）依赖调用方传入 `current_target`，而 `main.py:_update_target` 每帧用上一帧结果传参 —— 一旦有一帧检测为空就传 `None`，迟滞立即失效（附录 E）。

**攻击**：`dist <= 250` 即出手，没有 `dy` 上限、没有朝向确认、没有命中校验。`ATTACK_STOP_RADIUS=190` 松键，所以 190~250 区间是「边跑边打」——这点符合 README 的「非阻塞移动攻击」，是可取的。

**技能**：`config.py:39` 只有一个 `KEY_ATTACK = "e"`。没有技能表、没有按怪数切群攻、没有冷却模型（`ATTACK_DELAY=0.35` 是固定值，不反映实际技能 CD；真实 CD 更长时会在 CD 中空按）。

**Buff / 拾取**：`config.py:36-41` 只有 `left/right/space/e/1/2`，没有 buff 键、没有 loot 键；YOLO 类别（`README.md:55-64`）无掉落物类。

### 4.6 目标新鲜度与仇恨

| 子项 | 判定 | 证据 |
|---|---|---|
| 跳帧复用 | 已实现（有坑） | `main.py:295-306` |
| 玩家丢失沿用 | 半成品有坑 | `main.py:160-179` |
| 目标丢失 | 半成品有坑 | `main.py:181-192` |
| 残影/尸体 | **完全缺失** | `detector.py:30-38` |
| 仇恨 | **完全缺失** | — |

**跳帧复用**（这部分做对了）：`main.py:296-306` 按 `INFERENCE_INTERVAL=0.08` 推理，其余帧复用 `last_frame_dets`，确实修掉了「跳帧时目标突然消失」的老 bug。坑在异常路径（见 4.3）。

**玩家沿用**：`main.py:163` 判定能否把上一帧玩家传给 `select_player` 用的是 `< 1.0s`，而 `main.py:172` 判定能否沿用其**位置**用的是 `PLAYER_GRACE_SEC = 0.45s`。两个窗口不一致：
- 0.45~1.0s 之间：`player_pos` 已被置 `None`，但 `select_player` 仍拿到 1s 前的旧框做「就近跟踪」参考；
- `PLAYER_TRACK_MAX_DIST=260`（`config.py:63`）相当大，此时若有路人在旧位置 260px 内，会被锁成本体 → 对着路人跑过去。

**目标丢失**：`main.py:184-188` 目标为 `None` 就立刻清空 `target_detection`，零 TTL、零「最后已知位置」。后果：YOLO 单帧漏检 → 松键 → 下一帧重新选，迟滞被重置，两怪距离接近时来回切。

**残影/尸体**：`detector.py:30-38` 的 `Detection` 只有坐标 + conf + cls，没有 `track_id`、没有 `age`、没有「已死亡」标记。死亡动画仍会被 YOLO 框住 → 继续被选为目标 → 持续挥空（见 P0-6）。没有把 ultralytics 的 tracker（ByteTrack/BoTSORT，依赖里已有）接进来。

**仇恨**：无 aggro/受击反馈，选敌纯几何。视觉方案下可用「目标朝向变化 + 角色 HP 下降方向」做近似，但不属于 P0。

---

## 5. 缺失项落地路径（最小模块 / 接口 / 依赖 / 自检）

| 顺序 | 新模块 | 对外接口 | 依赖 | 自检脚本 | 是否触碰红线 |
|---|---|---|---|---|---|
| 1 | `src/navigation/edge.py` | `walkable_ahead(img, feet, dir, probe_px=56) -> bool` | cv2（已有） | `tools/verify_edge.py` | 否 |
| 2 | `src/engine/watchdog.py` | `feed(now, player_pos, in_combat) -> StuckEvent\|None` | 无（先用屏幕坐标，接受相机误差） | `tools/verify_watchdog.py` | **是**：必须内建 `none` 待机闸门 + 战斗期豁免 |
| 3 | `src/navigation/patrol.py` | `tick(now, monster_count, player_x) -> "left"\|"right"\|None` | 无 | `tools/verify_patrol.py` | 否（只产生方向意图） |
| 4 | `src/combat/hit_verify.py` | `on_attack() / tick(now, dets) -> hit\|miss\|pending` | 无 | `tools/verify_hit_verify.py` | 否 |
| 5 | `src/navigation/ladder.py` + `detector.ladders` 字段 | `scan_ladders(dets) -> list[LadderSeg]` | 模型 `Ladder` 类 + 视觉组改 `_parse` | `tools/verify_ladder.py` | **跨层**：`detector.py` 属视觉组，需先对齐 `FrameDetections.ladders` |
| 6 | `src/navigation/world_state.py` | `update(img, dets) / to_screen(wx,wy)` | 小地图定位（视觉组） | `tools/verify_world_state.py` | **跨层** |
| 7 | `src/navigation/topology.py` + `planner.py` | `build(map_json) -> Graph`、`astar(g, a, b)` | `map_data/`（本仓库不存在） | `tools/verify_topology_navigation.py` | 否 |

设计约束（照团队红线写进接口）：
- watchdog / patrol 的输入必须是「方向意图 + 是否战斗」，不能读 UI 或线程状态 → 保证 `none none none` 时无动作；
- 所有新模块必须是**纯函数或纯状态机**，输入 `now`/detections，输出意图，不直接调 `_press` → 才能在 Linux 沙箱跑离线自检。

**建议的验收门槛**（配合现有 `verify_*` 惯例）：
```bash
python -m compileall -q src tools
python -m tools.verify_yolo_logic      # 现有 15 条，需 numpy
python -m tools.verify_edge
python -m tools.verify_watchdog
python -m tools.verify_patrol
python -m tools.verify_hit_verify
```

---

## 6. 附录

### A. 复现命令（只读，不落盘）
```bash
cd /workspace/Auto-main-w15zeoco
python3 -m compileall -q src tools && echo COMPILE_OK      # 实测通过
python3 -c "import numpy"      # ModuleNotFoundError（cvv2/ultralytics/pywin32 同样缺失）
```

### B. 行为探针（`sys.modules` 打桩 numpy/ultralytics，仅驱动 controller/utils，不写仓库）
实测输出摘要：

| 场景 | 输入 | 实测结果 | 结论 |
|---|---|---|---|
| A 上跳代价 vs 同层 | 上方 dy=-170 / 同层 dx=260 | 选同层 Pig（475 vs 260） | 打分本身合理 |
| B 上方 100px | dy=-100, dx=0 | `press space`（不是 `press e`） | 上跳抢占攻击 |
| C 同上连续 3 帧 | 同上 | `跳 → 打 → 冷却 → 跳…` | 跳/打交替，无法稳定输出 |
| D 不可达上方 | dy=-100 | 每 0.8s 起跳，永不换目标 | 无失败重试/换边 |
| F 身后目标 | dx=-160 | `down left → up left → press e` | 无前后盒，未确认朝向即出手 |
| G 垂直边界 | dy=169/170/171 | 选中 / 选中 / 过滤 | `>` 边界含 170 |
| H 平台边界 | dx=300 | 无条件 `held right` | 无边界保护 |
| E 迟滞重置 | `current_target=None` | 直接按最近距离选 | 掉帧即失效 |

### C. 未能在沙箱验证的项
1. `main.py` 主循环时序（需 Windows + 窗口）；
2. `detector._parse` 的真实类别解析（需 `best.pt`，仓库 `.gitignore:26-28` 已排除）；
3. `Ladder` 类实际召回率（同上，无模型）；
4. `pydirectinput` vs `pyautogui` 在国服客户端的实际按键成功率；
5. HP/MP 颜色比例阈值是否可靠（属视觉组，`ui_detector.py:65-152`）。

---

## 7. 给团队的一句话交接

Auto-main 的**当前形态**是「单屏最近怪平A器」，可直接复用的资产是：`Detection/FrameDetections` 数据结构、`select_player` 的多 Player 锚点+跟踪、跳帧复用、非阻塞按键。**寻路（边界/爬绳/卡死/巡逻）与技能（群攻/Buff/命中）需要从零建**，且第一步不是写 A*，而是补「平台边界 + 卡死 + 巡逻」这三件不依赖地图数据的事，否则机器人连「跑一晚上不掉层」都做不到。
