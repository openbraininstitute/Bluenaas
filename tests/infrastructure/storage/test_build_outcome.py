import unittest

from app.domains.circuit.morphology_pack import NoPackReason
from app.infrastructure.storage.build_outcome import built, info_of, reason_of, refused
from app.infrastructure.storage.morphology_pack import PackInfo


class TestBuildOutcome(unittest.TestCase):
    def test_read_back(self):
        info = PackInfo(size=10, sha256="abc", queue="low")

        self.assertEqual(info_of(built(info), PackInfo), info)
        self.assertIsNone(reason_of(built(info), NoPackReason))
        self.assertEqual(
            reason_of(refused(NoPackReason.NO_MORPHOLOGIES), NoPackReason),
            NoPackReason.NO_MORPHOLOGIES,
        )
        self.assertIsNone(info_of(refused(NoPackReason.NO_MORPHOLOGIES), PackInfo))
        self.assertIsNone(info_of(None, PackInfo))

    def test_one_of_another_release_is_none(self):
        self.assertIsNone(info_of({"info": {"size": 10, "sha256": "abc"}}, PackInfo))
        self.assertIsNone(
            info_of({"info": {"size": 10, "sha256": "abc", "queue": "low", "x": 1}}, PackInfo)
        )
        self.assertIsNone(reason_of({"reason": "unknown"}, NoPackReason))
