# 怪堆定位算法说明

## 概述

怪堆定位算法用于**自动选择最优刷怪平台**和**计算最佳落脚点**，让角色站在上层平台放治愈术(AOE)时能打到最多的怪。

核心问题：
- 怪物在哪层平台？
- 站在哪层平台能打到更多怪？
- 在平台内站在哪个位置能覆盖最多怪？

---

## 四个核心算法

### 1. 重力射线法 — 怪物归平台

**文件**: `map_monsters_to_platforms()`

**原理图示**:
```
    YOLO 检测怪物框 [x, y, w, h]
              ↓
    取框底上移5px → "脚踝探测点" (避开阴影误差)
              ↓
    屏幕坐标 → 世界坐标 (相对玩家位置偏移)
              ↓
    从脚踝向下投射射线，找第一个命中的平台
              ↓
    返回: {平台ID: [(世界X, 平台表面Y), ...]}
```

**为什么用"脚踝"而不是"脚底"？**
- 怪物跳跃时框底会偏高
- 受击抖动会导致框底不准确
- 框底上移5px更接近怪物实际站立位置

**处理边界情况**:
- **边缘悬空**: 水平范围加 25px padding
- **重叠平台**: 选怪物下方最高的平台（第一个命中的）
- **漂浮/跳起**: 合法落脚区间 -15px ~ 100px

---

### 2. 双清可达关系

**文件**: `compute_clear_reach()`

**原理图示**:
```
        平台2 (顶层)
    ━━━━━━━━━━━━━━━━━━━━━
         ↓ 治愈术范围 ±rx, 向下 reach_down
    ━━━━━━━━━━━━━━━━━━━━━
        平台1 (中层) ← 能打到！
    ━━━━━━━━━━━━━━━━━━━━━
         ↓ 超出 reach_down
    ━━━━━━━━━━━━━━━━━━━━━
        平台0 (底层) ← 打不到
```

**判定条件**:
1. **下方**: 平台 b 在 p 下方 (`by > py + 1`)
2. **距离**: 垂直距离 ≤ `reach_down` (默认 130px)
3. **水平**: 水平范围有交集 (`b.x_min ≤ cx+rx` 且 `b.x_max ≥ cx-rx`)

**用途**: 站在上层平台时，下层平台的怪也会计入收益

---

### 3. 平台评分选择

**文件**: `select_best_platform()`

**评分公式**:
```
score = (本层怪数 + 双清借来的下层怪数) × 150 - 路径代价
```

**参数解释**:
- `本层怪数`: 当前平台上的怪物数量
- `双清借来的下层怪数`: 站在上层能打到的下层怪数量
- `150`: 每只怪的权重分
- `路径代价`: 到达该平台需要付出的移动成本

**路径代价计算**:
| 情况 | 代价计算 |
|------|----------|
| 同一平台 | `距离 × 0.3` (走过去很快) |
| 跨平台 (有planner) | A* 路径长度 |
| 跨平台 (无planner) | 默认 500 |

**特殊惩罚**:
- 平台 #202: 底层死胡同，绝不作为目标
- 平台 #229: 底层桥梁，加 500 惩罚让 AI 优先选上层

---

### 4. 滑动窗口聚类中心

**文件**: `calculate_cluster_center()`

**原理图示**:
```
平台上的怪物:  🐛 ─── 🐛 ─── 🐛 ─── 🐛
              ←rx→
              候选中心1: 覆盖3只
                   ←rx→
                   候选中心2: 覆盖3只
                        ←rx→
                        候选中心3: 覆盖2只

选择: 覆盖最多怪的窗口 → 返回窗口内怪物的几何重心
```

**算法**:
1. 遍历每只怪作为候选中心
2. 统计治愈术范围 (±rx) 内的怪物数
3. 选覆盖最多的窗口
4. 返回窗口内怪物的**几何重心**

---

## 数据流

```
YOLO 检测怪物 → map_monsters_to_platforms() → 平台怪数统计
                              ↓
                        compute_clear_reach() → 双清关系
                              ↓
                        select_best_platform() → 最优平台ID
                              ↓
                        calculate_cluster_center() → 最佳落脚点
                              ↓
                        设置 dynamic_target → 走过去打
```

---

## 配置参数

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `rx` | 180 | 治愈术水平半宽 |
| `reach_down` | 130 | 垂直可达深度 |
| `x_padding` | 25 | 水平边缘容差 |
| `max_drop_height` | 100 | 向下最大探测距离 |
| `weight_count` | 150 | 每只怪的权重分 |

---

## 使用示例

```python
from 怪堆定位算法 import (
    map_monsters_to_platforms,
    compute_clear_reach,
    select_best_platform,
    calculate_cluster_center
)

# 1. 怪物归平台
platform_mobs = map_monsters_to_platforms(
    detections, platforms,
    player_screen_x, player_screen_y,
    player_world_x, player_world_y
)

# 2. 计算双清关系
clear_reach = compute_clear_reach(platforms, rx=180, reach_down=130)

# 3. 选择最优平台
best_pid = select_best_platform(
    platform_mobs, current_plat_id=0,
    current_world_x=200.0,
    clear_reach=clear_reach
)

# 4. 计算聚类中心
if best_pid:
    mobs = platform_mobs[best_pid]
    center = calculate_cluster_center(mobs, rx=180)
    print(f"站在 ({center[0]:.0f}, {center[1]:.0f}) 放治愈术最优")
```

---

## 代码位置

| 文件 | 说明 |
|------|------|
| `src/xunlu/patrol_core.py` | 原始实现 (被 xunlu_farm.py 调用) |
| `tools/怪堆定位算法.py` | 独立提取版 (可单独运行测试) |
| `docs/怪堆定位算法说明.md` | 本文档 |
