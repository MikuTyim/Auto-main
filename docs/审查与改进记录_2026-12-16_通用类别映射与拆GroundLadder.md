# 审查与改进记录：通用类别映射 + 拆 Ground/Ladder（2026-12-16）

## 1. 目标与范围

复审两段合并补丁「通用类别映射（第一步）」+「拆掉 Ground/Ladder 的 YOLO 依赖（第二步）」，通过后推送 `main`。

| 项 | 值 |
| --- | --- |
| 补丁 | `strip-groundladder.diff`，675775 字节，sha256 `fb97f2e93e52614cd9c4b2ddb88a3078154ba8e657438d3b87b04e1ae0701944` |
| 基线 | `7d4428b`（`docs: 补齐推送对账哈希与文件数`） |
| 应用结果 | `git apply --3way` 13 个文件全部干净应用，无冲突、无 fuzz |
| 复审前远端 | `git fetch` + `ls-remote origin main` 均为 `7d4428b…`；PR #37 为 OPEN / CONFLICTING 未合并，**远端未被推进**，基线有效 |
| 推送时远端 | 复审期间远端前进了 9 个提交到 `3474726`（PR #38–#41）：补丁本体 13 个文件的改动**已被同样内容合入**，因此本次推送只是 `3474726..6aa6f9b` 的 5 文件增量（4 处文案修正 + 本文档），无重复引入、无 force |
| 复审约束 | 保留 upstream 功能、不删测试、不放宽阈值 |

复审结论：**通过**。仅修正 3 处误导性提示/注释（不改行为、不改阈值、不删断言），四条自检全部复现产出方数字。

## 2. 复审结论逐条

### 2.1 断言性质变化（最关键）

用 AST 抽取每个 `check()` 的第一参数做机器比对，不靠肉眼：

**【9】`test_patrol`**：旧 9 条 → 新 10 条。

| 旧断言 | 新断言 | 判定 |
| --- | --- | --- |
| `巡逻时按抓梯键` | `巡逻时按拓扑梯子 x 抓梯` | 改名 + 换驱动源（梯子框 → 拓扑边 x） |
| `抓梯冷却内不连按` | `抓梯冷却内不连按` | 文本一字未动 |
| `远处梯子先走向它` | `远处拓扑梯子先走向它` | 改名 + 换驱动源 |
| `没到梯子不抓梯` | `没到梯子不抓梯` | 文本一字未动 |
| — | `无拓扑时画面梯子框不触发抓梯` | 新增（负向补齐） |

净增 1 条，与产出方自述 `【9】` 4 条改拓扑驱动、净增 1 条一致。

- **原断言确实无法保留**：`_ladder_step` 已完全不读 `ladders`，旧的“传梯子框 → 同 x 抓梯”路径在代码里不存在；原样保留只会变成恒假断言（必然抓不到梯），比改名更糟。改名同时把“梯子框”换成“拓扑边 x”，意图等价。
- **等价覆盖已验证**（我另写离线探针直接跑 FSM，不改仓库）：

| 场景 | 结果 | 说明 |
| --- | --- | --- |
| 拓扑 ladder 边 x=505，玩家 x=500 | `press_ladder` 1 次，action=`抓梯尝试换层` | “有拓扑时按 x 抓梯”成立 |
| 拓扑 ladder 边 x=900 | `held_dir=right`，action=`走向梯子（400px）` | 正向走向 |
| 同用例把边改到 x=100 | `held_dir=left` | 方向随梯子位置翻转，**不是随机巡逻蒙对**，断言有判别力 |
| 无拓扑 + 只传画面梯子框 | 不抓梯，且 `_ladder_target is None` | “无拓扑时不抓梯/不猜位置”成立 |

**【30】`test_items_blocked_while_busy`**：机器比对断言列表**完全相等**——
`踩稳平台时会补 Buff` / `爬梯接近中不补 Buff` / `爬梯接近中不拾取` / `满怪进入换台` / `换台期间不补 Buff` / `换台期间不拾取`。
只换夹具：`fsm.topology = parse_topology({...ladder x=900...})` + 补 `layer_band=1004, layer_source="minimap"`，不再传梯子框。

- **空转风险已排除**：探针显示该帧 `_ladder_target = TopoEdge(from_id=1, to_id=2, action='ladder', x=900.0)`、`steady=True`、`_items_allowed(2.0)=False`、action=`走向梯子（400px）`。也就是说“不补 Buff / 不拾取”确实是爬梯接近态造成的，不是靠“没踩稳”之类旁路偶然通过。

