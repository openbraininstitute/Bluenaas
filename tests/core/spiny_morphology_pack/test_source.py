import tempfile
from pathlib import Path

import h5py
import numpy as np
import pytest

from app.core.spiny_morphology_pack.source import (
    InvalidSourceError,
    SourceTooLargeError,
    read_source,
)
from tests.core.spiny_morphology_pack.utils import BOX_CUTS, NEURON, datasets, spines, write_h5


@pytest.fixture
def directory():
    with tempfile.TemporaryDirectory() as name:
        yield Path(name)


# More than the tiny file's data takes
BUDGET = 2**20


def test_reads_the_file(directory):
    source = read_source(write_h5(directory / "spines.h5", datasets()), max_bytes=BUDGET)

    assert source.neuron == NEURON
    assert source.spines == 3
    assert source.types == ["thin", "mushroom", "thin"]
    assert source.has_split.tolist() == [True, False, False]
    assert source.neck_end[0] == 2 * BOX_CUTS**2
    assert source.head_end[0] == len(spines()[0].triangles)


def _with(change) -> dict[str, np.ndarray]:
    found = datasets()
    change(found)
    return found


def _offsets_out_of_range(found):
    found[f"spines/meshes/{NEURON}/offsets"][-1, 0] += 1


def _triangle_names_a_missing_vertex(found):
    triangles = found[f"spines/meshes/{NEURON}/triangles"]
    triangles[0, 0] = len(spines()[0].vertices)


def _two_neurons(found):
    found["morphology/456/points"] = found[f"morphology/{NEURON}/points"]


def _section_out_of_range(found):
    found[f"edges/{NEURON}/afferent_section_id"][1] = 3


def _soma_section(found):
    found[f"edges/{NEURON}/afferent_section_id"][1] = 0


def _segment_out_of_range(found):
    found[f"edges/{NEURON}/afferent_segment_id"][1] = 2


def _split_outside_the_triangles(found):
    found[f"spines/meshes/{NEURON}/head_neck_values"][2] = 1_000


def _spine_table_too_short(found):
    found[f"edges/{NEURON}/spine_length"] = found[f"edges/{NEURON}/spine_length"][:2]


def _missing_dataset(found):
    del found[f"soma/meshes/{NEURON}/triangles"]


def _not_finite(found):
    found[f"spines/meshes/{NEURON}/vertices"][0, 0] = np.nan


def _section_not_finite(found):
    found[f"edges/{NEURON}/afferent_section_id"][1] = np.nan


def _section_not_whole(found):
    found[f"edges/{NEURON}/afferent_section_id"][1] = 1.5


def _soma_triangles_in_floats(found):
    triangles = found[f"soma/meshes/{NEURON}/triangles"]
    found[f"soma/meshes/{NEURON}/triangles"] = triangles.astype(np.float32)


def _spine_type_too_short(found):
    found[f"edges/{NEURON}/spine_type"] = found[f"edges/{NEURON}/spine_type"][:2]


def _spine_type_not_utf8(found):
    found[f"edges/{NEURON}/spine_type"] = np.array([b"\xff", b"thin", b"thin"])


def _first_section_not_the_soma(found):
    structure = found[f"morphology/{NEURON}/structure"].copy()
    structure[0, 1] = 3
    found[f"morphology/{NEURON}/structure"] = structure


@pytest.mark.parametrize(
    "change, message",
    [
        (_offsets_out_of_range, "spine vertex offsets"),
        (_triangle_names_a_missing_vertex, "names a vertex the spine does not have"),
        (_two_neurons, "holds 2 neurons"),
        (_section_out_of_range, "on a section the morphology does not have"),
        (_soma_section, "on a section the morphology does not have"),
        (_segment_out_of_range, "on a segment its section does not have"),
        (_split_outside_the_triangles, "split lies outside its triangles"),
        (_spine_table_too_short, "count different spines"),
        (_missing_dataset, "is missing"),
        (_not_finite, "not finite"),
        (_section_not_finite, "afferent_section_id` hold values that are not finite"),
        (_section_not_whole, "section or segment is not a whole number"),
        (_soma_triangles_in_floats, "not whole numbers"),
        (_first_section_not_the_soma, "first section is not its soma"),
        (_spine_type_too_short, "count different spines"),
        (_spine_type_not_utf8, "can't be read: UnicodeDecodeError"),
    ],
)
def test_rejects_a_broken_file(directory, change, message):
    path = write_h5(directory / "spines.h5", _with(change))

    with pytest.raises(InvalidSourceError, match=message):
        read_source(path, max_bytes=BUDGET)


