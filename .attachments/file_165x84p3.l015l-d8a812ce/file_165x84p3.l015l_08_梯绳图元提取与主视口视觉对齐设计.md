# 08_梯绳图元提取与主视口视觉对齐设计文档

## 1. 模块定位与核心痛点

在 2D 横版平台巡航中，垂直跨层移动严重依赖梯子（Ladder）与绳索（Rope）。然而在实机巡航中，角色频繁出现**梯绳抓附超时、偏离中轴原地起跳、挥空无法上梯**的问题。

### 1.1 核心矛盾与根因定位
1. **小地图黄点的离散量化放大误差**：
   - 小地图视口尺寸通常仅约为 $110 \times 112\text{ px}$，而物理世界跨度常达 $2000 \sim 4000\text{ px}$。
   - 小地图上 **1 像素** 的离散量化抖动或亚像素噪声，放大到物理世界坐标系（World PX）会产生 **$15 \sim 35\text{ px}$ 的绝对误差**。
2. **物理抓附判定的苛刻容差**：
   - 游戏底层对爬梯动作判定的水平物理容差通常仅为 $\pm 6 \sim 8\text{ px}$（`rope_x_tolerance = 8`）。
   - 小地图解算的 World X 精度在临界边界波动，导致角色即使在小地图上判定到达，但在游戏画面中人物脚底仍偏离梯子数个像素，按 Up 键无法抓附。
3. **第三方全景底图 `render.png` 的先天缺陷**：
   - `render.png` 在离线烘焙时存在动态包围盒裁剪与非对称 Padding，其图像原点 `(0, 0)` 与世界坐标原点无法建立稳定一致的数学映射，直接从底图裁切切片会引入未知坐标平移偏差。

### 1.2 本方案核心目标
- **离线资产无感化**：直接从游戏客户端 Bundle 提取官方带 Alpha 掩模的纯净梯绳图元切片（RGBA 32位透明 PNG），建立高复用梯绳图元库。
- **CAD 自动化映射**：加载地图时根据 `skeleton.json` 中的 `ladderRopes` 属性自动关联切片，用户无需在游戏内截图或手动抠图。
- **主视口视觉伺服对齐（Visual Servoing）**：小地图仅负责宏观粗导航（送至梯绳附近），微观抓附前由主视口通过带掩模模板匹配进行 1:1 像素级相对对准（收敛至 $\le 1\sim 2\text{ px}$），彻底根除黄点抖动导致的抓绳失败。

---

## 2. 总体架构与数据流流转

本模块严格遵循系统架构红线：**主视口仅输出局部相对几何量，严禁覆写小地图世界坐标全局真源**。

```mermaid
flowchart TD
    subgraph Offline [阶段一：离线资产萃取 (tools/)]
        A[客户端 StreamingAssets/.../spritesheet_*.bundle] -->|BundleSpriteReader 离线解析| B[提取带 Alpha 通道的标准梯绳 Sprite]
        B --> C[落盘至 assets/ladder_templates/ RGBA PNG]
        C --> D[生成 catalog.json 图元索引库]
    end

    subgraph Studio [阶段二：CAD 拓扑展示与自动关联 (src/gui/)]
        E[CAD 加载地图 skeleton.json] --> F[解析 ladderRopes 几何拓扑]
        D & F --> G[自动匹配梯绳切片模板]
        G --> H[CAD 大画布以物理尺寸平铺渲染梯绳真实贴图]
        G --> I[属性面板预览切片与样式微调 (可选)]
    end

    subgraph Runtime [阶段三：挂机运行时两阶段对齐消费 (src/engine/)]
        J[A* 巡航寻路] --> K[阶段 1: 小地图粗定位逼近梯绳 (|ΔX_world| < 35px)]
        K --> L[阶段 2: 触发主视口视觉伺服对齐 (Visual Servoing)]
        L --> M[主视口在角色头顶上方截取 100x50 安全 ROI]
        M --> N[cv2.matchTemplate 带 Alpha 掩模匹配梯绳中轴]
        N --> O[计算视口相对偏差 ΔX = X_ladder_vp - X_player_vp]
        O -->| |ΔX| > 2px | P[执行 pulse_horizontal 微步点按脉冲]
        P --> M
        O -->| |ΔX| <= 2px | Q[阶段 3: 立即触发 UP / UP+JUMP 抓附]
        N -.->|匹配失败 / 超时 1.0s| R[降级退化: 回退小地图既有走位]
    end
```

