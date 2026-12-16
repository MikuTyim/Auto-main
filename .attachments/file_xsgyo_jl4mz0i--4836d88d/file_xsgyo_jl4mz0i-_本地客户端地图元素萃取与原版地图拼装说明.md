# 本地客户端地图元素萃取与原版地图拼装说明

> 2026-11-12｜整理范围：`src/gui/cad_*` CAD 工作台 + 其调用的 `tools/` 离线脚本链。
> 本文所称「脚本 CAD 模块」即这两者的合称：GUI 负责触发与展示，`tools/` 负责解包、装配、拼图。
> 文档性质：机理说明 + 可执行 SOP（非 UI 使用说明）。所有实现细节以代码为准，括号内给出文件与行号。
> 历史依据：`outputs/2026-11-08_local_full_map_render_poc.md`（破译 POC）、
> `outputs/2026-11-08_cad_local_clean_underlay_integration.md`（接入交付）、
> `开发文档/设计文档/04_拓扑地图建模与路径规划.md` §3.3。

---

## 1. 一句话结论与两条链路

从本地客户端还原地图，做的是**两件不同的事**，共用同一批 Addressables bundle，但产物互不依赖：

| 链路 | 目标 | 主脚本 | 最终产物 |
| :--- | :--- | :--- | :--- |
| **A · 物理骨架还原** | 把 WZJS v5 二进制还原成 100% 同构的 `skeleton.json`（碰撞线/梯绳/传送门/刷怪点/小地图） | `tools/wzjs_to_skeleton.py`、`tools/map_calibrator.py` | `assets/maps/<id>/skeleton.json` |
| **B · 视觉原图拼装** | 把 Unity SpriteSheet 图集切片按 WZJS 图层记录逐片裁切、排序、贴合，拼成 **1:1 原版地图 PNG** | `tools/map_render_local.py` | `assets/maps/<id>/render_local_clean.png` + `.json` |

**关键区分**：链路 B 不用 `skeleton.json` 里的 `miniMap.canvas` 缩略图，只借它的 `footholds` 端点参与画幅计算。
CAD 画布上的「原版地图」是链路 B 的 PNG；「缩略像素图」是 `miniMap.canvas` 拉伸来的降级显示，二者是并列关系。

```
[本地游戏客户端]  StreamingAssets/aa/w/*.bundle
        │
        ├── <id>.wzjson ─────────► WzTree 节点树 ──┬──► build_skeleton ──► fuse ──► skeleton.json  (链路 A)
        ├── <id>.wzspritesheet ──┐                 │
        ├── <id>_0.png ─────────┴─► miniMap.canvas┘
        └── spritesheet_fa1998…bundle
                 {Back,Tile,Obj}/<set>.asset + <set>_<page>.png
                                 └──► collect + composite ──► render_local_clean.png (链路 B)
                                                                    │
                          [离线子进程]  ◄── subprocess ──  [GUI] localRenderBridge
                                                                    │  data URL + offset
                                                          CadCanvas.drawImage 1:1 叠加
```

---

## 2. 前置条件与环境定位

### 2.1 依赖与分工（红线 4）

`UnityPy / Pillow / numpy` **只允许存在于 `tools/` 的离线子进程**；运行时主循环只读静态 `skeleton.json` 与 PNG。
GUI 侧 `src/gui/local_clean_render.py:78` 会依次探测可用解释器：
配置的 `offline_python` / `render_python` → `sys.executable` → PATH → `%LOCALAPPDATA%/Programs/Python/Python3*` → `.venv`，
用 `python -c "import UnityPy, PIL, numpy"` 验证（`local_clean_render.py:66`）。找不到时提示
`pip install UnityPy==1.25.3` 或在 `extract_maps.config.json` 里写绝对路径。

### 2.2 客户端根目录