def test_rejects_a_file_that_is_not_hdf5(directory):
    path = directory / "spines.h5"
    path.write_bytes(b"not an HDF5 file")

    with pytest.raises(InvalidSourceError, match="not HDF5"):
        read_source(path, max_bytes=BUDGET)


POINTS = f"morphology/{NEURON}/points"


def _write_without(path: Path, name: str) -> h5py.File:
    """The file with every dataset but `name`, open to add it in another way."""
    found = datasets()
    del found[name]
    write_h5(path, found)
    return h5py.File(path, "a")


def test_rejects_an_external_link(directory):
    secret = write_h5(directory / "secret.h5", {"points": datasets()[POINTS]})
    path = directory / "spines.h5"
    with _write_without(path, POINTS) as f:
        f[POINTS] = h5py.ExternalLink(str(secret), "/points")

    with pytest.raises(InvalidSourceError, match="is a link"):
        read_source(path, max_bytes=BUDGET)


def test_rejects_a_soft_link_to_a_group(directory):
    path = write_h5(directory / "spines.h5", datasets())
    with h5py.File(path, "a") as f:
        f.move("soma", "elsewhere")
        f["soma"] = h5py.SoftLink("/elsewhere")

    with pytest.raises(InvalidSourceError, match="`/soma` is a link"):
        read_source(path, max_bytes=BUDGET)


def test_rejects_a_dataset_stored_in_another_file(directory):
    points = datasets()[POINTS]
    raw = directory / "points.bin"
    raw.write_bytes(points.tobytes())
    path = directory / "spines.h5"
    with _write_without(path, POINTS) as f:
        f.create_dataset(
            POINTS, shape=points.shape, dtype=points.dtype, external=[(str(raw), 0, points.nbytes)]
        )

    with pytest.raises(InvalidSourceError, match="stored outside the file"):
        read_source(path, max_bytes=BUDGET)


def test_rejects_a_virtual_dataset(directory):
    points = datasets()[POINTS]
    other = write_h5(directory / "other.h5", {"points": points})
    path = directory / "spines.h5"
    layout = h5py.VirtualLayout(shape=points.shape, dtype=points.dtype)
    layout[:] = h5py.VirtualSource(str(other), "points", shape=points.shape)
    with _write_without(path, POINTS) as f:
        f.create_virtual_dataset(POINTS, layout)

    with pytest.raises(InvalidSourceError, match="stored outside the file"):
        read_source(path, max_bytes=BUDGET)


def test_a_declared_size_over_the_budget_is_not_read(directory):
    path = directory / "spines.h5"
    with _write_without(path, POINTS) as f:
        # Chunked and never written: a few KB on disk, 192 GiB read
        f.create_dataset(POINTS, shape=(2**34, 4), dtype=np.float32, chunks=(1024, 4))
    assert path.stat().st_size < BUDGET

    with pytest.raises(SourceTooLargeError, match=f"`/{POINTS}` takes {2**34 * 16} bytes"):
        read_source(path, max_bytes=BUDGET)


def test_the_budget_counts_every_dataset(directory):
    path = write_h5(directory / "spines.h5", datasets())

    with pytest.raises(SourceTooLargeError):
        read_source(path, max_bytes=1_000)


def test_a_dataset_is_counted_at_the_size_it_is_converted_to(directory):
    found = datasets()
    found[POINTS] = found[POINTS].astype(np.float16)
    path = write_h5(directory / "spines.h5", found)
    # As float32, it alone is over this
    budget = found[POINTS].size * 4 - 1

    with pytest.raises(SourceTooLargeError, match=f"`/{POINTS}` takes {found[POINTS].size * 4}"):
        read_source(path, max_bytes=budget)


def test_rejects_a_truncated_file(directory):
    path = write_h5(directory / "spines.h5", datasets())
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])

    with pytest.raises(InvalidSourceError, match="can't be read"):
        read_source(path, max_bytes=BUDGET)


def test_reads_a_compressed_file_by_the_size_of_its_data(directory):
    found = datasets()
    path = directory / "spines.h5"
    with h5py.File(path, "w") as f:
        for name, values in found.items():
            f.create_dataset(name, data=values, compression="gzip")
    data = sum(v.nbytes for v in found.values())

    assert read_source(path, max_bytes=2 * data).spines == 3
