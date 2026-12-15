"""A morphology with spines' pack, built from its H5.

The format is specified in docs/format.md beside this module.
"""

import json
import math
import struct
from dataclasses import dataclass, replace
from pathlib import Path

import DracoPy
import numpy as np

from app.core.spiny_morphology_pack.simplify import simplify
from app.core.spiny_morphology_pack.source import SOMA_TYPE, Repaired, Source, read_source
from app.domains.cell_morphology.spiny_morphology_pack import SPINY_MORPHOLOGY_PACK_VERSION

MAGIC = b"SMPK"
HEADER = struct.Struct("<4sHHI")

# The simplified spines: no corner moves more than 1 nm off the surface, and the normals of the
# full mesh are kept with this weight, so that domed caps keep their shading
VIEW_ERROR_UM = 0.001
NORMAL_WEIGHT = 0.05
NORMAL_BITS = 8
# A spine simplified to fewer triangles keeps its full mesh
MIN_TRIANGLES = 12
SOMA_ERROR_UM = 0.002
# Positions are quantized to steps of at most this
STEP_UM = 0.001
DRACO_LEVEL = 5

CODEC_DRACO = 0
CODEC_RAW = 1


FIELDS = (
    "x", "y", "z", "qx", "qy", "qz", "qw", "ax", "ay", "az", "length", "section", "sectionPos",
    "type", "arbor", "area", "diagonal", "headLength", "neckLength", "pathToSoma", "tx", "ty", "tz",
    "cx", "cy", "cz", "radius", "centerX", "centerY", "centerZ", "fullTriangles",
)  # fmt: skip
COLUMN = {name: i for i, name in enumerate(FIELDS)}


@dataclass(frozen=True)
class Pack:
    data: bytes
    # The byte ranges of the pack's parts, end excluded, by name
    parts: dict[str, list[int]]
    # What the file was read around, for the log
    repairs: tuple[Repaired, ...] = ()


@dataclass
class Encoded:
    """Meshes one after another, with where each starts and how it is stored."""

    blob: bytearray
    offsets: list[int]
    codecs: list[int]
    triangles: int = 0

    @classmethod
    def empty(cls) -> "Encoded":
        return cls(bytearray(), [0], [])

    def add(self, data: bytes, codec: int, triangles: int) -> None:
        self.blob += data
        self.offsets.append(len(self.blob))
        self.codecs.append(codec)
        self.triangles += triangles


def _bits(positions: np.ndarray) -> int:
    """The quantization bits that keep every step within STEP_UM over the widest extent."""
    extent = float(np.max(positions.max(axis=0) - positions.min(axis=0))) if len(positions) else 0
    return min(30, max(1, math.ceil(math.log2(extent / STEP_UM + 1))))


def _raw(positions: np.ndarray, triangles: np.ndarray, normals: np.ndarray | None) -> bytes:
    parts = [
        struct.pack("<II", len(positions), triangles.size),
        np.ascontiguousarray(positions, "<f4").tobytes(),
    ]
    if normals is not None:
        parts.append(np.ascontiguousarray(normals, "<f4").tobytes())
    parts.append(np.ascontiguousarray(triangles, "<u4").tobytes())
    return b"".join(parts)


_EMPTY = _raw(np.zeros((0, 3), np.float32), np.zeros((0, 3), np.uint32), None)


def _encode(
    target: Encoded,
    positions: np.ndarray,
    triangles: np.ndarray,
    normals: np.ndarray | None = None,
) -> None:
    """Add the mesh in Draco, or as it is where Draco cannot encode it."""
    try:
        data = DracoPy.encode(
            positions,
            triangles,
            quantization_bits=_bits(positions),
            compression_level=DRACO_LEVEL,
            normals=None if normals is None else normals.astype(np.float64),
            normal_quantization_bits=NORMAL_BITS if normals is not None else None,
        )
        target.add(data, CODEC_DRACO, len(triangles))
    except DracoPy.EncodingFailedException:
        target.add(_raw(positions, triangles, normals), CODEC_RAW, len(triangles))


def _compact(positions: np.ndarray, triangles: np.ndarray, *attributes: np.ndarray):
    """Only the vertices the triangles use, the triangles renumbered."""
    used = np.bincount(triangles.reshape(-1), minlength=len(positions)) > 0
    if used.all():
        return (positions, triangles.astype(np.uint32, copy=False), *attributes)
    renumber = (np.cumsum(used) - 1).astype(np.uint32)
    return (positions[used], renumber[triangles], *(a[used] for a in attributes))


def _face_normals(positions: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    """Each triangle's normal, as long as twice its area."""
    corners = positions.astype(np.float64)[triangles]
    return np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])


