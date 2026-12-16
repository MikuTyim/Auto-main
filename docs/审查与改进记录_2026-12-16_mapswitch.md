# 审查与改进记录（2026-12-16）：过图自动识图 P0 修复

| 项目 | 内容 |
| --- | --- |
| 仓库 | https://github.com/MikuTyim/Auto-main.git |
| 提交 | `054798c23c4aead743e7c9fffe757edd139bc974` |
| 父提交（推送前远端 main） | `34f9083b0629fe57244eb8d6affe90ad3f111118` |
| 补丁基线 | `22c793c0c11191f804e37a3cfb256aaad2ec4024` |
| 补丁文件 | `auto-main-mapswitch_merged_main..fix.diff`（32.5 KB） |
| 补丁 sha256 | `a7a1faa9788dacf84cbf9e5a2cad9f323b0248c6051f5766b16f2a04c50864ff`（实测一致） |
| 改动规模 | 3 文件，+531 / −25 |
| 回归结果 | `verify_yolo_logic`：基线口径 475 通过 / 0 失败；当前远端口径 512 通过 / 0 失败 / 1 待验证 |
| 推送方式 | `git push origin main`，普通快进推送，**未 force** |

---

## 1. 本次变更要解决的问题与根因

### 1.1 现象

真机挂机时，主循环**每一帧**都抛：

```
AttributeError: 'AutoMapleStory' object has no attribute 'map_watcher'
```

不是偶发，是启动即崩：一轮挂机连第一帧都走不完，属于 P0。

### 1.2 调用链（为什么会每帧触发）

| 位置 | 访问方式 | 触发时机 |
| --- | --- | --- |
| 主循环 `_map_switch_step(...)` 调用点 | — | 每帧 |
| `_map_switch_step` 内 `self.map_watcher.update(...)` | 直接属性访问 | 每帧（开关默认 `True`） |
| `_reset_after_map_change` 内 `self.map_watcher.reset(...)` | 直接属性访问 | 换图/热重载 |
| 预览叠加 `_map_hud_text()`（`cv2.putText` 每帧调用） | `self.map_watcher.state` | 每帧 |
| 诊断快照 | `self.map_watcher.state/changed/stable_for` | `--diagnose` 周期 |
| 外部接管释放分支 | `self.map_watcher.reset(None)` | 接管结束 |

### 1.3 根因

重构/合并过程中，`AutoMapleStory.__init__` **只保留了过图自动识图的开关日志与模块导入，丢掉了 `self.map_watcher = MapSwitchWatcher(...)` 的创建点**；而主循环、预览、诊断、接管恢复四处仍然无条件直接访问该属性。

典型形态是"属性只在某个初始化分支里创建，主循环却假设它一定存在"：

- `src/config.py` 中 `MAP_AUTO_SWITCH_ENABLED` 默认 `True`，所以默认部署就会走到判定分支；
- 纯分层模式（没有拓扑目录 / 目录里没有合法拓扑）同样每帧调用 `_map_switch_step`，同样崩；
- `main.py` 里只剩下 `from .topology_manager import MapRecognition, MapSwitchWatcher, TopologyManager` 这行导入，`MapSwitchWatcher` 无任何构造点（补丁前全文件仅此一处引用）。

结论：**不是识图算法问题，是初始化缺失导致的主循环不可运行**。

---

## 2. 审查过程与结论

### 2.1 方案

采用"入口短路 + 惰性补建"的最小修复，而不是回填 `__init__`：

1. 新增 `_map_watcher()`：`getattr` 取不到就现场 `MapSwitchWatcher()` 并缓存，兼容"旧分支/测试用 `__new__` 构造的实例"；
2. `_map_switch_step` 明确三种短路，全部 `return None`，与"没有这个功能"之前的行为完全等价：
   - 开关关闭；
   - 没有拓扑候选（纯分层模式，此时没有任何可切目标，连帧签名统计都不做）；
   - 判定器属性缺失（交给 `_map_watcher()` 补建）。
3. 其余直接访问点（`_reset_after_map_change`、接管释放、HUD、诊断）统一改走 `_map_watcher()`；旁路属性（`_last_map_switch_at`、`map_ocr`、`map_recognition`、`topology_source`）用 `getattr` 兜底，避免"少一个字段就整轮退出"。

选择惰性补建而非 `__init__` 回填的理由：主循环每帧都会调这条链路，任何一条历史分支（旧配置、测试桩、`__new__` 实例）都可能绕过 `__init__`；补建点放在访问点旁边，能兜住全部入口。

