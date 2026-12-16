# Auto-main 只读功能体检报告：生存与安全 + 测试/门禁

- 仓库：`https://github.com/MikuTyim/Auto-main.git`（本地 `/workspace/Auto-main-eincvr12`，HEAD `112ffca`，仅 1 个提交）
- 体检方式：Linux 沙箱静态阅读 + `python -m compileall` + 纯逻辑探针（不装依赖、不改代码、不提交）
- 代码规模：`src/` 8 个文件 1589 行（含 `tools/`），**与 MSBot-CN 目标架构无关**。README 描述的是本项目自身，不是 MSBot-CN
- 一句话结论：这是一个「YOLO 打怪小工具」，不是自动练级机器人。**血蓝半成品且失败方向危险；死亡、测谎、抢图、定时换线、断线重连、配置校验六项完全缺失；退出链路无 atexit/signal，硬杀进程会把方向键留在游戏里**；无 CI、仅 1 个自检脚本（15 项断言里至少 2 项是空转或名不副实）。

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
| 7 | 退出与防卡键（F12/pynput、atexit/signal、强杀、release_all 真实性） | **半成品有坑** | **P0** | [main.py:137-157](file:///workspace/Auto-main-eincvr12/src/main.py#L137-L157)、[main.py:390-402](file:///workspace/Auto-main-eincvr12/src/main.py#L390-L402)、[controller.py:81-98](file:///workspace/Auto-main-eincvr12/src/controller.py#L81-L98) | 只有一个依赖未声明的 F12；**无 atexit/signal**，`taskkill /F` 后方向键留在游戏里；`release_all` 可能"假成功" |
| 8 | 异常自愈（推理异常/窗口丢失/最小化/帧冻结/error_count） | **半成品有坑** | P1（含 1 条 P0） | [main.py:268-279](file:///workspace/Auto-main-eincvr12/src/main.py#L268-L279)、[main.py:371-386](file:///workspace/Auto-main-eincvr12/src/main.py#L371-L386)、[detector.py:144-151](file:///workspace/Auto-main-eincvr12/src/detector.py#L144-L151) | 窗口丢失/最小化→**静默无限空转**（无日志无重找）；推理异常永不升级；20 次熔断被每帧成功重置 |
| 9 | 日志与崩溃恢复 | **半成品有坑** | P1 | [main.py:40-55](file:///workspace/Auto-main-eincvr12/src/main.py#L40-L55)、[main.py:352-363](file:///workspace/Auto-main-eincvr12/src/main.py#L352-L363) | 状态日志**不含 HP/MP**；无轮转；崩溃只有 traceback，无退出原因归因 |
| 10 | 配置校验 | **完全缺失** | P1 | [config.py](file:///workspace/Auto-main-eincvr12/src/config.py#L74-L81)、[detector.py:93-108](file:///workspace/Auto-main-eincvr12/src/detector.py#L93-L108) | 零校验：阈值/半径/ROI 互相矛盾也能启动；模型类别名缺失静默兜底到硬编码 ID |

---

## 1. P0 Top 清单（按危害排序）

| 编号 | 问题 | 触发条件 | 后果 | 位置 |
|---|---|---|---|---|
| **P0-1** | **补药失败方向错误：读不到血条 = 认为满血** | 分辨率/缩放不是 1366×768×100%、UI 被遮挡（死亡灰屏、过图黑屏、弹窗、分辨率变化） | `detect_hp_bar/detect_mp_bar` 返回 `1.0` → `auto_heal` 不喝药 → **站着被打死** | [ui_detector.py:76-77](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L76-L77)、[:128-129](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L128-L129)、[:115](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L115)、[:152](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L152) |
| **P0-2** | **空血/空蓝被当成"UI 无效"，禁止喝药** | MP 真的耗尽（技能抽蓝）、HP 真的见底 | `POTION_MIN_VALID=0.01` 一刀切：`0.005` 不按、`0.011` 才按；MP=0 时**永远**不补蓝 → 攻击变成空挥，软锁死 | [controller.py:216-222](file:///workspace/Auto-main-eincvr12/src/controller.py#L216-L222)、[config.py:81](file:///workspace/Auto-main-eincvr12/src/config.py#L81) |
| **P0-3** | **死亡无处置，进入"永动空转"** | 角色死亡 | 尸体不再被识别为 Player → `player is None` → 每帧只松方向键 + 打日志，**无限循环、永不恢复**；同时仍在按 `e` 吗？不会，但也不会复活 | [main.py:312-317](file:///workspace/Auto-main-eincvr12/src/main.py#L312-L317) |
| **P0-4** | **急停不可靠：F12 依赖未安装的 pynput** | 干净环境 `pip install -r requirements.txt` | `from pynput import keyboard` 失败 → 只打一条 warning，程序继续跑；此时唯一可靠的停止手段是 Console 的 Ctrl+C | [main.py:137-157](file:///workspace/Auto-main-eincvr12/src/main.py#L137-L157)、`requirements.txt` 无 `pynput` |
| **P0-5** | **按键可能发给非游戏窗口** | `SetForegroundWindow` 被系统前台锁拒绝（Windows 常见）、用户切走窗口 | `ensure_foreground()` 返回值被丢弃（[main.py:283](file:///workspace/Auto-main-eincvr12/src/main.py#L283)），`pydirectinput` 发键给**当前前台窗口** → 在浏览器/聊天框里疯狂打 `e/1/2/左右` | [window_manager.py:74-84](file:///workspace/Auto-main-eincvr12/src/window_manager.py#L74-L84)、[main.py:283](file:///workspace/Auto-main-eincvr12/src/main.py#L283) |
| **P0-6** | **硬杀进程后方向键卡在游戏里** | `taskkill /F`、关控制台、驱动/显存崩溃 | 无 `atexit`/`signal`/`faulthandler`，没人发 `keyUp` → **角色沿最后方向一直跑** | [main.py:390-402](file:///workspace/Auto-main-eincvr12/src/main.py#L390-L402)（全仓无 atexit/signal） |
| **P0-7** | **`release_all` 可能"假成功"且日志说谎** | `keyUp` 抛异常、输入后端为 `none`、`ensure_facing_target` 被打断 | `held_dir` 先被清空、异常被吞、`finally` 无条件打印"方向键已释放" → 事后无法判断 | [controller.py:81-98](file:///workspace/Auto-main-eincvr12/src/controller.py#L81-L98)、[controller.py:121-124](file:///workspace/Auto-main-eincvr12/src/controller.py#L121-L124)、[main.py:402](file:///workspace/Auto-main-eincvr12/src/main.py#L402) |

> P0-1~P0-5 构成一条完整的事故链：**血条读歪(P0-1) → 不喝药(P0-2) → 死亡(P0-3) → 无人复活、原地空转到天荒地老**；期间还可能把按键打进别的窗口(P0-5)，且按不了 F12(P0-4)。P0-6/P0-7 是另一条线：**用户发现卡住 → 杀进程 → 方向键留在游戏里继续跑**，而且日志还告诉你"已释放"。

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
| 退出与防卡键 | **半成品有坑**（仅 F12/Ctrl+C 两条可用路径；无 atexit/signal，硬杀必留残键；`release_all` 可假成功） |
| 异常自愈 | **半成品有坑**（推理异常能自愈但不升级；窗口丢失/最小化静默空转；无帧冻结判定） |
| 日志与崩溃恢复 | **半成品有坑**（无 HP/MP、无轮转、`limit=3` 截断栈、无 excepthook/faulthandler） |
| 配置校验 | **完全缺失** |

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

**D. 只读声明**：未修改任何 `src/` `tools/` 文件，未由我提交任何内容，未安装依赖。本报告是唯一新增文件（详见 §13 末尾关于沙箱自动快照提交的说明）。

---
---

# 第二部分：退出链路 / 异常自愈 / 观测 / 配置校验（第二轮）

## 6. 退出与防卡键链路 —— 半成品有坑（P0）

### 6.1 现有退出路径全图

| 路径 | 触发 | 是否真抬键 | 证据 |
|---|---|---|---|
| `q` | 预览窗获得焦点时按 q | 是（走 `finally`） | [main.py:330-333](file:///workspace/Auto-main-eincvr12/src/main.py#L330-L333) |
| `F12` | pynput 全局钩子 | 是（回调里直接 `release_all`） | [main.py:142-151](file:///workspace/Auto-main-eincvr12/src/main.py#L142-L151) |
| `Ctrl+C` | 控制台 | 是（`KeyboardInterrupt` → `finally`） | [main.py:388-389](file:///workspace/Auto-main-eincvr12/src/main.py#L388-L389) |
| 窗口关闭 | `pywintypes.error` 且重找失败 | 是 | [main.py:371-378](file:///workspace/Auto-main-eincvr12/src/main.py#L371-L378) |
| 连续 20 次异常 | `error_count>=20` | 是 | [main.py:384-386](file:///workspace/Auto-main-eincvr12/src/main.py#L384-L386) |
| **`taskkill /F` / 控制台被关 / 驱动崩溃** | 无 | **否** | **全仓无 `atexit`、无 `signal`**（grep 0 命中） |

统一收口在：

```python
# main.py:390-402
finally:
    self.controller.release_all()
    ...
    logger.info("✅ 已退出；方向键已释放，共处理 %d 帧", self.frame_count)
```

**关键问题：这行日志是无条件打印的。** 即使 `_input is None` 或 `keyUp` 抛异常被吞掉，日志照样写"方向键已释放"（[controller.py:57-71](file:///workspace/Auto-main-eincvr12/src/controller.py#L57-L71) 全 `except` 吞掉，只 `print`）。日志会说谎，事后无法判断角色是否还在跑。

### 6.2 `release_all` 是否真抬键：三个断点

1. **状态先于 I/O 更新，且两侧失败都被吞**
   ```python
   # controller.py:85-91（release_all → set_direction(None) 走的就是 85-89）
   if self.held_dir == "left":
       self._key_up(KEY_LEFT)       # ← 抬起失败被 except 吞掉
   elif self.held_dir == "right":
       self._key_up(KEY_RIGHT)
   self.held_dir = direction        # ← 无论抬起是否成功，这里都置 None
   ```
   `_key_down/_key_up` 内部 `except Exception` 只打日志（[controller.py:62-63](file:///workspace/Auto-main-eincvr12/src/controller.py#L62-L63)、[:70-71](file:///workspace/Auto-main-eincvr12/src/controller.py#L70-L71)）。`keyUp` 失败后 `held_dir` 仍是 `None`，**状态撒谎、按键仍按下**。

2. **没有输入后端时"静默成功"**
   两个后端都导入失败时 `_input = None`（[controller.py:21-27](file:///workspace/Auto-main-eincvr12/src/controller.py#L21-L27)），`_key_down/_key_up/_press` 全部直接 `return`。`init()` 只把 `输入后端=none` 打进日志（[main.py:132-133](file:///workspace/Auto-main-eincvr12/src/main.py#L132-L133)），**不拒绝启动**。实测：无后端时 `set_direction("right") → release_all()` 后 `held_dir is None`，一切"正常"。（§13-5）

3. **`ensure_facing_target` 的 keyDown 没有 try/finally**
   ```python
   # controller.py:121-124
   self._key_down(key)
   time.sleep(0.02)      # ← 若这里被 KeyboardInterrupt/异常打断
   self._key_up(key)     # ← 永远不会执行 → 方向键永久按下
   ```
   这条路径专门用于"转身攻击"，是每次攻击都会走的路径（[controller.py:168](file:///workspace/Auto-main-eincvr12/src/controller.py#L168)）。

### 6.3 硬杀必留残键（P0）

- 用 `pydirectinput`（SendInput 扫描码）注入，**按键的"按下"状态是系统输入队列里的真实状态**；进程被 `taskkill /F` 或控制台关闭（`CTRL_CLOSE_EVENT` 不可靠捕获）后，没有任何人发 `keyUp`。
- 结果：游戏里角色**一直朝最后方向跑**，直到玩家手动点一下该方向键或角色撞墙/换图。这是本项目最危险的失效模式（用户常常就是在卡住时才去杀进程）。
- 缺失件：`atexit.register(controller.release_all)`、`signal.signal(SIGINT/SIGTERM/SIGBREAK, ...)`、`faulthandler`、以及"父进程看门狗"。
- 额外：`F12` 的 `Listener` 是 `daemon=True`（[main.py:154](file:///workspace/Auto-main-eincvr12/src/main.py#L154)），进程一死钩子随之消失，**没有第二道保险**。

### 6.4 F12 的两个硬伤

1. **`pynput` 不在 `requirements.txt`**：干净环境装完依赖后 `from pynput import keyboard` 抛 `ImportError` → 只打 warning（[main.py:156-157](file:///workspace/Auto-main-eincvr12/src/main.py#L156-L157)）→ **急停功能静默消失**，而 `init()` 仍然 `return True`。
2. **跨线程改状态**：`on_press` 在 pynput 的钩子线程里执行 `self.running=False` + `controller.release_all()`（[main.py:146-147](file:///workspace/Auto-main-eincvr12/src/main.py#L146-L147)），而主线程可能正在 `update_combat → set_direction` 里。`held_dir` 没有锁；正常收尾靠 `finally` 兜住，但**只要在 F12 到 finally 之间进程被杀，方向键就留在按下**。

### 6.5 补充：`q` 退出其实经常按不到

`cv2.waitKey(1)` 只在**预览窗有焦点**时收到按键（[main.py:328-333](file:///workspace/Auto-main-eincvr12/src/main.py#L328-L333)）。而主循环每帧都在 `ensure_foreground()` 把游戏抢回前台（[main.py:283](file:///workspace/Auto-main-eincvr12/src/main.py#L283)），所以**焦点基本永远在游戏上，q 收不到**。README 写的"按 q 退出"实际只有点一下预览窗再按才有效。真正的退出手段只剩：F12（依赖缺失）、控制台 Ctrl+C、或杀进程。

### 6.6 待真机确认项

- `pydirectinput` 沿用 pyautogui 的 `FAILSAFE` 约定：鼠标停在屏幕**左上角**时，`keyDown/keyUp/press` 会抛 `FailSafeException`。若成立，本项目会把异常吞成"按键失败"日志（[controller.py:62-63](file:///workspace/Auto-main-eincvr12/src/controller.py#L62-L63)），表现为**角色不动但程序看起来正常**。本沙箱未安装该库，无法实证，列为真机首查项。
- `pydirectinput` 每次调用有约 30ms 内部 pause，`_press` 是 keyDown+keyUp（[controller.py:73-79](file:///workspace/Auto-main-eincvr12/src/controller.py#L73-L79)），单次攻击实际阻塞 ~60ms，再加转身 20ms（[controller.py:123](file:///workspace/Auto-main-eincvr12/src/controller.py#L123)）≈ 80ms，**"非阻塞"说法只对移动成立，攻击路径是阻塞的**，会拖低 FPS 并挤掉一次推理窗口（`INFERENCE_INTERVAL=0.08`）。

---

## 7. 异常自愈与看门狗 —— 半成品有坑（P1；7.2 是本组最高优先，且会放大 P0-5）

### 7.1 推理异常：能自愈，但永不升级

- `detect()` 捕获异常 → 返回带 `error` 字段的空 `FrameDetections`（[detector.py:144-151](file:///workspace/Auto-main-eincvr12/src/detector.py#L144-L151)）。
- 主循环 2s 限频打 warning（[main.py:301-303](file:///workspace/Auto-main-eincvr12/src/main.py#L301-L303)），随后 `player` 为空 → 松方向键（[main.py:312-314](file:///workspace/Auto-main-eincvr12/src/main.py#L312-L314)）。**下一帧会重试，这条链路是健康的。**
- 坑：推理异常**不计入 `error_count`**，所以 20 次熔断对它无效。模型持续坏（CUDA OOM、`.pt` 被替换成半截文件、显卡掉驱动）时，程序会以"每 2 秒一条 warning + 永远待机"的形态**无限存活**，不退出也不告警。
- 另外 `warmup()` 失败返回 `-1.0`（[detector.py:120-121](file:///workspace/Auto-main-eincvr12/src/detector.py#L120-L121)），`init()` 不判负值，直接打印"🔥 YOLO 预热完成: -1ms"（[main.py:119-120](file:///workspace/Auto-main-eincvr12/src/main.py#L119-L120)）。

### 7.2 窗口丢失/无效句柄：静默无限空转（最隐蔽）

```python
# main.py:268-271
rect = get_window_rect(self.window_hwnd)
if rect["width"] <= 0 or rect["height"] <= 0:
    time.sleep(0.05)
    continue                      # ← 不重找、不计数、不打日志
```
- `get_window_rect` **自己吞掉所有异常**并返回 `{"width":0}`（[window_manager.py:22-34](file:///workspace/Auto-main-eincvr12/src/window_manager.py#L22-L34)），所以外层那个"重找窗口"的 `except pywintypes.error`（[main.py:371-378](file:///workspace/Auto-main-eincvr12/src/main.py#L371-L378)）**对窗口丢失而言是死代码**——异常根本冒不上去。
- 后果：游戏崩溃/被关掉后，进程以 20Hz 永远转圈，日志一行都不写，`error_count` 不动，`running` 仍为 True。用户看到的是"程序在跑"，实际什么都没做。
- 唯一的重找入口是 `init()`（[main.py:125-128](file:///workspace/Auto-main-eincvr12/src/main.py#L125-L128)）和那个死掉的 handler。

### 7.3 最小化：不检测、还可能强行抢回焦点

- `IsIconic` 只在 `find_game_window()` 里用（[window_manager.py:64-65](file:///workspace/Auto-main-eincvr12/src/window_manager.py#L64-L65)），**主循环从不检查**。
- 最小化后 `ClientToScreen` 会给出屏幕外坐标（典型 `-32000`），`mss` 抓到黑图或抛异常 → `capture()` 返回 `None`（[window_manager.py:106-111](file:///workspace/Auto-main-eincvr12/src/window_manager.py#L106-L111)）→ 走 [main.py:273-279](file:///workspace/Auto-main-eincvr12/src/main.py#L273-L279) 的计数分支。
- 但每帧的 `ensure_foreground()`（[main.py:283](file:///workspace/Auto-main-eincvr12/src/main.py#L283)）会对着最小化窗口调 `SetForegroundWindow`，Windows 通常会**把它还原并抢焦点**——用户正在浏览器里打字时窗口被抢走，紧接着按键可能落到错误窗口（接 P0-5）。
- 全程**没有任何一条日志说"窗口最小化/抓到黑屏"**，只有 `error_count` 到 100 倍数时的"截图连续为空（100 次），检查窗口是否最小化"（[main.py:276-278](file:///workspace/Auto-main-eincvr12/src/main.py#L276-L278)）——而这条在窗口丢失（`rect=0`）路径上**根本不会执行**。

### 7.4 帧冻结 / 加载态：完全没有判定

- 代码里没有任何"同一帧重复"检测（无 hash、无 diff、无 `frame_count` 停滞判定）。游戏卡死成静态画面时，YOLO 每帧返回同样结果，脚本继续对着静止画面按 `e`，日志看起来一切正常。
- 过图黑屏/加载：`player=None` → 松方向键（安全），但 HP/MP 读到 0 → 触发"死亡?" warning（[main.py:287-293](file:///workspace/Auto-main-eincvr12/src/main.py#L287-L293)）。**加载态与真死亡无法区分**，也没有"等待恢复"状态机。
- 没有任何"画面指纹校验"（例如确认血条 UI 区域纹理存在），所以就算读到的是别人的游戏画面，也发现不了。

### 7.5 `error_count` 语义：计数被每帧重置，且两条失败路径待遇不同

| 失败类型 | 计数 | 有阈值判定吗 | 结果 |
|---|---|---|---|
| `img is None`（[main.py:274-279](file:///workspace/Auto-main-eincvr12/src/main.py#L274-L279)） | +1 | **没有** | 永远不退出，100 倍数打一条 warning |
| 通用异常（[main.py:380-386](file:///workspace/Auto-main-eincvr12/src/main.py#L380-L386)） | +1 | 有（≥20→break） | 会退出 |
| 任意成功帧（[main.py:364](file:///workspace/Auto-main-eincvr12/src/main.py#L364)） | **清零** | — | 抖动型异常永远攒不到 20 |

命名说"连续错误"，实现是"自上次成功以来累计"。对"每 19 次错误夹 1 次成功"的抖动场景，熔断彻底失效，会永远半死不活。

---

## 8. HP/MP 与死亡/回城的补充（接 §2.1 / §2.2）

1. **只有 16:9 能用**。ROI 按 `sx=w/1366, sy=h/768` **独立**缩放（[ui_detector.py:22-30](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L22-L30)）。4:3 客户区（如 1024×768）时 `sx=0.75, sy=1.0`，ROI 落在 x≈377、y=750——血条位置按 4:3 布局根本不是这里 → 读 0（或读错）→ 触发"死亡?"警告且**永久不喝药**。窗口比例失真（带黑边、拉伸）同理。
2. **`POTION_MIN_VALID` 是纯负担，不是保护**。ROI 读取失败已经返回 `1.0`（满血），所以唯一可能读到 `≤0.01` 的情况就是**血条真的空了**；而代码偏偏把"空"当成"无效"拒绝对待（[controller.py:217-222](file:///workspace/Auto-main-eincvr12/src/controller.py#L217-L222)）。它挡住了唯一有效的一次喝药。
3. **没有"喝药无效"反馈**：按了 `1` 之后 1~2 秒内 HP 不涨（包里没药 / 药在冷却 / 键位不对），无检测、无计数、无告警，只会 3.3 次/秒无限重按。
4. **观测缺口**：2 秒状态日志只有 fps/推理/玩家/目标/路人/动作（[main.py:352-363](file:///workspace/Auto-main-eincvr12/src/main.py#L352-L363)），**不含 HP/MP 数值**。出事后无法从日志判断"是没喝药、是读歪了、还是读成 0 被拦"。
5. **死亡**：无复活键、无回城、无重进、无告警（唯一动作是限频日志）。且 `main` 的顺序是"先读血喝药、再推理打架"（[main.py:284-286](file:///workspace/Auto-main-eincvr12/src/main.py#L284-L286)），死亡期间仍会对尸体坐标按 `1`/`2`（无害但无意义），**没有任何一条路径能把控制权交给"复活流程"**。

---

## 9. 日志与崩溃恢复 —— 半成品有坑（P1）

| 观察点 | 现状 | 风险 |
|---|---|---|
| 初始化 | `os.makedirs(LOG_DIR)` 无保护（[main.py:43](file:///workspace/Auto-main-eincvr12/src/main.py#L43)），且 `init()` 在 `try` 之外（[main.py:250-252](file:///workspace/Auto-main-eincvr12/src/main.py#L250-L252)） | 装在 `Program Files`/只读目录时，启动即 traceback，无友好提示 |
| 文件命名 | 精确到秒（[main.py:47-49](file:///workspace/Auto-main-eincvr12/src/main.py#L47-L49)） | 同一秒双开 → 追加到同一文件，交织难读 |
| 轮转 | 无 `RotatingFileHandler`、无上限 | 长跑日志膨胀（状态 2s 一条，可接受，但异常栈会爆） |
| 行内时间 | `datefmt="%H:%M:%S"`，无日期（[main.py:46](file:///workspace/Auto-main-eincvr12/src/main.py#L46)） | 跨天/跨国时段排查易错 |
| 崩溃栈 | `traceback.format_exc(limit=3)`（[main.py:381-382](file:///workspace/Auto-main-eincvr12/src/main.py#L381-L382)） | **截断到 3 层**，`cv2/numpy/win32` 深层异常看不到根因 |
| 进程级崩溃 | 无 `sys.excepthook`、无 `faulthandler`、无 `atexit` | 访问违例/段错误（cv2/torch 常见）时**日志戛然而止**，无线索、无抬键 |
| 退出归因 | `finally` 统一打"已退出；方向键已释放"（[main.py:402](file:///workspace/Auto-main-eincvr12/src/main.py#L402)） | 不区分 q/F12/Ctrl+C/20 次异常/窗口关闭；且**无论 release 成败都这么写** |
| 状态日志 | 不含 HP/MP、不含 `held_dir`、不含窗口 rect | 无法还原"卡键""读歪血条"两类事故 |

**崩溃恢复**：目前只有"20 次异常 → 退出"，没有"重启自己/重新拉起主循环"。窗口丢失既不退也不重连（§7.2），是"既不恢复也不报告"的最差组合。

---

## 10. 配置校验 —— 完全缺失（P1）

`config.py` 全是裸常量，**没有任何一处校验**（无 `assert`、无 `validate()`、无启动期检查）。`init()` 也不检查（[main.py:99-135](file:///workspace/Auto-main-eincvr12/src/main.py#L99-L135)）。

以下任一条错误配置都会**静默把安全系统关掉**：

| 错误配置 | 实际后果 | 相关位置 |
|---|---|---|
| `POTION_MIN_VALID >= HP_THRESHOLD` | 永不喝药 | [config.py:78-81](file:///workspace/Auto-main-eincvr12/src/config.py#L78-L81) |
| `HEAL_COOLDOWN <= 0` | 每帧狂按药 | [controller.py:213](file:///workspace/Auto-main-eincvr12/src/controller.py#L213) |
| `HP_BAR_REGION` 超出 1366×768 | 读不到 → `1.0` → 永不喝药 | [config.py:75-77](file:///workspace/Auto-main-eincvr12/src/config.py#L75-L77) |
| `ATTACK_STOP_RADIUS >= ATTACK_RADIUS` | 进圈即松键，攻击窗口消失 | [controller.py:145-150](file:///workspace/Auto-main-eincvr12/src/controller.py#L145-L150) |
| `PLAYER_ANCHOR_RADIUS` 过大 | 更容易锁到路人 | [detector.py:219](file:///workspace/Auto-main-eincvr12/src/detector.py#L219) |
| `INFERENCE_INTERVAL <= 0` | 每帧推理，FPS 崩 | [main.py:296](file:///workspace/Auto-main-eincvr12/src/main.py#L296) |
| `CLASS_MONSTER_NAMES` 与模型 `names` 不匹配 | `monster_ids` 为空 → 兜底 `[2,3,5,6,7]`（[detector.py:103-107](file:///workspace/Auto-main-eincvr12/src/detector.py#L103-L107)）→ 可能把 `Ladder`/`Ground` 当怪打 | [detector.py:99-108](file:///workspace/Auto-main-eincvr12/src/detector.py#L99-L108) |
| 客户区非 16:9 | ROI 漂移 → 永不喝药 | [ui_detector.py:19-32](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L19-L32) |

唯一"看起来像校验"的是 `init()` 打印 `玩家ID/怪物ID/classes`（[main.py:115-118](file:///workspace/Auto-main-eincvr12/src/main.py#L115-L118)）——需要人肉看日志才能发现类别兜底。
附注：`MODEL_PATH = r"models\best.pt"` 是 Windows 反斜杠（[config.py:13](file:///workspace/Auto-main-eincvr12/src/config.py#L13)），任何在 Linux/CI 上构造该路径的离线测试都会失败，写跨平台自检时要留意。

---

## 11. `verify_yolo_logic.py`：15 项断言的覆盖矩阵与盲区

### 11.1 现有 15 项逐条定位

| # | 断言 | 位置 | 是否有效 |
|---|---|---|---|
| 1 | players=1 | [L64](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L64) | 有效 |
| 2 | monsters=2 且无 Player | [L65-68](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L65-L68) | 有效 |
| 3 | 锚点附近选本体 | [L79](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L79) | 有效 |
| 4 | 上一帧位置跟踪 | [L86-87](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L86-L87) | 有效 |
| 5 | 选最近同层怪 | [L97](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L97) | 有效 |
| 6 | 异层不抢同层 | [L98](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L98) | **名不副实**：靠 `+100` 惩罚通过（[utils.py:67](file:///workspace/Auto-main-eincvr12/src/utils.py#L67)），同层怪远到 400px 时上方怪照样抢（§13-1） |
| 7 | 当前目标不被远处目标抢走 | [L102](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L102) | 有效 |
| 8 | 高差 > 170 不选 | [L108](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L108) | 有效，但只测了 `>`，未测 `==170` |
| 9 | 同层用脚底判断 | [L110-111](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L110-L111) | 有效，未测 44/45/46 边界 |
| 10 | 下方异层默认不选 | [L116](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L116) | 有效 |
| 11 | 远处目标按住右 | [L129](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L129) | 有效 |
| 12 | 无阻塞 sleep 后松键 | [L130](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L130) | 弱：只断言"没有 up 事件" |
| 13 | 进圈松方向 | [L133](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L133) | 有效 |
| 14 | 攻击键已发送 | [L134](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L134) | 有效 |
| 15 | `release_all` 后无方向 | [L136](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L136) | **空断言**：第 13 项之后 `held_dir` 已经是 `None`，`release_all` 什么都没做，断言恒真 |

### 11.2 盲区（按风险排序，含源码位置）

| 盲区 | 未覆盖的源码 | 为什么必须补 |
|---|---|---|
| **`auto_heal` 零覆盖** | [controller.py:206-226](file:///workspace/Auto-main-eincvr12/src/controller.py#L206-L226) | P0-1/P0-2 都在这里，现状一个断言都没有 |
| **`ui_detector` 零覆盖** | [ui_detector.py:65-166](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L65-L166) | 失败方向返回 `1.0` 无人发现 |
| **`release_all` 未验证"真抬键"** | [controller.py:95-98](file:///workspace/Auto-main-eincvr12/src/controller.py#L95-L98) | 第 15 项空转，抬键失败/无后端都被吞 |
| **`__init__` 类别推导被 `__new__` 绕过** | [detector.py:93-108](file:///workspace/Auto-main-eincvr12/src/detector.py#L93-L108)、[verify L48-51](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L48-L51) | 决定"打什么"的核心映射从未被执行 |
| **置信度阈值未测** | [detector.py:176-181](file:///workspace/Auto-main-eincvr12/src/detector.py#L176-L181) | 测试框 conf 全是 0.7~0.9（[verify L59-61](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L59-L61)），0.30/0.45 两条门槛是死的 |
| **未知类 Ground/Ladder 未测** | [detector.py:171-181](file:///workspace/Auto-main-eincvr12/src/detector.py#L171-L181) | 它们应只进 `detections` 不进 `monsters` |
| **`detect()` 异常自愈未测** | [detector.py:144-151](file:///workspace/Auto-main-eincvr12/src/detector.py#L144-L151) | 异常必须返回空结果而不是崩主循环 |
| **`select_player` 返回 None 未测** | [detector.py:194-195](file:///workspace/Auto-main-eincvr12/src/detector.py#L194-L195)、[:219](file:///workspace/Auto-main-eincvr12/src/detector.py#L219) | "宁可放弃也不锁路人"是安全承诺，无断言 |
| **跳跃分支未测** | [controller.py:152-164](file:///workspace/Auto-main-eincvr12/src/controller.py#L152-L164) | 主动按空格跳楼/掉平台全靠它 |
| **冷却未测** | [controller.py:157](file:///workspace/Auto-main-eincvr12/src/controller.py#L157)、[:167](file:///workspace/Auto-main-eincvr12/src/controller.py#L167) | 需注入假时钟 |
| **`ensure_facing_target` 未测** | [controller.py:110-124](file:///workspace/Auto-main-eincvr12/src/controller.py#L110-L124) | 含"按住同方向不 tap"的关键分支（L118-120） |
| **`_update_player` grace 未测** | [main.py:160-179](file:///workspace/Auto-main-eincvr12/src/main.py#L160-L179) | 且 L163 写死 `1.0s` 与 `PLAYER_GRACE_SEC=0.45` 冲突 |
| **`_same_target` 位置近似未测** | [utils.py:70-77](file:///workspace/Auto-main-eincvr12/src/utils.py#L70-L77) | 两只怪相距 <45px 会被当成同一目标 |
| **`ALLOW_ABOVE/BELOW` 开关未测** | [utils.py:58-66](file:///workspace/Auto-main-eincvr12/src/utils.py#L58-L66) | 配置分支永远只走了默认值 |
| **`_input is None` 未测** | [controller.py:57-79](file:///workspace/Auto-main-eincvr12/src/controller.py#L57-L79) | 无后端仍"正常"运行 |
| **`update_combat(None, …)` 未测** | [controller.py:129-132](file:///workspace/Auto-main-eincvr12/src/controller.py#L129-L132) | 每帧都会走到的空输入分支 |
| **`is_on_same_platform` 元组入参未测** | [utils.py:40-46](file:///workspace/Auto-main-eincvr12/src/utils.py#L40-L46) | 兼容层 |
| **`window_manager` 零覆盖** | [window_manager.py](file:///workspace/Auto-main-eincvr12/src/window_manager.py) | 丢失/最小化行为（§7.2/7.3） |

### 11.3 需要补的断言清单（可直接落成新 verify 脚本）

按"是否需要 cv2/torch"分层：**L1 纯逻辑**（只依赖 numpy 或连 numpy 都不要）、**L2 需要 cv2**。

| 新断言 | 层 | 输入 | 期望 | 覆盖的源码 |
|---|---|---|---|---|
| `__init__` 按 names 推导 | L1 | 假 model.names 含 `Player/Mushroom` | `player_ids=={4}`, `monster_ids` 正确 | [detector.py:99-108](file:///workspace/Auto-main-eincvr12/src/detector.py#L99-L108) |
| names 缺失走兜底 | L1 | 空 names | 回退 `CLASS_PLAYER/CLASS_MONSTER`，并给出警告标志 | [detector.py:99-107](file:///workspace/Auto-main-eincvr12/src/detector.py#L99-L107) |
| 置信度边界 | L1 | conf=0.29/0.30/0.44/0.45 | 拒/收/拒/收 | [detector.py:176-181](file:///workspace/Auto-main-eincvr12/src/detector.py#L176-L181) |
| Ground/Ladder 不进 monsters | L1 | 三类混合 | `len(monsters)==2` 且 `len(detections)==5` | [detector.py:171-181](file:///workspace/Auto-main-eincvr12/src/detector.py#L171-L181) |
| `detect` 抛异常 | L1 | 让 model 抛 RuntimeError | `error!=""`、列表为空、不抛 | [detector.py:144-151](file:///workspace/Auto-main-eincvr12/src/detector.py#L144-L151) |
| `select_player` 全越界 | L1 | 唯一 Player(900,100)，anchor(500,348) | `None` | [detector.py:194-195](file:///workspace/Auto-main-eincvr12/src/detector.py#L194-L195) |
| 跟踪丢失回退锚点 | L1 | last(900,120)，Player(520,350) | 返回该 Player | [detector.py:218-219](file:///workspace/Auto-main-eincvr12/src/detector.py#L218-L219) |
| 跳跃：上方高差 60、水平 0 | L1 | `dy=-60, dx=0` | 发 `space`，不发 `e` | [controller.py:154-164](file:///workspace/Auto-main-eincvr12/src/controller.py#L154-L164) |
| 跳跃：水平 200 不跳 | L1 | `dx=200, dy=-60` | 不发 `space` | [controller.py:155-156](file:///workspace/Auto-main-eincvr12/src/controller.py#L155-L156) |
| 攻击冷却 | L1 | 假时钟连调两次 | 第二次不发 `e` | [controller.py:167](file:///workspace/Auto-main-eincvr12/src/controller.py#L167) |
| 跳跃冷却 | L1 | 连调两次 | 第二次不发 `space` | [controller.py:157](file:///workspace/Auto-main-eincvr12/src/controller.py#L157) |
| `ensure_facing_target` 同向不 tap | L1 | 已 `held_dir="right"` | 事件为空 | [controller.py:118-120](file:///workspace/Auto-main-eincvr12/src/controller.py#L118-L120) |
| `ensure_facing_target` 反向 | L1 | `held_dir=None`，dx>0 | `down right`→`up right` | [controller.py:121-124](file:///workspace/Auto-main-eincvr12/src/controller.py#L121-L124) |
| `release_all` 真抬键 | L1 | 先按 right 再 release | 事件含 `("up","right")` | [controller.py:95-98](file:///workspace/Auto-main-eincvr12/src/controller.py#L95-L98) |
| 无输入后端 | L1 | `_input=None` | 不抛、`backend=="none"` | [controller.py:57-79](file:///workspace/Auto-main-eincvr12/src/controller.py#L57-L79) |
| `auto_heal` 空血 | L1 | hp=0.0 | **按 `1`**（修完 P0-2 后） | [controller.py:217](file:///workspace/Auto-main-eincvr12/src/controller.py#L217) |
| `auto_heal` 无效读数 | L1 | hp=None | 不按、计数 +1 | [controller.py:216-217](file:///workspace/Auto-main-eincvr12/src/controller.py#L216-L217) |
| `auto_heal` 迟滞 | L1 | 0.54→0.76 序列 | 补到 0.76 才停 | [config.py:78](file:///workspace/Auto-main-eincvr12/src/config.py#L78) |
| `auto_heal` HP/MP 独立冷却 | L1 | 补血后立刻 MP 低 | 仍按 `2` | [controller.py:213](file:///workspace/Auto-main-eincvr12/src/controller.py#L213) |
| `auto_heal` 无药检测 | L1 | 连按 3 次读数不涨 | 返回告警/停机信号 | [controller.py:218-225](file:///workspace/Auto-main-eincvr12/src/controller.py#L218-L225) |
| `_same_target` 45px 边界 | L1 | 44/45/46 | 44/45 True，46 False | [utils.py:70-77](file:///workspace/Auto-main-eincvr12/src/utils.py#L70-L77) |
| `target_score` 170 边界 | L1 | dy=169/170/171 | 前者可选、后者 inf | [utils.py:59-60](file:///workspace/Auto-main-eincvr12/src/utils.py#L59-L60) |
| 死守：连续 3 帧 HP=0 | L1（新增模块） | 三帧 0 | 进 DEAD 且 `release_all` 被调 | 待新增 `death_guard.py` |
| 死守：黑屏 3 帧 | L1（新增模块） | `hp_valid=False` | 不进 DEAD | 待新增 `death_guard.py` |
| 血条 ROI 越界 | L2 | 全黑 105×14 | 返回 `None`（不是 1.0） | [ui_detector.py:76-77](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L76-L77) |
| 血条满/半 | L2 | 合成红条 100%/50% | ≈1.0 / ≈0.5（±0.05） | [ui_detector.py:108-115](file:///workspace/Auto-main-eincvr12/src/ui_detector.py#L108-L115) |
| 非 16:9 警告 | L1 | 1024×768 | `validate_config()` 返回告警 | 待新增 `config.validate()` |

> 说明：L1 断言所需的 `numpy` 仅是 `verify_yolo_logic` 现有 import 带来的；把 `detector.py` 顶部的 `from ultralytics import YOLO` 下沉到 `__init__` 内，L1 就只需要标准库 + numpy，CI 装一个 wheel 即可跑完 —— 这属于改 `src/`，需对应角色确认后再动。

---

## 12. 增补建议（P0 → P2）

### P0（必须，和安全直接相关）

**P0-6 硬杀防卡键** — 在 `main.py` 顶部加（零依赖）：
```python
import atexit, signal
# controller 实例化后立即注册，保证任何路径都发 keyUp
atexit.register(self.controller.release_all)
for _sig in ("SIGINT", "SIGTERM", "SIGBREAK"):
    if hasattr(signal, _sig):
        signal.signal(getattr(signal, _sig),
                      lambda *_: (self.controller.release_all(), sys.exit(130)))
```
- 生效率说明：`taskkill /F` 与 `TerminateProcess` **绕过一切用户态清理**，所以还必须配"第二道保险"：把方向键改成**限时脉冲**（每 100ms 重发一次 keyDown，最长 150ms 不发就自然松开），或改用 Interception 并在退出钩子里 `release`。至少要接受"硬杀必卡键"这个现实并在 README 写清楚。
- 自检 `tools/verify_exit_guard.py`：用假 `_input` 记录事件，模拟 `atexit` 注册与 `SIGTERM`，断言最后一帧事件是 `up`。

**P0-7 `release_all` 必须可证明** — 改 `_key_up` 返回 bool，`release_all` 汇总失败并返回 `False`；`finally` 里按结果打印"已释放 / **释放失败，请手动点方向键**"；`_input is None` 时在 `init()` 直接拒绝启动（fail-closed）。
自检：假 `_input` 抛异常 → 断言 `release_all() is False` 且日志含"释放失败"。

### P1

**P1-5 窗口丢失/最小化看门狗** — `main` 循环里加：
```python
if not win32gui.IsWindow(hwnd) or win32gui.IsIconic(hwnd):
    rect = None   # 触发重找 + 还原 + WARNING 日志（每 10s 一次）
```
并在 `rect["width"]<=0` 分支里调用 `find_game_window()`，连续 30s 找不到 → 停机告警。自检：假 win32 模块注入 `IsIconic=True`，断言"发了 WARNING 且调用了 find_game_window"。

- **退出原因归因**：`self.exit_reason = "q"|"f12"|"ctrl_c"|"errors"|"window_lost"`，`finally` 里打印；同时补 `sys.excepthook` + `faulthandler.enable(file=...)`。
- **推理异常升级**：`detector.detect` 的 `error` 计入独立 `infer_error_streak`，连续 20 次 → 停机告警（不要混进 `error_count`）。
- **`error_count` 语义修正**：改名为 `failures_since_ok`，并对 `img is None` 路径同样做 `>=N` 判定。
- **配置校验** `config.validate() -> list[str]`，`init()` 开头调用；不合法直接拒绝启动并打印全部问题。加 `python -m src.config --check` 离线模式。
- **日志补 HP/MP**：状态行加 `hp=..% mp=..% held=..`，让"没喝药"这类事故可从日志复盘。
- **`POTION_MIN_VALID` 删除或改义**：把"UI 无效"判定上移到 `ui_detector` 返回 `None`，让 `0.0` 表示真实的空血，恢复"空血必喝"。

### P2

- 帧冻结/画面指纹：每帧算 ROI 区 `cv2.absdiff` 均值，连续 N 帧 <阈值 → 判"画面静止"，暂停按键 + 告警。
- 日志轮转（`RotatingFileHandler(maxBytes=20MB)`）与行内日期。
- 输入脉冲化（见 P0-6），降低硬杀/异常导致的持续移动时长。
- `pydirectinput` 的 `FAILSAFE` 显式关闭（`pydirectinput.FAILSAFE = False`）或改用 scancode 直发，避免鼠标停角落导致全键盘失效（需真机确认）。

---

## 13. 第二轮验证记录

**1. 同层优先不是绝对**
```
player(500,400) | 同层怪 dx=400 | 上方怪 dx=20, 脚底差 -70
→ 选中 AboveNear（上方怪）
```
结论：`target_score` 里同层只加 `0`、异层加 `100`（[utils.py:67](file:///workspace/Auto-main-eincvr12/src/utils.py#L67)），距离一拉开就翻转。现有断言名"异层不抢同层"（[verify L98](file:///workspace/Auto-main-eincvr12/tools/verify_yolo_logic.py#L98)）夸大了保证。

**2. 迟滞用位置而非身份**
```
_same_target(Old@(600,400), Other@(640,400)) == True
```
结论：两只相距 <45px 的怪会被当成"同一目标"（[utils.py:70-77](file:///workspace/Auto-main-eincvr12/src/utils.py#L70-L77)）；击退/瞬移 >45px 则迟滞立刻失效。

**3. 战斗冷却与空输入**
```
update_combat(None, None) → "待机（无目标）", held_dir=None
update_combat(p, tgt, 60) 第1帧 → [down right, up right, press e]
                       第2帧 → []（冷却内不重复攻击）
```
结论：空输入分支与冷却均**正常**，但都没有断言保护。

**4. `ensure_facing_target` 同向早退**
```
held_dir="right" 时调用 → 事件列表 []
```
结论：分支（[controller.py:118-120](file:///workspace/Auto-main-eincvr12/src/controller.py#L118-L120)）正确，保证不会把持续移动误松；无断言。

**5. 无后端时 `release_all` "假成功"**
```
_input=None; set_direction("right"); release_all() → held_dir=None，无异常
```
结论：状态显示已释放，实际什么都没发。

**6. 静态检索（`src/` 范围）**
```
grep -E "atexit|signal\.|IsIconic|daemon|winsound|frame_hash" src/
→ 仅命中 main.py:154(daemon) 与 window_manager.py:64(IsIconic，只在 find_game_window 内)
→ atexit / signal / winsound / 帧指纹 全部 0 命中
```

**未能验证（真机项）**：`pydirectinput` 的 FAILSAFE/内部 pause 实际行为、`SetForegroundWindow` 对最小化窗口的还原策略、`taskkill /F` 后游戏内按键是否真的持续、`mss` 对屏幕外坐标的返回。这些无法在 Linux 沙箱断言，已在正文标出。

**只读声明（第二轮）**：本轮仍只读——未触碰 `src/` `tools/`，未安装任何依赖，未由我执行任何 `git add/commit`。
需要告知的一点：沙箱环境在两轮之间自动生成了一个工作区快照提交 `02c5057 "feat: update workspace"`，其内容**只有本报告的第一版（274 行）**，没有任何源码改动；当前工作区相对该提交只有本报告自身的修改。若你要求仓库绝对干净，可执行 `git reset --soft HEAD~1 && git reset` 撤销该快照，我没有擅自改写历史。
