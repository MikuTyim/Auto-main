# Auto-main 只读功能体检报告：生存与安全 + 测试/门禁

- 仓库：`https://github.com/MikuTyim/Auto-main.git`（本地 `/workspace/Auto-main-eincvr12`，HEAD `112ffca`，仅 1 个提交）
- 体检方式：Linux 沙箱静态阅读 + `python -m compileall` + 纯逻辑探针（不装依赖、不改代码、不提交）
- 代码规模：`src/` 8 个文件 1589 行（含 `tools/`），**与 MSBot-CN 目标架构无关**。README 描述的是本项目自身，不是 MSBot-CN
- 一句话结论：这是一个「YOLO 打怪小工具」，不是自动练级机器人。**血蓝半成品且失败方向危险；死亡、测谎、抢图、定时换线、断线重连五项全部缺失；无 CI、仅 1 个自检脚本。**

---

## 0. 总表

| # | 体检项 | 状态 | 优先级 | 核心证据 | 一句话结论 |
|---|---|---|---|---|---|
| 1 | 血蓝（HP/MP 读取、喝药、连续帧、迟滞、冷却、失败方向） | **半成品有坑** | **P0** | [controller.py](file:///workspace/Auto-main-eincvr12/src/controller.py#L206-L226)、[ui_detector.py](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L65-L152)、[config.py](file:///workspace/Auto-main-eincvr12/src/config.py#L75-L81) | 单帧即喝、阈值硬切无迟滞、HP/MP 共用冷却、读数非法时返回 1.0（=满血）→ **静默不喝药**；MP 见底被判"UI 无效"→ 永不补蓝 |
| 2 | 死亡 / 回城 / 复活 | **完全缺失** | **P0** | [main.py](file:///workspace/Auto-main-eincvr12/src/main.py#L287-L293)、[main.py](file:///workspace/Auto-main-eincvr12/src/main.py#L312-L317) | 只有一行"HP/MP 读数为 0（角色死亡？）"的日志；无状态机、无复活键、无回城、无重进 |
| 3 | 测谎小游戏 | **完全缺失** | P1 | 全仓 `grep 测谎` 命中 0（仅 `POTION_MIN_VALID` 注释提到"已死亡"） | 无识别、无处理、无报警；被测谎时只会继续对着空气打怪 |
| 4 | 抢图 / 来人 | **完全缺失**（仅有"识别"没有"处置"） | P1 | [main.py](file:///workspace/Auto-main-eincvr12/src/main.py#L169)、[main.py](file:///workspace/Auto-main-eincvr12/src/main.py#L206-L207)、[detector.py](file:///workspace/Auto-main-eincvr12/src/detector.py#L186-L219) | 路人只被计数并画成 `OTHER`；不换线、不换图、不停手、不报警；且路人可能被误锁成"我自己" |
| 5 | 定时换线 / 上下线宏 / 断线重连 | **完全缺失** | P2 | [main.py](file:///workspace/Auto-main-eincvr12/src/main.py#L371-L378) | 无调度器、无宏回放；窗口消失直接 `break` 退出，不重连 |
| 6 | 测试与门禁 | **半成品有坑** | P1 | [verify_yolo_logic.py](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py)、无 `.github/`、无 `pytest.ini` | 仅 1 个自检 15 项，**零覆盖 HP/MP 与喝药**；无 CI、无 compile 门禁；自检还硬依赖 torch/ultralytics |

---

## 1. P0 Top 清单（按危害排序）

| 编号 | 问题 | 触发条件 | 后果 | 位置 |
|---|---|---|---|---|
| **P0-1** | **补药失败方向错误：读不到血条 = 认为满血** | 分辨率/缩放不是 1366×768×100%、UI 被遮挡（死亡灰屏、过图黑屏、弹窗、分辨率变化） | `detect_hp_bar/detect_mp_bar` 返回 `1.0` → `auto_heal` 不喝药 → **站着被打死** | [ui_detector.py:76-77](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L76-L77)、[:128-129](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L128-L129)、[:115](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L115)、[:152](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L152) |
| **P0-2** | **空血/空蓝被当成"UI 无效"，禁止喝药** | MP 真的耗尽（技能抽蓝）、HP 真的见底 | `POTION_MIN_VALID=0.01` 一刀切：`0.005` 不按、`0.011` 才按；MP=0 时**永远**不补蓝 → 攻击变成空挥，软锁死 | [controller.py:216-222](file:///workspace/Auto-main-eincvr12/src/controller.py#L216-L222)、[config.py:81](file:///workspace/Auto-main-eincvr12/src/config.py#L81) |
| **P0-3** | **死亡无处置，进入"永动空转"** | 角色死亡 | 尸体不再被识别为 Player → `player is None` → 每帧只松方向键 + 打日志，**无限循环、永不恢复**；同时仍在按 `e` 吗？不会，但也不会复活 | [main.py:312-317](file:///workspace/Auto-main-eincvr12/src/main.py#L312-L317) |
| **P0-4** | **急停不可靠：F12 依赖未安装的 pynput** | 干净环境 `pip install -r requirements.txt` | `from pynput import keyboard` 失败 → 只打一条 warning，程序继续跑；此时唯一可靠的停止手段是 Console 的 Ctrl+C | [main.py:137-157](file:///workspace/Auto-main-eincvr12/src/main.py#L137-L157)、`requirements.txt` 无 `pynput` |
| **P0-5** | **按键可能发给非游戏窗口** | `SetForegroundWindow` 被系统前台锁拒绝（Windows 常见）、用户切走窗口 | `ensure_foreground()` 返回值被丢弃（[main.py:283](file:///workspace/Auto-main-eincvr12/src/main.py#L283)），`pydirectinput` 发键给**当前前台窗口** → 在浏览器/聊天框里疯狂打 `e/1/2/左右` | [window_manager.py:74-84](file:///workspace/Auto-main-eincvr12/src/window_manager.py#L74-L84)、[main.py:283](file:///workspace/Auto-main-eincvr12/src/main.py#L283) |

> 这 5 条构成一条完整的事故链：**血条读歪(P0-1) → 不喝药(P0-2) → 死亡(P0-3) → 无人复活、原地空转到天荒地老**；期间还可能把按键打进别的窗口(P0-5)，且按不了 F12(P0-4)。

---

## 2. 逐项核对（含证据与复现）

### 2.1 血蓝 —— 半成品有坑

**A. 读取口径：固定像素 ROI + HSV 色彩占比**

- ROI 基于 1366×768 写死：`HP_BAR_REGION={"x":503,"y":750,"w":105,"h":14}`、`MP_BAR_REGION={"x":611,...}`（[config.py:75-77](file:///workspace/Auto-main-eincvr12/src/config.py#L75-L77)），由 `scale_region()` 按帧尺寸等比缩放（[ui_detector.py:19-32](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L19-L32)）。
- 判定口径 = **彩色像素数 / ROI 像素总数**：HP 数红+绿（[ui_detector.py:84-102](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L84-L102)），MP 只数蓝（[ui_detector.py:135-139](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L135-L139)）。
- 坑 1：**这不是"血条填充比例"，而是"ROI 内红绿面积占比"**。ROI 只要不是像素级贴合血条（含边框、数字、渐变、半透明底），满血也读不到 1.0，0.5 阈值就整体偏移。需真机校准，无法在 Linux 验证。
- 坑 2：HP 同时接受红与绿。画面底部中央任何红/绿元素（技能冷却、地面、他人血条）落入 ROI 都会抬高读数。
- 坑 3：缩放用 `img.shape` 等比拉伸，**非 16:9 或带黑边的窗口会让 ROI 漂移**，漂移后读数可能落到 0（触发 P0-1/P0-2）或误读高。

**B. 自动喝药：单帧触发，无任何确认**

```python
# controller.py:206-226
if (now - last_heal_time) < HEAL_COOLDOWN:   # 共用冷却
    return last_heal_time
if hp_percent > POTION_MIN_VALID and hp_percent < HP_THRESHOLD:
    self.heal()
```
- 冷却是 HP/MP **共用**一个 `last_heal_time`（`HEAL_COOLDOWN=0.3`，[config.py:80](file:///workspace/Auto-main-eincvr12/src/config.py#L80)）：HP 刚喝完，MP 再低也要等 0.3s（实测见 §5-B）。
- HP 与 MP 同一帧都低时，会**同一 tick 连按 `1` 和 `2`**（实测 `['1','2']`），没有先后与间隔。
- 写回时间加了 0~30ms 随机抖动（[controller.py:224](file:///workspace/Auto-main-eincvr12/src/controller.py#L224)），只是防风控节拍，不解决任何状态问题。
- **无药水耗尽检测**：背包没药时按 `1` 不会有任何反馈，脚本会以 3.3 次/秒永久按下去。

**C. 连续帧确认：无**

`main.py` 每帧直接 `auto_heal(hp, mp, ...)`（[main.py:284-286](file:///workspace/Auto-main-eincvr12/src/main.py#L284-L286)），没有 N 帧滑窗、没有中值/均值滤波、没有"读数跳变视为无效"的判定。YOLO 那侧有跳帧复用，血条这侧完全没有。

**D. 迟滞：无**

`HP_THRESHOLD=MP_THRESHOLD=0.5` 是硬阈值（[config.py:78-79](file:///workspace/Auto-main-eincvr12/src/config.py#L78-L79)）。实测 `0.499 → 按`、`0.501 → 不按`，没有 0.5→0.7 的回差带。后果：血量在阈值附近抖动时会**反复喝药**；而如果药水是固定恢复量，也会在 51% 这个高水位浪费药。

**E. 失败方向：反了（最严重）**

| 情况 | 返回 | 后果 |
|---|---|---|
| ROI 越界 / 取不到（[ui_detector.py:76-77](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L76-L77)） | `1.0` | 认为满血，不喝 |
| `total_pixels==0` 兜底（[:115](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L115) / [:152](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L152)） | `1.0` | 同上 |
| 真正空血/空蓝 | `≈0.0` | 被 `POTION_MIN_VALID` 判定为"UI 无效"，**也不喝** |

即两头都通向"不喝药"，只有中间区间会喝。安全系统里这叫 **fail-unsafe**。

**F. 死代码**

`UIDetector.need_heal()/need_mp()`（[ui_detector.py:168-174](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L168-L174)）全仓无调用方，`main` 走的是 `auto_heal` 里另一套判断。两套阈值逻辑并存，改参数时容易只改一边。

---

### 2.2 死亡 / 回城 / 复活 —— 完全缺失

**证据**
- 全仓对"死亡"的唯一处理：连日志都只是**问号**——
  ```python
  # main.py:287-293
  if (self.hp_percent <= POTION_MIN_VALID and self.mp_percent <= POTION_MIN_VALID ...):
      logger.warning("HP/MP 读数均为 0（UI 无效/角色死亡？）——已停止补药；...")
  ```
  它既不能区分"UI 读歪"和"角色死亡"，也不改变任何行为，5 秒限频打印一条。
- 无 `复活/回城/town/revive/respawn` 任何标识符（grep 0 命中）。
- 死亡后表现推演：角色变墓碑/幽灵，YOLO 的 `Player` 类大概率不再命中 → `_update_player` 在 `PLAYER_GRACE_SEC=0.45s` 后清空 → 主循环走 `player is None` 分支（[main.py:312-317](file:///workspace/Auto-main-eincvr12/src/main.py#L312-L317)），只松方向键、每 2s 打一条 `[状态] ... 玩家=None`。**没有任何超时升级、没有报警、没有退出**，只能人工发现。这是标准的"僵尸进程"。
- 也没有"重进地图/恢复路线"的概念：项目没有地图/路线/坐标系统，`src/` 里只有检测+按键，所谓"恢复"目前无宿主。

**误判风险**：该 warning 的判据是 `hp<=0.01 且 mp<=0.01`，过图黑屏、切图加载、窗口最小化（截图返回 `None` 会 `continue`，但若返回黑图则两读数都是 0）都会命中，日志会把人往"死亡"方向误导。

---

### 2.3 测谎小游戏 —— 完全缺失

- `grep -i "测谎|quiz|captcha|timer|scheduler|macro"` 在全仓 `src/`+`tools/`：**0 命中**（命中只出现在本报告自身）。
- 没有弹窗识别、没有按键应答、没有超时报警，也没有"检测到未知 UI 变化就停手"的兜底。
- 现实后果：被 GM 测谎时，脚本继续 `e` 攻击、继续左右移动，测谎必然失败 → 封号风险。本项目连"当前画面是否还是正常战斗画面"都没有判断（无模板匹配、无画面指纹）。
- 归为 **缺失**，不是半成品。

---

### 2.4 抢图 / 来人 —— 完全缺失（只有识别，没有处置）

**已有的一半**
- `Player` 类被严格从怪物列表剔除（[detector.py:176-181](file:///workspace/Auto-main-eincvr12/src/detector.py#L176-L181)），路人只参与"选我自己"。
- 路人数量被统计成 `ignored_players`（[main.py:169](file:///workspace/Auto-main-eincvr12/src/main.py#L169)），并画成紫色 `OTHER` 框（[main.py:206-207](file:///workspace/Auto-main-eincvr12/src/main.py#L206-L207)）。

**缺的另一半**
- 这个计数**只用于日志和画面文字**（[main.py:242](file:///workspace/Auto-main-eincvr12/src/main.py#L242)、[main.py:359-363](file:///workspace/Auto-main-eincvr12/src/main.py#L359-L363)），无分支、无阈值、无冷却、无换线换图、无停手、无报警。`ignored_players>0` 时行为与 0 时**完全一致**。

**误判风险（这条是真坑）**
- `select_player` 的兜底是"锚点 420px 内离锚点最近的 Player"（[detector.py:196-219](file:///workspace/Auto-main-eincvr12/src/detector.py#L196-L219)）。锚点固定 `(0.50, 0.58)`。若有人站在你角色附近（抢图场景恰恰如此），跟踪一旦断 0.45s 以上，就会把**路人锁成自己**；随后 `update_combat` 用这个假坐标算 `dx` 去移动，角色会朝错误方向跑甚至卡墙。
- 更隐蔽：锁错之后 `select_player` 的"上一帧 260px 内优先"会**持续跟随路人**，越走越远也不会自愈。
- 另一个不一致：`_update_player` 里"上一帧可信"的窗口写死 `1.0s`（[main.py:163](file:///workspace/Auto-main-eincvr12/src/main.py#L163)），而 grace 配置是 `0.45s`。等于**多信任 0.55s 的过期坐标**，对着空地打。

---

### 2.5 定时换线 / 上下线宏 / 断线重连 —— 完全缺失

- 无调度器、无时间轴、无宏录制/回放（`grep 宏|定时|schedule|timer` 0 命中）。唯一的"时间"逻辑是攻击/跳跃/喝药冷却与 2s 状态日志。
- 无"开始/停止重置"概念：所有冷却状态只存在于内存 `GameController` 实例里，进程退出即丢；也没有暂停/恢复接口。
- 断线重连：窗口消失时不是重连而是**退出**——
  ```python
  # main.py:371-378
  except pywintypes.error as e:
      self.controller.release_all()
      self.window_hwnd = find_game_window()
      if not self.window_hwnd:
          logger.error("❌ 游戏窗口已关闭，退出")
          break
  ```
  同层还有个更粗的熔断：任何异常累计 20 次就 `break`（[main.py:384-386](file:///workspace/Auto-main-eincvr12/src/main.py#L384-L386)）。两者都是"停机"，不是"重连"。
- 上下线（登录器/选区/输入密码）完全没有。

---

### 2.6 测试与门禁 —— 半成品有坑

**现状**
- `tools/` 只有 **1** 个自检：[verify_yolo_logic.py](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py)，4 组 15 项断言（README 称"通过 15，失败 0"）。
- 无 `.github/`，**无 CI**，无 `pytest/unittest`，无 lint 配置。
- `compileall` 通过（见 §5-A），但**没有任何门禁会跑它**。

**已覆盖**：Player 不混入 monsters、锚点/跟踪选本体、同层优先/迟滞/异层过滤、控制器按住-松键-攻击-release_all。

**覆盖缺口（按危害排序）**

| 缺口 | 为什么致命 |
|---|---|
| **`auto_heal` 零测试** | 这是唯一的安全阀，P0-1/P0-2 两个 bug 都在里面，现有自检完全没碰（`grep auto_heal tools/` 无命中） |
| **`ui_detector` 零测试** | HP/MP 解析、缩放、越界兜底全无覆盖；失败方向错误（返回 1.0）没人发现 |
| **`main` 主循环零测试** | 状态机（无玩家/无目标/异常熔断/焦点）全靠人肉烟测 |
| **`YoloDetector.__init__` 类别解析零测试** | 自检用 `__new__` 手工塞 `_name_by_id/player_ids`，真正按 `names` 推导的代码（[detector.py:93-108](file:///workspace/Auto-main-eincvr12/src/detector.py#L93-L108)）和 `CLASS_*` 兜底分支**从未执行** |
| **无边界值** | `TARGET_MAX_VERTICAL=170`、脚底差 `44/45/46`、`POTION_MIN_VALID=0.01` 附近都没有断言 |

**分层问题**：`verify_yolo_logic` 为了测纯逻辑，导入了 `src.detector`，而后者在模块顶层 `from ultralytics import YOLO`（[detector.py:20](file:///workspace/Auto-main-eincvr12/src/detector.py#L20)）。**于是"离线自检"实际需要 torch/ultralytics/numpy**，Linux CI 上不装 2GB 依赖就跑不了——当前沙箱即为此报错（§5-C）。这是把"业务逻辑"和"推理框架"耦合在一个 import 上的直接代价。

---

## 3. 建议（最小模块 / 接口 / 依赖 / 自检）

> 下列均为**建议**，本次未改动任何代码。

### P0（先做，做完才谈扩展）

**P0-1/P0-2 血蓝状态机** — 新增 `src/health/potion_manager.py`（纯 Python，零依赖）
```python
class PotionManager:
    def update(self, hp: float | None, mp: float | None, now: float) -> list[str]:
        """hp/mp 为 None 表示"读数无效"（UI 层不再用 1.0 冒充满血）。
        返回本轮要按的键，如 ['1'] / ['2']。"""
```
- 关键约定：`ui_detector` 越界/取不到时返回 `None`，**不再返回 1.0**；`0.0` 是合法读数（空血），不特殊对待。
- 连续帧确认：同向连续 3 帧才动作（3 帧约 50ms@60fps，不会误伤）。
- 迟滞：`HP_HEAL_ENTER=0.55` / `HP_HEAL_EXIT=0.75`，MP 同理；进入后一直补到 EXIT 才停。
- 冷却：HP、MP **各自独立** `last_time` 与 `cooldown`。
- 无药检测：按键后 1.2s 内读数未上升 → 累计；连续 3 次 → 返回 `['__ALARM_NO_POTION__']` 由上层停机报警。
- 自检 `tools/verify_potion_manager.py`：注入假时钟 + 假读数序列，断言"单帧抖不动手""0.0 会喝""升到 EXIT 才停""无药 3 次报警""HP/MP 冷却互不阻塞"。**无需 cv2/torch**。

**P0-3 死亡守卫** — 新增 `src/safety/death_guard.py`（零依赖）
```python
class DeathGuard:
    def update(self, hp_valid: bool, hp: float, player_seen: bool, now: float) -> str:
        """返回 NORMAL / SUSPECT / DEAD / RECOVERING / RECOVERED"""
```
- `DEAD` 判据（满足任一，且持续 ≥1.5s）：①`hp_valid and hp<=HP_DEAD_EPS` 连续 N 帧；②`player_seen` 连续 5s 为 False 且 `FrameDetections.players` 一直为空。
- 动作：`controller.release_all()` → 按复活/回城键（新增 `KEY_REVIVE`/`KEY_TOWN_SCROLL`）→ 每 2s 重试，最多 5 次 → 仍失败则停机 + 告警（日志 WARNING + 可选 `winsound.Beep`）。
- 由于本项目**没有地图/路线系统**，"恢复后重进地图"只能退化为"回到安全点后把控制权交回主循环"；真正的重进需要先补 §2.5 的地图能力，别再假装它存在。
- 自检 `tools/verify_death_guard.py`：喂"HP 正常→0→0→0"序列断言进 DEAD；喂"过图黑屏 3 帧"断言**不**进 DEAD（防误判）。

**P0-4/P0-5 输入安全闸** — 新增 `src/safety/input_gate.py`
- `ensure_foreground_strict(hwnd) -> bool`：发键前必须为 True，否则本轮**跳过所有按键**并累计；连续 10 次失败 → 停机报警（fail-closed）。
- 把 `main.py:283` 改成检查返回值；`pydirectinput` 调用全部收口到 `InputGate.press/key_down/key_up`。
- `requirements.txt` 补 `pynput`；`F12` 监听器启动失败时，**拒绝进入主循环**（或在预览窗画红字"急停不可用"并要求 `--force`）。
- 自检 `tools/verify_input_gate.py`：用假 `win32gui`（`sys.modules` 注入）断言"前台失败→0 次按键""连续失败→停机"。

### P1

**抢图/来人 `src/safety/player_guard.py`**
- `count_foreign(dets, me) -> int`（= `len(players)` 减去本体），连续 10 帧 ≥1 且距离 <300px → 返回 `HOSTILE`。
- 最小处置（没有换线系统时）：停止攻击 3s → 报警 → 可选按 `CHANGE_CHANNEL_KEY`；误判冷却 60s。
- 顺带修 `select_player` 的误锁：给"锚点兜底"加"必须在画面下方 1/3 且宽高比合理"的硬约束，并在 `main.py:163` 把写死的 `1.0` 换成 `PLAYER_GRACE_SEC`。

**测谎 `src/vision/lie_detector.py`**
- 依赖 cv2 + 1 张真机截图模板；`matchTemplate` 比对固定弹窗区域，>0.85 视为测谎。
- 处理：按提示顺序点 `1/2/3/4`（可配置序列）；不识别具体题型就**停手 + 报警**，别硬猜。
- 自检 `tools/verify_lie_detector.py`：用合成图断言"命中/未命中"，需 cv2（L2 层）。

**门禁 `.github/workflows/ci.yml`**
- `on.push.branches: [main, master]`（注意仓库默认分支是 `main`，别再只写一个）。
- L0：`python -m compileall -q src tools`（零依赖，最快，先跑）。
- L1：纯逻辑自检（`verify_potion_manager` / `verify_death_guard` / `verify_input_gate` / `verify_yolo_logic`），只装 `numpy`；为此把 `detector.py` 的 `from ultralytics import YOLO` 下沉到 `YoloDetector.__init__` 内（**这属于改 `src/`，需找对应角色确认**）。
- L2（可选）：装 `opencv-python-headless` 跑 `ui_detector`/`lie_detector` 合成图测试。
- L3 真机项**不进 CI**：窗口截图、真实按键、分辨率校准，写成 `tools/README` 清单人工过。

### P2

- 定时/换线/上下线：`src/automation/scheduler.py`（`now` 注入式时间轴 + `start/stop/reset`），断线重连先做"检测窗口消失 → 重新 `find_game_window` → 重试 3 次 → 仍失败才退出"。
- 卡死脱困：连续 N 秒 `target_dist` 不下降且方向键一直按住 → 反向/跳跃脱困。
- 环境可复现：`requirements.txt` 里 `opencv-python>=5.0.0`、`numpy>=2.4.0`、`torch>=2.5.0` 下限偏高，干净环境可能解析失败（本次未联网验证），建议先锁定到实测可用版本并生成 `requirements.lock`。

---

## 4. 判定汇总（按要求口径）

| 项 | 判定 |
|---|---|
| 血蓝 | **半成品有坑**（读数口径脆弱、单帧触发、无迟滞、冷却共用、失败方向反了） |
| 死亡/回城/复活 | **完全缺失** |
| 测谎 | **完全缺失** |
| 抢图/来人 | **完全缺失**（有检测、无处置；本体误锁是真实隐患） |
| 定时换线/上下线宏/断线重连 | **完全缺失** |
| 测试与门禁 | **半成品有坑**（1 个自检、0 覆盖安全路径、无 CI、自检还依赖 torch） |

---

## 5. 本次实际验证记录（可复核）

**A. 语法级（已跑）**
```
$ python -m compileall -q src tools   → exit=0（全绿）
```
（`__pycache__` 已清理，工作区保持干净，`git status` 无输出。）

**B. 纯逻辑探针（已跑，注入假时钟/假按键，不碰游戏）**

| 输入 | 实际按键 | 说明 |
|---|---|---|
| HP 0.499 | `['1']` | 阈值硬切，无回差 |
| HP 0.501 | `[]` | 51% 立即停止补药 |
| HP 0.005 | `[]` | **濒死被 `POTION_MIN_VALID` 拦下** |
| HP/MP 0.011 | `['1','2']` | 同一 tick 连按两个药 |
| HP 药刚按完、MP 0.20 | `[]` | 共用冷却，补蓝被延 0.3s |
| 脚底差 46px 的单只怪 | 仍被选中 | 同层判定边界 45px，46 即加 100 分惩罚但仍可选中 |
| 当前目标 B(118 分) vs 更优 A(100 分) | 保持 A | 迟滞生效（差 18 < 30 不切换）——这一项是**正常**的 |

**C. 未能执行（环境限制，非代码问题）**
- `python -m tools.verify_yolo_logic` → `ModuleNotFoundError: numpy`。按约束未安装依赖。
- 因此 README 里"通过 15，失败 0"**无法在本沙箱复现**；且该脚本 import `src.detector` 会连带 `ultralytics/torch`，在无 GPU 的 CI 上也偏重。
- 所有涉及真实截图、HP/MP ROI 校准、真实按键、死亡表现、测谎弹窗、抢图反应的结论，**只能真机验证**。

**D. 只读声明**：未修改任何 `src/` `tools/` 文件，未提交，未安装依赖。本报告是唯一新增文件（未跟踪）。
