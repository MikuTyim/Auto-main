# 评审：`start_webui.bat`（双击起控制后端并弹网页 UI）

- 评审对象：拟新增仓库根 `start_webui.bat`（7 步逻辑），基线 `main` @ `d6e813f`
- 评审方式：只读，未改动任何代码，未推送
- 结论先行：**需求可行，但现方案不建议直接落地**。核心问题不是 bat 写不写得出来，而是
  1）URL 硬编码 24910 与 `--port` 冲突；2）"端口已监听就开浏览器"会把用户带到别人的页面；
  3）关控制台会**非优雅**地打死挂机脚本（按键不抬 = 角色暴走），这正好踩项目红线；
  4）建议把"等就绪 + 开浏览器"下沉成服务端 `--open`，bat 只做"找解释器 + 前台运行 + 挡住窗口关闭误操作"。

---

## 1. 已核对的事实（与现状描述对齐）

| 事实 | 代码位置 | 结论 |
| --- | --- | --- |
| 纯标准库、只绑 `127.0.0.1`、默认 24910 | `tools/webui_control_server.py:64-65` | 与描述一致 |
| 端口占用打印中文提示并 `return 2` | `:691-698` | 一致；但**不区分**占用者是本后端还是别的程序 |
| 不自动开浏览器（设计如此） | `:700` 注释 | 一致，`--open` 必须默认关闭才不破坏设计 |
| `--port` / `--stop-timeout` | `:681-685` | 一致 |
| 静态根：`GET /` → `config_panel.html`，且只服务 `webui/` 白名单后缀 | `:554-566`、`:637-648` | 打开 `/` 正确；`/index.html` 会 404 |
| POST 校验 Origin，只认 `http://127.0.0.1:<port>` / `http://localhost:<port>` | `:615-624` | 同源打开没问题；端口必须与访问 URL 一致 |
| 面板 API 走同源（`API_BASE=""` when http） | `webui/config_panel.html:1304-1306` | **自定义端口可用**，所以 bat 里写死 24910 必然错位 |
| `config_panel.html` 是生成物 | `tools/gen_config_webui.py:40`（模板 `webui/panel_template.html`） | 要改文案只能改模板再重新生成，别手改 HTML |
| 子进程 `CREATE_NEW_PROCESS_GROUP`、继承同一控制台、stdout 重定向到日志 | `:205-228` | Ctrl+C 不波及子进程；但**关窗会波及**（见 §5） |
| 脚本只注册 `atexit` + `SIGTERM` + `SIGBREAK` | `src/main.py:432-443` | 没有 `CTRL_CLOSE_EVENT` 处理 → 关窗 `release_all()` 不会执行 |
| CI 会自动发现 `tools/verify_*.py` | `.github/workflows/ci.yml`（`for script in tools/verify_*.py`） | 新增自检脚本自动进 CI，无需改 workflow |
| 仓库无 `.gitattributes`；`.gitignore` 已忽略 `logs/`、`*.log` | — | 运行产物安全；但 `.bat` 换行需要额外保证 |
| README 完全没有 webui 段落 | `README.md`（grep `webui` 无命中） | 文档缺口是既有的，本次应补 |

---

## 2. 可行性结论

**做，但分两层：**

- **薄 bat（必须）**：双击入口、解释器发现（venv 优先）、`pushd` 到仓库根、前台运行、退出后 `pause` 留证据。
- **服务端加 `--open`（强烈建议）**：谁成功 bind 谁负责开浏览器，端口、就绪时机、占用者身份全在 Python 里判定。

不建议在 bat 里用 PowerShell 轮询 `/api/status` 再 `start "" URL`：它把三件事（就绪、端口归属、引号转义）塞进最容易出错、且 CI 完全测不到的一层。

---

## 3. 必须改的点（按优先级）

