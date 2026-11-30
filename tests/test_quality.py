"""Guard against a few known sources of non-speech audio."""

import logging
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import torch

import server


class FakeModel:
    def __init__(self, bad_attempts: int = 0) -> None:
        self.bad_attempts = bad_attempts
        self.calls: list[dict] = []

    def generate(self, text: str, **options: object) -> torch.Tensor:
        self.calls.append(options)
        if len(self.calls) <= self.bad_attempts:
            logging.getLogger(
                "chatterbox.models.t3.inference.alignment_stream_analyzer"
            ).warning("🚨 Detected 2x repetition of token 6405")
        return torch.full((1, 24000), 0.1)


class QualityTest(unittest.TestCase):
    def test_stage_direction_is_not_spoken(self) -> None:
        segments = server.build_segments(
            "A short refusal carries weight [0.3s durak]. Adding excuses weakens it.",
        )
        self.assertEqual(
            segments,
            [
                "A short refusal carries weight.",
                "Adding excuses weakens it.",
            ],
        )
        self.assertEqual(
            server.build_segments("Hello. [pause] Next."),
            ["Hello.", "Next."],
        )
        self.assertEqual(
            server.build_segments("[pause] Hello."),
            ["Hello."],
        )
        self.assertEqual(server.build_segments("Hello [pause] world."), ["Hello world."])

    def test_segments_have_no_inserted_pause_even_across_paragraphs(self) -> None:
        self.assertEqual(
            server.build_segments("Hello, world. Next!\n\nLast one."),
            ["Hello, world.", "Next!", "Last one."],
        )

    def test_clean_generation_keeps_requested_parameters(self) -> None:
        model = FakeModel()
        audio, retries, fallback = server._generate_checked_segment(
            model, "Hello world.", "en", 0.8, 0.35, 0.85, threading.Event()
        )
        self.assertEqual((retries, fallback), (0, False))
        self.assertEqual(audio.shape[-1], 24000)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(model.calls[0]["temperature"], 0.85)

    def test_token_loop_retries_with_safer_sampling(self) -> None:
        model = FakeModel(bad_attempts=1)
        _, retries, fallback = server._generate_checked_segment(
            model, "Hello world.", "en", 0.8, 0.35, 0.85, threading.Event()
        )
        self.assertEqual(retries, 1)
        self.assertFalse(fallback)
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(model.calls[1]["temperature"], 0.85)
        self.assertEqual(model.calls[1]["cfg_weight"], 0.45)
        self.assertEqual(model.calls[1]["top_p"], 0.90)

    def test_repeated_token_loop_tries_third_setting(self) -> None:
        model = FakeModel(bad_attempts=2)
        _, retries, fallback = server._generate_checked_segment(
            model, "Hello world.", "en", 0.8, 0.35, 0.85, threading.Event()
        )
        self.assertEqual((retries, fallback), (2, False))
        self.assertEqual(len(model.calls), 3)
        self.assertTrue(all(call["temperature"] == 0.85 for call in model.calls))

    def test_all_warned_selects_most_complete_usable_candidate(self) -> None:
        class VariedModel:
            def __init__(self) -> None:
                self.calls = 0

            def generate(self, text: str, **options: object) -> torch.Tensor:
                self.calls += 1
                server._ALIGNMENT_LOG.warning("Detected 2x repetition of token 6405")
                frames = (2400, 24000, 4800)[self.calls - 1]
                return torch.full((1, frames), 0.1)

        model = VariedModel()
        audio, retries, fallback = server._generate_checked_segment(
            model, "Hello world.", "en", 0.65, 0.5, 0.8, threading.Event()
        )
        self.assertEqual((retries, fallback), (2, True))
        self.assertEqual(audio.shape[-1], 24000)

    def test_long_noisy_tail_is_retried_even_without_token_warning(self) -> None:
        sr = 24000
        speech = 0.03 * np.sin(2 * np.pi * 220 * np.arange(2 * sr) / sr)
        rumble = 0.004 * np.sin(2 * np.pi * 60 * np.arange(int(1.5 * sr)) / sr)
        noisy_take = torch.from_numpy(np.r_[speech, rumble].astype("float32")).unsqueeze(0)
        clean_take = torch.from_numpy(speech.astype("float32")).unsqueeze(0)
        score, suspect = server._candidate_quality(noisy_take, "Some example words.", sr)
        self.assertTrue(suspect)
        self.assertLess(score, server._candidate_quality(clean_take, "Some example words.", sr)[0])

        class TailModel:
            def __init__(self) -> None:
                self.calls = 0

            def generate(self, text: str, **options: object) -> torch.Tensor:
                self.calls += 1
                if self.calls == 1:
                    server._ALIGNMENT_LOG.warning(
                        "forcing EOS token, long_tail=tensor(True), "
                        "alignment_repetition=tensor(False), token_repetition=False"
                    )
                return noisy_take if self.calls == 1 else clean_take

        model = TailModel()
        selected, retries, risky = server._generate_checked_segment(
            model, "Some example words.", "en", 0.65, 0.5, 0.8, threading.Event(), sr
        )
        self.assertEqual((retries, risky), (1, False))
        self.assertEqual(model.calls, 2)
        self.assertEqual(selected.shape[-1], 2 * sr)

    def test_short_fricative_and_normal_decay_are_not_flagged(self) -> None:
        sr = 24000
        speech = 0.03 * np.sin(2 * np.pi * 220 * np.arange(2 * sr) / sr)
        short_decay = np.zeros(int(0.25 * sr))
        audio = torch.from_numpy(np.r_[speech, short_decay].astype("float32")).unsqueeze(0)
        self.assertFalse(server._candidate_quality(audio, "Some example words.", sr)[1])

    def test_long_hiss_and_long_quiet_tail_are_flagged(self) -> None:
        sr = 24000
        speech = 0.03 * np.sin(2 * np.pi * 220 * np.arange(2 * sr) / sr)
        hiss = 0.004 * np.sin(2 * np.pi * 7000 * np.arange(int(1.5 * sr)) / sr)
        for tail in (hiss, np.zeros(int(1.5 * sr))):
            wav = torch.from_numpy(np.r_[speech, tail].astype("float32")).unsqueeze(0)
            self.assertTrue(server._candidate_quality(wav, "Some example words.", sr)[1])

    def test_late_token_loop_continues_with_best_take(self) -> None:
        import soundfile as sf

        class LateFailureModel:
            def __init__(self) -> None:
                self.calls = 0

            def generate(self, text: str, **options: object) -> torch.Tensor:
                self.calls += 1
                if self.calls > 1:
                    server._ALIGNMENT_LOG.warning("Detected 2x repetition of token 6405")
                return torch.full((1, 2400), 0.1)

        model = LateFailureModel()
        job_id = "a" * 32
        job = {
            "id": job_id, "cancel": threading.Event(), "created_at": time.time(),
            "status": "queued", "chunks_done": 0, "progress": 0.0,
        }
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(server, "OUTPUTS_DIR", Path(directory)),
                patch.object(server.MODEL, "model", model),
                patch.object(server.MODEL, "status", "ready"),
                patch.object(server.MODEL, "sr", 24000),
                patch.object(server.MODEL, "builtin_conds", object()),
                patch.object(server.MODEL, "device", "cpu"),
            ):
                server.MODEL.ready.set()
                server._run_job(
                    job, "First sentence. Second sentence.", "en",
                    0.65, 0.5, 0.8, "default", None, None,
                )
                meta = json.loads((Path(directory) / f"{job_id}.json").read_text())
                info = sf.info(str(Path(directory) / f"{job_id}.wav"))
                self.assertEqual(job["status"], "done")
                self.assertEqual(job["chunks_done"], 2)
                self.assertEqual(job["stage"], "Tamamlandı")
                self.assertEqual(meta["chunks_completed"], 2)
                self.assertEqual(meta["quality_fallback_segments"], [2])
                self.assertFalse(meta["incomplete"])
                self.assertEqual(meta["text"], "First sentence. Second sentence.")
                self.assertEqual(meta["temperature"], 0.8)
                self.assertNotIn("pause_style", meta)
                self.assertEqual(info.frames, 2400 * 2)
                self.assertEqual(model.calls, 4)


if __name__ == "__main__":
    unittest.main()