结论：两处均为“驱动源变了所以夹具必须变”，没有把断言改成更弱的形式，**无放宽**。

### 2.2 Ground 拆除

- 全仓检索后，`Ground` 只剩三处：`LEGACY_CLASS_NAMES` 显示表、`LEGACY_GROUND_ID` 自保常量、注释。**没有任何代码分支消费地面框**：平台边界来自 `combat_fsm.x_bounds`（拓扑 x_min/x_max + 边距）、本层判定与站立高度来自 `MinimapTracker` + `platform_band(feet_y)`、小地图链路独立。
- legacy 兜底 + 怪物通配时 id 0（旧 Ground）三处都排：`monster_ids.discard(0)`；`class_filter` 由剔除后的 `monster_ids` 派生（故推理过滤里也没有 0）；`_parse` 用 `excluded_monster_ids` 直接 `continue`（连 `detections` 都不进）。
- 提示只打一次：逻辑在 `YoloDetector.__init__` 的 `_log_resolution()`，不是每帧；`【71】` 有“自保提示只打一次”断言。
- 非 legacy 模型不受影响：`excluded_monster_ids` 仅在 `class_name_source == "legacy" and wildcard_monsters` 时非空；`【71】` 另有“真实怪照常进 monsters”。

### 2.3 Ladder 拆除

- `_pick_ladder_exit()` 只读**当前平台节点**的 `ladder` 边：`neighbors(node.platform_id)`（只返回 `from_id == 当前节点` 的边）→ 过滤 `action == "ladder"` → 按 `|walk_x - px|` 取最近。无拓扑 / 本平台无梯子边 / `node_for` 未命中都返回 `None`（不猜）。
- `_ladder_step()` 形参改名 `_ladders` 且全文无任何读取；接近判定与走向改用 `_ladder_target.walk_x`。
- `_switch_fallback()` 现在直接 `return self._patrol(...)`，不再从 `frame.ladders` 里挑“最近梯子”。
- `update(ladders=…)` 保留签名（main 直接透传 `frame.ladders`），但整条链 `update → _patrol/_switch_step → _switch_fallback → _ladder_step` 无人读取内容。为避免“死参数误导”，已把模块 docstring 的“这里只消费 monsters/ladders”改为“ladders 形参仅为兼容 main 透传，第二步起不参与决策”。
- 地图数据侧对账：`map_data/topology_example.json` 的 ladder 边双向成对（4 对双向 / 0 单向），`neighbors()` 只看 outgoing 不会漏边。

### 2.4 通配与路人

- `monitor.other_player_list()` 是唯一取数口径：`main.AutoMapleStory._other_players()` 直接委托给它，原先内联的“players 减自己（45px）”实现已删除（连带移除 `main.py` 的 `math` 导入）。
- 两条路径：`other_players` 非空直接用（detector 已按类名分出，不可能含自己）；为空退回“players 减自己”，按 45px 去重防“同一个人两份框”。
- `CrowdGuard.update(now, others)` 仍只吃外部传入列表，自己不做取数；`【72】` 覆盖两条路径 + “只有自己永不触发”。

### 2.5 类别解析

- 名字表（id→类名）四级：模型 `names`（`class0..` 占位名视为无名字）> 同目录 `classes.txt` > 同目录 `data.yaml` > 旧 8 类兜底（空表）。
- 语义分组（谁是主角/路人/忽略/怪/梯子）四级：配置类名列表 > `CLASS_PLAYER_NAME` 旧键 > 内置别名（player/自己/主角/玩家）> 兜底 ID。
- onnx 丢 metadata 的落地情况：占位名 → `classes.txt` ✓；→ `data.yaml`（list 与 dict 两种写法）✓；→ **配置类名列表 ✗**（见 3.1，已改提示文案）。
- `class_name_source` 日志可见：`类别解析：来源=模型元数据（3 类），主角=[0]（依据=alias）…`，`【60】` 有断言。
- 中文 UTF-8 / BOM / 空行不前移 ID、最小 YAML 解析、pt 与 onnx 统一 `YOLO(path)` 不写后缀分支：`【65】`、`【67】` 覆盖。

### 2.6 配置与生成物