### M1（阻断）端口不能写死：URL 必须和实际监听端口同源
现方案第 4/5 步写死 24910，但服务端支持 `--port`，面板也支持任意端口同源。
- 若用户已经用 `--port 24911` 跑着后端：bat 探测 24910 未监听 → **再起第二个后端** → 两个 `ProcessSupervisor` 各自能拉起 `src.main` → 两个机器人抢同一个游戏窗口。
- 若用户端口被改到 24911 而后端已在跑：bat 打开 24910 → 空白/错误页。

改法二选一：
- **A（推荐）**：bat 只 `"%PYEXE%" %PYARG% "%ENTRY%" --open %*`，端口由服务端自己拼 URL；
- **B**：bat 接收 `%1` 作为端口（默认 24910），校验为纯数字，并把 `--port %1` 一起传给服务端，URL 用同一变量拼。

顺带：URL 一律用 `127.0.0.1`，**不要用 `localhost`**。服务端只绑 IPv4，Windows 上 `localhost` 可能先解析到 `::1`，Chrome 要等连接失败再回退，首屏会白 1–3 秒。

### M2（阻断）"端口已监听"不等于"是本后端"
现方案第 4 步一旦监听到就开浏览器，用户很可能看到别人的页面（24910 被任意本地程序占用的情况真实存在）。
必须在打开前做**身份校验**，三档结果分别处理：

| 探测结果 | 行为 |
| --- | --- |
| 无监听 | 起后端（正常路径） |
| 是本后端 | 只开浏览器，不起进程；提示"已有实例在运行" |
| 是别的程序 | **不开浏览器**，明确报"端口 X 被其它程序占用（不是本控制后端）"，给出 `--port 24911` 的替代命令，退出码 2 |

身份校验的两个实现（推荐前者）：
- 零改动方案：`/api/status` 响应头带 `Server: AutoMainControl/1.0`（`server_version`，`:549`）。用 `curl.exe -s -D -` 或 `Invoke-WebRequest` 判这个头。
- 推荐方案：`/api/status` 的 JSON 里加显式字段
  ```python
  SERVICE_NAME = "auto-main-webui-control"
  # status() 返回字典里补：
  "service": SERVICE_NAME, "api_version": 1,
  ```
  JSON 字段比 HTTP 头更稳（反代、大厂安全软件改写响应头都会动 `Server`），也方便面板和自检脚本共用。

### M3（阻断）关控制台 = 非优雅杀脚本，必须处理
`_default_spawn` 用 `CREATE_NEW_PROCESS_GROUP` 但**没有** `DETACHED_PROCESS`/`CREATE_NEW_CONSOLE`，子进程仍挂在同一个控制台。Windows 关闭控制台窗口会向该控制台所有进程发 `CTRL_CLOSE_EVENT`，而 `src/main.py` 只注册了 `SIGTERM`/`SIGBREAK`/`atexit`，默认处理器会直接终止进程 → **`release_all()` 不执行 → 方向键/下键留在按下状态**。

双击启动恰恰会诱导用户"看完就点 X"，把原本低频的操作变成默认操作。三条路，任选其一，但必须选：

1. **服务端兜底（推荐，改动最小且可控）**：控制后端注册控制台事件处理器，收到 `CTRL_CLOSE_EVENT` 时用 ≤4s 的预算向子进程发 `CTRL_BREAK_EVENT`（子进程的 SIGBREAK 链路会自己抬键），然后退出：
   ```python
   # 仅 Windows；放在 main() 里 serve_forever 之前
   def _console_handler(event):
       if event in (2, 5, 6):        # CLOSE / LOGOFF / SHUTDOWN
           try:
               supervisor.stop()     # 内部 stop_timeout 需临时压到 ~4s
           finally:
               supervisor.control_log_flush()
           return True
       return False
   ctypes.windll.kernel32.SetConsoleCtrlHandler(
       ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)(_console_handler), True)
   ```
   注意：`--stop-timeout` 默认 15s > 关窗的 ~5s 宽限，必须在 close 分支里压到 4s 以内，否则强杀，等于没救。
