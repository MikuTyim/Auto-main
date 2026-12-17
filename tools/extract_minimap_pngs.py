#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从**本地客户端**只读提取小地图原图：``map_data/minimaps/<mapId>.png``。

本地 Unity 客户端把每张地图的小地图存在 ``Map/Map/<id>.asset``（切片表）和
``Map/Map/<id>_0.png``（图集页）里，其中名为 ``miniMap/canvas`` 的切片按
1:1 像素裁出来就是游戏里小地图面板显示的原图（masked-NCC 判图依赖这份原图）。

用法::

    # 看看本地地图库还缺哪些小地图原图（不需要客户端/UnityPy）
    python -m tools.extract_minimap_pngs --list-missing

    # 从客户端提取全部缺失的小地图原图到 map_data/minimaps/
    python -m tools.extract_minimap_pngs --client "D:\\Maplestory Classic"

    # 只提取指定几张，或全部（含地图库里没有的）
    python -m tools.extract_minimap_pngs --client "D:\\Maplestory Classic" --ids 100000000,103000201
    python -m tools.extract_minimap_pngs --client "D:\\Maplestory Classic" --all

依赖：``pip install UnityPy Pillow``（仅提取时用；运行时识别只读 PNG）。
不写游戏目录、不改任何游戏文件；输出只落到本仓库 ``map_data/minimaps``。

解析 asset 切片表 / 裁切逻辑参考了 MIT 许可的 MSBot-CN 公共解包工具
（``tools/extract_maps_public.py``），这里只保留小地图所需的最小实现。
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import re
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RE_ASSET = re.compile(r"^(\d+)\.asset$")
RE_PAGE = re.compile(r"^(\d+)_(\d+)\.png$")

BUNDLE_PRIORITY = ("spritesheet_", "spriteset_", "atlas_")
DEFAULT_MAPS_DIR = ROOT / "map_data" / "maps"
DEFAULT_OUT_DIR = ROOT / "map_data" / "minimaps"

#: 候选 .bundle 目录（相对游戏根目录，按优先级）
_BUNDLE_LAYOUTS = (
    os.path.join("StreamingAssets", "aa", "w"),
    os.path.join("StreamingAssets", "aa"),
    os.path.join("Maplestory_Classic_Data", "StreamingAssets", "aa", "w"),
    os.path.join("Maplestory_Classic_Data", "StreamingAssets", "aa"),
    os.path.join("aa", "w"),
    os.path.join("aa"),
    os.path.join("w"),
)


