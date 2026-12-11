"""A tiny morphology with spines, in the layout of the H5 files the pack is built from."""

import json
import math
from dataclasses import dataclass
from pathlib import Path

import h5py
import numpy as np

from app.core.spiny_morphology_pack.build import HEADER
from app.core.spiny_morphology_pack.source import EDGE_COLUMNS

NEURON = "123"

# A soma section of three points, then a section along +x from the soma to x = 20, then its child
# along +y to y = 20
POINTS = np.array(
    [
        [0, 0, 0, 10],
        [1, 0, 0, 10],
        [0, 1, 0, 10],
        [0, 0, 0, 2],
        [10, 0, 0, 2],
        [20, 0, 0, 2],
        [20, 0, 0, 1],
        [20, 10, 0, 1],
        [20, 20, 0, 1],
    ],
    dtype=np.float32,
)
STRUCTURE = np.array([[0, 1, -1], [3, 3, 0], [6, 3, 1]], dtype=np.int32)

# Faces of a box, -y first and +y last: a corner and the two edges from it
_FACES = [
    ((0, 0, 0), (1, 0, 0), (0, 0, 1)),
    ((0, 0, 0), (0, 0, 1), (0, 1, 0)),
    ((1, 0, 0), (0, 1, 0), (0, 0, 1)),
    ((0, 0, 0), (0, 1, 0), (1, 0, 0)),
    ((0, 0, 1), (1, 0, 0), (0, 1, 0)),
    ((0, 1, 0), (0, 0, 1), (1, 0, 0)),
]


def box(size: tuple[float, float, float], n: int) -> tuple[np.ndarray, np.ndarray]:
    """A closed box of `size`, x and z centred on 0 and y from 0, each face cut in n × n squares.
    Its triangles go face by face, 2 n² each, in the order of _FACES.
    """
    points: dict[tuple, int] = {}
    triangles = []

    def vertex(p) -> int:
        key = tuple(round(float(c), 9) for c in p)
        return points.setdefault(key, len(points))

    scale = np.array(size)
    shift = np.array([-size[0] / 2, 0, -size[2] / 2])
    for origin, u, v in _FACES:
        o, u, v = np.array(origin, float), np.array(u, float), np.array(v, float)
        for i in range(n):
            for j in range(n):
                corners = [
                    vertex((o + (u * a + v * b) / n) * scale + shift)
                    for a, b in [(i, j), (i + 1, j), (i + 1, j + 1), (i, j + 1)]
                ]
                triangles += [corners[:3], [corners[0], corners[2], corners[3]]]
    return np.array(list(points), dtype=np.float32), np.array(triangles, dtype=np.uint32)


BOX_SIZE = (0.5, 1.0, 0.5)
BOX_CUTS = 6
SMALL_BOX_SIZE = (0.2, 0.4, 0.3)


def quaternion_z(angle: float) -> list[float]:
    return [0, 0, math.sin(angle / 2), math.cos(angle / 2)]


@dataclass
class Spine:
    vertices: np.ndarray
    triangles: np.ndarray
    split: list[int]
    section: int
    segment: int
    offset: float
    surface: tuple[float, float, float]
    rotation: list[float]
    type: str


def spines() -> list[Spine]:
    """A box with a split, its neck its -y face; a smaller box turned by 90° about z; and a spine
    whose vertices are all one point, which Draco can't encode.
    """
    vertices, triangles = box(BOX_SIZE, BOX_CUTS)
    neck = 2 * BOX_CUTS**2
    small_vertices, small_triangles = box(SMALL_BOX_SIZE, 2)
    return [
        Spine(
            vertices,
            triangles,
            [0, neck, len(triangles)],
            section=2,
            segment=1,
            offset=2.5,
            surface=(20, 12.5, 0),
            rotation=[0, 0, 0, 1],
            type="thin",
        ),
        Spine(
            small_vertices,
            small_triangles,
            [],
            section=1,
            segment=0,
            offset=3,
            surface=(3, 0, 0),
            rotation=quaternion_z(math.pi / 2),
            type="mushroom",
        ),
        Spine(
            np.zeros((4, 3), dtype=np.float32),
            np.array([[0, 1, 2], [1, 2, 3], [0, 2, 3]], dtype=np.uint32),
            [],
            section=1,
            segment=1,
            offset=1,
            surface=(11, 0, 0),
            rotation=[0, 0, 0, 1],
            type="thin",
        ),
    ]