2. **bat 侧拦住**：窗口标题写清用途，退出后不直接 `pause`，而是 `choice /c YN /m "..."` 二次确认；但拦不住任务管理器/误点 X。
3. **不改协议，只改文档与启动方式**：`DETACHED_PROCESS` 起子进程，让"关控制台不停脚本"变成字面事实。代价是孤儿进程无 UI，只能靠 F12，运维上更差，不推荐。

### M4（阻断）中文与编码：bat 保持纯 ASCII，别用 `chcp 65001`
- Python 在 Windows 控制台上走 `WriteConsoleW`，**中文输出与代码页无关**，`chcp` 对它没帮助；重定向到文件时 `_default_spawn` 已经设了 `PYTHONIOENCODING=utf-8`。
- `chcp 65001` 真正影响的是 **cmd 自己解析 .bat 字节**：文件是 UTF-8 且无 BOM → `chcp` 之前的中文行必乱码；加 BOM → 部分环境首行 `@echo off` 被污染；文件是 GBK → `chcp 65001` 之后的行又乱码。而 Git 在 Linux 侧生成/提交的文件默认就是 UTF-8。
- 结论：**bat 里不要出现中文**（提示一律用 Python 打，或 ASCII 药方式英文），去掉 `chcp`。若产品上一定要中文提示，那就整份 bat 存 GBK 且不加 `chcp`，并在 `.gitattributes` 里用 `working-tree-encoding=GBK`——复杂度不值得。

### M5（阻断）行尾必须是 CRLF
沙箱是 Linux，新建 `.bat` 极可能写成 LF。cmd 对纯 LF 的批处理在 `goto :label`、块结构上会出诡异行为。必须：
- 文件用 CRLF 写盘；
- 新增 `.gitattributes`（仓库目前没有）：
  ```gitattributes
  * text=auto
  *.bat text eol=crlf
  ```
  否则 Windows 用户 `core.autocrlf=false` 时拿到的就是 LF。

### M6（必须）解释器发现：venv 优先，且 `py -3` 要"真跑一次"
1. **venv 优先**：`_default_spawn` 用的是 `sys.executable`，后端用什么解释器，挂机脚本就用什么解释器。用户按 README 装了 venv 却因 bat 选了 `py -3` 而拿到系统 Python → 子进程缺 torch/ultralytics，启动即失败。
   顺序：`.venv\Scripts\python.exe` → `venv\Scripts\python.exe` → `py -3` → `python`。
2. **`where /q py` 不够**：`py.exe` 可能存在但 `-3` 解析失败（只装了 2.x、launcher 损坏、Microsoft Store 别名）。必须用 `py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 3)"` 实测；`python` 同理（Store 别名 `python.exe` 会打印"未找到 Python"并非 0 退出）。
3. **`%errorlevel%` 在括号块里是解析期展开的**，块内必须用 `if errorlevel 1` / `if not errorlevel 1`，或 `setlocal EnableDelayedExpansion` + `!errorlevel!`。现方案的"退回 python"逻辑几乎一定要写在 `if (...)` 里，这是最容易踩的坑。
4. **不要 `set "PY=py -3"` 然后 `"%PY%"`**：展开成 `"py -3"` 直接"不是内部或外部命令"。要么两个变量（`PYEXE` + `PYARG`），要么用子程序。