# ---------------------------------------------------------------------------
# 纯函数：asset 切片表解析 / 裁切（可离线单测）
# ---------------------------------------------------------------------------
def parse_asset_sprites(raw: bytes):
    """解析 ``Map/Map/<id>.asset`` 切片表。

    布局（游标推进，不写死固定偏移）::

        0..27        固定头
        28           <I name_len><name><align4>
                     <I path_len><path><align4>
                     <I page_count> × (<I 32><32B hash><8B>)
                     <I sprite_count>
                     × sprite_count: <I name_len><name><align4> + <i6f>
                                     = page_idx, rect(x,y,w,h), pivot(px,py)

    返回 ``(name, path, page_count, sprites)``；``sprites`` 是
    ``[(name, (page_idx, x, y, w, h, pivot_x, pivot_y)), ...]``。
    结构对不上抛 ``ValueError``。
    """
    if len(raw) < 36:
        raise ValueError("asset 太短，放不下固定头")
    name_len = struct.unpack_from("<i", raw, 28)[0]
    if not (0 <= name_len <= 512):
        raise ValueError("asset 名称长度异常：%r" % (name_len,))
    end = 32 + ((name_len + 3) // 4) * 4
    if end > len(raw):
        raise ValueError("asset 名称越界")
    name = raw[32:32 + name_len].decode("utf-8", "replace")
    p = end
    if p + 4 > len(raw):
        raise ValueError("asset 缺少 path 长度")
    path_len = struct.unpack_from("<i", raw, p)[0]
    if not (0 <= path_len <= 1024) or p + 4 + path_len > len(raw):
        raise ValueError("asset path 长度异常：%r" % (path_len,))
    path = raw[p + 4:p + 4 + path_len].decode("utf-8", "replace")
    p += 4 + ((path_len + 3) // 4) * 4
    if p + 8 > len(raw):
        raise ValueError("asset 缺少 page_count/sprite_count")
    page_count = struct.unpack_from("<i", raw, p)[0]
    if not (0 <= page_count <= 4096):
        raise ValueError("asset page_count 异常：%r" % (page_count,))
    p += 4 + page_count * 44
    if p + 4 > len(raw):
        raise ValueError("asset 缺少 sprite_count")
    sprite_count = struct.unpack_from("<i", raw, p)[0]
    if not (0 <= sprite_count <= 100000):
        raise ValueError("asset sprite_count 异常：%r" % (sprite_count,))
    p += 4
    sprites = []
    for index in range(sprite_count):
        if p + 4 > len(raw):
            raise ValueError("asset 第 %d 条切片越界（共 %d 条）"
                             % (index, sprite_count))
        nlen = struct.unpack_from("<i", raw, p)[0]
        if not (0 <= nlen <= 512) or p + 4 + nlen > len(raw):
            raise ValueError("asset 第 %d 条切片名长度异常：%r"
                             % (index, nlen))
        sname = raw[p + 4:p + 4 + nlen].decode("utf-8", "replace")
        p += 4 + ((nlen + 3) // 4) * 4
        if p + 28 > len(raw):
            raise ValueError("asset 第 %d 条切片数据越界" % index)
        vals = struct.unpack_from("<i6f", raw, p)
        p += 28
        sprites.append((sname, vals))
    return name, path, page_count, sprites


def crop_asset_sprite(page_img, vals):
    """按 ``<I6f>``（page_idx, x, y, w, h, pivot）裁一张切片。

    Unity 的 rect.y 以**页底**为原点：``top = page_h - (y + h)``。
    """
    _page_idx, x, y, w, h, _px, _py = vals
    x, y, w, h = int(x), int(y), int(w), int(h)
    pw, ph = page_img.size
    if w <= 0 or h <= 0:
        raise ValueError("切片宽高非法：%dx%d" % (w, h))
    if x < 0 or y < 0 or x + w > pw or y + h > ph:
        raise ValueError("切片矩形越界：(%d,%d,%d,%d) vs 页 %dx%d"
                         % (x, y, w, h, pw, ph))
    return page_img.crop((x, ph - (y + h), x + w, ph - y))


def _crop_by_alpha(page_img, canvas_size=None):
    """asset 缺失/解析失败时的兜底：按 Alpha 墨迹包围盒裁切。"""
    bb = page_img.getchannel("A").getbbox()
    if bb is None:
        raise ValueError("图集页整张全透明")
    if canvas_size:
        cw, ch = int(canvas_size[0]), int(canvas_size[1])
        pw, ph = page_img.size
        if 0 < cw <= pw and 0 < ch <= ph:
            left = max(0, min(pw - cw, bb[2] - cw + 2))
            top = max(0, min(ph - ch, bb[3] - ch + 2))
            return page_img.crop((left, top, left + cw, top + ch))
    return page_img.crop(bb)


def extract_minimap(asset_raw, page_img, canvas_size=None, how=""):
    """从 asset 原始字节 + 图集页（PIL RGBA）裁出小地图画布。

    返回 ``(PIL.Image, 说明)``；asset 不可用时退回 Alpha 墨迹兜底。
    """
    if asset_raw:
        try:
            name, path, _pc, sprites = parse_asset_sprites(asset_raw)
            picked = None
            for entry in sprites:
                if str(entry[0]).replace("\\", "/").lower() == "minimap/canvas":
                    picked = entry
                    break
            if picked is None and sprites:
                picked = max(sprites, key=lambda it: int(it[1][3]) * int(it[1][4]))
            if picked is not None:
                _page_idx, x, y, w, h, _px, _py = picked[1]
                crop = crop_asset_sprite(page_img, picked[1])
                return crop, (
                    "%sasset 切片 %r rect=(%d,%d,%d,%d)"
                    % (how, picked[0], int(x), int(y), int(w), int(h)))
        except Exception as exc:                                 # noqa: BLE001
            print("  ! 小地图 .asset 解析失败，退回 Alpha 包围盒：%s: %s"
                  % (type(exc).__name__, exc))
    crop = _crop_by_alpha(page_img, canvas_size)
    return crop, f"{how}Alpha 包围盒兜底 canvas={canvas_size or '-'}"


# ---------------------------------------------------------------------------
# 地图库扫描 / 目录解析
# ---------------------------------------------------------------------------
def _map_id_from_json(path: Path) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:                                            # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("mapId")
    if value is None:
        value = path.stem
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return None


def map_library_ids(maps_dir=None) -> list[str]:
    """本地地图库里所有 mapId（升序字符串）。"""
    directory = Path(maps_dir) if maps_dir else DEFAULT_MAPS_DIR
    if not directory.is_dir():
        return []
    ids: list[str] = []
    for path in sorted(directory.glob("*.json")):
        map_id = _map_id_from_json(path)
        if map_id:
            ids.append(map_id)
    return ids


def missing_minimap_ids(maps_dir=None, out_dir=None) -> list[str]:
    """本地地图库里存在、但 ``out_dir`` 还没有 ``<mapId>.png`` 的 mapId。"""
    out = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
    return [map_id for map_id in map_library_ids(maps_dir)
            if not (out / f"{map_id}.png").is_file()]


def existing_minimap_ids(out_dir=None) -> list[str]:
    out = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
    if not out.is_dir():
        return []
    return sorted(path.stem for path in out.glob("*.png")
                  if path.stem.isdigit())


def _has_bundles(directory: str) -> bool:
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.is_file() and entry.name.endswith(".bundle"):
                    return True
    except Exception:                                            # noqa: BLE001
        pass
    return False


def _bundle_score(directory: str) -> int:
    low = directory.lower().replace("/", "\\")
    score = 0
    if "streamingassets" in low:
        score -= 2
    if low.endswith("\\aa\\w") or low.endswith("\\aa"):
        score -= 2
    elif "\\aa\\" in low:
        score -= 1
    return score


def resolve_bundle_dir(root: str):
    """把用户给的客户端目录解析成真正放 ``.bundle`` 的目录。"""
    if not root:
        return None, "没有提供客户端目录"
    root = os.path.abspath(str(root).strip().strip('"'))
    if not os.path.isdir(root):
        return None, f"目录不存在：{root}"
    if _has_bundles(root):
        return root, "该目录本身就有 .bundle"
    for rel in _BUNDLE_LAYOUTS:
        candidate = os.path.join(root, rel)
        if os.path.isdir(candidate) and _has_bundles(candidate):
            return candidate, f"按常见布局找到：{rel}"
    # 有界广度搜索兜底
    skip = {"windows", "program files", "program files (x86)", "programdata",
            "$recycle.bin", "system volume information", "node_modules",
            ".git", "windows.old", "perflogs", "msocache", "recovery",
            "__pycache__"}
    best, visited, queue = None, 0, [(root, 0)]
    while queue and visited < 30000:
        directory, depth = queue.pop(0)
        visited += 1
        if _has_bundles(directory):
            score = _bundle_score(directory)
            if best is None or score < best[0]:
                best = (score, directory)
            continue
        if depth >= 6:
            continue
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if not entry.is_dir():
                        continue
                    name = entry.name
                    if name.startswith((".", "$")) or name.lower() in skip:
                        continue
                    queue.append((entry.path, depth + 1))
        except Exception:                                        # noqa: BLE001
            pass
    if best:
        return best[1], f"搜索子目录找到（探访 {visited} 个目录）"
    return None, "在这个目录里没找到含 .bundle 的地方"


def list_bundles(aa_dir: str) -> list[str]:
    out: list[str] = []
    for dirpath, _dirs, files in os.walk(aa_dir):
        for name in files:
            if name.endswith(".bundle"):
                out.append(os.path.join(dirpath, name))

    def priority(path: str) -> int:
        base = os.path.basename(path)
        for idx, prefix in enumerate(BUNDLE_PRIORITY):
            if base.startswith(prefix):
                return idx
        return len(BUNDLE_PRIORITY)

    out.sort(key=lambda p: (priority(p), os.path.basename(p)))
    return out


def _load_bundle(path: str, log):
    """读一只 bundle；内存紧张时释放重试一次。"""
    from UnityPy import load as unity_load
    err = None
    for attempt in (1, 2):
        try:
            return unity_load(path), None
        except MemoryError as exc:
            err = exc
            gc.collect()
            if attempt == 1:
                log("  ! %s 第一次读不进（内存紧张），重试一次…"
                    % os.path.basename(path))
                continue
        except Exception as exc:                                # noqa: BLE001
            return None, exc
    return None, err


def _page_image(obj):
    try:
        image = obj.read().image
    except Exception:                                            # noqa: BLE001
        return None
    if image is None:
        return None
    return image.convert("RGBA")


def _canvas_size_for(map_id: str, maps_dir: Path):
    """从地图库 JSON 的 miniMap 元数据取画布宽高（兜底裁切用）。"""
    path = maps_dir / f"{map_id}.json"
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        mini = data.get("miniMap") or {}
        width = int(mini.get("canvasWidth") or 0)
        height = int(mini.get("canvasHeight") or 0)
        if width > 0 and height > 0:
            return (width, height)
    except Exception:                                            # noqa: BLE001
        pass
    return None


# ---------------------------------------------------------------------------
# 提取主流程
# ---------------------------------------------------------------------------
def do_extract(client_dir, out_dir=None, maps_dir=None, ids=None,
               all_maps=False, dry_run=False, log=print) -> dict:
    out_path = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
    maps_path = Path(maps_dir) if maps_dir else DEFAULT_MAPS_DIR
    if ids:
        wanted = {str(int(x)) for x in ids}
    elif all_maps:
        wanted = None
    else:
        wanted = set(missing_minimap_ids(maps_path, out_path))
    log("输出目录：%s" % out_path)
    log("目标：%s" % ("全部 mapId" if wanted is None
                     else "%d 张（缺失/指定）" % len(wanted)))
    if wanted is not None and not wanted:
        log("没有需要提取的小地图（本地库已有全部 PNG）。")
        return {"png": 0, "fail": 0, "skipped": 0, "wanted": 0}

    aa_dir, why = resolve_bundle_dir(client_dir)
    if not aa_dir:
        log("×× %s" % why)
        return {"png": 0, "fail": 1, "error": why, "wanted": (
            0 if wanted is None else len(wanted))}
    log("资源包目录：%s（%s）" % (aa_dir, why))
    if dry_run:
        bundles = list_bundles(aa_dir)
        log("[dry-run] 找到 %d 个 .bundle，未实际解包" % len(bundles))
        return {"png": 0, "fail": 0, "dry_run": True, "bundles": len(bundles),
                "wanted": 0 if wanted is None else len(wanted)}

    try:
        import UnityPy  # noqa: F401
    except Exception as exc:                                     # noqa: BLE001
        log("×× 未安装 UnityPy（%s），无法解包客户端 bundle。" % exc)
        log("   请先执行：pip install UnityPy Pillow")
        return {"png": 0, "fail": 1, "error": "UnityPy missing",
                "wanted": 0 if wanted is None else len(wanted)}
    try:
        from PIL import Image  # noqa: F401
    except Exception as exc:                                     # noqa: BLE001
        log("×× 未安装 Pillow（%s）。请先执行：pip install UnityPy Pillow"
            % exc)
        return {"png": 0, "fail": 1, "error": "Pillow missing",
                "wanted": 0 if wanted is None else len(wanted)}

    out_path.mkdir(parents=True, exist_ok=True)
    bundles = list_bundles(aa_dir)
    if not bundles:
        log("×× %s 下没有找到任何 .bundle" % aa_dir)
        return {"png": 0, "fail": 1, "error": "no bundles",
                "wanted": 0 if wanted is None else len(wanted)}
    log("共 %d 个 .bundle，开始扫描贴图包…" % len(bundles))
    stat = {"png": 0, "fail": 0, "wanted": 0 if wanted is None else len(wanted)}
    done_ids: set[str] = set()
    failed: dict[str, str] = {}
    found_any_page = False
    t_start = time.time()
    for index, path in enumerate(bundles, 1):
        if wanted is not None and wanted.issubset(done_ids | set(failed)):
            break
        env, err = _load_bundle(path, log)
        if env is None:
            log("  [跳过] %s：%s: %s" % (os.path.basename(path),
                                          type(err).__name__, err))
            continue
        assets: dict[str, object] = {}
        pages: dict[str, dict[int, object]] = {}
        try:
            for obj in env.objects:
                container = (getattr(obj, "container", "") or "").replace(
                    "\\", "/")
                base = os.path.basename(container)
                ma = RE_ASSET.match(base)
                if ma and "/map/map/" in container.lower():
                    assets[ma.group(1)] = obj
                    continue
                mp = RE_PAGE.match(base)
                if mp:
                    pages.setdefault(mp.group(1), {})[int(mp.group(2))] = obj
        except Exception as exc:                                 # noqa: BLE001
            log("  [跳过] %s 列对象失败：%s: %s"
                % (os.path.basename(path), type(exc).__name__, exc))
            del env
            gc.collect()
            continue
        candidates = list(dict.fromkeys(list(assets) + list(pages)))
        for map_id in candidates:
            if wanted is not None and map_id not in wanted:
                continue
            if map_id in done_ids or map_id in failed:
                continue
            page_objs = pages.get(map_id) or {}
            if not page_objs:
                continue
            found_any_page = True
            try:
                page_img = _page_image(page_objs[min(page_objs)])
                if page_img is None:
                    raise ValueError("Texture2D 取图返回 None")
                asset_raw = None
                asset_obj = assets.get(map_id)
                if asset_obj is not None:
                    try:
                        asset_raw = asset_obj.get_raw_data()
                    except Exception:                            # noqa: BLE001
                        asset_raw = None
                crop, how = extract_minimap(
                    asset_raw, page_img,
                    canvas_size=_canvas_size_for(map_id, maps_path))
                target = out_path / f"{map_id}.png"
                crop.save(target, "PNG")
                done_ids.add(map_id)
                stat["png"] += 1
                log("  ✓ %s.png  %dx%d  %s"
                    % (map_id, crop.width, crop.height, how))
            except Exception as exc:                             # noqa: BLE001
                failed[map_id] = "%s: %s" % (type(exc).__name__, exc)
                stat["fail"] += 1
                log("  × %s 提取失败：%s" % (map_id, failed[map_id]))
        del env
        gc.collect()
        if index % 20 == 0 or index == len(bundles):
            log("  [%d/%d] 已提取 %d 张，失败 %d，%.1fs"
                % (index, len(bundles), stat["png"], stat["fail"],
                   time.time() - t_start))
    if wanted is not None:
        not_found = sorted(wanted - done_ids - set(failed))
        if not_found:
            log("  ! 客户端里没找到这些小地图：%s%s"
                % (",".join(not_found[:20]),
                   " …共 %d 张" % len(not_found) if len(not_found) > 20 else ""))
            log("    （部分地图本身没有小地图贴图，属正常）")
    if not found_any_page and stat["png"] == 0:
        log("  ! 没有扫描到 Map/Map/<id>_0.png 图集页；确认客户端版本/目录正确")
    log("完成：提取 %d 张，失败 %d 张，用时 %.1fs，输出 %s"
        % (stat["png"], stat["fail"], time.time() - t_start, out_path))
    return stat


def build_parser():
    parser = argparse.ArgumentParser(
        description="从本地客户端只读提取小地图原图到 map_data/minimaps/<mapId>.png")
    parser.add_argument("--client", default="",
                        help="游戏客户端目录（或直接是含 .bundle 的 aa/w 目录）")
    parser.add_argument("--out", default=None,
                        help="输出目录，默认 map_data/minimaps")
    parser.add_argument("--maps-dir", default=None,
                        help="地图库 JSON 目录，默认 map_data/maps")
    parser.add_argument("--ids", default="",
                        help="逗号分隔的 mapId 列表（只提这些）")
    parser.add_argument("--missing", action="store_true",
                        help="只提本地地图库缺 PNG 的 mapId（未指定 --ids/--all 时默认）")
    parser.add_argument("--all", action="store_true",
                        help="提取客户端里所有带小地图的地图（不限本地地图库）")
    parser.add_argument("--list-missing", action="store_true",
                        help="只列出缺失 PNG 的 mapId，不解包（无需 UnityPy）")
    parser.add_argument("--dry-run", action="store_true",
                        help="解析目录并统计 bundle 数，不解包不写文件")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.list_missing:
        missing = missing_minimap_ids(args.maps_dir, args.out)
        existing = existing_minimap_ids(args.out)
        print("本地地图库：%d 张；已有小地图 PNG：%d 张；缺失：%d 张"
              % (len(map_library_ids(args.maps_dir)), len(existing),
                 len(missing)))
        if missing:
            print("缺失 mapId：")
            for start in range(0, len(missing), 12):
                print("  " + " ".join(missing[start:start + 12]))
        return 0
    if not args.client:
        print("需要 --client <游戏客户端目录> 才能提取；"
              "或用 --list-missing 查看缺失清单。")
        return 2
    ids = [x.strip() for x in args.ids.split(",") if x.strip()] \
        if args.ids else None
    stat = do_extract(args.client, out_dir=args.out, maps_dir=args.maps_dir,
                      ids=ids, all_maps=args.all, dry_run=args.dry_run)
    return 0 if not stat.get("fail") else 1


if __name__ == "__main__":
    sys.exit(main())