| 项 | 值 |
| :--- | :--- |
| 读序 | `config.json` 优先，其次 `extract_maps.config.json`（`wzjs_to_skeleton.py:153`）；本项目实测只有后者 |
| 唯一写落点 | `extract_maps.config.json` 的 `game_dir` |
| 当前实测 | `E:\Game\冒险岛online\mxdclassic` |
| 三级解析 | 配置 → 多盘符嗅探（关键词 `冒险岛/maplestory/mxdclassic/mxd`，深度 ≤3）→ CAD 手动设置 |
| GUI 真源 | `map_calibrator.get_client_status()` / `setClientDir()`（`cad_bridge.py:194-213`）；`wzjs_to_skeleton.resolve_client_source()` 是另一套并行实现 |

`resolve_bundle_dir()`（`wzjs_to_skeleton.py:91`）依次试：
`StreamingAssets/aa/w`、`StreamingAssets/aa`、`Maplestory_Classic_Data/StreamingAssets/aa/w`、
`Maplestory_Classic_Data/StreamingAssets/aa`、`aa/w`、`aa`，再以有界 BFS 兜底；命中判据是目录内含 `*.bundle`。

### 2.3 bundle 与 container 命名规则（最易踩的坑）

> **bundle 文件名是散列 hash，与 map_id 无关，严禁按文件名遍历**（设计文档 04 §3.3.5）。
> 必须按 **Asset Container 名**精准匹配：

| 正则 / 常量 | container 名 | 内容 |
| :--- | :--- | :--- |
| `^(\d+)\.wzjson$` | `<id>.wzjson` | 地图拓扑 WZJS v5 二进制段（MonoBehaviour） |
| `^(\d+)\.wzspritesheet$` | `<id>.wzspritesheet` | 小地图切片元数据（float32 画幅） |
| `^(\d+)_0\.png$` | `<id>_0.png` | 小地图图集贴图页（Texture2D 256×256） |
| `Map.json` | 本地中文地图名表 | `mapName` / `streetName`（CN Classic 为中文，与 API 英文名属区域版本差异） |

`BUNDLE_PRIORITY`（`wzjs_to_skeleton.py:72`）只是**扫描排序优先、命中即提前收工**，三个已知名：

```
json_573635e18aaf09bb1af0a8f165b71c75.bundle     # 地图 WZJS 数据
json_a2909ccd82f5e94bdf23907755d47da0.bundle     # 内含 Map.json 字符串表
spritesheet_fa1998bbc1509b70c09550e4d5a164c7.bundle  # 图集（链路 B 硬编码此名）
```

链路 B 的图集容器前缀 `PREFIX = "Assets/WzAssets/SpriteSheet/CN/Map/"`，下分 `Back/` `Tile/` `Obj/`：
`{PREFIX}{kind}/{set}.asset`（切片表）与 `{PREFIX}{kind}/{set}_{pidx}.png`（图集页）。

---

## 3. 阶段一：从客户端提取「地图元素」

### 3.1 WZJS v5 二进制 → 节点树（物理元素真源）

Unity 的 `read_typetree()` 因缺 TypeTree 必然失败，必须 `get_raw_data()` 读原始字节：

```
头部偏移 = 32 + align4(len(name))            # 12 m_GameObject + 4 m_Enabled + 12 m_Script + 4 长度 + 名称 + 对齐
魔数 b"WZJS" 版本 5，前缀 = 36 × int32 段表
  P[26..28] 键名池   P[29..31] 扁平路径池   P[32..34] 取值串池   P[10..11] 整型数组   P[35] 总长
节点记录区：每 32 字节 = <8i> (type, key_idx, val_idx, first_child, child_count, parent, own_path_idx, pos7)
  type=2 容器 / 6 整型 / 8,11 字符串
```

`WzTree`（`wzjs_to_skeleton.py:555`）把记录索引成扁平路径，例如 `foothold/1/0/40/x1`；
`check_containers()` 自检「first_child..+count-1 的 parent 均等于自身」，失败即**拒绝装配**（`build_skeleton:739`）。

**元素清单与字段映射**（`build_skeleton()` `wzjs_to_skeleton.py:734`，原则：只映射、不推断，取不到就留空）：

