import numpy as np

from app.core.spiny_morphology_pack.simplify import simplify


def grid(n: int, z=lambda x, y: 0 * x) -> tuple[np.ndarray, np.ndarray]:
    """n × n squares in two triangles each, over [0, n]²."""
    xs, ys = np.meshgrid(np.arange(n + 1), np.arange(n + 1))
    positions = np.stack([xs.ravel(), ys.ravel(), z(xs, ys).ravel()], axis=1).astype(np.float32)
    triangles = []
    for i in range(n):
        for j in range(n):
            a = i * (n + 1) + j
            triangles += [[a, a + 1, a + n + 2], [a, a + n + 2, a + n + 1]]
    return positions, np.array(triangles, dtype=np.uint32)


def test_a_flat_grid_comes_down_to_a_few_triangles():
    positions, triangles = grid(10)

    simplified = simplify(triangles, positions, 0.001)

    assert simplified.shape[1] == 3
    assert 2 <= len(simplified) <= 16
    assert simplified.max() < len(positions)


def test_a_curved_grid_keeps_its_shape():
    positions, triangles = grid(10, lambda x, y: 0.5 * np.sin(x) * np.cos(y))

    assert len(simplify(triangles, positions, 0.001)) > len(triangles) // 2


def test_attributes_that_vary_keep_triangles_a_flat_grid_would_lose():
    positions, triangles = grid(10)
    flat = np.tile([0, 0, 1], (len(positions), 1)).astype(np.float32)
    varying = np.stack([np.sin(positions[:, 0]), np.cos(positions[:, 1]), positions[:, 2]], axis=1)

    kept_flat = simplify(triangles, positions, 0.001, flat, (1, 1, 1))
    kept_varying = simplify(triangles, positions, 0.001, varying, (1, 1, 1))

    assert len(kept_flat) <= 16
    assert len(kept_varying) > len(kept_flat)
