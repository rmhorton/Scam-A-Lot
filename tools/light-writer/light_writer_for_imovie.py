#!/usr/bin/env python3
"""Convert Light Writer video exports into iMovie editing copies."""
import argparse
import re
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory


def read_frame_rate(source):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=avg_frame_rate", "-of", "default=nw=1:nk=1",
         str(source)],
        capture_output=True,
        text=True,
        check=True,
    )
    raw = result.stdout.strip()
    if not re.fullmatch(r"[1-9]\d*/[1-9]\d*", raw):
        raise ValueError("Could not read the source frame rate.")
    return Fraction(raw)


def convert(source, prores):
    source = source.resolve(strict=True)
    suffix = "-imovie-prores.mov" if prores else "-imovie.mp4"
    destination = source.with_name(source.stem + suffix)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Editing copy already exists: {destination}")
    rate = read_frame_rate(source)
    timescale = rate.numerator if rate.denominator > 1 else rate.numerator * 1000
    if prores:
        codecs = ["-c:v", "prores_ks", "-profile:v", "1",
                  "-pix_fmt", "yuv422p10le", "-c:a", "pcm_s16le"]
    else:
        codecs = ["-c:v", "libx264", "-preset", "medium", "-crf", "16",
                  "-pix_fmt", "yuv420p", "-profile:v", "high",
                  "-g", str(max(1, round(rate))), "-bf", "0", "-sc_threshold", "0",
                  "-c:a", "aac", "-b:a", "192k"]
    with TemporaryDirectory(prefix=".light-writer-", dir=destination.parent) as directory:
        temp = Path(directory) / destination.name
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
             "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?", *codecs,
             "-r", str(rate), "-fps_mode", "cfr", "-video_track_timescale",
             str(timescale), "-movflags", "+faststart", str(temp)],
            check=True,
        )
        # Publish only the finished clip and refuse to replace an existing copy.
        subprocess.run(["mv", "-n", str(temp), str(destination)], check=True)
        if temp.exists():
            raise FileExistsError(f"Editing copy already exists: {destination}")
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prores", action="store_true", help="write ProRes LT .mov files")
    parser.add_argument("clips", nargs="+", type=Path, help="one or more Light Writer exports")
    args = parser.parse_args()
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        parser.exit(1, "This script requires ffmpeg and ffprobe. On a Mac with Homebrew, run: brew install ffmpeg\n")
    failed = False
    for clip in args.clips:
        try:
            print(convert(clip, args.prores), flush=True)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"{clip}: {getattr(error, 'stderr', None) or error}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
