import math
import tempfile
from pathlib import Path

import DracoPy
import numpy as np
import pytest

from app.core.spiny_morphology_pack.build import (
    CODEC_DRACO,
    CODEC_RAW,
    FIELDS,
    MAGIC,
    build_spiny_morphology_pack_file,
)
from app.core.spiny_morphology_pack.source import Repair
from app.domains.cell_morphology.spiny_morphology_pack import SPINY_MORPHOLOGY_PACK_VERSION
from tests.core.spiny_morphology_pack.utils import (
    BOX_SIZE,
    NEURON,
    POINTS,
    SMALL_BOX_SIZE,
    STRUCTURE,
    Pack,
    Spine,
    datasets,
    read_pack,
    spines,
    write_h5,
)

# The sections each part holds, in order
HELD = {
    "morphology": ["table", "points", "structure"],
    "view": ["soma", "spine-offsets", "spine-codecs", "spines", "full-offsets", "full-codecs"],
    "full": ["full"],
}


@pytest.fixture(scope="module")
def built():
    with tempfile.TemporaryDirectory() as name:
        return build_spiny_morphology_pack_file(
            write_h5(Path(name) / "spines.h5", datasets()), max_bytes=2**30
        )


@pytest.fixture(scope="module")
def pack(built) -> Pack:
    return read_pack(built.data)


def table(pack: Pack) -> dict[str, np.ndarray]:
    rows = pack.array("table", "<f4").reshape(pack.index["spines"], len(FIELDS))
    return {name: rows[:, i] for i, name in enumerate(FIELDS)}


def box_area(size) -> float:
    x, y, z = size
    return 2 * (x * y + y * z + z * x)


def test_the_header(pack):
    assert (pack.magic, pack.version, pack.reserved) == (MAGIC, SPINY_MORPHOLOGY_PACK_VERSION, 0)
    assert (pack.body - 12) % 4 == 0


def test_the_index(pack):
    assert pack.index["neuron"] == "123"
    assert pack.index["spines"] == 3
    assert pack.index["fields"] == list(FIELDS)
    assert pack.index["typeNames"] == ["mushroom", "thin"]
    assert pack.index["morphology"] == {"points": len(POINTS), "sections": len(STRUCTURE)}
    assert pack.index["soma"] == {"triangles": 8, "codec": CODEC_DRACO}
    assert pack.index["levels"]["full"] == {"triangles": sum(len(s.triangles) for s in spines())}


def test_the_sections_follow_one_another_on_4_bytes(pack):
    sections = pack.index["sections"]

    assert [s["name"] for s in sections] == [name for names in HELD.values() for name in names]
    end = 0
    for section in sections:
        assert section["offset"] == end
        assert section["offset"] % 4 == 0
        end = section["offset"] + section["length"] + -section["length"] % 4
    assert pack.body + end == len(pack.data)


def test_the_parts_cover_the_file_in_order(pack):
    parts = pack.index["parts"]

    assert list(parts) == ["morphology", "view", "full"]
    assert parts["morphology"][0] == 0
    assert parts["morphology"][1] == parts["view"][0]
    assert parts["view"][1] == parts["full"][0]
    assert parts["full"][1] == len(pack.data)


def test_the_parts_built_are_the_index_s(built, pack):
    assert built.parts == pack.index["parts"]


def test_each_part_holds_its_sections(pack):
    parts = pack.index["parts"]
    for part, names in HELD.items():
        start, end = parts[part]
        for section in pack.index["sections"]:
            if section["name"] in names:
                assert start <= pack.body + section["offset"]
                assert pack.body + section["offset"] + section["length"] <= end


def test_the_morphology_as_it_is_stored(pack):
    np.testing.assert_array_equal(pack.array("points", "<f4").reshape(-1, 4), POINTS)
    np.testing.assert_array_equal(pack.array("structure", "<i4").reshape(-1, 3), STRUCTURE)