---

## 3. 核心设计环节一：图元提取与资产规格 (`tools/`)

### 3.1 梯绳在游戏中的物理与视觉规范
- **物理刚体**：`skeleton.json` 的 `ladderRopes` 数组只记录碰撞中轴与端点：
  ```json
  {"x": 23, "y1": -53, "y2": 135, "isLadder": true}
  ```
- **视觉图元**：引擎以高度为 16px 或 32px 的单切片 Sprite，从 `y1` 到 `y2` 垂直平铺（Tiling）。
- **水平居中对齐法则**：切片的水平几何中轴在渲染时与 `ladder.x` 严格重合。

### 3.2 梯绳图元库规格 (`assets/ladder_templates/`)
全游戏梯绳样式高度集中，建立全局通用标准切片库：

| 模板 ID | 图元类型 | 常见风格/区域 | 尺寸 (W×H) | 视觉特征 |
| :--- | :--- | :--- | :--- | :--- |
| `ladder_wood_default` | 梯子 | 维多利亚岛绝大部分城镇、林中之城 | 16 × 32 | 双侧深棕色立柱，横档间距固定，双侧带 1px 高光 |
| `rope_hemp_default` | 绳索 | 全岛通用绳索 | 8 × 32 | 单列黄褐色麻绳，表面带编织斜纹 |
| `ladder_vine_forest` | 梯/绳 | 魔法密林、天空之城、水下世界 | 16 × 32 | 深绿/浅绿植物藤蔓，表面附着叶片细节 |
| `ladder_metal_pipe` | 梯子 | 废弃都市、矿山、玩具城工厂 | 16 × 32 | 银灰金属钢管立柱，防滑花纹横档 |

### 3.3 离线提取工具 (`tools/ladder_sprite_fetcher.py`)
- **零运行时解包侵入（红线 4）**：工具独立运行于 `tools/`，挂机主进程仅读取静态 PNG。
- **掩模生成算法**：
  提取出的 Sprite 切片保存为 32 位 RGBA 格式：
  - RGB 通道：梯绳本身实体颜色；
  - Alpha 通道：透明背景区为 0，实体像素区为 255。
  - 生成 `catalog.json` 记录每个切片的 `id`、`width`、`height`、`anchor_x`（中轴偏移）与推荐匹配阈值。

---

## 4. 核心设计环节二：拓扑 CAD 窗口展示与自动配置 (`src/gui/`)

### 4.1 自动映射（Zero Configuration）
在 CAD 窗口加载地图时，无需用户手动配置，采用自适应规则绑定：
1. 若 `isLadder == True`：默认绑定 `ladder_wood_default`；
2. 若 `isLadder == False`：默认绑定 `rope_hemp_default`；
3. 地图主题推断（可选元数据匹配）：若地图名包含“废弃都市”或“地铁”，默认匹配金属梯；若包含“魔法密林”，默认匹配藤蔓。
4. 扩展信息持久化：保存至地图拓扑配置，允许用户在 CAD 属性栏微调更换。

