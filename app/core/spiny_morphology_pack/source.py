"""A morphology with spines as its H5 stores it, read and checked.

The file is user data: every count and offset is checked before it is used. It is read with h5py,
not morph-spines, whose validation refuses spine types that files hold (`irregular`).

Only what is stored in the file itself is read: no link, which h5py would follow to another file
or path, and no dataset stored in other files or made of others' (virtual), which would read the
worker's own files into the pack. The size a dataset declares is held to a budget before it is
read, as a file of a few KB can declare any size, and a compressed one expands.
"""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

import h5py
import numpy as np


class InvalidSourceError(Exception):
    """A file that is not a morphology with spines this builder can read: why is the message."""


class UnsupportedFormatError(InvalidSourceError):
    """A file in the legacy layout, without head and neck splits or spine types, which the viewer
    is not made for.
    """


# Rows moved at a time where faulty ones are dropped in place
_MOVE_ROWS = 1 << 20


class Repair(StrEnum):
    NON_FINITE_VERTICES = "non_finite_vertices"
    TRIANGLES_DROPPED = "triangles_dropped"
    SPLITS_DROPPED = "splits_dropped"


@dataclass(frozen=True)
class Repaired:
    """A fault local to spines that the file was read around: in how many spines, and how many
    vertices, triangles or splits.
    """

    kind: Repair
    spines: int
    count: int

    def __str__(self) -> str:
        return {
            Repair.NON_FINITE_VERTICES: f"{self.count} non-finite vertices",
            Repair.TRIANGLES_DROPPED: (
                f"{self.count} triangles dropped that name a missing or non-finite vertex"
            ),
            Repair.SPLITS_DROPPED: f"{self.count} head and neck splits dropped that do not fit",
        }[self.kind] + f", in {self.spines} spines"


class SourceTooLargeError(Exception):
    """A file whose data, uncompressed, is over the budget the build was given: how much is the
    message. Not an `InvalidSourceError`: a larger budget may read it.
    """


# What h5py raises reading a file that is broken, truncated, or not as this reader expects it
_READ_ERRORS = (OSError, KeyError, ValueError, TypeError, UnicodeDecodeError)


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
    # from its first vertex. A vertex no triangle uses may be other than finite.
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
    repairs: tuple[Repaired, ...] = ()

    @property
    def spines(self) -> int:
        return len(self.vertex_offsets) - 1


def _fail(message: str) -> NoReturn:
    raise InvalidSourceError(message)


@dataclass
class _Budget:
    """The bytes of data the file may still be read into."""

    left: int

    def take(self, item: h5py.Dataset, itemsize: int) -> None:
        # None only for a dataset of no dataspace, refused before
        size = (item.size or 0) * itemsize
        if size > self.left:
            raise SourceTooLargeError(
                f"`{item.name}` takes {size} bytes in memory, over what is left of the budget,"
                f" {self.left}"
            )
        self.left -= size


def _item[T: (h5py.Group, h5py.Dataset)](parent: h5py.Group, name: str, kind: type[T]) -> T:
    """The `kind` named `name` in `parent`, if it is stored in this file."""
    path = f"{(parent.name or '').rstrip('/')}/{name}"
    link = parent.get(name, getlink=True)
    if link is None:
        _fail(f"`{path}` is missing")
    if not isinstance(link, h5py.HardLink):
        _fail(f"`{path}` is a link, which is not read")
    item = parent[name]
    if not isinstance(item, kind):
        _fail(f"`{path}` is missing")
    if isinstance(item, h5py.Dataset) and (item.is_virtual or item.external):
        _fail(f"`{item.name}` is stored outside the file")
    return item


def _group(parent: h5py.Group, name: str) -> h5py.Group:
    return _item(parent, name, h5py.Group)


def _dataset(
    parent: h5py.Group, name: str, budget: _Budget, dtype=None, columns: int | None = None
) -> np.ndarray:
    item = _item(parent, name, h5py.Dataset)
    shape = item.shape
    if shape is None:
        _fail(f"`{item.name}` holds nothing")
    if columns is None and len(shape) != 1 or columns is not None and shape[1:] != (columns,):
        _fail(f"`{item.name}` has the shape {shape}")
    if item.dtype.kind not in "fiu":
        _fail(f"`{item.name}` holds {item.dtype}, not numbers")
    if dtype is not None and np.dtype(dtype).kind in "iu" and item.dtype.kind == "f":
        _fail(f"`{item.name}` holds {item.dtype}, not whole numbers")
    # As read, or as converted where that is larger
    budget.take(item, max(item.dtype.itemsize, 0 if dtype is None else np.dtype(dtype).itemsize))
    values = np.asarray(item[()])
    return values if dtype is None else values.astype(dtype, copy=False)