def _vertex_normals(triangles: np.ndarray, faces: np.ndarray, vertices: int) -> np.ndarray:
    """Unit normals a vertex, each the sum of its triangles' area-weighted normals."""
    normals = np.zeros((vertices, 3))
    for c in range(3):
        for k in range(3):
            normals[:, c] += np.bincount(triangles[:, k], weights=faces[:, c], minlength=vertices)
    length = np.linalg.norm(normals, axis=1)
    length[length == 0] = 1
    return (normals / length[:, None]).astype(np.float32)


def _span_y(positions: np.ndarray, triangles: np.ndarray) -> float:
    if len(triangles) == 0:
        return math.nan
    y = positions[triangles.reshape(-1), 1]
    return float(y.max() - y.min())


def _paths(structure: np.ndarray, length: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Where each section starts along the path from the soma, and the first section of its
    arbor.
    """
    start = np.zeros(len(structure))
    arbor = np.arange(len(structure))
    for s in range(len(structure)):
        parent = structure[s, 2]
        if parent < 0 or structure[parent, 1] == SOMA_TYPE:
            continue
        start[s] = start[parent] + length[parent]
        arbor[s] = arbor[parent]
    return start, arbor


def _rotate(q: np.ndarray, v: np.ndarray) -> np.ndarray:
    u, w = q[:3], q[3]
    uv = np.cross(u, v)
    return v + 2 * (w * uv + np.cross(u, uv))


def _morphology_rows(source: Source, type_index: np.ndarray) -> np.ndarray:
    """The table's columns that come from the spine table and the morphology."""
    e = source.edges
    points = source.points[:, :3].astype(np.float64)
    first = source.structure[:, 0].astype(np.int64)
    end = np.append(first[1:], len(points))
    gaps = np.concatenate([[0], np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))])
    # Within a section only: the gap from a section's last point to the next one's first is not
    start, arbor = _paths(source.structure, gaps[end - 1] - gaps[first])

    section = e["afferent_section_id"].astype(np.int64)
    segment = e["afferent_segment_id"].astype(np.int64)
    p = first[section] + segment
    along = e["afferent_segment_offset"] + gaps[p] - gaps[first[section]]
    p0 = np.minimum(p, end[section] - 2)
    tangent = points[p0 + 1] - points[p0]
    tangent_length = np.linalg.norm(tangent, axis=1)
    tangent_length[tangent_length == 0] = 1

    rows = np.full((source.spines, len(FIELDS)), np.nan)

    def put(name: str, values) -> None:
        rows[:, COLUMN[name]] = values

    for c in "xyz":
        put(c, e[f"afferent_surface_{c}"])
        put(f"a{c}", e[f"spine_orientation_vector_{c}"])
        put(f"t{c}", tangent[:, "xyz".index(c)] / tangent_length)
        put(f"center{c.upper()}", e[f"afferent_center_{c}"])
    for c in "xyzw":
        put(f"q{c}", e[f"spine_rotation_{c}"])
    put("length", e["spine_length"])
    put("section", section)
    put("sectionPos", e["afferent_section_pos"])
    put("type", type_index)
    put("arbor", arbor[section])
    put("pathToSoma", start[section] + along)
    return rows


