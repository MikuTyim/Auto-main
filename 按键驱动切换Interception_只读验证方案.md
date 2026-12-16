# 按键驱动切换 Interception 1.0.1 —— 只读验证方案

> **只读声明**：本次未修改任何现有源码、配置、脚本，未提交、未建 PR。仓库里只新增了本方案文档一份；`src/`、`tools/`、`requirements.txt` 均未动。
> **环境**：Linux 沙箱，无法加载 Windows 内核驱动，也无法 import cv2 / ultralytics / pywin32。下文的事实分两类标注：**[已离线证实]** 与 **[只能真机]**。

---

## 0. 先给结论（含一个必须先纠正的前提）

### 0.1 前提偏差：点名的自检不在 Auto-main

你点名的 `verify_driver_precheck`、`verify_key_failure_visible`、`verify_key_name_alias` 在 **Auto-main 里不存在**：

- Auto-main 的 `tools/` 只有 [verify_yolo_logic.py](file:///workspace/Auto-main-uba251p6/tools/verify_yolo_logic.py) 一个脚本；
- Auto-main 的输入栈是 **pydirectinput → pyautogui → None** 三级降级（[controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L18-L27)），全仓 **没有任何 Interception 代码**；
- Auto-main 也**没有** `.github/`，即还没有 CI 白名单这条链路。

那三个脚本在 **MSBot-CN**（`MikuTyim/MSBot-CN`，本次只读核对 commit `a68662403f8f5cec50d90e049717848c13207a3f`），且已列入其 CI 白名单（`.github/workflows/ci.yml` 第 78/79/92 行）。所以第 2 节拆成两栏：**Auto-main 现状** 与 **MSBot-CN 那三个脚本**。如果真正要落地的是 MSBot-CN，请直接看 2.2、3、5 节；如果确实是 Auto-main，则先要有一个可注入的驱动适配层（3.0 的契约），否则新用例没有承接点。

### 0.2 三条硬结论

1. **包本身是官方 Interception 1.0.1**：DLL `FileVersion=1.0.1`；installer 构建于 2018-03（zip 时间 2018-03-25），内部嵌了 **20 个已签名驱动镜像**（keyboard/mouse × 10 个 WDK 目标），命令只有 `/install` 与 `/uninstall`，**装和卸都必须重启**。[已离线证实]
2. **Python 路线不需要包里的 `interception.dll`**：`interception-python 1.13.6` 是纯 Python，直接 `DeviceIoControl` 与驱动通信（wheel 里没有 `WinDLL('interception')`、没有 DLL 文件）。所以“x86/x64 与 Python 位数匹配”只对 C/C++ 集成、官方 samples、以及 cffi 版扩展包成立，对纯 Python 路线**不成立**。真正决定成败的是**内核驱动能不能加载**（签名 / Secure Boot / HVCI）。[已离线证实]
3. **最大风险不是装不上，而是“装上了但按键静默失败”**：pyinterception 的 `key_down/key_up` **不检查** `DeviceIoControl` 返回值，失败不抛异常；设备号选错、句柄失效、被 filter 抢占都表现为“程序在发键、角色不动、日志干净”。现有 `verify_key_failure_visible` 只覆盖“调用抛异常”，盖不住这一类。[已离线证实]

### 0.3 建议的落地边界

- 驱动适配层、键位归一化、后端切换属于“客户端与输入集成（拓野）”，本方案只给**验收契约与用例**；
- `tools/`、CI 白名单、真机验收单属于本角色；
- 本方案不主张把驱动塞进仓库或 Release（体积、授权、杀软三方面都不合适），见 5.5。

---

## 1. 解包后的安装/卸载前提

### 1.1 包内清单（27 项，解压后 808,347 字节）

| 路径 | 大小 | 说明 |
|---|---:|---|
| `library/interception.h` | 7,601 | C API 头文件（v1.0.1，含 `interception_send/receive/set_filter` 等 14 个导出） |
| `library/x64/interception.dll` / `.lib` | 11,264 / 5,174 | x64 C API，DLL `FileVersion=1.0.1` |
| `library/x86/interception.dll` / `.lib` | 10,752 / 5,232 | x86 C API |
| `command line installer/install-interception.exe` | 470,528 | PE32 控制台程序，内嵌 20 个驱动镜像 |
| `samples/x86/*.exe` | 8–44 KB | 只有 x86 样例；`identify.exe` 可用来枚举设备号/HWID |
| `licenses/non-commercial-usage/LGPL 3.0.txt` | 7,651 | 非商业 LGPL 3.0 |
| `licenses/commercial-usage/*.pdf` | 100 KB | 商业授权说明 |

包指纹（建议写进发版校验）：

```
zip                SHA256 ad038963d6413055765128b0b931f6e765147c9916dba79e65d872b261f9af10
install-interception.exe SHA256 e137863a79da797f08e7a137280ff2a123809044a888fd75ce9c973198915abe
library/x64/interception.dll SHA256 ab88164c11b1b48488772d4c3bfaa4509d5b0ae9dbc5a691dc4f96f0260443c8
library/x86/interception.dll SHA256 9e1def27b804df9ba97fd07f9de835c70660ae568c00950102f70034e293a684
```

### 1.2 前提表

| 前提 | 结论 | 证据 / 说明 |
|---|---|---|
| **管理员权限（安装）** | **必须**，且要手动提权 | installer 里搜不到 `requireAdministrator` / `requestedExecutionLevel` / `asInvoker`（ASCII 与 UTF-16 都没有），说明它没有自动提权清单；它要写 `C:\Windows\System32\drivers\` 和 `HKLM\...\Services\keyboard|mouse`，不提权会直接失败。**必须以管理员身份开 cmd 再执行**。 |
| **管理员权限（运行）** | 按“需要管理员”验收 | 驱动设备 `\\.\interceptionNN` 的默认安全描述符通常只允许 SYSTEM/Administrators 打开；不确认就落“驱动没装”的误判。计划里按“**需要**”验收，并用普通用户做一次反证。[只能真机] |
| **签名** | 驱动有签名，installer/DLL **没有** | 20 个内嵌 `.sys` 各带 5,736 字节 Authenticode 证书表：SHA-1 + `sha1WithRSAEncryption`，签名者 `CN=Francisco Lopes da Silva` ← `GlobalSign CodeSigning CA - G2` ← `GlobalSign Root`，并交叉到 `Microsoft Code Verification Root`；时间戳 `signingTime=2012-02-15 23:55:20Z`（Certum TSA）。我用 Authenticode 规范重算首图摘要 = `56988a44…7c9eeebc`，与 PKCS#7 里的 `messageDigest` **完全一致**，说明镜像未被篡改。installer 与两个 DLL 的证书表长度为 0（无签名）。 |
| **是否需要重启** | **装、卸都要** | installer 字符串：`Interception successfully installed. You must reboot for this to take effect.` / `Interception uninstalled. You must reboot for this to take effect.` 重启前设备节点不可用。 |
| **x86/x64 与 Python 位数** | 纯 Python 路线**不需要匹配 DLL**；cffi 路线要匹配 | `interception-python 1.13.6` wheel 内只有 `.py`，无 DLL，直接用 ctypes 调 `DeviceIoControl`。`interception 0.6.0` 是按 `cp312-win_amd64` 编译的 `.pyd`，Python 位数/版本必须与 wheel 一致；其 `.pyd` 里没有 `interception.dll` 的动态加载串，实际不依赖 zip 内的 DLL（是否另有静态链接以实现为准，但结论不变）。**两条 Python 路线都不需要拷贝 zip 里的 DLL**。只有自己写 C/C++ 扩展或跑 `samples/*.exe` 才涉及 x86/x64 DLL。 |
| **驱动与系统架构** | 由 installer 按 OS 选 | 内嵌 x86/x64/IA64 三套；**没有 ARM64**，ARM64 Windows 不支持。samples 只有 x86（x64 上靠 WOW64 跑）。 |
| **版本自证** | 不能用 FileVersion 相等判同版本 | DLL：`FileVersion 1.0.1 / ProductVersion 1.0.1`；驱动：`FileVersion 1.00 / ProductVersion 1.00`（`Keyboard Upper Filter Driver`）。同架构镜像大小完全相同（x64 都是 18,536 字节），**只能靠 SHA256 区分**。 |
| **许可** | 分发前必须确认 | 非商业 LGPL 3.0；商业用途需另行授权（包内 PDF）。若随 Release 分发驱动，这是发版门禁项。 |

### 1.3 安装/卸载命令

```bat
:: 管理员身份打开 cmd，cd 到解压目录的 command line installer\
install-interception.exe /install
echo %ERRORLEVEL%

:: 卸载
install-interception.exe /uninstall
echo %ERRORLEVEL%
```

包内没有文档化退出码语义，所以验收要求**双判据**：退出码 + 文件/服务/设备状态，缺一不可。

### 1.4 安装落点（由 installer 字符串确认）

- 文件：`C:\Windows\System32\drivers\keyboard.sys`、`C:\Windows\System32\drivers\mouse.sys`
- 服务：`HKLM\SYSTEM\CurrentControlSet\Services\keyboard`、`...\mouse`（含 `Enum`、`Security` 子键）
- 设备：`\Device\Interception00` … `\Device\Interception19`，用户态路径 `\\.\interception00` … `\\.\interception19`
- 卸载会删上述文件与服务键；**正常模式删不掉时要进安全模式**（见 5.4）

### 1.5 与 Python 库的接口事实（决定用例怎么写）

`interception-python 1.13.6`（`requires-python >=3.10`）的关键行为 [已离线读源码证实]：

- `import interception` 时就在模块顶层 `_g_context = Interception()`，会尝试打开 20 个设备句柄；驱动缺失时 `valid=False`，之后任何 `key_down` 由 `requires_driver` 抛 `DriverNotFoundError`。
- 设备号是 **0–9 键盘 / 10–19 鼠标**（C API 是 1–10 / 11–20，注意日志口径差 1）。
- `auto_capture_devices(keyboard=True, mouse=True)` 逐号读 HWID，**每遇到一个有效键盘就覆盖 `keyboard=num`，循环结束取到的是编号最大的键盘**（不是第一个；`mouse=False` 才会在第一个键盘处 `break`）。
- 找不到任何键盘时**不报错**，`keyboard` 保持默认值 1；后续 `key_down` 往无效设备发，`DeviceIoControl` 失败但 **`inputs.key_down` 丢弃返回值**，无异常、无日志。
- `key_down/key_up` 只做键名查表 + 发 stroke，**不校验发送结果**；`press` 是 `down → sleep → up`。
- 库**不会自动 set_filter**；只要应用不主动设 filter，物理键盘照常透传（F12、Alt+Tab 仍可用）。一旦有人设了全量 filter 又不转发，系统就收不到物理键。

---

## 2. 现有按键自检：哪些继续有效、哪些要改、缺什么

### 2.1 Auto-main 现状

| 用例/位置 | 结论 | 说明 |
|---|---|---|
| [verify_yolo_logic.py](file:///workspace/Auto-main-uba251p6/tools/verify_yolo_logic.py#L119-L136) 的 `test_controller` | **继续有效（推荐保留）** | 它 monkeypatch 了 `_key_down/_key_up/_press`，断言的是“控制器决策 → 发键序列”，与后端无关。换驱动后这层契约不变。 |
| 同上，覆盖度 | **要补** | 只断言 `held_dir` 与 `press("e")`，不校验次数/顺序/失败路径/残留。 |
| `tools/` 其余 | **缺** | 没有驱动前置检查、没有失败可见性、没有键名映射、没有残留键、没有后端切换。 |
| `.github/` | **缺** | Auto-main 无 CI，白名单尚不存在。 |

Auto-main 现状的三个具体隐患（只定位，不改）：

1. `_key_up` 捕获异常后只 `print`（且只在 `DEBUG_MODE` 下），失败等同于成功 —— [controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L65-L71)；
2. `press()` 是 `_input.press` 一条路，若内部 down 成功、up 失败，应用层**不知道按下了什么**，`release_all` 也只抬左右方向键 —— [controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L95-L98)；
3. `ensure_facing_target` 先按下、`sleep(0.02)`、再抬起，中间没有 `try/finally`，异常/中断会留下按住状态 —— [controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L117-L124)。

另外：`requirements.txt` **没有 `pynput`**（[requirements.txt](file:///workspace/Auto-main-uba251p6/requirements.txt#L25-L35)），而 F12 全局停止依赖它（[main.py](file:///workspace/Auto-main-uba251p6/src/main.py#L137-L157)），失败只 `warning`。也就是说“暂停/停止不残留”目前**少了一条兜底通道**，新方案必须把这条补上或明确不依赖 F12。

### 2.2 MSBot-CN 那三个脚本（你点名的）

核对基线：commit `a686624`，三个脚本都在 CI 白名单里（`.github/workflows/ci.yml` 第 78/79/92 行），CI 跑在 `windows-latest`（**没有装驱动**）——这决定新用例必须分“离线桩 / 真机”两层。

| 脚本 | 结论 | 要改什么 | 缺什么 |
|---|---|---|---|
| `verify_driver_precheck` | **继续有效**。它钉的是“启动前拦住 + 安装指引可照做 + `start_bot` 返回 -2 且先于 `start()`”。 | ① 第 63–71 行接受“降级到 SendInput 也算 ok”，与“用户指定改用这份包”矛盾：若禁止静默降级，这条分支要改成 FAIL；② 安装指引的下载入口写的是 `releases/latest`，应固定到本包指纹/版本；③ “删 keyboard.sys / mouse.sys 即可恢复”不完整，还要清 `Services\keyboard|mouse` 并重启；④ 静态读 `ui.py` / `AutoBotController.py` 源码的断言（108–127 行）耦合实现位置，重构即红，建议改成行为断言；⑤ **没有校验设备号/HWID**，`auto_capture_devices` 找不到键盘也不抛异常，`driver_status` 可能给 `ok=True`。 | 驱动版本、重启生效、签名、键盘设备号。 |
| `verify_key_failure_visible` | **继续有效**。钉“失败要 WARNING、每类只报一次、带原因”。 | ① 只覆盖“调用抛异常”，盖不住“不抛异常但没发出去”（见 0.2-3）；② `key_up` 失败只报一次，没有重试/收敛，急停时正是残留键来源；③ 判重 key 是 `api:异常类型`，不同键只报第一个，建议把 key 纳入；④ 回退到 SendInput 后，SendInput 的 `_send` 返回 `False` 也被忽略（`SendInputController.key_down` 的返回值没人看），同样静默。 | 抬键失败重试与 stuck 标记；回退路径的失败可见性。 |
| `verify_key_name_alias` | **继续有效**。钉“control→ctrl / pgdown→pgdn / ins→insert”与“不能改坏本来就对的键”。 | ① 依赖 `interception._keycodes` 私有模块（1.13.6 仍在，升级会断），要加版本护栏 + skip；② 只测 3 个同义词，建议用 `_KEYBOARD_KEYS` 全表做交叉断言；③ 没覆盖 `Key_` 前缀、空白、数字、大小写；④ **没验“未知键不得触发 SendInput 回退”** —— 现在 `_fallback_to_sendinput` 对任何异常都切，会把键名 bug 变成静默错键/无键。 | 全量键名；回退排除项。 |

### 2.3 两仓共有的三个盲区（新用例必须补）

1. **设备号缺失是静默的**：见 1.5；`auto_capture_devices` 取“最后一个有效键盘”，找不到也不报错。
2. **发送失败是静默的**：`Device.send` 返回 `DeviceIOResult(succeeded=...)`，`inputs.py` 不检查；适配层必须自己把 `succeeded=False` 转成异常/计数。
3. **驱动层没有“版本/生效”概念**：只能靠文件哈希 + 服务 + 设备句柄 + 一次真实回读，`FileVersion` 不可靠（DLL 1.0.1 vs 驱动 1.00）。

### 2.4 Auto-main 键名兼容性核对 [已离线证实]

`config.py` 的键位是 [left/right/space/e/1/2](file:///workspace/Auto-main-uba251p6/src/config.py#L35-L41)，我在 `interception-python 1.13.6` 的 `_keycodes._KEYBOARD_KEYS` 里逐个确认**全部存在**；`left/right` 会自动带扩展键标志 `E0`（`data.is_extended`），对游戏兼容性有利。当前值已经是小写，`normalize_key` 不会改坏。

### 2.5 汇总

| 现有资产 | 换驱动后 | 处理 |
|---|---|---|
| Auto-main `test_controller` | 有效 | 保留，补序列/失败断言 |
| MSBot-CN `verify_driver_precheck` | 有效，需改 5 处 | 见 2.2 |
| MSBot-CN `verify_key_failure_visible` | 有效，需扩 | 补“静默失败”“抬键失败” |
| MSBot-CN `verify_key_name_alias` | 有效，需扩 | 补全量键名、回退排除 |
| CI 白名单 | 需分层 | 离线桩进 CI；真机项进人工验收单 |

---

## 3. 新增自检建议（每条：夹具 + 断言）

### 3.0 先定义“可测的入口”（否则会变成复刻判据）

建议适配层只暴露这几个**真实入口**，用例只调它们、不打桩内部判据（沿用 MSBot-CN 的风格）：

```
driver_status() -> (ok: bool, detail: str)      # 不抛异常；detail 给人看
driver_versions() -> dict                       # zip/installer/dll/driver/pkg 版本与 hash
keyboard_device() -> (num: int|None, hwid: str)
key_down/key_up/press_key/release_all()         # 统一入口
held_keys() -> frozenset                        # 当前按键登记表（关键新增）
backend_name() -> "interception" | "sendinput" | "none"
```

在 Auto-main 落地前，可直接对 `GameController._key_down/_key_up/_press` 打桩写 T4/T6 的一部分；T1/T2/T3/T5 需要适配层先存在。

### T1 `verify_driver_absent` —— 驱动未安装

- **层次**：离线，进 CI（不装驱动）。
- **夹具**：假 `interception` 模块，`auto_capture_devices` 抛 `DriverNotFoundError`；`sendinput.available()` 分别置 True/False；假 UI 的 `start_bot`。
- **断言**：
  1. `driver_status()` 不抛异常，返回 `ok=False`；
  2. `detail` 同时包含“驱动/未安装”与“重启”，且说明“程序装了 ≠ 驱动装了”；
  3. 禁止降级策略下：`start_bot()` 返回 `-2`，且 `driver_status` 的调用发生在 `engine.start()` **之前**（用调用顺序记录断言，不读源码）；
  4. 失败路径下 `key_down` 调用次数 = 0，`held_keys()` 为空；
  5. 允许降级策略下：`ok=True`，`detail` 含 `SendInput`，**恰好 1 条** WARNING（不刷屏）；
  6. 安装指引必须含本包的 `install-interception.exe /install`、管理员、重启、安全模式退路。

### T2 `verify_driver_version` —— 驱动版本不符 / 安装不完整

- **层次**：判定表离线；真实版本信息真机。
- **夹具**：临时目录放假 `keyboard.sys/mouse.sys`（可控 SHA256），monkeypatch 文件读取与 `importlib.metadata.version("interception-python")`；设备探测桩。
- **基线**（来自本包，见附录 B）：`dll=1.0.1`、`driver=1.00`、`pkg=1.13.6`、x64 Win10/11 的 6.1 构建哈希。
- **断言**：
  1. 文件缺失 → `ok=False`，detail 指向“重新 `/install` + 重启”；
  2. 哈希不在基线（旧版/别的分支/被替换）→ `ok=False`，detail 打出实际哈希前 12 位与期望值；
  3. 只缺 `mouse.sys` 而键盘可用 → `ok=True` + 1 条 WARNING（鼠标功能不可用，不阻止挂机）；
  4. `pkg` 版本不在允许集（如 1.14.x）→ `ok=False`（键表可能变），或按显式白名单放行并 WARNING；
  5. 20 次连续调用幂等（不重复打开句柄、不重复告警）；
  6. **不得**用 `FileVersion` 相等做通过条件（回归用例：DLL 1.0.1 + 驱动 1.00 必须判为匹配）。

### T3 `verify_keyboard_device` —— 键盘设备号缺失/选错

- **层次**：判定离线；真实枚举真机。
- **夹具**：伪造 20 个设备的 HWID 列表：全 None；只有鼠标；键盘在 0 与 6 两个槽；只有虚拟键盘（白名单外 HWID）。
- **断言**：
  1. 全 None → `ok=False`，detail 含“没有可用键盘/设备号”，且**一次键都不发**；
  2. 双键盘 → 选择结果**确定**（先声明策略：第一个有效 / HWID 白名单 / 配置指定），并在 detail 打 `device=N hwid=前 60 字符`；
  3. 配置指定 device 时优先于自动探测；
  4. 白名单外的虚拟键盘（远程桌面/输入法）不被选中；
  5. `keyboard_device().num ∈ [0,9]`，且该槽 HWID 非空；
  6. 回归：**不能**依赖 `auto_capture_devices` 的“最后一个”行为（当前实现取最后一个，见 1.5）。

### T4 `verify_key_up_failure` —— 抬键失败 / 半按残留

- **层次**：离线，进 CI。
- **夹具**：假后端 + 按键登记表；`key_up` 第 1 次抛错、第 2 次成功；`time.sleep` 抛 `KeyboardInterrupt` 模拟中途退出；模拟 `press` 内部 down 成功后 up 失败。
- **断言**：
  1. `release_all()` 对 `held_keys()` 里**每一个**键至少尝试一次 up（不只方向键）；
  2. 首次 up 失败会重试（默认 1 次，可配），重试成功 → 登记表清空；
  3. 全部失败 → 登记表**保留**该键 + 1 条 WARNING（含键名）+ 顶层状态“按键未释放”，不得静默清空；
  4. `press()` 中途被中断仍发 up；`ensure_facing_target` 的 down 后抛错也必须 up（当前无 `try/finally`）；
  5. 失败日志级别 ≥ WARNING（Auto-main 现在只有 `DEBUG_MODE` 的 print）。

### T5 `verify_sendinput_fallback` —— 回退策略与可见性

- **层次**：离线，进 CI；真实回退效果真机。
- **夹具**：假 `interception`（初始化抛 / 运行期抛）、假 `sendinput`（记录 down/up、可返回 False）、配置 `allow_fallback` 两态。
- **断言**：
  1. 初始化失败且允许回退 → `backend_name()=="sendinput"`，**只切一次**，WARNING 恰好 1 条；
  2. 禁止回退 → `ok=False`、0 次发送、`start_bot` 返回 `-2`；
  3. 运行期从 Interception 切走时，**切换前按下的键要用切换后的后端抬起**（记录 up 的键集合 == 切换前 held 集合）；
  4. `UnknownKeyError` **不得**触发回退（键名 bug 必须显式失败，否则变成静默错键）；
  5. 回退后不得出现同一键 down 两次 / up 两次；
  6. `backend_name()` 是运行期值；Auto-main 现在把 `backend` 在 import 时定死并只打一次日志（[controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L20-L27)、[main.py](file:///workspace/Auto-main-uba251p6/src/main.py#L132-L133)），回退后日志会撒谎 —— 用例要钉住“日志/状态跟实际后端一致”。

### T6 `verify_no_stuck_on_pause_stop` —— 暂停/停止/异常/失焦不残留

- **层次**：离线路径断言，进 CI；真实键状态真机。
- **夹具**：假后端 + 假引擎；依次注入 7 条路径：暂停、恢复、停止、主循环异常、窗口丢失、F12、`q`/Ctrl+C。
- **断言**：
  1. 进入暂停**之前**调用过 `release_all()`，随后 `held_keys()` 为空；
  2. 暂停期间 `key_down` 调用数 = 0（含 Buff/拾取这类自主定时动作）；
  3. 恢复后不自动重按，等新指令再按；
  4. `stop()` 幂等：连续调用不抛、不重复发 up；
  5. 异常/窗口丢失路径在 `finally` 里 `release_all()`；
  6. F12 回调里 `release_all()` 且监听器停止（并断言 `pynput` 缺失时启动日志有明确 warning，而不是静默）；
  7. 7 条路径结束后 `held_keys()` 必须为空；若有 up 失败，必须进 stuck 集合并对外可见。
- **真机**：进程被 `taskkill /F` 时无法在进程内断言，见第 4 节。

### T7 `verify_key_names_all` —— 全量键名（扩 `verify_key_name_alias`）

- **层次**：离线，进 CI（只需 pip 包，不装驱动）。
- **夹具**：`config` 全部键值 + UI 可能产出的 Qt 名称列表 + `interception._keycodes._KEYBOARD_KEYS`。
- **断言**：
  1. 所有配置键归一化后 `get_key_information()` 不抛；
  2. `normalize_key` 幂等（`normalize(normalize(x)) == normalize(x)`）；
  3. 大小写/空白/数字输入不崩；
  4. 未知键抛 `UnknownKeyError`，且**不触发** SendInput 回退；
  5. 驱动表确实拒绝 `control/pgdown/ins`（证明这层不可省），且接受 `ctrl/pgdn/insert`；
  6. 私有模块缺失时优雅跳过并打印原因（CI 上用固定版本 1.13.6，缺了应当红）。

### T8 `verify_passthrough_and_context` —— 物理键透传与 context 清理

- **层次**：静态 + 运行时桩，进 CI；F12 真机。
- **夹具**：静态扫描输入模块；假 context 记录 `set_filter` 调用。
- **断言**：
  1. 运行期不得对键盘设“全量拦截”filter；若必须设，必须把非自动化键**原样转发**，并有对应用例；
  2. context 在退出/异常路径可达 `destroy()`（pyinterception 的 `_g_context` 在 import 时创建，退出不清理会一直占用设备）；
  3. 不设 filter 时 F12/Alt+Tab 仍可用（真机）。

### T9 `verify_driver_install_state` —— 安装态与重启生效（仅真机）

- **层次**：真机，不进 CI。
- **夹具**：无（读真实系统）。
- **断言**：两个服务存在且 `ImagePath` 指向基线文件；两个 `.sys` 哈希 ∈ 基线；`\\.\interception00` 可打开；安装时间早于本次启动时间（已重启）；设备 HWID 非空。

### 新增用例分层表

| 编号 | CI | 真机 | 依赖适配层 | 对应缺口 |
|---|---|---|---|---|
| T1 驱动未安装 | ✅ | — | 是 | 前置检查/降级策略 |
| T2 版本不符 | ✅（判定表） | ✅（读真实版本） | 是 | 版本/完整性 |
| T3 设备号缺失 | ✅（判定） | ✅（真实枚举） | 是 | 静默选错设备 |
| T4 抬键失败 | ✅ | — | 部分（Auto-main 可直接写） | 残留键 |
| T5 SendInput 回退 | ✅ | ✅（效果） | 是 | 静默降级 |
| T6 暂停/停止残留 | ✅（路径） | ✅（真实键状态） | 部分 | 残留键 |
| T7 全量键名 | ✅ | — | 否 | 键名映射 |
| T8 透传/context | ✅（静态） | ✅（F12） | 是 | 物理键被吞 |
| T9 安装态 | — | ✅ | 是 | 重启/服务 |

> 现状下 T4/T6 在 Auto-main 上会**先红**（release_all 只抬方向键、无 held 登记表），这是预期的“目标态用例”，建议先以失败状态落库、修好后转绿再进白名单，避免“写了但从没红过”。

---

## 4. 只能真机验证的清单

| # | 项目 | 为什么不能离线 | 判定方式 | 通过标准 |
|---|---|---|---|---|
| 1 | 驱动加载与签名策略 | Linux 无法加载 `.sys`；签名链是否被 Win10/11 接受取决于 Secure Boot/HVCI | `signtool verify /kp /v C:\Windows\System32\drivers\keyboard.sys`；`sc query keyboard`；设备管理器；事件查看器“代码完整性” | 签名通过、服务 RUNNING、无 219/3004 类拦截事件 |
| 2 | Secure Boot / HVCI 状态 | 同上 | `Confirm-SecureBootUEFI`；`Get-CimInstance Win32_DeviceGuard -Namespace root\Microsoft\Windows\DeviceGuard`；`msinfo32` | 记录实际状态；若开 HVCI 仍能加载则通过，否则把“关闭内存完整性”写进前提 |
| 3 | 重启生效 | 驱动在重启前不工作 | 安装后**不重启**先跑 T1（应报不可用）→ 重启后再跑（应通过） | 两次结果符合预期 |
| 4 | 设备枚举与 HWID | 需要真实驱动与硬件 | 运行包内 `samples\x86\identify.exe` | 打印出键盘设备号 + 真实 HWID，与 T3 选择一致 |
| 5 | 实际发键（非游戏） | 需要真实注入 | 打开记事本、输入法切英文，跑 `tools/test_input_driver.py`（MSBot-CN）或等价探针 | 记事本出现 `hello 123`，读回文本一致 |
| 6 | 实际发键（游戏前台） | 需要游戏与前台 | 窗口化 1366×768、100% 缩放、跑 5 分钟 | 移动/攻击/跳跃/喝药均生效，无“发键但不动” |
| 7 | 抬键确认 | 需要真实 OS 键状态 | PowerShell 调 `GetAsyncKeyState`（见 5.3）逐键检查 | 停止/暂停后所有键为 0 |
| 8 | 崩溃/强杀残留 | 进程内无法断言 | `taskkill /F /IM python.exe`，再查键状态与角色 | 无残留（若有，说明必须靠 OS 兜底或避免长按） |
| 9 | 前台/焦点切换 | 需要真实窗口 | 运行中切到别的窗口再切回 | 失焦立即松键，切回不暴走 |
| 10 | 多键盘/IME/远程桌面 | 需要真实设备组合 | 插第二个键盘、开 IME、RDP 分别跑 T3 + 发键 | 选中物理键盘；IME 不吞键；RDP 不被误选 |
| 11 | 反作弊兼容 | 需要客户端 | 装驱动后启动游戏 | 不闪退/不踢线；若被拦，记录并回退 |
| 12 | 性能/延迟 | 需要真实链路 | 记录每次 `key_down→key_up` 耗时、发键到角色动作的延迟 | 在可接受范围（建议按下保持 40–90 ms 与人手一致） |
| 13 | 卸载可恢复 | 需要真实系统 | 见 5.4 | 卸载 + 重启后键鼠正常，程序能走降级/拒绝 |

---

## 5. 安装/回退验收清单（可执行）

### 5.1 安装前（留证据、可回滚）

```powershell
# 1) 系统与位数
systeminfo | findstr /B /C:"OS 名称" /C:"OS 版本" /C:"系统类型"
python -c "import platform,sys; print(sys.version); print(platform.architecture())"

# 2) 安全启动 / 内存完整性（决定签名风险）
Confirm-SecureBootUEFI
(Get-CimInstance -ClassName Win32_DeviceGuard -Namespace root\Microsoft\Windows\DeviceGuard).SecurityServicesRunning

# 3) 是否已装过 Interception（避免重复安装）
reg query "HKLM\SYSTEM\CurrentControlSet\Services\keyboard" /s
reg query "HKLM\SYSTEM\CurrentControlSet\Services\mouse" /s
certutil -hashfile C:\Windows\System32\drivers\keyboard.sys SHA256
certutil -hashfile C:\Windows\System32\drivers\mouse.sys SHA256

# 4) 回滚准备
Checkpoint-Computer -Description "before-interception" -RestorePointType MODIFY_SETTINGS
```

- [ ] 已记录上述输出（贴进验收单）
- [ ] 若已装过：先 `/uninstall` + 重启，再进入 5.2
- [ ] 关闭游戏与其它会发键的工具
- [ ] 解压到**纯英文、无空格**路径（避免 installer 的 CWD 问题）

### 5.2 安装

```bat
:: 管理员身份运行 cmd
cd /d D:\Interception\command line installer
install-interception.exe /install
echo EXITCODE=%ERRORLEVEL%

dir C:\Windows\System32\drivers\keyboard.sys C:\Windows\System32\drivers\mouse.sys
reg query "HKLM\SYSTEM\CurrentControlSet\Services\keyboard" /v ImagePath
reg query "HKLM\SYSTEM\CurrentControlSet\Services\mouse" /v ImagePath
certutil -hashfile C:\Windows\System32\drivers\keyboard.sys SHA256
certutil -hashfile C:\Windows\System32\drivers\mouse.sys SHA256
```

- [ ] 退出码为 0，且出现 `successfully installed ... must reboot`
- [ ] 两个 `.sys` 存在；哈希与附录 B 的**同架构 6.1 构建**一致（Win10/11 预期值）
- [ ] 两个服务的 `ImagePath` 指向上述文件
- [ ] **重启**（不重启不要往下做）

### 5.3 重启后验收

```powershell
# 签名（需要 Windows SDK 的 signtool；/kp 才是内核策略校验）
signtool verify /kp /v C:\Windows\System32\drivers\keyboard.sys

# 设备可用
sc query keyboard
sc query mouse
D:\Interception\samples\x86\identify.exe

# 离线自检（按落地仓库替换模块名）
python -m tools.verify_driver_precheck
python -m tools.verify_driver_absent
python -m tools.verify_driver_version
python -m tools.verify_keyboard_device
python -m tools.verify_key_up_failure
python -m tools.verify_sendinput_fallback
python -m tools.verify_no_stuck_on_pause_stop
python -m tools.verify_key_names_all

# 抬键检查（停止/暂停后各跑一次）
Add-Type @"
using System;using System.Runtime.InteropServices;
public class K{[DllImport("user32.dll")]public static extern short GetAsyncKeyState(int v);}
"@
foreach($vk in 0x25,0x26,0x27,0x28,0x20,0x45,0x31,0x32){ "{0:X2}={1}" -f $vk,[K]::GetAsyncKeyState($vk) }
```

- [ ] 签名通过；服务 RUNNING；`identify.exe` 打出键盘设备号 + HWID
- [ ] 8 条离线自检全绿（T1–T7）
- [ ] 记事本闭环：出现 `hello 123`
- [ ] 游戏内 5 分钟：移动/攻击/跳跃/喝药均生效
- [ ] 暂停/停止后 `GetAsyncKeyState` 全 0；`taskkill /F` 后也全 0
- [ ] 失焦立即松键；切回不暴走
- [ ] 任一失败 → 停止验收，走 5.4

### 5.4 回退

```bat
:: 正常回退（管理员 cmd）
cd /d D:\Interception\command line installer
install-interception.exe /uninstall
echo EXITCODE=%ERRORLEVEL%
:: 重启

:: 重启后确认
dir C:\Windows\System32\drivers\keyboard.sys
reg query "HKLM\SYSTEM\CurrentControlSet\Services\keyboard"
```

- [ ] 退出码 0；两个 `.sys` 与两个服务键都已删除；重启后键鼠正常
- [ ] 程序能按策略走 SendInput 或明确拒绝启动（T1/T5）

**键鼠异常时（安全模式）**：

1. 设置 → 恢复 → 高级启动 → 疑难解答 → 启动设置 → 重启 → 按 4 进安全模式；
2. 删除 `C:\Windows\System32\drivers\keyboard.sys`、`mouse.sys`；
3. 管理员 cmd：`sc delete keyboard`、`sc delete mouse`（这两个服务名是 Interception 建的；删前先用 `sc qc` 确认 `ImagePath` 指向上述文件，避免误删系统服务）；
4. 重启；仍异常则用 5.1 的系统还原点。

> 注意：卸载/删除属于系统级变更，必须由真机操作者在场执行；本文只给步骤，不代替操作。

### 5.5 发版门禁（本角色）

- [ ] **驱动不进仓库、不进 Release**：README/程序里给下载地址 + zip/installer SHA256；理由：体积、LGPL/商业授权、杀软误报。
- [ ] `requirements.txt` 增加 `interception-python==1.13.6`（只加纯 Python 包），**不**引入 cffi 版 `interception`。
- [ ] 按既有红线：`requirements.txt` 变更的版本**不发增量补丁**，只发完整包。
- [ ] CI 只跑离线项（T1/T4/T5/T6/T7 + 现有三项），真机项进《真机验收单》并由人工签字。
- [ ] `verify_ci_green` 只在 CI 真正跑过当前 commit 后使用；**CI 绿 ≠ 驱动可用**，两者必须分开写进发布说明。
- [ ] 发布说明里写清：需要管理员运行、装完必须重启、失败如何回退。

---

## 6. 风险与需要拍板的决策

| # | 决策点 | 选项 | 影响 |
|---|---|---|---|
| 1 | 是否允许 SendInput 自动回退 | 默认禁止 / 默认允许 / 仅显式配置 | 禁止才能暴露“驱动没装”；允许则静默退化，与“指定这份包”冲突 |
| 2 | 是否随包分发驱动 | 不分发（推荐）/ 分发 | 授权、杀软、体积、更新责任 |
| 3 | 设备选择策略 | 第一个有效 / HWID 白名单 / 配置指定 | 多键盘、RDP、虚拟键盘场景的正确性 |
| 4 | 是否强制管理员启动 | 是 / 否 | 打包清单、用户摩擦、失败提示 |
| 5 | Win10/11 Secure Boot + HVCI 是否作为支持基线 | 先真机验证再定 | 决定是否要在 README 写“关闭内存完整性” |
| 6 | 落地仓库 | Auto-main / MSBot-CN | 决定适配层与 CI 白名单放哪 |
| 7 | 是否依赖 F12 兜底 | 补 `pynput` 依赖 / 改用其它停止通道 | Auto-main 当前缺依赖，F12 很可能不可用 |

---

## 附录 A：本次只读核对记录

| 核对项 | 方法 | 结果 |
|---|---|---|
| 包结构 | `unzip -l` + 解包到 `/tmp` | 27 项，808,347 字节，与 1.1 一致 |
| PE 架构/版本 | 手写 PE 解析（`e_lfanew`/COFF/可选头） | installer=PE32；DLL x64=0x8664、x86=0x14C；版本见 1.2 |
| 内嵌驱动 | 扫描 installer 内 `MZ…PE`，按节表算文件长度 | 20 个镜像（keyboard/mouse × 10 目标），每个带 5,736 字节证书表 |
| 签名链 | 提取 PKCS#7，`openssl pkcs7 -print_certs` + `asn1parse` | SHA-1、GlobalSign→Microsoft 交叉、Certum 时间戳、signingTime 2012-02-15 |
| 签名完整性 | 按 Authenticode 规范重算 SHA-1（跳过 checksum 与证书表） | 与 `messageDigest` 一致（`56988a44…7c9eeebc`） |
| Python 库行为 | 下载并解包 `interception-python 1.13.6` wheel，读 `inputs.py`/`device.py`/`interception.py`/`_keycodes.py` | 无 DLL；设备 0–9；发送结果被忽略；`auto_capture_devices` 取最后一个有效键盘 |
| cffi 版 | 下载 `interception 0.6.0 cp312-win_amd64` wheel | 有 `.pyd`，无 `interception.dll` 加载串，位数必须匹配 wheel |
| Auto-main 语法 | `python -m compileall -q src tools` | 通过 |
| Auto-main 自检可跑性 | 读 `src/detector.py` 顶部 | 顶层 `import ultralytics`，本沙箱无法运行 `verify_yolo_logic`；只能做语法检查 |
| 工作区状态 | `git status --porcelain` / `git symbolic-ref` | 起始干净，分支 `trae/agent-3a0140e25608606a`；除本文件外无改动 |

## 附录 B：驱动哈希基线（用于 T2/T9 与真机比对）

Win10/11 x64 预期（installer 选 6.1 构建）：

```
keyboard.sys x64  size=18536  sha256=2cb5ec142cfac879bce4a2f9549258db972aebbd24f4551b6b748b464eb7dba9
mouse.sys    x64  size=18536  sha256=0f12d47d01864ca5e1eb663a52b3d2c060521e57b68ff99d70e7f01506e400f9
```

32 位 Windows 预期（6.1 构建）：

```
keyboard.sys x86  size=15464  sha256=979f790b75860fc713c159740f00ed4a11e7bc785e417b3442f765ffec4ddc36
mouse.sys    x86  size=15464  sha256=548c86a06fdacc093e7a3b9a5484ffae6f66d9676a05b7b7e8d666da52defdc6
```

其它构建（同架构不同目标系统，仅用于“版本不符”时区分）：

```
keyboard x64 6.0 (WLH)  sha256=39ec0dad42164332e506af730f5a0d8309d6648ad6c70d65df83b80c984115af
keyboard x64 5.2 (WNET) sha256=ba219ef5c872b99f95467396722ffc8e5236dfb1230f68e93917cb0e24b09441
mouse    x64 6.0        sha256=6883febd0d83f6ff9170199a6ca5ed9ed9bbe052084048da59d6c537e48f8e64
mouse    x64 5.2        sha256=b5289df2042c5f5c3fe47a18a4ec268d9f019ffb4df1dfa2c3e41b4c214a79cf
```

> 说明：架构 x64 的三个镜像大小完全相同，**只能靠哈希区分**；上述 6.1 是 installer 按 OS 版本选择的最高目标，实际以真机安装后的 `certutil` 结果为准（若 installer 的选择逻辑与预期不同，以实测更新基线，不反向改判定逻辑）。

## 附录 C：引用

- Auto-main（本地工作库，只读）：
  - [controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L18-L27) 输入后端与降级
  - [controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L56-L79) 底层按键与异常吞掉
  - [controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L95-L98) `release_all`
  - [controller.py](file:///workspace/Auto-main-uba251p6/src/controller.py#L117-L124) `ensure_facing_target` 的 down/up
  - [main.py](file:///workspace/Auto-main-uba251p6/src/main.py#L137-L157) F12 全局停止
  - [main.py](file:///workspace/Auto-main-uba251p6/src/main.py#L371-L391) 异常/退出释放路径
  - [config.py](file:///workspace/Auto-main-uba251p6/src/config.py#L35-L41) 键位
  - [requirements.txt](file:///workspace/Auto-main-uba251p6/requirements.txt#L25-L35) 现有依赖（无 pynput）
  - [verify_yolo_logic.py](file:///workspace/Auto-main-uba251p6/tools/verify_yolo_logic.py#L119-L136) 现有按键契约用例
- MSBot-CN（远端只读，commit `a68662403f8f5cec50d90e049717848c13207a3f`）：
  - `src/input/InterceptionController.py`、`src/input/SendInputController.py`、`src/input/KeyBoardController.py`
  - `tools/verify_driver_precheck.py`、`tools/verify_key_failure_visible.py`、`tools/verify_key_name_alias.py`、`tools/test_input_driver.py`
  - `.github/workflows/ci.yml`（三个自检在第 78/79/92 行）
- 第三方：
  - `interception-python 1.13.6`（PyPI wheel，纯 Python；`interception/_keycodes.py`、`inputs.py`、`device.py`、`interception.py`）
  - `interception 0.6.0`（PyPI wheel，cffi/扩展版，按 CPython 版本与架构分发）