def octahedron() -> tuple[np.ndarray, np.ndarray]:
    vertices = np.array(
        [[1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1], [0, 0, -1]], dtype=np.float32
    )
    triangles = np.array(
        [[0, 2, 4], [2, 1, 4], [1, 3, 4], [3, 0, 4], [2, 0, 5], [1, 2, 5], [3, 1, 5], [0, 3, 5]],
        dtype=np.uint32,
    )
    return vertices, triangles


def datasets(of: list[Spine] | None = None) -> dict[str, np.ndarray]:
    """The file's datasets by path."""
    of = spines() if of is None else of
    soma_vertices, soma_triangles = octahedron()
    vertex_offsets = np.cumsum([0] + [len(s.vertices) for s in of])
    triangle_offsets = np.cumsum([0] + [len(s.triangles) for s in of])
    split_offsets = np.cumsum([0] + [len(s.split) for s in of])

    edges: dict[str, list[float]] = {column: [] for column in EDGE_COLUMNS}
    for s in of:
        values = {
            **{f"afferent_surface_{c}": s.surface[i] for i, c in enumerate("xyz")},
            **{f"afferent_center_{c}": s.surface[i] for i, c in enumerate("xyz")},
            **{f"spine_rotation_{c}": s.rotation[i] for i, c in enumerate("xyzw")},
            **{f"spine_orientation_vector_{c}": [0, 1, 0][i] for i, c in enumerate("xyz")},
            "spine_length": 1.0,
            "afferent_section_id": s.section,
            "afferent_segment_id": s.segment,
            "afferent_segment_offset": s.offset,
            "afferent_section_pos": 0.5,
        }
        for column in EDGE_COLUMNS:
            edges[column].append(values[column])

    found = {
        f"morphology/{NEURON}/points": POINTS,
        f"morphology/{NEURON}/structure": STRUCTURE,
        f"soma/meshes/{NEURON}/vertices": soma_vertices,
        f"soma/meshes/{NEURON}/triangles": soma_triangles,
        f"spines/meshes/{NEURON}/vertices": np.concatenate([s.vertices for s in of]),
        f"spines/meshes/{NEURON}/triangles": np.concatenate([s.triangles for s in of]),
        f"spines/meshes/{NEURON}/offsets": np.stack(
            [vertex_offsets, triangle_offsets, split_offsets], axis=1
        ),
        f"spines/meshes/{NEURON}/head_neck_values": np.array(
            [v for s in of for v in s.split], dtype=np.int64
        ),
        f"edges/{NEURON}/spine_type": np.array([s.type.encode() for s in of]),
    }
    for column, values in edges.items():
        found[f"edges/{NEURON}/{column}"] = np.array(values, dtype=np.float64)
    return found


def write_h5(path: Path, found: dict[str, np.ndarray]) -> Path:
    with h5py.File(path, "w") as f:
        for name, values in found.items():
            f.create_dataset(name, data=values)
    return path


@dataclass
class Pack:
    magic: bytes
    version: int
    reserved: int
    index: dict
    # Where the sections start in the file
    body: int
    data: bytes

    def section(self, name: str) -> bytes:
        entry = next(s for s in self.index["sections"] if s["name"] == name)
        start = self.body + entry["offset"]
        return self.data[start : start + entry["length"]]

    def array(self, name: str, dtype) -> np.ndarray:
        return np.frombuffer(self.section(name), dtype=dtype)


def read_pack(data: bytes) -> Pack:
    magic, version, reserved, length = HEADER.unpack_from(data)
    index = json.loads(data[HEADER.size : HEADER.size + length])
    return Pack(magic, version, reserved, index, HEADER.size + length, data)