### 2.2 合并基线漂移

- 补丁声明的基线是 `22c793c`；
- 执行时 `git ls-remote origin main` 为 `34f9083`，比基线多 **4 个提交**（PR #23 合并，14 个文件变化）；
- 其中与补丁重叠的只有 `src/main.py`（+45/−15）和 `tools/verify_yolo_logic.py`（+295），`src/topology_manager.py` 与基线完全一致（blob 相同）；
- 本地初始 clone 是 shallow，基线 blob 缺失，已 `git fetch --unshallow` 补齐对象后再做 `--3way`。

### 2.3 补丁校验

1. `sha256sum` 与给定值逐字符一致；
2. `git apply --check --3way` 三个文件全部预检通过；
3. 实际 `git apply --3way` 应用成功、**零冲突**，仅 1 条"尾随空白"警告（补丁自带，未改内容）；
4. 应用后 `git diff --stat` 仅 3 个文件，无其他附带改动。

### 2.4 为什么用 merged 补丁，不用另外两个 diff

同目录还有 `p0fix_only` 与 `full_origin-main..HEAD` 两份 diff，均**未使用**：

- `full_origin-main..HEAD.diff`（363 KB）：上游分支基线早于远端现状，整体套用会**删除** `src/dash.py`、`src/login_guard.py`、`src/low_hp_guard.py`、`tools/webui_control_server.py`、`tools/verify_webui_control.py` 以及 webui 两个 html —— 等于回退远端已合并的功能与测试，明确越界；
- `p0fix_only`（16.9 KB）：只覆盖 P0 的一半（初始化缺失），不含 `verify_yolo_logic` 的【42】【43】【44】回归用例，无法满足"合入后带回归验证"的验收口径；
- `merged_main..fix.diff`：正好是"main 基线 + 修复 + 回归用例"的最小集，只碰 3 个文件，因此选它。

### 2.5 合并时发现并处理的远端既有缺陷

`34f9083`（**未打任何补丁**）直接运行 `python -m tools.verify_yolo_logic` 会在【42】位移赶路技处中断：

```
NameError: name 'DashSkill' is not defined
```

即远端 PR #23 合并后的验证脚本里 `DashSkill(...)` 有调用但漏了导入。为保证"保留两边功能、不删任何测试"，本次在 `tools/verify_yolo_logic.py` 的导入区补回一行：

```python
from src.dash import DashSkill  # noqa: E402
```

这是**远端既有缺陷的合并修复**，不属于上游补丁内容，已在提交说明中写明。

---

## 3. 实际改动清单与逐处理由

| 文件 | 增 | 删 | 说明 |
| --- | --- | --- | --- |
| `src/main.py` | 53 | 22 | P0 主修复：惰性补建 + 入口短路 + 旁路字段兜底 |
| `src/topology_manager.py` | 8 | 1 | 加载失败原因可读性，reload 不误报成功 |
| `tools/verify_yolo_logic.py` | 470 | 2 | 新增 5 组回归用例 + 注册 + `DashSkill` 导入修复 |
| 合计 | 531 | 25 | 无新增/删除模块，无删除测试 |

### 3.1 `src/main.py`

| 改动 | 理由 |
| --- | --- |
| 新增 `_map_watcher()`（惰性补建并缓存） | P0 根因修复。所有访问点统一走它，属性缺失时自动补建，兼容绕过 `__init__` 的实例 |
| `_map_switch_step` 三种情况 `return None`，并在开关/无拓扑时提前返回 | 纯分层模式不做无意义的帧签名统计；同时给出稳定返回值契约，避免调用方依赖 `None` 之外的隐式行为 |
| 无拓扑时直接返回，不创建判定器 | 没有可切目标就没有必要持有状态，也避免测试中"顺手创建"造成的行为漂移（【45】断言） |
| `_reset_after_map_change`、接管释放处改 `self._map_watcher().reset(...)` | 换图与接管恢复路径不再依赖属性一定存在 |
| `_auto_recognize_map` 用 `getattr` 兜底 `_last_map_switch_at`、`map_ocr` | 防止旁路字段缺失把主循环打成每帧异常 |
| `_map_hud_text` 用 `getattr` 兜底 `topology_manager`/`topology_source`/`map_recognition`/`_map_switch_note` | HUD 每帧都在 `cv2.putText` 里调用，必须永不抛异常 |
| 诊断快照改为 `_map_watcher()` + `MapRecognition()` 默认值 | 同上，`--diagnose` 周期性执行，不能因缺字段中断 |

