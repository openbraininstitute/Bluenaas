"""A morphology with spines as its H5 stores it, read and checked.

The file is user data: every count and offset is checked before it is used. It is read with h5py,
not morph-spines, whose validation refuses spine types that files hold (`irregular`).
"""

from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import h5py
import numpy as np


class InvalidSourceError(Exception):
    """A file that is not a morphology with spines this builder can read: why is the message."""


# Soma, in the section types of H5v1
SOMA_TYPE = 1

EDGE_COLUMNS = (
    *(f"afferent_surface_{c}" for c in "xyz"),
    *(f"afferent_center_{c}" for c in "xyz"),
    *(f"spine_rotation_{c}" for c in "xyzw"),
    *(f"spine_orientation_vector_{c}" for c in "xyz"),
    "spine_length",
    "afferent_section_id",
    "afferent_segment_id",
    "afferent_segment_offset",
    "afferent_section_pos",
)


@dataclass(frozen=True)
class Source:
    neuron: str
    # The morphology: x, y, z and diameter a point; first point, type and parent a section
    points: np.ndarray
    structure: np.ndarray
    soma_vertices: np.ndarray
    soma_triangles: np.ndarray
    # The spines' meshes, each in its own frame, one after another. Spine `s` has the vertices
    # `vertex_offsets[s]:vertex_offsets[s + 1]` and the triangles likewise, whose indices count
    # from its first vertex.
    vertices: np.ndarray
    triangles: np.ndarray
    vertex_offsets: np.ndarray
    triangle_offsets: np.ndarray
    # Where each spine's neck starts, and its neck and head end, counted in its own triangles: the
    # neck is `neck_start:neck_end`, the head `neck_end:head_end`. Zero where `has_split` is not.
    neck_start: np.ndarray
    neck_end: np.ndarray
    head_end: np.ndarray
    has_split: np.ndarray
    edges: dict[str, np.ndarray]
    types: list[str]

    @property
    def spines(self) -> int:
        return len(self.vertex_offsets) - 1


def _fail(message: str) -> NoReturn:
    raise InvalidSourceError(message)


def _group(parent: h5py.Group, name: str) -> h5py.Group:
    item = parent.get(name)
    if not isinstance(item, h5py.Group):
        _fail(f"`{parent.name}/{name}` is missing")
    return item


def _dataset(parent: h5py.Group, name: str, dtype=None, columns: int | None = None) -> np.ndarray:
    item = parent.get(name)
    if not isinstance(item, h5py.Dataset):
        _fail(f"`{parent.name}/{name}` is missing")
    shape = item.shape
    if columns is None and len(shape) != 1 or columns is not None and shape[1:] != (columns,):
        _fail(f"`{item.name}` has the shape {shape}")
    if item.dtype.kind not in "fiu":
        _fail(f"`{item.name}` holds {item.dtype}, not numbers")
    if dtype is not None and np.dtype(dtype).kind in "iu" and item.dtype.kind == "f":
        _fail(f"`{item.name}` holds {item.dtype}, not whole numbers")
    values = np.asarray(item[()])
    return values if dtype is None else values.astype(dtype, copy=False)


def _text(parent: h5py.Group, name: str) -> list[str]:
    item = parent.get(name)
    if not isinstance(item, h5py.Dataset) or len(item.shape) != 1:
        _fail(f"`{parent.name}/{name}` is missing")
    return [v.decode() if isinstance(v, bytes) else str(v) for v in item[()]]


def _increasing_from_zero(values: np.ndarray, end: int, what: str) -> None:
    if values[0] != 0 or values[-1] != end or np.any(np.diff(values) < 0):
        _fail(f"The {what} offsets do not run from 0 to {end}")


def _finite(values: np.ndarray, what: str) -> None:
    if not np.all(np.isfinite(values)):
        _fail(f"The {what} hold values that are not finite")


def _split(source_offsets: np.ndarray, values: np.ndarray, triangle_offsets: np.ndarray):
    """Each spine's neck start, neck end and head end: three values a spine with a split, none
    without.
    """
    counts = np.diff(source_offsets)
    if np.any((counts != 0) & (counts != 3)):
        _fail("A spine has a head and neck split of other than three values")
    has_split = counts == 3
    at = source_offsets[:-1][has_split]
    ends = []
    for k in range(3):
        column = np.zeros(len(counts), dtype=np.int64)
        column[has_split] = values[at + k]
        ends.append(column)
    neck_start, neck_end, head_end = ends
    triangles = np.diff(triangle_offsets)
    if np.any(
        has_split
        & (
            (neck_start < 0)
            | (neck_start > neck_end)
            | (neck_end > head_end)
            | (head_end > triangles)
        )
    ):
        _fail("A spine's head and neck split lies outside its triangles")
    return neck_start, neck_end, head_end, has_split


