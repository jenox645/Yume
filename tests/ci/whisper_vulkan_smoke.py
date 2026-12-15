"""CI smoke test for whisper.cpp on Linux Vulkan (Mesa lavapipe).

Runs WhisperCpp("tiny") on 3 seconds of generated audio, verifies the child
process started on Vulkan, runs transcribe(), and closes it cleanly. When the
whisper-server binary is missing locally, skips with a clear message unless
--require-binary is passed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "server"))
import _whispercpp  # noqa: E402


def _generated_tone(seconds: float = 3.0, hz: float = 440.0) -> np.ndarray:
    """Return mono 16 kHz float32 audio containing a quiet sine tone."""
    samples = int(_whispercpp.SAMPLE_RATE * seconds)
    t = np.arange(samples, dtype=np.float32) / _whispercpp.SAMPLE_RATE
    return (0.1 * np.sin(2.0 * np.pi * hz * t)).astype(np.float32)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Smoke-test whisper.cpp on Vulkan.")
    parser.add_argument(
        "--require-binary",
        action="store_true",
        help="Fail instead of skipping when tools/whisper.cpp/whisper-server is missing (used in CI).",
    )
    args = parser.parse_args(argv)

    # Exercise audio generation and pin lookup even before the binary check.
    audio = _generated_tone(seconds=3.0)
    model_path = _whispercpp.model_file("tiny")

    if not _whispercpp.BINARY.exists():
        msg = f"whisper-server not found at {_whispercpp.BINARY}"
        if args.require_binary:
            print(f"FAIL: {msg}", file=sys.stderr)
            return 1
        print(f"SKIP: {msg}")
        return 0

    print(f"Starting WhisperCpp('tiny') with binary={_whispercpp.BINARY}, model={model_path}")
    try:
        model = _whispercpp.WhisperCpp("tiny")
    except Exception:
        log_path = _whispercpp.LOGS / f"whisper-cpp-{model_path.stem}.log"
        if log_path.exists():
            print("--- whisper-server log ---", file=sys.stderr)
            print(log_path.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
        raise

    try:
        log_text = model._log_path.read_text(encoding="utf-8", errors="replace")
        print("--- whisper-server log ---")
        print(log_text.rstrip())
        assert "using Vulkan" in log_text, f"Expected 'using Vulkan' in {model._log_path}"

        segments, info = model.transcribe(audio)
        lines = list(segments)
        print(f"PASS: Vulkan smoke test succeeded ({len(lines)} segment(s), language={info.language!r})")
    finally:
        model.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