def _text(parent: h5py.Group, name: str, budget: _Budget, length: int) -> list[str]:
    item = _item(parent, name, h5py.Dataset)
    if item.shape is None or len(item.shape) != 1:
        _fail(f"`{item.name}` has the shape {item.shape}")
    if item.shape[0] != length:
        _fail("The spine table and the spine meshes count different spines")
    budget.take(item, item.dtype.itemsize)
    return [v.decode() if isinstance(v, bytes) else str(v) for v in item[()]]


def _check_layout(meshes: h5py.Group, edges: h5py.Group) -> None:
    """Refuse the legacy layout, whose spines have no head and neck split or no type."""
    offsets = _item(meshes, "offsets", h5py.Dataset)
    shape = offsets.shape or ()
    if len(shape) == 2 and shape[1] == 2:
        raise UnsupportedFormatError("The spine meshes have the legacy layout of two offsets")
    if meshes.get("head_neck_values", getlink=True) is None:
        raise UnsupportedFormatError("The spine meshes have no head and neck split")
    if (
        _item(meshes, "head_neck_values", h5py.Dataset).shape == (0,)
        and len(shape) >= 1
        and shape[0] > 1
    ):
        raise UnsupportedFormatError("No spine has a head and neck split")
    if edges.get("spine_type", getlink=True) is None:
        raise UnsupportedFormatError("The spine table has no spine types")


def _increasing_from_zero(values: np.ndarray, end: int, what: str) -> None:
    if values[0] != 0 or values[-1] != end or np.any(np.diff(values) < 0):
        _fail(f"The {what} offsets do not run from 0 to {end}")


def _finite(values: np.ndarray, what: str) -> None:
    if not np.all(np.isfinite(values)):
        _fail(f"The {what} hold values that are not finite")


def _split(source_offsets: np.ndarray, values: np.ndarray, triangle_offsets: np.ndarray):
    """Each spine's neck start, neck end and head end: three values a spine with a split, none
    without. A split of other than three values, or outside the spine's triangles, is dropped, and
    so are the spines that lost it.
    """
    counts = np.diff(source_offsets)
    has_split = counts == 3
    at = source_offsets[:-1][has_split]
    ends = []
    for k in range(3):
        column = np.zeros(len(counts), dtype=np.int64)
        column[has_split] = values[at + k]
        ends.append(column)
    neck_start, neck_end, head_end = ends
    triangles = np.diff(triangle_offsets)
    has_split &= (
        (neck_start >= 0)
        & (neck_start <= neck_end)
        & (neck_end <= head_end)
        & (head_end <= triangles)
    )
    for column in ends:
        column[~has_split] = 0
    return neck_start, neck_end, head_end, has_split, int(((counts != 0) & ~has_split).sum())


def _usable_triangles(
    vertices: np.ndarray,
    triangles: np.ndarray,
    vertex_offsets: np.ndarray,
    triangle_offsets: np.ndarray,
) -> tuple[np.ndarray | None, np.ndarray]:
    """Per triangle, whether all its vertices are its spine's and finite, None where all are; and
    the vertices that are not finite.
    """
    vertex_counts = np.diff(vertex_offsets)
    finite = np.asarray(np.isfinite(vertices).all(axis=1))
    not_finite = np.flatnonzero(~finite)
    suspects = np.searchsorted(vertex_offsets, not_finite, side="right") - 1
    # Per spine first, as the whole file at once would take memory the build is limited in
    filled = np.flatnonzero(np.diff(triangle_offsets) > 0)
    if len(filled):
        corners = triangles.reshape(-1)
        at = 3 * triangle_offsets[filled]
        out = np.maximum.reduceat(corners, at) >= vertex_counts[filled]
        if triangles.dtype.kind == "i":
            out |= np.minimum.reduceat(corners, at) < 0
        suspects = np.concatenate([suspects, filled[out]])
    if len(suspects) == 0:
        return None, not_finite

    keep = np.ones(len(triangles), dtype=bool)
    for s in np.unique(suspects):
        start, end = triangle_offsets[s], triangle_offsets[s + 1]
        named = triangles[start:end]
        if vertex_counts[s] == 0:
            keep[start:end] = False
            continue
        ok = np.asarray(((named >= 0) & (named < vertex_counts[s])).all(axis=1))
        spine_finite = finite[vertex_offsets[s] : vertex_offsets[s + 1]]
        ok &= spine_finite[np.where(ok[:, None], named, 0)].all(axis=1)
        keep[start:end] = ok
    return keep, not_finite