| 元素 | WZJS 路径 / 字段 | 装配到 `skeleton.json` |
| :--- | :--- | :--- |
| 碰撞刚体 | `foothold/<layer>/<group>/<id>/{x1,x2,y1,y2,next,prev,piece}` | `footholds[id]`；`layerId/groupId/id` **从路径反解**（本地键名池无这三个键） |
| 梯 / 绳 | `ladderRope/<n>/{x,y1,y2,l}` | `ladderRopes[] = {x,y1,y2,isLadder: l==1}` |
| 传送门 | `portal/<n>/{pn,tn,pt,tm,x,y}` | `portals[]`，**type 0/1/2 全量保留**；`tm==999999999` 记为出生/未知出口 |
| 怪点 / NPC | `life/<n>/{type,id,fh,x,cy,rx0,rx1,hide}` | `mobs[]` / `npcs[]`，内嵌对应 foothold |
| 地图元信息 | `info/{bgm,returnMap,town,mobRate,VRLeft..VRBottom}` | `backgroundMusic / returnMap / isTown / vrBounds` |
| 小地图几何 | `miniMap/{width,height,centerX,centerY,mag}` | `miniMap`，实测 `mag=4`，`width/height ≈ canvas_px × 16` |

### 3.2 小地图 Canvas 提取（另一套几何，勿与 §4.1 混淆）

`harvest()`（`wzjs_to_skeleton.py:386`）汇总时：从 `wzspritesheet` 原始字节滑窗找
`float32(1.0, 0, 0, (cw, ch))` 定画幅；取图集页 `Alpha>0` 的墨迹包围盒；
按 **「墨迹右下角 +2px 对齐 Canvas 右下角」** 定裁剪矩形并夹紧到页边界（`canvas_rect:355`）。
缺元数据时用 `墨迹+(5,11)` 兜底并记 warning。输出 `miniMap.canvas` 必须是**裸 Base64**，
严禁 `data:image/png;base64,` 前缀，否则 OpenCV 解码得到空矩阵。

### 3.3 视觉图元（链路 B）与 `.asset` 切片表

`collect()`（`map_render_local.py:183`）按 WZJS 图层记录收集三类图元：

| 图元 | WZJS 节点 | 关键字段 | sprite 命名规则 |
| :--- | :--- | :--- | :--- |
| 背景 `back` | `back/<idx>` | `no,bS,ani,front,type,x,y,f,a` | `Back/<bS>.asset` → `back/{no}` 或 `back/{no}/0` |
| 瓦片 `tile` | `<layer>/tile/<idx>`，`layer∈[0,8)` | `u,no,x,y,zM,f`；tileset 取 `<layer>/info.tS` | `Tile/<tS>.asset` → `{u}/{no}` |
| 物件 `obj` | `<layer>/obj/<idx>` | `l0,l1,l2,oS,x,y,z,zM,f` | `Obj/<oS>.asset` → `{l0}/{l1}/{l2}/0`（含别名兜底） |

`.asset` 二进制布局（`parse_asset()` `map_render_local.py:54`）——**注意怪物版 `bundle_sprite_reader.py:244` 的固定 `count@104` 在此不适用**，地图 asset 的 count 随页表长度浮动：

```
0..27        固定头
28           <I name_len><name><align4>
             <I path_len><path><align4>          如 "Map/Obj/acc1"
             <I page_count> × (<I 32><32B hash><8B>)
             <I sprite_count>                    实测 112 / 156 / 544 等
             × sprite_count: <I name_len><name><align4> + <I6f>
                            = page_idx, rect(x,y,w,h), pivot(px,py)
尾段         别名 / link 表（别名 → 主切片索引）
```

精确名匹配失败时按前缀模糊补一次（帧号/别名差异，`:149-154`），POC 里这一兜底补回了 3 条 `connect` 绳图元。

### 3.4 附属图元

- **梯绳切片**：`tools/local_ladder_extractor.py:39` 在 `connect_0.png` 上按实测矩形裁
  `ROPE=(927,20,5,40)`、`LADDER=(0,20,51,44)`（该处是人工标定的 Unity texture space，**不做 y 翻转**），
  按 `skeleton.json.ladderRopes` 逐条写 `assets/maps/<id>/ladders/ladder_{n}.png`；CAD 里从 `y1` 到 `y2` 垂直平铺。
