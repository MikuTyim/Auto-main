"""
多图拓扑目录管理（第七阶段）。

Auto-main 没有地图名 OCR，所以“识别当前在哪张图”这件事**不做**。地图名只是
拓扑索引键：

  · 启动时加载 cfg.MAP_TOPOLOGY_NAME 指向的拓扑（为空则用 MAP_TOPOLOGY /
    MAP_TOPOLOGY_PATH 的原有逻辑）；
  · 运行中用热键（默认 F5 重载、F6 切下一张）或外部信号切换索引；
  · 目录里每个 *.json 的文件名（stem）就是地图名。

目录不存在/为空 JSON 损坏都只记警告，不影响启动。
"""

from __future__ import annotations

import os

from . import config as cfg
from .map_topology import MapTopology, load_topology, parse_topology


class TopologyManager:
    """按地图名索引 topology 目录，提供加载/重载/轮换。"""

    def __init__(self, directory=None):
        self.directory = str(directory if directory is not None
                             else cfg.MAP_TOPOLOGY_DIR)
        self.index = {}            # 地图名 -> 文件路径
        self.current = ""
        self.errors = []
        self.scan()

    # ── 索引 ────────────────────────────────────────────────────────
    def scan(self):
        self.index = {}
        self.errors = []
        if not self.directory or not os.path.isdir(self.directory):
            return self.index
        try:
            names = sorted(os.listdir(self.directory))
        except Exception as e:                                   # noqa: BLE001
            self.errors.append(f"读取拓扑目录失败: {e}")
            return self.index
        for name in names:
            if not name.lower().endswith(".json"):
                continue
            stem = os.path.splitext(name)[0]
            self.index[stem] = os.path.join(self.directory, name)
        return self.index

    @property
    def names(self):
        return list(self.index.keys())

    def next_name(self):
        names = self.names
        if not names:
            return ""
        if self.current not in names:
            return names[0]
        return names[(names.index(self.current) + 1) % len(names)]

    # ── 加载 ────────────────────────────────────────────────────────
    def load(self, name):
        """按名字加载；名字为空返回 None。损坏 JSON 记错误并返回 None。"""
        name = str(name or "").strip()
        if not name:
            return None
        path = self.index.get(name)
        if path is None:
            # 允许直接传路径（方便 --topology 之类的用法）
            if os.path.isfile(name):
                path = name
            else:
                self.errors.append(f"拓扑目录里没有 {name!r}")
                return None
        topo = load_topology(path=path)
        if not topo.active:
            self.errors.append(f"{name}: {topo.error_text()}")
            return None
        self.current = name
        return topo

    def reload(self):
        """重新扫目录并重载当前地图；返回 (topology|None, message)。"""
        previous = self.current
        self.scan()
        if previous and previous in self.index:
            topo = self.load(previous)
            return topo, (f"重载 {previous}" if topo else f"{previous} 重载失败")
        if self.names:
            topo = self.load(self.names[0])
            return topo, f"原拓扑已消失，改载 {self.names[0]}"
        return None, "拓扑目录为空或不存在"

    def switch_next(self):
        name = self.next_name()
        if not name:
            return None, "没有可切换的拓扑"
        topo = self.load(name)
        return topo, (f"切换到 {name}" if topo else f"{name} 加载失败")


def topology_from_dict(data, source="inline"):
    """测试/外部信号用：直接从 dict 造拓扑。"""
    return parse_topology(data, source=source)


__all__ = ["TopologyManager", "MapTopology", "topology_from_dict"]