### M7（必须）路径与目录：`pushd` 而不是 `cd /d`
- `%~dp0` 自带结尾反斜杠，`"%ROOT%tools\..."` 正常，但**不要**写成 `"%~dp0\ tools..."`（双反斜杠某些场景会被当成 UNC）。
- 从网络共享（`\\nas\share\...`）双击时 `cd /d` 会直接失败（CMD 不支持 UNC 作为当前目录），`pushd` 会自动映射临时盘符。建议 `pushd "%~dp0" || goto :err_cd`，结尾 `popd`。
- 全路径一律加引号：`Program Files`、`D:\测试 目录\`、`D:\a&b\`、`D:\x(1)\` 都是真实用户目录。

### M8（必须）所有分支都要 `pause`，并且不能吞掉退出码
现方案第 7 步只有一个 `pause`；一旦"文件不存在 / 没有解释器 / 进目录失败"中途 `exit /b`，双击用户看不到任何东西就闪退。
模式：每个失败分支 `goto :fail`，统一 `echo 原因 → pause → exit /b 1`；正常路径先 `set "RC=%ERRORLEVEL%"` 再 `pause`（`pause` 之后不要再读 `%ERRORLEVEL%` 做判断），最后 `echo 退出码 %RC%` 方便报障。

### M9（必须）文档与位置
- **README 补一段**（现在整份 README 没有 webui 字样）：双击方式、URL、`--port`/`--stop-timeout`、以及"**关窗 ≠ 停脚本，请先在页面点停止或游戏内按 F12**"。放在"快速开始"之后。
- **面板提示**（可选）：`panel_template.html:1304-1310` 的 `CONN_HINT` 仍写着"请在仓库根目录运行 python tools/webui_control_server.py"，可补一句"或双击 start_webui.bat"。**必须改模板再 `python -m tools.gen_config_webui` 重新生成**，直接改 `webui/config_panel.html` 会被 `verify_config_webui` 的一致性断言打回。
- **位置：仓库根，不放进 `tools/`**。理由：`%~dp0` 天然等于仓库根，路径最稳；双击可发现性最高；`run.py` 已在根做"启动脚本"的先例；`tools/` 是 Python 测试/运维层且被 CI 用 `verify_*.py` 通配，塞 bat 进去没有任何收益。文件名保持 ASCII：`start_webui.bat`。
- **`.gitignore` 无需改**：`logs/`、`*.log` 已覆盖后端产物，bat 不会被误忽略。若 bat 里做临时文件，写到 `%TEMP%`，别写仓库。

---

## 4. 与现有服务端行为的冲突清单（逐条）

1. **端口占用退出码 2**：bat 若把它当"启动失败"提示用户，会误报——大多数情况是"已经有一个在跑"。必须先做身份判定（M2），再决定文案与退出码。
2. **`--port` 自定义**：见 M1。另外要意识到 `_origin_allowed` 用的是 `self.server.server_port`，所以只要 URL 端口与实际监听一致，改端口不影响启停按钮；不一致才会 403。
3. **静态根路径**：入口必须是 `http://127.0.0.1:<port>/`（或 `/config_panel.html`）。`webui/` 前缀会被 `_resolve_static` 剥掉，但 `/index.html`、`/webui`（目录）都 404，别拼错。
4. **Origin 校验**：面板同源访问没问题；但如果将来有人改成 `file://` 打开，POST 会被 403——这正是 `CONN_HINT` 在提示的事，bat 不要试图绕过，直接开 http URL。
5. **中文输出编码**：Python 侧没问题（见 M4），不要为了"让中文好看"去改服务端编码或加 `chcp`。
6. **单实例不成立**：唯一互斥是端口。只要用非默认端口就能并存两个后端、两个挂机进程。若 bat 支持传端口，请同时在 README 里写明"同时只能有一个后端"。

---

## 5. 批处理实际坑位（逐条核对现方案）