### 4.2 CAD 画布真实贴图平铺渲染 (`cad_canvas.js`)
在 CAD 画布的 `ladder` 图层中，替代单纯的黄色虚线，实现真机级渲染预览：
- **Canvas 平铺绘制逻辑**：
  ```javascript
  // ladder: {x, y1, y2, template}
  const tileH = templateImg.height;
  const tileW = templateImg.width;
  const drawX = ladder.x - template.anchor_x; // 居中对齐世界坐标 x
  const totalH = ladder.y2 - ladder.y1;
  
  for (let offsetY = 0; offsetY < totalH; offsetY += tileH) {
    const h = Math.min(tileH, totalH - offsetY);
    ctx.drawImage(templateImg, 0, 0, tileW, h, drawX, ladder.y1 + offsetY, tileW, h);
  }
  ```
- **中轴校准线**：切片正中绘制 1px 细红虚线指示真实碰撞中轴，便于直观校准。

### 4.3 节点属性面板交互
- 选中梯绳节点时，右侧卡片显示：
  - 梯绳基本几何参数：`ID`、`X`、`Y_top`、`Y_bottom`、`Height`；
  - 关联模板下拉框（支持在预设库中切换）；
  - 缩略图预览（棋盘格透明背景展现切片）；
  - 视觉对齐启用开关（默认开启）。

---

## 5. 核心设计环节三：运行时主视口视觉伺服对齐 (`src/engine/`)

### 5.1 运行时两阶段对齐协议
将 `MotionController.climb_ladder` 升级为两阶段闭环对齐：

```mermaid
sequenceDiagram
    participant FSM as PatrolFSM
    participant MC as MotionController
    participant DET as MainViewDetector
    participant DRV as InputDriver

    FSM->>MC: climb_ladder(ladder_x, y_top, y_bottom)
    Note over MC: 阶段一：小地图粗定位寻路
    MC->>MC: walk_to_x(ladder_x, tolerance=25)
    MC-->>MC: 到达梯绳宏观邻域 (|World_X - ladder_x| <= 25)
    
    Note over MC: 阶段二：主视口视觉伺服精对齐
    loop 最多 1.0 秒微调
        MC->>DET: 获取主视口人物脚底坐标 (feet_x, feet_y)
        MC->>MC: 在人物脚底上方 [feet_y - 120, feet_y - 50] 截取 100x50 ROI
        MC->>MC: cv2.matchTemplate(ROI, template_bgr, mask=template_mask)
        MC->>MC: 计算梯子中轴视口坐标 ladder_vp_x
        MC->>MC: 计算相对偏差 ΔX = ladder_vp_x - feet_x
        alt |ΔX| <= 2px
            Note over MC: 对齐达标！
        else ΔX > 2px
            MC->>DRV: pulse_horizontal("right", press_ms=25)
        else ΔX < -2px
            MC->>DRV: pulse_horizontal("left", press_ms=25)
        end
    end

    Note over MC: 阶段三：抓附执行
    MC->>DRV: key_down(UP) / (UP + JUMP)
    MC->>FSM: 确认角色进入 Climbing 状态并持续爬升
```

### 5.2 主视口带 Alpha 掩模匹配算子设计
为规避全屏大算力消耗与误报，采用严苛的局部受限计算：

1. **头顶安全搜索区（Avoid Occlusion）**：
   - 角色身体部位（头发、时装、披风、武器）会遮挡身体附近的梯绳；
   - 截取区域固定为**角色脚底踏足点向上 50 ~ 120 像素的垂直空间**：
     $$\text{ROI} = [feet_x - 50, feet_y - 120, 100, 70]$$
   - 这一段空间悬空露在角色头部上方，永无角色身体遮挡。
2. **带 Alpha 掩模的互相关匹配**：
   ```python
   # template_bgr: 3通道彩色切片 (如 16x32)
   # template_mask: 单通道 8位二值掩模 (Alpha > 0 为 255, 其余为 0)
   res = cv2.matchTemplate(roi_bgr, template_bgr, cv2.TM_CCOEFF_NORMED, mask=template_mask)
   _, max_val, _, max_loc = cv2.minMaxLoc(res)
   
   if max_val >= match_threshold: # 门限通常设为 0.70
       ladder_vp_x = roi_origin_x + max_loc[0] + template_anchor_x
       delta_x = ladder_vp_x - feet_x
   ```