### 3.2 `src/topology_manager.py`

| 改动 | 理由 |
| --- | --- |
| `load()` 失败时补 `"没有 platforms 字段（不是本项目的拓扑 JSON）"` 原因 | 目录里混入别项目 JSON 时，原先 `error_text()` 为空，日志看不出"不是拓扑文件"还是"字段写坏" |
| `reload()` 在改载失败时返回 `None` + 明确原因 | 原逻辑会打出"改载成功"却返回 `None`，属于误报 |

### 3.3 `tools/verify_yolo_logic.py`

新增并注册 5 组用例（全部在 `main()` 中调用）：

| 用例 | 覆盖点 |
| --- | --- |
| 【42】小地图指纹：采集/打分/指纹库/OCR 回调 | `minimap_fingerprint`、`fingerprint_similarity`、`save/load_fingerprints`、`TopologyManager.recognize`、打平分不切图、空库/目录缺失降级、OCR 开关与"不在索引"分支 |
| 【43】过图判定：突变 → 稳定 `MAP_STABLE_SEC` → 触发 | `MapSwitchWatcher` 状态机：突变、稳定阈值、只触发一次、持续变化放弃、爬梯/暂停/接管四类阻断、解除阻断不补触发、回弹不误判、无签名帧 |
| 【44】切图清缓存 / F5-F6 仍可用 / diagnose 字段 | `reset_after_map_change` 清路径/避让/看门狗/换拓扑、`busy_climbing`、手动 `reload`/`switch_next` 不受识图失败影响、诊断字段 |
| 【45】纯分层模式（无拓扑）主循环不炸（P0 回归） | 用 `__new__` 构造复现 P0 现场，驱动 11 帧不抛异常、`_map_switch_step` 返回 `None`、不进识图、不创建判定器、HUD 可生成；有拓扑+指纹时仍能触发（功能没被关死）；开关关闭时零行为差异 |
| 【46】外部地图 JSON（MSBot 风格）不会被误当拓扑 | 外部 JSON 仍被索引但 `load()` 返回 `None`、错误原因可读、`switch_next` 不抛异常、`current` 不被污染、不被当指纹库 |

另：`from src.dash import DashSkill` —— 修复远端 PR #23 漏导入（见 2.5），否则整套用例在【42】直接中断，无法完成回归。

**边界声明**：除这一行导入外，`verify_yolo_logic.py` 的其余改动全部来自 merged 补丁；未删除任何既有用例或模块。

---

## 4. 验证结果

### 4.1 编译

```text
python -m compileall -q src tools   # exit 0
```

### 4.2 回归数字来源与差异

| 口径 | 组合 | 结果 |
| --- | --- | --- |
| 上游口径 | `22c793c` + merged 补丁 | **475 通过 / 0 失败**（与上游声明完全一致） |
| 本次远端口径 | `34f9083` + merged 补丁 + `DashSkill` 导入修复 | **512 通过 / 0 失败 / 1 待验证** |

差异原因：远端 PR #23 在基线上新增了位移赶路技（dash）、掉线/登录守护（login_guard）、无药/低血兜底（low_hp_guard）以及"三项开关默认关闭"等用例，合计 **+37** 项检查；`475 + 37 = 512`，失败数仍为 0。这不是补丁导致的数量偏差。

补充证据：未打补丁的 `34f9083` 运行同一脚本，在【42】处以 `NameError: DashSkill` 中断（通过 375 后崩溃），说明该缺陷是远端既有问题，与本次补丁无关。

### 4.3 待真机的 1 项

`[PENDING]`：小地图黄色 HSV 能否命中真实角色点。仓库内六张真机调试图只校验"不锁徽标 / 点不恒定"这类结构性质，HSV 命中率必须回 Windows 真机复核，因此**不计入通过数**。

### 4.4 验证环境边界

- Linux 沙箱、Python **3.13.5**（仓库目标是 Windows + Python 3.12）；
- 依赖装在 `/tmp` 临时 venv：`numpy 2.5.3`、`opencv-python-headless 4.13.0`、`mss`、`PyYAML`；
- Windows 专有/重型依赖用 `/tmp/stubs` 桩：`ultralytics`（仅 `YOLO` 导入）、`win32gui`、`win32con`、`pywintypes`；
- **桩不进仓库、不改 `requirements.txt`**，仅用于离线跑逻辑用例。

### 4.5 推送对账