| 现方案元素 | 判断 | 说明 |
| --- | --- | --- |
| `@echo off` + `chcp 65001` | **去掉** | 见 M4；且 `chcp` 会让 `pause`/`findstr` 在部分老 conhost 上出现乱码或吞字符 |
| `cd /d "%~dp0"` | **换 `pushd`** | UNC 路径失败；空格本身没问题（已加引号） |
| `py -3` → 退回 `python` | **要改** | `where /q py` 不代表能跑；块内 `%errorlevel%` 失效；`PY="py -3"` 加引号即废（见 M6） |
| 校验 `tools\webui_control_server.py` | 保留 | 建议同时 `if not exist "%~dp0webui\config_panel.html"` 也检查，缺页面时后端能起但打开是 404 |
| `netstat`/`findstr` 判端口 | **不建议** | `findstr ":24910"` 会命中 `124910`、远端端口、IPv6 行；`netstat -ano` 输出列在不同语言版本宽度不同。真值判据是"HTTP 探测 + 身份字段" |
| PowerShell 轮询 | **不建议** | 引号要 `\"`/`^"` 转义、`%` 在 bat 里要写 `%%`、PS 代码里的 `(` `)` 会把外层 `if (...)` 块解析断掉、`Invoke-WebRequest` 走系统代理可能对 localhost 也生效。真要用就落成独立 `.ps1` + `-NoProfile -ExecutionPolicy Bypass -File`，并接受多一个文件的维护成本 |
| `start "" http://...` | 可用但要注意 | 第一个引号参数被当窗口标题，所以 `""` 必须写；URL 里若有 `&` 要 `^&`（本场景没有）；`start` 失败是静默的，建议失败时回退打印 URL 让用户手点；`rundll32 url.dll,FileProtocolHandler` 是更老但更稳的替代 |
| 服务前台运行、不 `start` | 正确 | 这也是唯一能让用户看到中文报错的地方 |
| 结尾 `pause` | 要扩到所有分支 | 见 M8；另注意双击时 `pause` 之后窗口会立刻关闭，想留证据就 `echo 退出码 %RC%` 放在 `pause` 之前 |

---

## 6. 推荐实现变体（命令级）

### 变体 A（推荐）：服务端 `--open` + 薄 bat

**A1. `tools/webui_control_server.py` 改动（4 处）**

1. 顶部常量：
   ```python
   SERVICE_NAME = "auto-main-webui-control"
   API_VERSION = 1
   ```
2. `ProcessSupervisor.status()` 返回字典（`:295` 起）加：
   ```python
   "service": SERVICE_NAME,
   "api_version": API_VERSION,
   ```
3. 新增两个小函数（放在 `main()` 之前）：
   ```python
   def probe_existing(port, host=HOST, timeout=0.8):
       """bind 失败后调用：分辨占用者是本后端还是别的程序。"""
       url = f"http://{host}:{port}/api/status"
       try:
           with urllib.request.urlopen(url, timeout=timeout) as resp:
               data = json.loads(resp.read(8192).decode("utf-8"))
       except Exception:
           return "other"
       if isinstance(data, dict) and data.get("service") == SERVICE_NAME:
           return "ours"
       return "other"


   def open_browser(port, host=HOST):
       url = f"http://{host}:{port}/"
       try:
           if not webbrowser.open(url, new=1):
               print(f"未能自动打开浏览器，请手动访问 {url}", file=sys.stderr)
       except Exception as exc:                      # noqa: BLE001
           print(f"自动打开浏览器失败（{exc}），请手动访问 {url}", file=sys.stderr)
   ```
4. `main()`：加参数、改成如下分支（保持既有退出码语义）：
   ```python
   parser.add_argument("--open", action="store_true",
                       help="启动成功后用默认浏览器打开控制页（双击启动脚本用）")
   ...
   try:
       server = ControlServer((HOST, args.port), supervisor)
   except OSError as exc:
       if not _port_in_use(exc):
           print(f"控制后端启动失败：{exc}", file=sys.stderr)
           return 2
       kind = probe_existing(args.port)
       if kind == "ours":
           print(f"控制后端已在运行：http://{HOST}:{args.port}/（本次不再启动第二个实例）")
           if args.open:
               open_browser(args.port)
           return 0
       print(f"端口 {args.port} 被其它程序占用（不是本控制后端），"
             f"为避免打开错误页面，本次不自动打开浏览器。\n"
             f"  · 换一个端口：python tools/webui_control_server.py --port 24911\n"
             f"  · 或结束占用 {args.port} 的进程后重试。", file=sys.stderr)
       return 2
   ```
   成功路径在打印完入口信息后：
   ```python
   if args.open:
       open_browser(args.port)      # 只有 bind 成功才会走到这里
   ```
   末尾记得 `import webbrowser`、`import urllib.request`（都是标准库，不新增依赖）。

**A2. `start_webui.bat`（纯 ASCII、CRLF、无 chcp、无 PowerShell）**