def spine_meshes(pack: Pack, level: str) -> list[tuple[int, bytes]]:
    prefix = "spine" if level == "spines" else "full"
    offsets = pack.array(f"{prefix}-offsets", "<u4")
    codecs = pack.array(f"{prefix}-codecs", "u1")
    blob = pack.section(level)
    assert len(offsets) == pack.index["spines"] + 1
    assert offsets[0] == 0
    assert offsets[-1] == len(blob)
    assert np.all(np.diff(offsets.astype(np.int64)) > 0)
    return [
        (int(codecs[s]), blob[offsets[s] : offsets[s + 1]]) for s in range(pack.index["spines"])
    ]


@pytest.mark.parametrize("level", ["spines", "full"])
def test_draco_where_it_encodes_raw_where_it_does_not(pack, level):
    meshes = spine_meshes(pack, level)

    assert [codec for codec, _ in meshes] == [CODEC_DRACO, CODEC_DRACO, CODEC_RAW]


def test_the_draco_meshes_decode_to_the_full_spines(pack):
    for (codec, data), spine in zip(spine_meshes(pack, "full"), spines()):
        if codec != CODEC_DRACO:
            continue
        mesh = DracoPy.decode(data)
        assert len(mesh.faces) == len(spine.triangles)
        low, high = np.min(mesh.points, axis=0), np.max(mesh.points, axis=0)
        np.testing.assert_allclose(low, spine.vertices.min(axis=0), atol=0.001)
        np.testing.assert_allclose(high, spine.vertices.max(axis=0), atol=0.001)


def test_the_view_meshes_have_normals(pack):
    codec, data = spine_meshes(pack, "spines")[0]

    assert codec == CODEC_DRACO
    mesh = DracoPy.decode(data)
    assert mesh.normals is not None
    assert len(mesh.normals) == len(mesh.points)


def test_the_view_simplifies_a_spine_with_flat_faces(pack):
    (_, view), (_, full) = spine_meshes(pack, "spines")[0], spine_meshes(pack, "full")[0]

    view_faces, full_faces = len(DracoPy.decode(view).faces), len(DracoPy.decode(full).faces)
    assert 12 <= view_faces < full_faces
    assert pack.index["levels"]["view"]["triangles"] < pack.index["levels"]["full"]["triangles"]


def test_a_raw_mesh(pack):
    degenerate = spines()[2]
    for level, with_normals in [("spines", True), ("full", False)]:
        _, data = spine_meshes(pack, level)[2]
        vertices, indices = np.frombuffer(data[:8], "<u4")
        floats = 3 * vertices * (2 if with_normals else 1)
        assert indices == degenerate.triangles.size
        assert len(data) == 8 + 4 * floats + 4 * indices
        triangles = np.frombuffer(data[8 + 4 * floats :], "<u4").reshape(-1, 3)
        assert triangles.max() < vertices


def test_the_soma_decodes(pack):
    mesh = DracoPy.decode(pack.section("soma"))

    assert len(mesh.faces) == pack.index["soma"]["triangles"] == 8


def test_the_table_from_the_spine_table(pack):
    t = table(pack)

    np.testing.assert_array_equal(t["section"], [2, 1, 1])
    np.testing.assert_array_equal(t["type"], [1, 0, 1])
    np.testing.assert_array_equal(t["arbor"], [1, 1, 1])
    np.testing.assert_array_equal(
        np.stack([t["x"], t["y"], t["z"]], 1), [s.surface for s in spines()]
    )
    np.testing.assert_allclose(t["qz"], [0, math.sin(math.pi / 4), 0], atol=1e-6)


def test_the_path_to_the_soma_runs_along_the_sections(pack):
    # 20 along the first section, then 10 to the second segment of its child and 2.5 into it
    np.testing.assert_allclose(table(pack)["pathToSoma"], [32.5, 3, 11], atol=1e-5)