| 时点 | `refs/heads/main` |
| --- | --- |
| 推送前 | `34f9083b0629fe57244eb8d6affe90ad3f111118` |
| 推送后 | `054798c23c4aead743e7c9fffe757edd139bc974` |

本地 `HEAD` 与 `ls-remote origin main` 一致，工作区干净；仓库停在 `main` 分支，无游离 HEAD、无遗留 worktree；`git push` 为 `34f9083..054798c` 快进，**未使用 force**。

---

## 5. 遗留风险（本次未处理）

| 风险 | 说明 | 影响 |
| --- | --- | --- |
| 用例编号重复 | 远端原有【42】位移技、【43】登录守护、【44】低血兜底、【45】开关位，与补丁新增的【42】指纹、【43】过图、【44】切图、【45】纯分层、【46】外部 JSON 同号并存 | 功能互不影响，但日志/报告里"第 42 项失败"会有歧义，排障容易找错用例 |
| 注释与实现不一致 | `_map_watcher()` 文档写"正常路径在 `__init__` 里已经建好"，但 `__init__` 实际没有创建点，真正依赖惰性补建 | 不误导运行时，但会误导后续维护者以为可以省掉补建逻辑 |
| `ci.yml` 分支不匹配 | 工作流触发分支是 `master`，仓库默认分支是 `main` | 本次推送不会自动触发 CI，回归结论只能来自本地脚本，缺少平台侧证据 |
| Python 版本 | 真机目标 3.12，本次在 3.13 验证 | 语法/标准库层面无差异，但 3.12 未实跑 |
| 桩的覆盖边界 | `ultralytics`/`win32gui`/`win32con`/`pywintypes` 是空实现 | 只证明"可导入 + 纯逻辑用例通过"，不覆盖真实推理、窗口句柄、Interception 按键与抓帧 |
| 未真机回归 | 需 Windows 10/11、窗口化 1366×768、系统缩放 100%、国服客户端 + Interception | 过图链路的真机稳定性（帧差阈值、稳定时长）尚未实测 |

---

## 6. 下一步建议

1. **用例编号重编号**：把两套【42】–【45】拆开，例如按模块前缀 `【42-dash】`/`【42-map】`，或把新增用例整体顺延为【47】–【51】；同步更新文档中的用例索引。
2. **修 CI 触发分支**：`.github/workflows/ci.yml` 的 `on.push.branches` / `on.pull_request.branches` 改为 `[main, master]`，让默认分支的推送能自动跑 `verify_*.py`，避免"本地绿、远端无记录"。
3. **真机复核 HSV**：在国服实机截帧上确认小地图黄点 HSV 区间，把当前 `[PENDING]` 转成正式断言；同时顺带复核 `MAP_CHANGE_MIN_DIFF`、`MAP_STABLE_SEC` 在真实过图动画下的取值。
4. **统一创建点语义**：二选一 —— 要么在 `__init__` 显式 `self.map_watcher = MapSwitchWatcher(...)` 并保留 `_map_watcher()` 作为兜底，要么把文档改成"惰性补建"。当前两处说法不一致，建议一次性对齐。
5. **拆分提交说明**：`DashSkill` 导入修复属于远端缺陷修复，与 P0 补丁同处一个提交；后续可用单独 commit/PR 记录，便于回溯责任边界。
6. **补一次 3.12 回归**：在 Windows + Python 3.12 上重跑 `python -m tools.verify_yolo_logic`，确认 512/0 在目标运行时同样成立。

---

## 附：可复现命令

```bash
# 1) 认证
gh auth status

# 2) 取远端基线（远端可能已前进）
git -c credential.helper='!gh auth git-credential' ls-remote origin main
git -c credential.helper='!gh auth git-credential' fetch --unshallow origin

# 3) 校验补丁
sha256sum auto-main-mapswitch_merged_main..fix.diff
# a7a1faa9788dacf84cbf9e5a2cad9f323b0248c6051f5766b16f2a04c50864ff

# 4) 应用（与应用前预检）
git apply --check --3way auto-main-mapswitch_merged_main..fix.diff
git apply --3way auto-main-mapswitch_merged_main..fix.diff

# 5) 验证
python -m compileall -q src tools
python -m tools.verify_yolo_logic     # 475/0（22c793c 口径）或 512/0/1（34f9083 口径）

# 6) 推送（非 force）
git -c credential.helper='!gh auth git-credential' push origin main
git -c credential.helper='!gh auth git-credential' ls-remote origin main
```