```bat
@echo off
setlocal EnableExtensions

pushd "%~dp0" >nul 2>nul
if errorlevel 1 goto :err_cd

set "ENTRY=%~dp0tools\webui_control_server.py"
if not exist "%ENTRY%" goto :err_entry
if not exist "%~dp0webui\config_panel.html" goto :err_panel

call :find_python
if not defined PYEXE goto :err_python

echo [INFO] python : "%PYEXE%" %PYARG%
echo [INFO] entry  : "%ENTRY%"
echo [INFO] Keep this window open. To stop the bot: use the web page (Stop), or press F12 in game.
echo.

"%PYEXE%" %PYARG% "%ENTRY%" --open %*
set "RC=%ERRORLEVEL%"

popd
echo.
if not "%RC%"=="0" echo [ERROR] Control backend exited with code %RC%.
pause
exit /b %RC%

:find_python
rem venv first: the backend spawns the bot with sys.executable
set "PYEXE="
set "PYARG="
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PYEXE=%~dp0.venv\Scripts\python.exe"
    exit /b 0
)
if exist "%~dp0venv\Scripts\python.exe" (
    set "PYEXE=%~dp0venv\Scripts\python.exe"
    exit /b 0
)
where /q py
if errorlevel 1 goto :try_python
py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 3)" >nul 2>nul
if errorlevel 1 goto :try_python
set "PYEXE=py"
set "PYARG=-3"
exit /b 0
:try_python
where /q python
if errorlevel 1 exit /b 1
python -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 3)" >nul 2>nul
if errorlevel 1 exit /b 1
set "PYEXE=python"
exit /b 0

:err_cd
echo [ERROR] Cannot switch to script directory: "%~dp0"
echo         If this is a UNC path, map it to a drive letter first.
goto :fail

:err_entry
echo [ERROR] Missing "%ENTRY%" - is this file in the repository root?
goto :fail

:err_panel
echo [ERROR] Missing "%~dp0webui\config_panel.html" - repository is incomplete.
goto :fail

:err_python
echo [ERROR] Python 3.10+ not found.
echo         Install Python 3.12 x64 (tick "Add python.exe to PATH"), or create .venv first:
echo             py -3 -m venv .venv
goto :fail

:fail
popd >nul 2>nul
echo.
pause
exit /b 1
```

要点：`%*` 透传 `--port 24911` / `--stop-timeout 20`；退出码原样带回；所有失败路径都有 `pause`；文件里没有一个非 ASCII 字节。

**A3. 还差"关窗杀脚本"的兜底**：按 M3 的第 1 条在 `main()` 里注册 `SetConsoleCtrlHandler`（Windows 分支，`try/except` 包住，Linux 沙箱跳过）。若要更保守，可先在 bat 启动时 `title` 写清用途 + 打印警告，把 handler 放到下一个提交。

### 变体 B（不碰 Python 的纯 bat）
只在前端加轮询，逻辑长得像这样，但**不推荐**（引号/编码/身份判定/CI 不可测全都留在这层）：

```bat
rem 需要独立文件，别塞进 if (...) 块里
start "" /b powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden ^
  -File "%~dp0tools\wait_webui.ps1" -Port %PORT% -Url "%URL%"
"%PYEXE%" %PYARG% "%ENTRY%" --port %PORT%
```

`tools/wait_webui.ps1`：
```powershell
param([int]$Port = 24910, [string]$Url = "")
$deadline = (Get-Date).AddSeconds(15)
while ((Get-Date) -lt $deadline) {
  try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/api/status"
    if ($r.StatusCode -eq 200 -and $r.Content -match 'auto-main-webui-control') {
      Start-Process $Url; exit 0
    }
  } catch { }
  Start-Sleep -Milliseconds 300
}
exit 1
```
即使这样，仍要：端口变量与 `--port` 同源、必须先探测再决定是否起进程（否则两个后端）、必须校验 service 字段（否则开错页）。工作量比变体 A 大，可测性更差。

### 权衡表