3. **消除背景污染**：
   - 因为传入了 `mask`，OpenCV 仅计算梯子立柱与横档实体像素，背景的天空、浮云、草地在计算中权重为 0，彻底解决明亮背景虚假匹配问题。

### 5.3 相对偏差微调与微步点按 (`pulse_horizontal`)
- 当测得 $|\Delta X| > 2\text{ px}$ 时：
  - 微调步长根据 $|\Delta X|$ 自适应计算：
    - 若 $|\Delta X| > 8\text{ px}$：点按持续时间 $35\text{ ms}$；
    - 若 $2\text{ px} < |\Delta X| \le 8\text{ px}$：极小脉冲 $20\text{ ms}$；
  - 点按后等待 $30\text{ ms}$ 读取下一帧位置更新；
  - 实测通常仅需 1~2 次微步点按，即可将 $|\Delta X|$ 迅速收敛至 $0 \sim 1\text{ px}$。

### 5.4 容灾与平滑降级（Graceful Degradation）
为保证挂机高鲁棒性，系统设定多层防崩门控：
1. **未配模板容灾**：地图未配置模板或资产缺失时，系统无缝沿用既有小地图吸附走位；
2. **低置信度跳过**：主视口模板匹配得分 $< 0.65$（如被大面积全屏技能白光掩盖），立即跳过微调，执行既有小地图对准；
3. **微调超时保护**：微步微调循环硬性限制为最多 1.0 秒；若 1.0 秒内未能收敛，不再继续纠缠，直接尝试按 Up 抓附，避免角色在梯子前原地抽搐卡死。

---

## 6. 模块职责与单文件行数分配

为严格遵守单文件 500 行以内与模块分层红线，相关代码规划如下：

| 文件路径 | 分层职责 | 预期行数 | 核心内容 |
| :--- | :--- | :--- | :--- |
| `tools/ladder_sprite_fetcher.py` | 离线资产工具 | ~260 行 | 破译 Unity Bundle 提取透明梯绳切片并生成 catalog |
| `src/vision/ladder_aligner.py` | Layer 2 感知层 | ~220 行 | 头顶安全 ROI 截取、带 Alpha 掩模的模板匹配与视口相对差 $\Delta X$ 纯函数计算 |
| `src/engine/motion_controller.py` | Layer 3 控制层 | ~480 行 | 改造 `climb_ladder`，集成主视口视觉伺服微步闭环与降级门控 |
| `src/gui/web/cad_canvas.js` | Layer 5 前端视图 | ~480 行 | CAD 大画布以物理尺寸平铺渲染梯绳真实贴图 |
| `src/gui/cad_host.py` / `cad_bridge.py` | Layer 5 业务桥接 | ~350 行 | 梯绳模板元数据注入与属性面板配置联动 |

---

## 7. 验收指标与量化标准 (Definition of Done)

按照系统交付红线（必须经真机数据仲裁）：

1. **切片纯净度验证**：
   - 提取的 RGBA 切片透明通道准确，无背景残留（透明区 Alpha=0）。
2. **主视口中轴匹配精度**：
   - 在角色站立于梯绳附近静止工况下，`ladder_aligner` 输出的视口梯绳中轴与人工标注基准偏差 $\le 1\text{ px}$，匹配置信度 $\ge 0.85$。
3. **抗背景干扰测试（负样本与极端工况对抗）**：
   - 在复杂背景、动态怪物穿过、不同天气图层下，零误检（False Positive = 0）。
4. **实机攀爬成功率指标**：
   - 实测 50 次连续梯绳攀爬，**对齐耗时 $\le 0.4\text{s}$，一次性抓绳成功率（Grab Success Rate）达到 $\ge 98\%$**，彻底消除原地挥空与超时重试。