- **怪物切片**：`tools/bundle_sprite_reader.py` 直接解析 BundleFile 块表，只解压 Node 0 与按需纹理块，
  从 `Mob/<id>` MonoBehaviour 取 `<I6f>` 表、`Texture2D` 名 `<id>_<pidx>`；页图需 `FLIP_TOP_BOTTOM`（`:217`）。
- **在线兜底**：`tools/map_fetcher.py` 从 `GMS/83`、`GMS/62`、`KMS/316` 拉 `skeleton.json` + `render.png`。
  注意该 API 大图是**逐图不同的非等比压缩**（实测 101040003 为 X 0.96 / Y 0.84），不能当 1:1 真源。

---

## 4. 阶段二：装配 `skeleton.json`（链路 A）

`build_local_skeleton()`（`wzjs_to_skeleton.py:829`）是**内存装配、不落盘**：
`harvest → WzTree(+自检) → load_map_strings → crop_canvas_png → build_skeleton(canvas_b64)`。

落到磁盘要走 CAD 的「比对与标定报告 → 采纳本地真值」或「一键采纳」，对应
`CadBridge.calibrateMap()` / `applyLocalGroundTruth()`（`cad_bridge.py:104-173`）→
`map_calibrator.fuse_local_skeleton()`（`:436`）。融合的**唯一铁律**是 miniMap 同源成对：

```text
# 铁律（map_calibrator.py:326）
canvas 与其 world 画幅 (width/height/centerX/centerY) 是一个整体。
不同源时 world = canvas_px * (width / canvas_w) 的比例被拉错，
误差随行号线性放大 —— 2026-10-29「底图整体上移」事故根因。
```

```pseudo
FUNCTION fuse_local_skeleton(map_id, local_sk):
    cur = read(assets/maps/<id>/skeleton.json)        # 可能不存在
    bak = read(skeleton.json.bak)
    write(skeleton.json.bak, cur)                     # 覆盖前备份本轮状态

    donor = choose_canvas_pair(cur.miniMap, bak.miniMap)   # 优先「未被缝合污染」的自洽一对
    IF local_sk.miniMap.canvas 非空:
        canvas_source = "local";  画幅缺项才用 donor 补
    ELSE:
        canvas_source = "inherited"
        整块沿用 donor.canvas + 全部画幅            # 绝不「本地画幅 + 外来底图」
        本地画幅差异记入 dropped[] 并回显给用户
    write canvas_w/canvas_h  ← 从 PNG IHDR 解码（严禁用 width/magnification 反推）

    IF local_sk.vrBounds 为空: local_sk.vrBounds = cur.vrBounds
    # 其余全部采用本地真值：footholds / ladderRopes / portals / mobs / npcs / 中文名
    write(skeleton.json, local_sk)
    RETURN {canvas_source, dropped, warnings, pair_source, canvas_px}
```

差异矩阵 `diff_skeleton_struct()`（`wzjs_to_skeleton.py:918`）分 6 模块：`mobs / portals / footholds / miniMap / ladderRopes / names`，
用多重集比对（顺序无关、计数敏感）；`miniMap` 两侧画幅不同且各自满足 16× 不变式时置 `blocked=True`，禁止单向覆盖。

---

## 5. 阶段三：拼成原版地图（链路 B，核心）

### 5.1 图集切片裁切 —— `rect.y` 自底向上

`AtlasStore.sprite()`（`map_render_local.py:144`）按 `(kind, set, names)` 取切片并缓存；只加载一次图集包：

```pseudo
FUNCTION sprite(kind, set, names):
    meta  = parse_asset(container[PREFIX + kind + "/" + set + ".asset"])
    key   = 精确名 → 别名表 → 前缀模糊匹配（补帧号 / 别名差异）
    (pidx, rx, ry, rw, rh, px, py) = meta.sprites[key]        # <I6f>
    page  = container[PREFIX + kind + "/" + set + "_" + pidx + ".png"].image  # 已是正立 RGBA
    # Y_MODE = "bottomup"：Unity rect.y 以页底为原点，翻到 PIL 自顶向下
    box = (rx, page.height - (ry + rh), rx + rw, page.height - ry)
    RETURN (page.crop(box), (px, py), key)
```

