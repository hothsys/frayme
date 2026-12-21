"""A retry must not destroy the last usable recovered file."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import recovery


class RecoveryReplacement(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name)
        self.source = root / "clip.mp4"
        self.source.write_bytes(b"synthetic source")
        self.out = root / "output"
        self.out.mkdir()
        self.previous = self.out / "clip_recovered.mp4"
        self.previous.write_bytes(b"earlier usable output")
        for method, value in (
            ("_ensure_donor_pool", None),
            ("_donor_files", []),
            ("has_ffmpeg", True),
            ("_probe_output", {}),
            ("_read_rotation", 0),
        ):
            mock = patch.object(recovery, method, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def recover(self):
        return recovery._execute_recovery(str(self.source), output_dir=str(self.out))

    def keep_previous(self):
        self.assertEqual(self.previous.read_bytes(), b"earlier usable output")
        self.assertEqual(list(self.out.iterdir()), [self.previous])

    def test_engine_can_discard_its_failed_candidate_without_touching_previous_file(self):
        def failed_engine(_source, _donor, output_dir, **_kwargs):
            candidate = Path(output_dir) / self.previous.name
            candidate.write_bytes(b"candidate failed to decode")
            candidate.unlink()
            raise ValueError("Decode check failed")

        patched = patch.object(recovery, "recover_no_moov", side_effect=failed_engine)
        with patched, self.assertRaisesRegex(ValueError, "Decode check failed"):
            self.recover()
        self.keep_previous()

    def finished_engine(self, _source, _donor, output_dir, **_kwargs):
        candidate = Path(output_dir) / self.previous.name
        candidate.write_bytes(b"new candidate output")
        return str(candidate), "fixture"

    def test_replacement_that_fails_final_verification_keeps_previous_bytes(self):
        with patch.object(
            recovery, "recover_no_moov", side_effect=self.finished_engine
        ), patch.object(
            recovery, "_check_decodes_cleanly", return_value=(False, "no video frames")
        ), self.assertRaisesRegex(ValueError, "earlier file was kept"):
            self.recover()
        self.keep_previous()

    def test_verified_replacement_updates_final_path_and_leaves_no_scratch(self):
        def verify(candidate):
            self.assertEqual(self.previous.read_bytes(), b"earlier usable output")
            self.assertEqual(Path(candidate).read_bytes(), b"new candidate output")
            self.assertNotEqual(Path(candidate).parent, self.out)
            return True, "all frames decode"

        with patch.object(
            recovery, "recover_no_moov", side_effect=self.finished_engine
        ), patch.object(recovery, "_check_decodes_cleanly", side_effect=verify):
            result = self.recover()
        self.assertEqual(result["output"], str(self.previous))
        self.assertEqual(self.previous.read_bytes(), b"new candidate output")
        self.assertEqual(list(self.out.iterdir()), [self.previous])

    def test_without_verifier_a_replacement_does_not_overwrite(self):
        engine = patch.object(recovery, "recover_no_moov", side_effect=self.finished_engine)
        ffmpeg = patch.object(recovery, "has_ffmpeg", return_value=False)
        expected = self.assertRaisesRegex(ValueError, "earlier recovered file was kept")
        with engine, ffmpeg, expected:
            self.recover()
        self.keep_previous()