def build_spiny_morphology_pack(source: Source) -> Pack:
    """The pack of a morphology with spines read from its H5."""
    type_names, type_index = np.unique(np.asarray(source.types, dtype=str), return_inverse=True)
    rows = _morphology_rows(source, type_index)
    view = Encoded.empty()
    full = Encoded.empty()

    for s in range(source.spines):
        positions = source.vertices[source.vertex_offsets[s] : source.vertex_offsets[s + 1]]
        triangles = source.triangles[source.triangle_offsets[s] : source.triangle_offsets[s + 1]]
        if len(triangles) == 0:
            # No surface: an empty mesh at both levels, the spine's box a point where it is placed
            row = rows[s]
            for name in ("area", "diagonal", "radius", "fullTriangles"):
                row[COLUMN[name]] = 0
            row[[COLUMN["cx"], COLUMN["cy"], COLUMN["cz"]]] = row[
                [COLUMN["x"], COLUMN["y"], COLUMN["z"]]
            ]
            view.add(_EMPTY, CODEC_RAW, 0)
            full.add(_EMPTY, CODEC_RAW, 0)
            continue
        # A vertex no triangle uses is not drawn, nor measured: the file may hold one not finite
        positions, triangles = _compact(positions, triangles)

        faces = _face_normals(positions, triangles)
        low, high = (
            positions.min(axis=0).astype(np.float64),
            positions.max(axis=0).astype(np.float64),
        )
        diagonal = float(np.linalg.norm(high - low))
        q = np.array([rows[s, COLUMN[f"q{c}"]] for c in "xyzw"])
        placed = _rotate(q, (low + high) / 2) + rows[s, [COLUMN["x"], COLUMN["y"], COLUMN["z"]]]
        row = rows[s]
        row[COLUMN["area"]] = np.linalg.norm(faces, axis=1).sum() / 2
        row[COLUMN["fullTriangles"]] = len(triangles)
        row[COLUMN["diagonal"]] = diagonal
        row[COLUMN["radius"]] = diagonal / 2
        row[[COLUMN["cx"], COLUMN["cy"], COLUMN["cz"]]] = placed
        if source.has_split[s]:
            neck = triangles[source.neck_start[s] : source.neck_end[s]]
            head = triangles[source.neck_end[s] : source.head_end[s]]
            row[COLUMN["neckLength"]] = _span_y(positions, neck)
            row[COLUMN["headLength"]] = _span_y(positions, head)

        normals = _vertex_normals(triangles, faces, len(positions))
        simplified = simplify(triangles, positions, VIEW_ERROR_UM, normals, (NORMAL_WEIGHT,) * 3)
        if len(simplified) < MIN_TRIANGLES:
            simplified = triangles
        _encode(view, *_compact(positions, simplified, normals))
        _encode(full, positions, triangles)

    soma = Encoded.empty()
    if len(source.soma_triangles) == 0:
        soma.add(_EMPTY, CODEC_RAW, 0)
    else:
        soma_triangles = simplify(source.soma_triangles, source.soma_vertices, SOMA_ERROR_UM)
        _encode(soma, *_compact(source.soma_vertices, soma_triangles))

    return _write(
        index={
            "neuron": source.neuron,
            "spines": source.spines,
            "fields": list(FIELDS),
            "typeNames": type_names.tolist(),
            "morphology": {"points": len(source.points), "sections": len(source.structure)},
            "soma": {"triangles": soma.triangles, "codec": soma.codecs[0]},
            "levels": {
                "view": {
                    "triangles": view.triangles,
                    "errorUm": VIEW_ERROR_UM,
                    "normalWeight": NORMAL_WEIGHT,
                    "normalBits": NORMAL_BITS,
                },
                "full": {"triangles": full.triangles},
            },
        },
        morphology=[
            ("table", rows.astype("<f4").tobytes()),
            ("points", np.ascontiguousarray(source.points, "<f4").tobytes()),
            ("structure", np.ascontiguousarray(source.structure, "<i4").tobytes()),
        ],
        view=[
            ("soma", soma.blob),
            ("spine-offsets", np.asarray(view.offsets, "<u4").tobytes()),
            ("spine-codecs", bytes(view.codecs)),
            ("spines", view.blob),
            ("full-offsets", np.asarray(full.offsets, "<u4").tobytes()),
            ("full-codecs", bytes(full.codecs)),
        ],
        full=[("full", full.blob)],
    )


def _padding(length: int) -> int:
    return -length % 4


def _write(
    index: dict,
    morphology: list[tuple[str, bytes | bytearray]],
    view: list[tuple[str, bytes | bytearray]],
    full: list[tuple[str, bytes | bytearray]],
) -> Pack:
    sections = []
    body = bytearray()
    part_ends = []
    for part in (morphology, view, full):
        for name, data in part:
            sections.append({"name": name, "offset": len(body), "length": len(data)})
            body += data
            body += bytes(_padding(len(data)))
        part_ends.append(len(body))

    # The parts' bounds are absolute, and so depend on the index's own length: settle it first
    def encoded(parts: dict) -> bytes:
        data = json.dumps({**index, "sections": sections, "parts": parts}).encode()
        return data + b" " * _padding(len(data))

    parts: dict = {}
    head = HEADER.size
    for _ in range(4):
        text = encoded(parts)
        base = head + len(text)
        bounds = [base + end for end in part_ends]
        settled = {
            "morphology": [0, bounds[0]],
            "view": [bounds[0], bounds[1]],
            "full": [bounds[1], bounds[2]],
        }
        if settled == parts:
            break
        parts = settled
    text = encoded(parts)
    if HEADER.size + len(text) + part_ends[0] != parts["morphology"][1]:
        raise RuntimeError("The pack's index did not settle")
    header = HEADER.pack(MAGIC, SPINY_MORPHOLOGY_PACK_VERSION, 0, len(text))
    return Pack(b"".join((header, text, body)), parts)


def build_spiny_morphology_pack_file(h5_path: Path, *, max_bytes: int) -> Pack:
    """The pack of the H5 file, whose data may take `max_bytes` in memory as read."""
    source = read_source(h5_path, max_bytes=max_bytes)
    return replace(build_spiny_morphology_pack(source), repairs=source.repairs)
