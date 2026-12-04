import tempfile
from pathlib import Path

import numpy as np
import pytest

from app.core.spiny_morphology_pack.source import InvalidSourceError, read_source
from tests.core.spiny_morphology_pack.utils import BOX_CUTS, NEURON, datasets, spines, write_h5


@pytest.fixture
def directory():
    with tempfile.TemporaryDirectory() as name:
        yield Path(name)


def test_reads_the_file(directory):
    source = read_source(write_h5(directory / "spines.h5", datasets()))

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
    ],
)
def test_rejects_a_broken_file(directory, change, message):
    path = write_h5(directory / "spines.h5", _with(change))

    with pytest.raises(InvalidSourceError, match=message):
        read_source(path)


def test_rejects_a_file_that_is_not_hdf5(directory):
    path = directory / "spines.h5"
    path.write_bytes(b"not an HDF5 file")

    with pytest.raises(InvalidSourceError, match="not HDF5"):
        read_source(path)