硬证据（POC）：`Back/dryRock_1.png` 上纯蓝 `back/0` 的像素包围盒为 `x 633..888, y 768..1023`，
正是 `(633,0,256,256)` 的底向上映射；按顶向下裁则全空。`topdown` 与 `pivot=top` 两种口径**已否决**。

### 5.2 放置 —— pivot、flip、alpha

`placement()`（`map_render_local.py:225`）：

```pseudo
FUNCTION placement(item):                # item.rec 是 WZJS 图层记录
    crop, (px, py) = item.sp
    IF rec.f:  crop = FLIP_LEFT_RIGHT(crop);  px = 1 - px     # 水平翻转并镜像 pivot
    # pivot.y = 1 表示「切片顶边」对齐世界 y；pivot.x 归一化直接乘宽
    left = rec.x - px * crop.width
    top  = rec.y - (1 - py) * crop.height
    RETURN (left, top, crop)
```

POC 印证：`bsc` 瓦片 pivot `(0,1)` 从 `(x,y)` 向下铺，`enH0` 草边 `(0,0)` 铺在 `y-h..y`，草正好落在岩石上沿。

### 5.3 层级排序 —— `order` 五元组

`collect()` 给每个图元打 order 后 `items.sort()`（`:221`）：

| 图元 | order | 含义 |
| :--- | :--- | :--- |
| `back` 普通 | `(0, 0, 0, 0, idx)` | 最底层 |
| `tile` | `(1, layer, zM, 0, 10000+idx)` | 同层内 tile 排在 obj 之后 |
| `obj` | `(1, layer, z, zM, idx)` | 主 z 取 `z` 回退 `zM` |
| `back` `front=1` | `(2, 0, 0, 0, idx)` | 前景背景，最后画 |

实际绘制序：非 front 背景 → `layer 0..7` 的 tile/obj（层内按 `z → zM`）→ front 背景。

### 5.4 画幅、合成与产物

`composite()`（`:237`）：

```pseudo
FUNCTION composite(items, foothold_points, back_mode="clean", pad=60):
    IF back_mode == "clean": items = [仅保留 back.type==3 的平铺天空] + tile + obj
    IF back_mode == "none":  items = 去掉全部 back

    # 画幅只由「可行走几何 + tile/obj」决定；视差背景按视口裁剪，不撑大画布
    bbox = 包围盒( 所有非 back 图元的 (left, top, right, bottom)
                  ∪ footholds 全部 (x1,y1),(x2,y2) 端点 )
    (ox, oy) = (-bbox.minx + pad, -bbox.miny + pad)     # 即 meta.offset
    (W,  H ) = (ceil(bbox.maxx-bbox.minx)+2*pad, ceil(bbox.maxy-bbox.miny)+2*pad)
    canvas = RGBA(W, H, 透明)

    # ① 平铺天空先铺满（避免有限画幅硬拼接缝）
    FOR each back.type==3:
        按 (w,h) 双循环铺满画布，每片 alpha = rec.a / 255
    # ② full 模式：no==1 视差天空仅沿水平方向平铺（纵向保持原位，避免重复地平线）
    # ③ 其余图元按 order 依次 alpha_composite(crop, left+ox, top+oy)
    #    back 用 rec.a/255，tile/obj 恒 1.0；paste() 做越界裁剪
    RETURN canvas, (W,H), (ox,oy), bbox
```

1 world unit = 1 px，`scale` 恒 `1.0`，无缩放、无重采样、无非等比压缩：

```
px = world_x + offset_x ;  py = world_y + offset_y
```

`render_map()`（`:319`）串起来并写盘：