def _without_rows(rows: np.ndarray, dropped: np.ndarray) -> np.ndarray:
    """The rows but the `dropped` ones, sorted, moved up in place: a copy would be the size of the
    largest array the read holds.
    """
    ends = np.append(dropped[1:], len(rows))
    at = dropped[0]
    for start, end in zip(dropped + 1, ends):
        for chunk in range(start, end, _MOVE_ROWS):
            n = min(chunk + _MOVE_ROWS, end) - chunk
            rows[at : at + n] = rows[chunk : chunk + n]
            at += n
    return rows[:at]


def _spines_of(offsets: np.ndarray, items: np.ndarray) -> int:
    return len(np.unique(np.searchsorted(offsets, items, side="right") - 1))


def read_source(path: Path, *, max_bytes: int) -> Source:
    """The file read and checked, its data taking at most `max_bytes` in memory as read: else
    `SourceTooLargeError`.
    """
    if not h5py.is_hdf5(path):
        _fail("The file is not HDF5")
    budget = _Budget(max_bytes)
    try:
        with h5py.File(path, "r") as f:
            names = list(_group(f, "morphology").keys())
            if len(names) != 1:
                _fail(f"The file holds {len(names)} neurons, not one")
            name = names[0]

            morphology = _group(_group(f, "morphology"), name)
            points = _dataset(morphology, "points", budget, np.float32, 4)
            structure = _dataset(morphology, "structure", budget, np.int32, 3)
            soma = _group(_group(_group(f, "soma"), "meshes"), name)
            soma_vertices = _dataset(soma, "vertices", budget, np.float32, 3)
            soma_triangles = _dataset(soma, "triangles", budget, np.int64, 3)
            meshes = _group(_group(_group(f, "spines"), "meshes"), name)
            edge_group = _group(_group(f, "edges"), name)
            _check_layout(meshes, edge_group)
            vertices = _dataset(meshes, "vertices", budget, np.float32, 3)
            # Read as they are stored, mostly u32: a copy in i64 is the build's largest array
            triangles = _dataset(meshes, "triangles", budget, None, 3)
            offsets = _dataset(meshes, "offsets", budget, np.int64, 3)
            head_neck = _dataset(meshes, "head_neck_values", budget, np.int64)
            spines = len(offsets) - 1
            if spines < 1:
                _fail("The file holds no spines")
            edges = {
                column: _dataset(edge_group, column, budget, np.float64) for column in EDGE_COLUMNS
            }
            types = _text(edge_group, "spine_type", budget, spines)
    except _READ_ERRORS as ex:
        # Only of the reading: a fault of the build after it is no reason to refuse the file
        raise InvalidSourceError(f"The file can't be read: {type(ex).__name__}: {ex}") from ex

    if any(len(values) != spines for values in edges.values()):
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
    if triangles.dtype.kind == "f":
        _fail("The spine triangles hold values that are not vertex numbers")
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

    neck_start, neck_end, head_end, has_split, splits_dropped = _split(
        offsets[:, 2], head_neck, triangle_offsets
    )
    keep, not_finite = _usable_triangles(vertices, triangles, vertex_offsets, triangle_offsets)
    repairs = []
    if len(not_finite):
        repairs.append(
            Repaired(
                Repair.NON_FINITE_VERTICES,
                _spines_of(vertex_offsets, not_finite),
                len(not_finite),
            )
        )
    if keep is not None and len(dropped := np.flatnonzero(~keep)):
        repairs.append(
            Repaired(Repair.TRIANGLES_DROPPED, _spines_of(triangle_offsets, dropped), len(dropped))
        )

        # The triangles kept before each place, which the offsets and splits now count in
        def kept_before(at: np.ndarray) -> np.ndarray:
            return at - np.searchsorted(dropped, at)

        spine_start = triangle_offsets[:-1]
        for column in (neck_start, neck_end, head_end):
            column[:] = kept_before(spine_start + column) - kept_before(spine_start)
        triangle_offsets = kept_before(triangle_offsets)
        triangles = _without_rows(triangles, dropped)
    if splits_dropped:
        repairs.append(Repaired(Repair.SPLITS_DROPPED, splits_dropped, splits_dropped))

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
        repairs=tuple(repairs),
    )