def test_the_tangent_of_the_section(pack):
    t = table(pack)

    np.testing.assert_allclose(
        np.stack([t["tx"], t["ty"], t["tz"]], 1), [[0, 1, 0], [1, 0, 0], [1, 0, 0]]
    )


def test_the_statistics_of_the_full_meshes(pack):
    t = table(pack)

    np.testing.assert_allclose(
        t["area"], [box_area(BOX_SIZE), box_area(SMALL_BOX_SIZE), 0], atol=1e-5
    )
    np.testing.assert_array_equal(t["fullTriangles"], [len(s.triangles) for s in spines()])
    diagonals = [math.dist((0, 0, 0), BOX_SIZE), math.dist((0, 0, 0), SMALL_BOX_SIZE), 0]
    np.testing.assert_allclose(t["diagonal"], diagonals, atol=1e-6)
    np.testing.assert_allclose(t["radius"], np.array(diagonals) / 2, atol=1e-6)


def test_the_centre_of_the_box_is_placed(pack):
    t = table(pack)
    centres = np.stack([t["cx"], t["cy"], t["cz"]], 1)

    # The box's centre is 0.5 up its axis, the small one's 0.2 up and turned to -x
    np.testing.assert_allclose(centres, [[20, 13, 0], [2.8, 0, 0], [11, 0, 0]], atol=1e-5)


def test_head_and_neck_lengths_only_with_a_split(pack):
    t = table(pack)

    # The neck is the box's -y face, flat in y; the head its other faces
    np.testing.assert_allclose(t["neckLength"][0], 0, atol=1e-6)
    np.testing.assert_allclose(t["headLength"][0], BOX_SIZE[1], atol=1e-6)
    assert np.isnan(t["neckLength"][1:]).all()
    assert np.isnan(t["headLength"][1:]).all()


def test_spines_without_triangles_and_a_soma_without_any(tmp_path):
    def without_triangles(vertices: int, x: float) -> Spine:
        return Spine(
            np.ones((vertices, 3), dtype=np.float32),
            np.zeros((0, 3), dtype=np.uint32),
            [],
            section=1,
            segment=0,
            offset=x,
            surface=(x, 0, 0),
            rotation=[0, 0, 0, 1],
            type="thin",
        )

    found = datasets([*spines(), without_triangles(0, 1), without_triangles(5, 2)])
    found[f"soma/meshes/{NEURON}/triangles"] = np.zeros((0, 3), dtype=np.int64)

    built = read_pack(
        build_spiny_morphology_pack_file(
            write_h5(tmp_path / "spines.h5", found), max_bytes=2**30
        ).data
    )

    assert built.index["soma"] == {"triangles": 0, "codec": CODEC_RAW}
    for level in ("spines", "full"):
        meshes = spine_meshes(built, level)
        assert [codec for codec, _ in meshes[-2:]] == [CODEC_RAW, CODEC_RAW]
        assert [data[:8] for _, data in meshes[-2:]] == [bytes(8), bytes(8)]
    rows = table(built)
    assert list(rows["fullTriangles"][-2:]) == [0, 0]
    assert list(rows["cx"][-2:]) == [1, 2]


def test_a_vertex_no_triangle_uses_changes_nothing_of_the_pack(tmp_path):
    of = spines()
    of[0].vertices = np.concatenate([of[0].vertices, [[np.nan, np.nan, np.nan]]]).astype(np.float32)
    of[1].vertices = np.concatenate([of[1].vertices, [[100, 100, 100]]]).astype(np.float32)

    stray = build_spiny_morphology_pack_file(
        write_h5(tmp_path / "stray.h5", datasets(of)), max_bytes=2**20
    )
    clean = build_spiny_morphology_pack_file(
        write_h5(tmp_path / "clean.h5", datasets()), max_bytes=2**20
    )

    assert stray.data == clean.data
    assert [r.kind for r in stray.repairs] == [Repair.NON_FINITE_VERTICES]
    assert clean.repairs == ()