- 键数 275；`verify_config_webui` 37/0，含“已提交 JSON 与内存 build 深比较一致（忽略 generatedAt）”“未显式 `--stamp` 时 generatedAt 为空”“内嵌 275 个字段”。
- 两次生成 md5 一致：`config_schema.json` = `21095156aed8b7729e4d511630f79a60`，`config_panel.html` = `335dc3bc6f124353250cdfb10d9fce3c`；且与我改动前（补丁原产物）逐字节相同。
- hot / restart / unused 的**全部**变化都有来源，不是为了对上常数而改常数：

| 变化 | 原因 |
| --- | --- |
| 字段 271 → 275、hot +4 | 新增 `PLAYER/OTHER_PLAYER/IGNORED/MONSTER_CLASS_NAMES` 四个只读键 |
| restart 79 → 74、hot 再 +4 | `CLASS_PLAYER_NAME` / `CLASS_LADDER_NAME` / `CLASS_PLAYER` / `CLASS_LADDER` 从“导入时绑定”变成 `resolve_roles()` 里 `cfg.X` 调用时读取 |
| unused 4 → 5 | `CLASS_MONSTER_NAMES` 在通配模式下不再参与解析，全仓零引用 |

196 = 188 + 4 + 4，74 = 79 − 5，5 = 4 + 1，总数 275 自洽。
- `verify_webui_panel` 常数 275 / 247 / 196 / 74 与生成物一致（39/0，含“可编辑 247 / 启动时读取 196 / 需重启 74 / 只读 6”）。

### 2.7 补丁洁净

13 个文件全部落在 `src/`、`tools/`、`webui/`；无 `ci-logs/`、`logs/`、`*.pyc`、`.patch`、临时桩、`models/`、二进制补丁、新增/删除文件模式。
我跑 `verify_webui_panel` 生成的 `ci-logs/webui-panel/` 已删除，未入库。

## 3. 发现并修的问题（3 处，均为文案/注释，不改行为）

### 3.1 legacy 兜底时给出了无效的修法

- 现象：detector 加载 WARN 与 preflight“类别来源”WARN 都提示“或在 config_custom.yaml 填 `PLAYER_CLASS_NAMES` / `MONSTER_CLASS_NAMES`”。但实测 `resolve_roles({}, ...)` 在**没有名字表**时直接返回 `CLASS_PLAYER / CLASS_MONSTER / CLASS_LADDER`，配置类名映射不到 ID：

```
legacy + 配置 PLAYER_CLASS_NAMES=["主角色"] → player_ids={4}  player_source=legacy
有 names + 同一配置             → player_ids={0}  player_source=config
```

- 修法：三处文案改为“这类模型只能靠模型同目录的 `classes.txt` / `data.yaml` 提供类名；没有名字表时这两个键也映射不到 ID，只有认出主角/怪时才用得上”。`src/config.py` 的注释同步拆成“名字表优先级”与“语义分组优先级”两层（原文把配置列表写成名字表最高优先级，正是误导来源）。
- 影响面：只改日志/提示/注释；行为、阈值、断言均未动。

### 3.2 梯子类缺失的提示与第二步自相矛盾

- 现象：detector info 写“模型里没有梯子类…爬梯/换台不可用”，preflight WARN 建议“需要爬梯/换台时把梯子类加进模型”。但第二步之后换层只走拓扑 `ladder` 边（`【73】` 已证明梯子类缺失仍能走到位并抓梯），这条建议会让用户去补一个不需要的类。
- 修法：改文案为“换层入口由拓扑 ladder 边驱动，不需要梯子类；只有预览窗要画梯子框/做诊断时才加”。
- **级别保持 WARN 不变**（不放宽）：只是不再建议做无用功。

### 3.3 `combat_fsm` 模块 docstring 与“ladders 不参与决策”冲突

原文“这里只消费 monsters/ladders”会让后来者以为 `ladders` 还有决策作用，已改为“只消费 monsters（ladders 形参仅为兼容 main 透传，第二步起不参与决策）”。

以上 3 处修改全部是**行数中性**的（改后重新生成，`config_schema.json` / `config_panel.html` 的 md5 与补丁原产物逐字节相同，没有把源码行号引用搅乱）。

## 4. 验证数字

本机环境：Linux 容器（非目标运行环境）、Python 3.13.5、离线。