```pseudo
FUNCTION render_map(map_id, aa_dir, out_dir, mode):
    rec  = harvest(aa_dir, [map_id], need=("json",))      # 只要 WZJS，不要小地图页
    tree = WzTree(rec.json)
    store = AtlasStore(aa_dir)                             # 610MB 图集包，只加载一次
    fh_points = skeleton.json.footholds 的全部 (x1,y1),(x2,y2) 端点
    items = collect(tree, store)
    FOR bm IN (mode=="all" ? ["clean","full"] : [mode]):
        res = composite(items, fh_points, back_mode=bm)
        save(out_dir / (bm=="clean" ? "render_local_clean.png" : "render_local_full.png"))
    write(out_dir / "render_local_clean.json", meta)
    # meta: map_id / file / size / offset / world_box / scale=1.0
    #       convention{atlas_rect_y:"bottomup", pivot:"unity", formula}
    #       source{bundle, wzjs_paths, footholds, primitives{back,tile,obj}}
    #       modes / missing_sprites / generated_at
```

`missing_sprites` 最多记 40 条，是判断「拼图是否完整」的第一手凭据。

---

## 6. 阶段四：CAD 视口里的 1:1 叠加

链路（详见 `outputs/2026-11-08_cad_local_clean_underlay_integration.md`）：

```
#btn-local-clean → cad_local_clean.js → localRenderBridge.generate(mid, force)  [QWebChannel]
   → LocalCleanRenderBridge 后台线程（渲染约 1 分钟，绝不阻塞 GUI）
   → local_clean_render.generate() → subprocess tools/map_render_local.py --map <id> --mode clean --json
   → 读产物 → PNG 转 data URL → renderFinished 信号 → JS apply()
   → CadCanvas.setLocalUnderlay(data_url, {offset, size, map_id}) → drawImage
```

`cad_canvas.js:241` 渲染时：

```pseudo
IF layers.canvasBg AND localUnderlay.meta.map_id == payload.map_id:
    ctx.globalAlpha = 1.0;  ctx.imageSmoothingEnabled = false
    ctx.drawImage(img, -offset[0], -offset[1], size[0], size[1])
ELSE:                                   # 降级：miniMap 缩略像素图
    ctx.globalAlpha = 0.65
    ctx.drawImage(minimap_img, -centerX, -centerY, width, height)
```

两道防串图：`setLocalUnderlay()` 用 `_underlayRev` 自增丢弃迟到解码回调，并校验 `meta.map_id === payload.map_id`；
`load_existing()`（`local_clean_render.py:138`）另校验 meta 归属、`offset/size` 长度与 `scale==1.0`，
不符即 `need_generate=true`（宁可不显示，也不能把别的图的拼图贴上来）。
偏好文件 `render_local_clean.pref.json` 记 `{map_id, enabled}`，默认 `true`：产物存在即重启自动套用。

---

## 7. 端到端伪代码（串起四个阶段）

```pseudo
PROCEDURE restore_original_map(map_id):
    # ---- 0. 定位客户端 ----
    game_dir = config["game_dir"] OR sniff_client_dir() OR user_input()
    aa_dir   = resolve_bundle_dir(game_dir)              # 必须含 *.bundle
    assert   aa_dir != None

    # ---- 1. 提取：按 container 名，不按 bundle 文件名 ----
    wzjs   = harvest(aa_dir, [map_id], need=("json","sheet"))
    tree   = WzTree(wzjs[map_id].json);  assert tree.check_containers().bad == []
    canvas = crop_canvas_png(wzjs[map_id])               # 墨迹 +2px 定则
    atlas  = AtlasStore(aa_dir)                          # spritesheet_fa1998…bundle

    # ---- 2. 物理骨架（可单独执行，CAD「比对与标定报告」）----
    local_sk = build_skeleton(map_id, tree, strings=load_map_strings(aa_dir),
                              canvas_b64=base64(canvas))
    report   = diff_skeleton_struct(local_sk, read(skeleton.json))
    IF user_accepts(report):
        fuse_local_skeleton(map_id, local_sk)            # miniMap 同源成对 + .bak 备份

    # ---- 3. 视觉拼图 ----
    items    = collect(tree, atlas)                      # back / tile(layer 0..7) / obj，带 order
    fh_pts   = flatten_foothold_endpoints(read(skeleton.json))
    image, size, offset, box = composite(items, fh_pts, "clean", pad=60)

    write("assets/maps/<id>/render_local_clean.png", image)
    write("assets/maps/<id>/render_local_clean.json",
          {map_id, size, offset, world_box: box, scale: 1.0,
           convention: {atlas_rect_y:"bottomup", pivot:"unity"},
           source: {primitives: count(items), footholds: len(fh_pts)/2},
           missing_sprites: atlas.miss})

    # ---- 4. CAD 展示 ----
    payload = {data_url: "data:image/png;base64,"+b64(image), size, offset, map_id}
    cad.setLocalUnderlay(payload)                        # 1:1 drawImage + 双防串图

    # ---- 5. 自检 ----
    assert meta.scale == 1.0
    assert world_box.min + offset == (60, 60)
    assert meta.missing_sprites == []
    assert overlay(footholds).目视贴合平台上表面
```