def read_source(path: Path) -> Source:
    if not h5py.is_hdf5(path):
        _fail("The file is not HDF5")
    with h5py.File(path, "r") as f:
        names = list(_group(f, "morphology").keys())
        if len(names) != 1:
            _fail(f"The file holds {len(names)} neurons, not one")
        name = names[0]

        morphology = _group(_group(f, "morphology"), name)
        points = _dataset(morphology, "points", np.float32, 4)
        structure = _dataset(morphology, "structure", np.int32, 3)
        soma = _group(_group(_group(f, "soma"), "meshes"), name)
        soma_vertices = _dataset(soma, "vertices", np.float32, 3)
        soma_triangles = _dataset(soma, "triangles", np.int64, 3)
        meshes = _group(_group(_group(f, "spines"), "meshes"), name)
        vertices = _dataset(meshes, "vertices", np.float32, 3)
        # Read as they are stored, mostly u32: a copy in i64 is the build's largest array
        triangles = _dataset(meshes, "triangles", None, 3)
        offsets = _dataset(meshes, "offsets", np.int64, 3)
        head_neck = _dataset(meshes, "head_neck_values", np.int64)
        edge_group = _group(_group(f, "edges"), name)
        edges = {column: _dataset(edge_group, column, np.float64) for column in EDGE_COLUMNS}
        types = _text(edge_group, "spine_type")

    spines = len(offsets) - 1
    if spines < 1:
        _fail("The file holds no spines")
    if any(len(values) != spines for values in edges.values()) or len(types) != spines:
        _fail("The spine table and the spine meshes count different spines")
    if len(structure) < 2 or len(points) < 1:
        _fail("The morphology has no sections")

    first = structure[:, 0]
    parent = structure[:, 2]
    if first[0] != 0 or np.any(np.diff(first) < 1) or first[-1] >= len(points):
        _fail("The morphology's sections do not take its points in order")
    if np.any(parent >= np.arange(len(structure))) or np.any(parent < -1):
        _fail("A section's parent does not come before it")
    if structure[0, 1] != SOMA_TYPE:
        _fail("The morphology's first section is not its soma")
    _finite(points, "morphology's points")

    vertex_offsets, triangle_offsets = offsets[:, 0], offsets[:, 1]
    _increasing_from_zero(vertex_offsets, len(vertices), "spine vertex")
    _increasing_from_zero(triangle_offsets, len(triangles), "spine triangle")
    _increasing_from_zero(offsets[:, 2], len(head_neck), "head and neck")
    if np.any(np.diff(vertex_offsets) > 2**32 - 1):
        _fail("A spine has too many vertices")
    if triangles.dtype.kind == "f" or len(triangles) and triangles.min() < 0:
        _fail("The spine triangles hold values that are not vertex numbers")
    filled = np.flatnonzero(np.diff(triangle_offsets) > 0)
    if len(filled):
        highest = np.maximum.reduceat(triangles.reshape(-1), 3 * triangle_offsets[filled])
        if np.any(highest >= np.diff(vertex_offsets)[filled]):
            _fail("A spine's triangle names a vertex the spine does not have")
    _finite(vertices, "spine vertices")
    if len(soma_triangles) and (
        soma_triangles.min() < 0 or soma_triangles.max() >= len(soma_vertices)
    ):
        _fail("A soma triangle names a vertex the soma does not have")
    _finite(soma_vertices, "soma vertices")

    for column, values in edges.items():
        _finite(values, f"spine table's `{column}`")
    sections = edges["afferent_section_id"]
    segments = edges["afferent_segment_id"]
    if np.any(sections % 1 != 0) or np.any(segments % 1 != 0):
        _fail("A spine's section or segment is not a whole number")
    if np.any(sections < 1) or np.any(sections >= len(structure)) or np.any(segments < 0):
        _fail("A spine sits on a section the morphology does not have")
    section_points = np.diff(np.append(first, len(points)))
    if np.any(segments > section_points[sections.astype(np.int64)] - 2):
        _fail("A spine sits on a segment its section does not have")

    neck_start, neck_end, head_end, has_split = _split(offsets[:, 2], head_neck, triangle_offsets)

    return Source(
        neuron=name,
        points=points,
        structure=structure,
        soma_vertices=soma_vertices,
        soma_triangles=soma_triangles,
        vertices=vertices,
        triangles=triangles.astype(np.uint32, copy=False),
        vertex_offsets=vertex_offsets,
        triangle_offsets=triangle_offsets,
        neck_start=neck_start,
        neck_end=neck_end,
        head_end=head_end,
        has_split=has_split,
        edges=edges,
        types=types,
    )