```
python -m compileall -q src tools     → 退出码 0，无输出
python -m tools.verify_yolo_logic     → 通过 832，失败 0，跳过 0，待验证 1
python -m tools.verify_config_webui   → 通过 37，失败 0
python -m tools.verify_webui_control  → 通过 98，失败 0
python -m tools.verify_webui_panel    → 通过 39，失败 0（7.5s）
```

- 与产出方自述 832 / 37 / 98 / 39 完全一致。
- “待验证 1”是既有真机项（小地图真机六帧 fixture），不计入失败；不是本补丁新增。
- 因 `verify_webui_panel` 会写 `ci-logs/webui-panel/`，跑完已清理，不入库。

## 5. 只能真机验证的清单

目标环境：Windows 10/11 + Python 3.12 + Interception 内核驱动 + 国服客户端（1366×768、缩放 100%）。

1. **抓梯时序与 ladder x 对齐**：拓扑 JSON 的 `x` 与画面里梯子像素是否同一参照系；在 `LADDER_APPROACH_TOLERANCE` 容差内能否稳定按出抓梯，会不会按早（贴不上）或按晚（走过头）。
2. **小地图层抖动导致 `node_for` 未命中**：观察 `_warn_node_miss(during="巡逻爬梯")` 的频次；频次高会表现为“只在同层巡逻、从不换层”。
3. **`LADDER_TRY_PROB` / `LADDER_APPROACH_TIMEOUT` 换层节奏**：走到一半超时会 `_ladder_fail_count++`，确认不会因此被看门狗误判卡死而提前脱困/暂停。
4. **路人类模型抢图灵敏度**：`other_players` 沿用玩家阈值 `PLAYER_CONF_THRESHOLD`，路人略低于阈值时保护是否及时；`CROWD_MIN_PLAYERS` / `CROWD_TRIGGER_SEC` 是否仍需按区服调。
5. **旧单 Player 类模型旧路径**：单类模型 + 同屏多人时走“players 减自己”，45px 去重是否真能区分“自己 + 路人”（锚点/跟踪选错本体时会不会把自己算成路人）。
6. **CROWD 阈值占位**：`CROWD_*` 默认值仍是占位，需在真实抢图场景标定。
7. **旧 8 类模型（无 classes.txt）**：legacy + 通配下 id 0 已剔除，确认平台活怪计数与群攻阈值不再被地面框污染，同时确认画面里其余非 8 类框仍按预期当怪。

## 6. 遗留项

1. `CLASS_MONSTER_NAMES` 在通配模式下不再参与解析（面板里已显示为 unused）。旧配置里写死怪物名的用户会“看起来还在生效、其实没用”，建议下一轮要么显式标废弃，要么在非通配模式才读取。
2. 旧 8 类模型 + 通配：除 id 0 外的旧类别若在地图里不存在问题不大，但宠物/掉落物等仍会被通配算成怪。建议这类用户显式写 `IGNORED_CLASS_NAMES`，不要长期依赖通配。
3. `src/main.py` 启动日志仍打印 `classes={self.detector.names}`，legacy 分支下 `names` 为空 → 显示 `classes={}`。`_log_resolution()` 已给出完整信息，属观感问题，本轮未改。
4. preflight 的“类别:梯子”在梯子类缺失时仍是 WARN（保留历史级别、未放宽）。真机确认无梯子类可长期运行后，再讨论是否降为 OK。
5. 没有名字表时配置类名无效属于结构性限制（类名 → ID 必须要有名字表）。若要支持“纯 ID 指定”，需要另加 `PLAYER_CLASS_IDS` 一类键，本轮未做。

## 7. 提交与推送

- 补丁本体（13 文件）已在复审期间由 PR #38–#41 合入 `main`（基线 `7d4428b` → `3474726`），内容与本补丁逐字节一致，无需重复引入。
- 本次提交只含复审增量：`src/combat_fsm.py`、`src/config.py`、`src/detector.py`、`src/preflight.py` 的 4 处文案修正（17 行）+ 本文档。
- 推送：`git -c credential.helper='!gh auth git-credential' push origin HEAD:main` → `3474726..6aa6f9b`（fast-forward，未使用 force）。
- 对账：`git ls-remote origin main` = `6aa6f9b4bc66ea055f366b887091edff1303df6a`，与本地 `HEAD` 一致。
- 注：本地 `main` 指针仍停在旧基线，推送用的是 `HEAD:main`；如后续基于本地 `main` 操作，先 `git rebase origin/main`。