| 维度 | 变体 A（`--open`） | 变体 B（bat 轮询） |
| --- | --- | --- |
| 端口一致性 | 天然一致（服务端自己知道） | 要手工同步两处 |
| 开错页面 | 不可能（bind 成功才开） | 必须加身份校验才可能避免 |
| 引号/编码坑 | 无（Python 处理） | PowerShell + bat 双层转义 |
| 默认设计（不自动开浏览器） | 保持（`--open` opt-in） | 保持 |
| Linux/CI 可测 | 可（注入假 opener、起两个真实 server 测三档分支） | 不可（只能静态 lint） |
| 新增文件 | 0 个（改一个 .py） | +1 个 .ps1 |

---

## 7. 端口被别的程序占用的提示（具体文案）

目标：用户一眼知道"不是我的后端"和"下一步怎么办"，且**绝不打开错误页面**。

```
端口 24910 被其它程序占用（不是本控制后端），为避免打开错误页面，本次不自动打开浏览器。
  · 换一个端口：python tools/webui_control_server.py --port 24911
  · 或结束占用 24910 的进程后重试：
      netstat -ano | findstr /R /C:":24910 .*LISTENING"
      taskkill /PID <上一步得到的 PID> /F
```

配套：`/api/status` 的 `service` 字段（M2）；面板 `CONN_HINT` 里也可以复用同一句话，避免两套说法。

---

## 8. 退出语义（既有设计）要不要拦

现状事实：
- 后端进程用 `CREATE_NEW_PROCESS_GROUP` 起，**Ctrl+C 不会传到脚本**，所以 bat 里按 Ctrl+C 只关后端、脚本继续跑（服务端 docstring 也是这么写的）。
- 但**关闭控制台窗口**会把 `CTRL_CLOSE_EVENT` 发给同控制台的**所有**进程，脚本没有对应处理器 → 进程被终止、`release_all()` 不执行。这不是"既有设计"，是既有隐患，只是双击 bat 后触发概率大幅上升。

建议：
1. 必做：bat 启动横幅 + README 各写一句"**关窗不等于停脚本；停脚本用页面停止或游戏内 F12**"；
2. 建议：按 M3 实现 `SetConsoleCtrlHandler`，把"关窗"变成"先抬键再退"；
3. 不要做：在 bat 里拦截关窗（做不到）、或用 `taskkill` 兜底（等于强杀，同样留键）。

---

## 9. 离线自检（Linux 沙箱可做）

沙箱跑不了 bat，但可以做两层，且都能进现有 CI：

**9.1 静态检查（新增 `tools/verify_start_webui.py`，会被 `for script in tools/verify_*.py` 自动发现）**
只做确定性、低误报的断言：
- 文件存在于仓库根，且 `\r\n` 覆盖全部行（无孤立 `\n`）；
- 全部字节 < 0x80（ASCII-only，等价于 M4 的防线）；
- 引用的入口 `tools\webui_control_server.py`、`webui\config_panel.html` 真实存在；
- `goto :X` 的每个 `X` 都有对应 `:X` 标签，且标签不重复；
- `pause` 出现次数 ≥ 失败分支数，且 `:fail`、`:err_*` 段落里都有 `pause`；
- 无 `chcp`、无 `%errorlevel%` 出现在 `(` 块内（正则近似）、无 `start ""` 后未加引号的 URL；
- 若存在 `--port` 字面量，则同时存在 `--open` 或者 URL 变量与端口变量同名引用。
输出格式照抄现有脚本（最后一行"通过 N，失败 N"），CI 自动解析。

**9.2 行为自检（扩展 `tools/verify_webui_control.py`）**
`--open` 与端口三档分支都可以在 Linux 上真测：
- 注入 fake `open_browser`（monkeypatch）统计调用次数与 URL；
- 真起一个 `ControlServer` 在临时端口 → 再起第二个同端口 → 断言返回"已在运行"、只开一次、URL 端口正确；
- 起一个"伪装"的 `http.server` 在同端口只回 200 HTML → 断言**不开浏览器**且退出码 2；
- 断言 `--open` 未给时一次都不开（守住"不自动弹窗"的既有设计）；
- 断言 `/api/status` 含 `service` 字段。