---

## 8. 可执行命令与 CAD 操作

```bash
# 链路 A：单图装配 skeleton（先用 --probe 核对布局，再 --build --write 落盘）
python tools/wzjs_to_skeleton.py --id 101040003 --probe
python tools/wzjs_to_skeleton.py --id 101040003 --build --write
python tools/wzjs_to_skeleton.py --backfill 101040003 --write        # 只回填 miniMap.canvas
python tools/wzjs_to_skeleton.py --id 101040003 --canvas --out-dir .scratch/

# 链路 B：拼 1:1 原版地图（须用装有 UnityPy 的解释器）
python tools/map_render_local.py --map 101040003 --mode clean
python tools/map_render_local.py --map 101040003 --mode all --force   # clean + full 都出
python tools/map_render_local.py --map 101040003 --mode clean --force --json  # GUI 用的单行 JSON
```

| CAD 操作 | 后端入口 | 作用 |
| :--- | :--- | :--- |
| `[🔍 探测]` / `[保存]` 客户端目录 | `getClientStatus` / `sniffClientDir` / `setClientDir` | 定位并记忆 `game_dir` |
| `[☁️ 拉取]` | `map_fetcher.fetch_map_data` | 在线 API 兜底骨架 + `render.png` |
| `[⚖️ 比对与标定报告]` | `calibrateMap` → `audit_map_with_local` | 内存萃取本地真值、生成 6 模块差异矩阵 |
| `[⭐ 采纳本地真值]` / `[⚡ 一键采纳]` | `applyLocalGroundTruth` → `fuse_local_skeleton` | 融合落盘，顺带批量萃取本地怪物切片 |
| `[生成原始底图]` | `localRenderBridge.generate` | 触发链路 B；`Ctrl/Shift+点击` 强制重渲染；再点还原缩略图 |
| `[一键全量/批量萃取]` | `batchExtractMaps` | 后台 `Popen`（**当前受 CLI 拦截，见 §10**） |

---

## 9. 实测数据与产物清单

`101040003`（Perion / dryRock）实跑结果（`assets/maps/101040003/render_local_clean.json`，2026-11-08）：

```
size      = [2491, 1187]              offset = [1475.0, 643.0]
world_box = [-1415, -583, 955, 484]   scale  = 1.0
图元       = 365（back 20 / tile 276 / obj 69），drawn=345，missing_sprites=[]
footholds = 156 条                wzjs_paths = 4285
对齐核验   = 156 条红色 foothold 贴合各层岩石平台上表面，3 条梯绳落在梯子图形上，无系统性偏移
端到端     = 子进程真实拼图 43s，8 张地图已有 clean 产物
```

`assets/maps/<id>/` 下的合法文件：

| 文件 | 生成者 | 说明 |
| :--- | :--- | :--- |
| `skeleton.json` / `.bak` | 融合 / 在线抓取 | 权威骨架 + 覆盖前备份 |
| `render.png` | 在线 API | 外部高清图（非 1:1，仅参考） |
| `render_local_clean.png` / `.json` | `map_render_local.py` | **原版 1:1 拼图 + 坐标契约** |
| `render_local_full.png` | `--mode all\|full` | 叠加全部视差层（静态全图会有缝） |
| `render_local_clean.pref.json` | GUI | 该图是否自动套用原图 |
| `ladders/*.png` | `local_ladder_extractor.py` | 梯绳真值切片 |

