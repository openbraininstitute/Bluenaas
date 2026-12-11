"""meshoptimizer's simplifier, built from `vendor/meshoptimizer` by `make simplifier`."""

import ctypes
from functools import cache
from pathlib import Path

import numpy as np

LIBRARY = Path(__file__).resolve().parents[3] / "build" / "libmeshopt_simplifier.so"

# meshopt_SimplifyErrorAbsolute: the error is a distance in the positions' unit, not a share of
# the mesh's size
ERROR_ABSOLUTE = 1 << 2

_F32 = ctypes.POINTER(ctypes.c_float)
_U32 = ctypes.POINTER(ctypes.c_uint)


@cache
def _library() -> ctypes.CDLL:
    if not LIBRARY.exists():
        raise RuntimeError(f"{LIBRARY} is missing: build it with `make simplifier`")
    library = ctypes.CDLL(str(LIBRARY))
    library.meshopt_simplifyWithAttributes.restype = ctypes.c_size_t
    library.meshopt_simplifyWithAttributes.argtypes = [
        _U32, _U32, ctypes.c_size_t, _F32, ctypes.c_size_t, ctypes.c_size_t,
        _F32, ctypes.c_size_t, _F32, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_float, ctypes.c_uint, _F32,
    ]  # fmt: skip
    return library


def simplify(
    triangles: np.ndarray,
    positions: np.ndarray,
    error: float,
    attributes: np.ndarray | None = None,
    weights: tuple[float, ...] = (),
) -> np.ndarray:
    """The triangles that remain when no corner moves farther than `error` from the surface.
    Triangles are rows of three indices into `positions`, rows of three floats. The attributes,
    rows of `len(weights)` floats, are kept close to what they were in proportion to their weights.
    """
    indices = np.ascontiguousarray(triangles, np.uint32).reshape(-1)
    if indices.size < 3:
        return indices.reshape(-1, 3)
    points = np.ascontiguousarray(positions, np.float32)
    values = None if attributes is None else np.ascontiguousarray(attributes, np.float32)
    weight = np.ascontiguousarray(weights, np.float32)
    out = np.empty_like(indices)
    count = _library().meshopt_simplifyWithAttributes(
        out.ctypes.data_as(_U32), indices.ctypes.data_as(_U32), indices.size,
        points.ctypes.data_as(_F32), len(points), 12,
        None if values is None else values.ctypes.data_as(_F32), 4 * len(weights),
        weight.ctypes.data_as(_F32) if len(weights) else None, len(weights),
        None, 3, error, ERROR_ABSOLUTE, None,
    )  # fmt: skip
    return out[:count].reshape(-1, 3)
