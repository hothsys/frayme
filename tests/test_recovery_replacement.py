"""A retry must not destroy the last usable recovered file."""

import fcntl
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import jobs, records, recovery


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
        state = patch.dict("os.environ", {"FRAYME_STATE_DIR": str(root / "state")})
        state.start()
        self.addCleanup(state.stop)
        # The earlier output came from this source, so a retry may replace it
        records.remember(str(self.previous), records.source_id(str(self.source)))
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
        self.assertEqual(result["output"], str(self.previous.resolve()))
        self.assertEqual(self.previous.read_bytes(), b"new candidate output")
        self.assertEqual(list(self.out.iterdir()), [self.previous])

    def test_default_destination_is_created_and_used(self):
        destination = self.out.parent / "default-downloads"
        with patch.object(recovery, "DEFAULT_OUTPUT_DIR", str(destination)), patch.object(
            recovery, "recover_no_moov", side_effect=self.finished_engine
        ):
            result = recovery._execute_recovery(str(self.source))
        final_file = destination.resolve() / self.previous.name
        self.assertEqual(result["output"], str(final_file))
        self.assertEqual(final_file.read_bytes(), b"new candidate output")
        self.assertEqual(list(destination.iterdir()), [final_file])

    def test_job_uses_original_directory_when_a_folder_shortcut_changes(self):
        other = self.out.parent / "new-output"
        other.mkdir()
        alias = self.out.parent / "chosen-output"
        try:
            alias.symlink_to(self.out, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"Directory symlinks are unavailable: {error}")

        def finish_and_update_shortcut(candidate):
            self.assertEqual(Path(candidate).parent.parent, self.out.resolve())
            alias.unlink()
            alias.symlink_to(other, target_is_directory=True)
            return True, "all frames decode"

        with patch.object(
            recovery, "recover_no_moov", side_effect=self.finished_engine
        ), patch.object(recovery, "_check_decodes_cleanly", side_effect=finish_and_update_shortcut):
            result = recovery._execute_recovery(str(self.source), output_dir=str(alias))

        self.assertEqual(result["output"], str(self.previous.resolve()))
        self.assertEqual(self.previous.read_bytes(), b"new candidate output")
        self.assertEqual(list(self.out.iterdir()), [self.previous])
        self.assertEqual(list(other.iterdir()), [])

    def test_path_fallback_checks_the_selected_directory_and_saves_a_replacement(self):
        with patch.object(recovery.os, "supports_dir_fd", set()), patch.object(
            recovery, "recover_no_moov", side_effect=self.finished_engine
        ), patch.object(recovery, "_check_decodes_cleanly", return_value=(True, "verified")):
            result = self.recover()
        self.assertEqual(result["output"], str(self.previous.resolve()))
        self.assertEqual(self.previous.read_bytes(), b"new candidate output")

    def test_unavailable_original_destination_is_reported_without_a_replacement(self):
        # A storage interruption is reported before the final write. No real target is moved.
        can_use_destination = True
        same_directory = recovery._same_directory

        def verify(_candidate):
            nonlocal can_use_destination
            can_use_destination = False
            return True, "verified"

        def same(path, earlier):
            if Path(path) == self.out.resolve() and not can_use_destination:
                return False
            return same_directory(path, earlier)

        with patch.object(
            recovery, "recover_no_moov", side_effect=self.finished_engine
        ), patch.object(recovery, "_check_decodes_cleanly", side_effect=verify), patch.object(
            recovery, "_same_directory", side_effect=same
        ), self.assertRaisesRegex(ValueError, "Recovery destination changed or is unavailable"):
            self.recover()
        self.keep_previous()

    def test_without_verifier_a_replacement_does_not_overwrite(self):
        engine = patch.object(recovery, "recover_no_moov", side_effect=self.finished_engine)
        ffmpeg = patch.object(recovery, "has_ffmpeg", return_value=False)
        expected = self.assertRaisesRegex(ValueError, "earlier recovered file was kept")
        with engine, ffmpeg, expected:
            self.recover()
        self.keep_previous()

    def recover_from(self, source, content):
        def engine(_source, _donor, output_dir, **_kwargs):
            candidate = Path(output_dir) / self.previous.name
            candidate.write_bytes(content)
            return str(candidate), "fixture"

        with patch.object(recovery, "recover_no_moov", side_effect=engine), patch.object(
            recovery, "_check_decodes_cleanly", return_value=(True, "verified")
        ):
            return recovery._execute_recovery(str(source), output_dir=str(self.out))

    def second_source(self):
        other = self.source.parent / "other-card" / self.source.name
        other.parent.mkdir()
        other.write_bytes(b"a different video")
        return other

    def test_two_same_named_sources_keep_both_results(self):
        result = self.recover_from(self.second_source(), b"second video")
        self.assertEqual(result["filename"], "clip_recovered_2.mp4")
        self.assertEqual(result["output"], str(self.out.resolve() / "clip_recovered_2.mp4"))
        self.assertEqual(self.previous.read_bytes(), b"earlier usable output")
        self.assertEqual(Path(result["output"]).read_bytes(), b"second video")
        self.assertEqual(len(list(self.out.iterdir())), 2)

    def test_retry_replaces_only_that_source_own_result(self):
        other = self.second_source()
        first = self.recover_from(other, b"second video")
        again = self.recover_from(other, b"second video, retried")
        self.assertEqual(again["output"], first["output"])
        self.assertEqual(self.previous.read_bytes(), b"earlier usable output")
        self.assertEqual(Path(again["output"]).read_bytes(), b"second video, retried")

        # Still found by the retry after the first result has been moved away
        self.previous.unlink()
        third = self.recover_from(other, b"third try")
        self.assertEqual(third["output"], first["output"])
        self.assertEqual(len(list(self.out.iterdir())), 1)

    def test_retry_from_a_copy_of_the_source_replaces_its_result(self):
        copy = self.source.parent / "copied" / self.source.name
        copy.parent.mkdir()
        copy.write_bytes(self.source.read_bytes())
        result = self.recover_from(copy, b"retried from a copy")
        self.assertEqual(result["output"], str(self.previous.resolve()))

    def test_a_file_with_no_matching_record_is_never_replaced(self):
        # Changed since it was recorded: something else is under that name now
        self.previous.write_bytes(b"something the user put here")
        result = self.recover_from(self.source, b"new output")
        self.assertEqual(result["filename"], "clip_recovered_2.mp4")
        self.assertEqual(self.previous.read_bytes(), b"something the user put here")

    def test_another_process_saving_is_waited_for(self):
        other = self.second_source()
        lock = os.open(os.path.join(records.records_dir(), "save.lock"), os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, lock)
        # What the app or the command line holds while it picks a name
        fcntl.flock(lock, fcntl.LOCK_EX)
        results = []
        worker = threading.Thread(
            target=lambda: results.append(self.recover_from(other, b"second video"))
        )
        worker.start()
        worker.join(0.5)
        self.assertEqual(results, [])
        taken = self.out / "clip_recovered_2.mp4"
        taken.write_bytes(b"saved by the other process")
        fcntl.flock(lock, fcntl.LOCK_UN)
        worker.join(10)
        self.assertEqual(results[0]["filename"], "clip_recovered_3.mp4")
        self.assertEqual(taken.read_bytes(), b"saved by the other process")

    def test_without_a_file_lock_nothing_is_replaced(self):
        with patch.object(records.fcntl, "flock", side_effect=OSError("unsupported")):
            result = self.recover_from(self.source, b"retried")
        self.assertRegex(result["filename"], r"^clip_recovered_[0-9a-f]{8}\.mp4$")
        self.assertEqual(self.previous.read_bytes(), b"earlier usable output")
        self.assertEqual(Path(result["output"]).read_bytes(), b"retried")

    def test_rotating_a_result_keeps_it_replaceable_by_its_source(self):
        job = {"status": "done", "result": {"output": str(self.previous)}}

        def rotate(path, _rotation):
            Path(path).write_bytes(b"rotated output, a new size")

        with patch.dict(jobs._recover_jobs, {"1": job}), patch.object(
            jobs, "_apply_rotation", side_effect=rotate
        ), patch.object(jobs, "_read_rotation", return_value=90):
            status, _ = jobs.rotate_output(str(self.previous), 90)
        self.assertEqual(status, 200)
        result = self.recover_from(self.source, b"retried")
        self.assertEqual(result["output"], str(self.previous.resolve()))