---

## 10. 坐标契约、红线与已知偏差

### 10.1 必须遵守

- **红线 4**：`UnityPy` 与二进制反序列化只在 `tools/` 的离线子进程；运行时只读 `skeleton.json` / PNG。
- **红线 1/2**：绝对世界坐标唯小地图解算为 Ground Truth；拼出来的 PNG 只是**参考显示层**，
  不参与寻路、模板匹配、任何判定，严禁反矫正世界坐标。
- **红线 6/7/8**：原始设计文档只读；真机验收为唯一交付标准；产物统一落 `assets/maps/`、
  `traces/`、`outputs/`，临时探针进 `.scratch/`。
- `miniMap.canvas` 用裸 Base64、真实物理像素尺寸，严禁用 `width / magnification` 反推。
- `portals` 全量保留（含 type 0 出生点）；`footholds` 严禁人工编辑。

### 10.2 文档 ↔ 实现偏差（写方案时不要照抄旧文档）

1. **`diff_report.json` 未落盘**：设计文档 04 §3.3.6 与 UI 文档提到它，实际 `fuse_local_skeleton()` 只返回内存诊断 dict，报告经 `calibrationFinished` 信号回传 GUI。全库检索无此文件。
2. **「一键全量萃取」当前不可用**：`cad_bridge.py:306` 拼的命令是 `--build --all --write`，而 CLI `main()` 明确拦截「`--build` 需 `--id`（`--all` 会尝试全量 1.4 万 id，暂不开放）」并 `return 2`。
3. **「无损保留既有 Canvas」措辞已过时**：2026-10-29 事故后改为 miniMap **同源成对**（`local` / `inherited` / `无底图` 三态），`cad_bridge._canvasStatusText()` 注释明确禁再写「无损保留」。
4. **章节号已重排**：`wzjs_to_skeleton.py` 注释引用「04 号文档 §8.1/§8.4/§8.5」，现行设计文档已重组为 §3.3.x。
5. **`config.json` 优先但不存在**：GUI 实际走 `map_calibrator.get_client_status()`，与 `wzjs_to_skeleton.resolve_client_source()` 是两套并行实现。
6. **UI 文档 04 §4.1 缺「原始 Clean 底图」图层**：`cad_local_clean.js` 的按钮与产物已实现，文档尚未覆盖。
7. 两套 `.asset` 布局不要混：`map_render_local.py` 用游标推进的 `count@浮动位置`，`bundle_sprite_reader.py` 用固定 `count@104`（仅怪物）；`local_ladder_extractor.py` 的矩形不翻 y。

### 10.3 拼图本身的已知限制（POC 结论，不影响「拼出来了」）

- 视差层（`back.type/rx/ry/cx/cy`）是相对镜头滚动的，**静态单图无法 1:1 表达**；`full` 版留少量矩形边界，故 CAD 只接 `clean` 版。
- 只取动画第 0 帧；NPC / 怪物 / 技能特效 / 天气 / 光照 / HUD 一律未拼（避免污染背景）。
- 拼出的是**干净背景，不是真机帧**，直接拿它标定视觉门限会偏乐观。
- `clean` 产物被复用前必须校验 `meta.map_id`；从别的地图目录复制过来的 PNG 会造成串图。

### 10.4 最小自检清单

```
[ ] aa_dir 含 *.bundle，且能按 container 名命中 <id>.wzjson / <id>_0.png
[ ] WzTree.check_containers() 无 bad 记录
[ ] meta.scale == 1.0 且 world_box.min + offset == (pad, pad) = (60,60)
[ ] meta.missing_sprites 为空；source.primitives 与 WZJS 图层记录数一致
[ ] foothold 叠加目视贴合平台上表面；梯绳落在梯子图形上
[ ] CAD 中 map_id 一致、drawImage 用 -offset 定位、imageSmoothingEnabled=false
[ ] skeleton.json.bak 已生成；canvas_source ∈ {local, inherited, none} 且未混搭
[ ] 运行时主进程无 UnityPy import；产物只落规范目录
```