可选：CI 里不建议上 wine 跑 bat（镜像重、行为与真机不一致，结论不可信），真机项写入下面的清单，由人工回归。

---

## 10. 真机验证清单（Windows 10/11 · Python 3.12 · 窗口化 1366×768）

| # | 场景 | 期望 |
| --- | --- | --- |
| 1 | 干净环境双击 bat（无 venv） | ≤3s 弹出浏览器，`/` 是配置面板，"运行控制"显示已连接 |
| 2 | 连点两次 | 第二个实例不产生第二个后端；提示"已在运行"并复用页面 |
| 3 | 端口被别的程序占用（`python -m http.server 24910`） | **不弹网页**；明确提示"被其它程序占用" + 给出 `--port 24911`；退出码 2 |
| 4 | `start_webui.bat --port 24911` | 浏览器打开 24911；页面启停按钮可用（Origin 校验通过，不出现 403） |
| 5 | 仓库放在 `D:\测试 目录\Auto-main\` | 全流程正常，无"系统找不到路径" |
| 6 | 从 `\\nas\share\Auto-main\` 双击 | `pushd` 映射成功并正常工作；映射失败时给出可读错误而非闪退 |
| 7 | 目录名含 `&`、`(`、`!` | 正常（引号与延迟展开都正确） |
| 8 | 只有 `python` 没有 `py` | 正确回退并打印所选解释器 |
| 9 | 两者都没有 / 只有 Store 别名 | 明确中文（或英文）错误 + `pause`，窗口不闪退 |
| 10 | 只装了 Python 3.8 | 明确报版本不足（不要静默用旧版） |
| 11 | 有 `.venv` 且装了依赖 | 日志显示用的是 `.venv` 的 python；启动的挂机脚本同样用它 |
| 12 | **脚本运行中（角色正在移动）点控制台 X 关窗** | 若未做 M3：复现"按键不抬、角色继续跑"；做完 M3：日志出现抬键成功、进程优雅退出。**这是决定 M3 是否必须的那一条** |
| 13 | 脚本运行中在 bat 控制台按 Ctrl+C | 后端退出、脚本继续跑；页面不可用；游戏内按键不受影响；再关窗即回到 #12 |
| 14 | 页面点"停止" | `released=true`，日志有抬键标记；强杀路径单独手工触发一次，确认红色警告出现 |
| 15 | 非管理员启动 | preflight 打印 `is_admin=false`；确认 Interception 是否仍可用（作为基线记录，不因本次改动而变化） |
| 16 | 英文版 Windows（cp437） | 若 bat 严格 ASCII：无乱码；若带中文：记录乱码情况（用于验证 M4 结论） |
| 17 | 运行后 `git status` | 仓库无新增未跟踪文件（日志都在 `logs/`，已被忽略） |
| 18 | 浏览器默认进程为 Edge/Chrome | URL 用 `127.0.0.1` 直连，无 `::1` 等待白屏；若被系统代理拦截，至少控制台打印了可手点的 URL |

---

## 11. 建议的落地顺序（供分派）

1. **决策**：是否接受 `--open`（Python 改动）。接受 → 走变体 A，否 → 变体 B，但 M1/M2/M6/M8 一条都不能省。
2. 服务端：`service` 字段 + `probe_existing` + `--open` + 端口占用三档文案（约 40 行，标准库）。
3. 服务端：`SetConsoleCtrlHandler` 兜底（独立提交，便于回退；涉及停机链路，必须过 `verify_webui_control`）。
4. 薄 bat + `.gitattributes`（CRLF、ASCII）。
5. `tools/verify_start_webui.py` 静态检查 + `verify_webui_control.py` 扩展断言。
6. README 段落（+ 可选模板文案 + 重新生成 `config_panel.html`）。
7. 真机清单 §10 人工回归，重点 #12/#3/#4。
