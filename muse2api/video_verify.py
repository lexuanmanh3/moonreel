"""Validate downloaded Muse video before reporting a successful task."""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess


class VideoVerificationError(RuntimeError):
    pass


def verify_video(path: str) -> None:
    """Require an actual, decodable local video, not just a MIME type or filename."""
    invalid = "Tệp nhận được không phải video MP4, MOV hoặc WebM phát được."
    try:
        source = Path(path)
        if str(source).startswith(("//", "\\\\")) or not source.is_file():
            raise VideoVerificationError("Không tìm thấy tệp video cục bộ để xác minh.")
        suffix = source.suffix.lower()
        if suffix not in (".mp4", ".mov", ".webm"):
            raise VideoVerificationError(invalid)
        # The Matroska demuxer also accepts MKV. Require WebM's EBML DocType.
        if suffix == ".webm":
            with source.open("rb") as handle:
                header = handle.read(4096)
            if not header.startswith(b"\x1a\x45\xdf\xa3") or b"\x42\x82\x84webm" not in header:
                raise VideoVerificationError(invalid)
        # Force the expected demuxer so a playlist disguised as a movie cannot
        # load other resources. Uppercase V excludes cover art and thumbnails.
        demuxer = "matroska" if suffix == ".webm" else "mov"
        command = [
            "ffprobe", "-v", "error", "-protocol_whitelist", "file",
            "-f", demuxer, "-select_streams", "V:0", "-count_frames",
            "-show_entries", "stream=width,height,duration,nb_read_frames:format=duration:format_tags=major_brand",
            "-of", "json", "-i", str(source.absolute()),
        ]
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode or result.stderr.strip():
            raise VideoVerificationError(invalid)
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        brand = data["format"].get("tags", {}).get("major_brand", "").lower()
        if brand.startswith(("3gp", "3g2", "mj2", "m4a", "avif", "heic")):
            raise VideoVerificationError(invalid)
        duration = float(stream.get("duration") or data["format"]["duration"])
        if not (math.isfinite(duration) and duration > 0 and int(stream["width"]) > 0
                and int(stream["height"]) > 0 and int(stream["nb_read_frames"]) > 1):
            raise VideoVerificationError(invalid)
    except FileNotFoundError as exc:
        if exc.filename and exc.filename != "ffprobe":
            raise VideoVerificationError(invalid) from None
        raise VideoVerificationError("Không tìm thấy ffprobe. Cần cài FFmpeg để xác minh video.") from None
    except subprocess.TimeoutExpired:
        raise VideoVerificationError("Hết thời gian xác minh video bằng ffprobe.") from None
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise VideoVerificationError(invalid) from None
