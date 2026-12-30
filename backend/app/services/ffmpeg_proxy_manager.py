import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from loguru import logger

from app.core.config import settings


_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_INPUT_SCHEMES = {"rtsp", "rtsps", "rtmp", "rtmps", "http", "https"}
_OUTPUT_SCHEMES = {"rtsp", "rtsps", "rtmp", "rtmps"}
_PROTOCOL_WHITELIST = "rtsp,rtsps,rtmp,rtmps,tcp,udp,rtp,tls,crypto,http,https"
_SUPPORTED_PROFILES = {"copy", "h264_baseline"}


@dataclass
class FfmpegProcessInfo:
    source_id: str
    cmd: str
    started_at: float
    proc: subprocess.Popen


class FfmpegProxyManager:
    """Start FFmpeg only from validated structured media parameters.

    Arbitrary command strings are deliberately not accepted. Callers must supply
    a network input/output URL (and the expected configured hosts), or use the
    constrained local-file entry point for cached MP4 playback.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._procs: dict[str, FfmpegProcessInfo] = {}
        self._generations: dict[str, int] = {}

    @staticmethod
    def _source_id(value: str) -> str:
        sid = str(value or "").strip()
        if not _SOURCE_ID_RE.fullmatch(sid):
            raise ValueError("Invalid FFmpeg source_id")
        return sid

    @staticmethod
    def _binary() -> str:
        configured = str(settings.FFMPEG_BIN or "").strip()
        path = Path(configured).expanduser()
        if not path.is_absolute():
            raise ValueError("FFMPEG_BIN must be an absolute path")
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise ValueError("Configured FFmpeg binary does not exist") from exc
        if resolved.name != "ffmpeg" or not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise ValueError("FFMPEG_BIN must point to an executable named ffmpeg")
        return str(resolved)

    @staticmethod
    def _validate_url(value: str, *, schemes: set[str], expected_host: str, label: str) -> tuple[str, str]:
        url = str(value or "").strip()
        if not url or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url):
            raise ValueError(f"Invalid FFmpeg {label} URL")
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").rstrip(".").lower()
            # Accessing .port validates malformed and out-of-range port values.
            _ = parsed.port
        except ValueError as exc:
            raise ValueError(f"Invalid FFmpeg {label} URL") from exc
        expected = str(expected_host or "").strip().strip("[]").rstrip(".").lower()
        if parsed.scheme.lower() not in schemes or not host or not expected or host != expected:
            raise ValueError(f"FFmpeg {label} URL must use an allowed protocol and the configured host")
        if parsed.fragment:
            raise ValueError(f"FFmpeg {label} URL fragments are not allowed")
        return url, parsed.scheme.lower()

    @staticmethod
    def _profile_args(profile: str) -> list[str]:
        normalized = str(profile or "").strip().lower()
        if normalized not in _SUPPORTED_PROFILES:
            raise ValueError("Unsupported FFmpeg profile; use copy or h264_baseline")
        if normalized == "copy":
            return ["-c", "copy"]
        return [
            "-c:v",
            "libx264",
            "-profile:v",
            "baseline",
            "-bf",
            "0",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-c:a",
            "copy",
        ]

    @staticmethod
    def _seek_args(seek_seconds: float | None) -> list[str]:
        if seek_seconds is None:
            return []
        try:
            value = float(seek_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid FFmpeg seek position") from exc
        if not 0 <= value <= 604800:
            raise ValueError("FFmpeg seek position must be between 0 and 604800 seconds")
        return ["-ss", f"{value:.3f}"]

    def _build_network_args(
        self,
        input_url: str,
        output_url: str,
        *,
        profile: str,
        expected_input_host: str,
        expected_output_host: str,
        seek_seconds: float | None = None,
    ) -> tuple[list[str], tuple[str, ...]]:
        safe_input, input_scheme = self._validate_url(input_url, schemes=_INPUT_SCHEMES, expected_host=expected_input_host, label="input")
        safe_output, output_scheme = self._validate_url(output_url, schemes=_OUTPUT_SCHEMES, expected_host=expected_output_host, label="output")
        args = [
            self._binary(),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-protocol_whitelist",
            _PROTOCOL_WHITELIST,
            *self._seek_args(seek_seconds),
        ]
        if input_scheme in {"rtsp", "rtsps"}:
            args.extend(["-rtsp_transport", "tcp"])
        args.extend(["-i", safe_input, *self._profile_args(profile)])
        if output_scheme in {"rtsp", "rtsps"}:
            args.extend(["-f", "rtsp", "-rtsp_transport", "tcp"])
        else:
            args.extend(["-f", "flv"])
        args.append(safe_output)
        return args, (safe_input, safe_output)

    def start_network(
        self,
        source_id: str,
        input_url: str,
        output_url: str,
        *,
        profile: str = "copy",
        expected_input_host: str,
        expected_output_host: str,
    ) -> FfmpegProcessInfo:
        sid = self._source_id(source_id)
        args, redactions = self._build_network_args(
            input_url,
            output_url,
            profile=profile,
            expected_input_host=expected_input_host,
            expected_output_host=expected_output_host,
        )
        return self._start(sid, args, redactions)

    def start_file(
        self,
        source_id: str,
        input_path: str,
        output_url: str,
        *,
        allowed_file_root: str,
        expected_output_host: str,
        seek_seconds: float = 0,
    ) -> FfmpegProcessInfo:
        sid = self._source_id(source_id)
        root = Path(allowed_file_root).expanduser().resolve()
        try:
            candidate = Path(input_path).expanduser().resolve(strict=True)
            candidate.relative_to(root)
        except (OSError, ValueError) as exc:
            raise ValueError("FFmpeg input file must remain inside the configured media storage directory") from exc
        if not candidate.is_file() or candidate.suffix.lower() != ".mp4":
            raise ValueError("FFmpeg local input must be an existing MP4 file")
        safe_output, output_scheme = self._validate_url(output_url, schemes=_OUTPUT_SCHEMES, expected_host=expected_output_host, label="output")
        args = [
            self._binary(),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-protocol_whitelist",
            "file," + _PROTOCOL_WHITELIST,
            "-re",
            *self._seek_args(seek_seconds),
            "-i",
            str(candidate),
            *self._profile_args("copy"),
        ]
        if output_scheme in {"rtsp", "rtsps"}:
            args.extend(["-f", "rtsp", "-rtsp_transport", "tcp"])
        else:
            args.extend(["-f", "flv"])
        args.append(safe_output)
        return self._start(sid, args, (str(candidate), safe_output))

    def _start(self, sid: str, args: list[str], redactions: tuple[str, ...]) -> FfmpegProcessInfo:
        # A generation token prevents an older concurrent start from replacing a
        # newer start/stop request. Process termination always happens outside
        # the short-lived registry lock.
        with self._lock:
            generation = self._generations.get(sid, 0) + 1
            self._generations[sid] = generation
            previous = self._procs.pop(sid, None)
        if previous:
            self._stop_process(previous)
        try:
            proc = subprocess.Popen(
                args,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                close_fds=True,
            )
        except (FileNotFoundError, OSError, PermissionError) as exc:
            logger.error("FFmpeg start failed: {}", exc)
            raise ValueError(f"FFmpeg 进程启动失败: {exc}") from exc
        info = FfmpegProcessInfo(
            source_id=sid,
            cmd="ffmpeg <structured arguments redacted>",
            started_at=time.time(),
            proc=proc,
        )
        with self._lock:
            superseded = self._generations.get(sid) != generation
            if not superseded:
                self._procs[sid] = info
        if superseded:
            self._stop_process(info)
            raise ValueError("FFmpeg start was superseded by a newer lifecycle request")
        self._attach_logger(info, redactions)
        return info

    def _stop_process(self, info: FfmpegProcessInfo) -> None:
        try:
            if info.proc.poll() is None:
                info.proc.terminate()
                try:
                    info.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    info.proc.kill()
                    info.proc.wait(timeout=5)
        except Exception as exc:
            logger.warning("FFmpeg process stop failed: {}", exc)
        finally:
            try:
                if info.proc.stdout:
                    info.proc.stdout.close()
            except Exception as exc:
                logger.warning("Failed to close FFmpeg stdout pipe: {}", exc)

    def stop(self, source_id: str) -> bool:
        sid = str(source_id or "").strip()
        if not sid:
            return False
        with self._lock:
            self._generations[sid] = self._generations.get(sid, 0) + 1
            info = self._procs.pop(sid, None)
        if info is None:
            return False
        self._stop_process(info)
        return True

    def is_running(self, source_id: str) -> bool:
        sid = str(source_id or "").strip()
        if not sid:
            return False
        with self._lock:
            info = self._procs.get(sid)
        return bool(info and info.proc.poll() is None)

    def get(self, source_id: str) -> FfmpegProcessInfo | None:
        sid = str(source_id or "").strip()
        if not sid:
            return None
        with self._lock:
            return self._procs.get(sid)

    def _attach_logger(self, info: FfmpegProcessInfo, redactions: tuple[str, ...]) -> None:
        def _reader():
            try:
                assert info.proc.stdout is not None
                for line in info.proc.stdout:
                    if not line:
                        continue
                    safe_line = line.rstrip()
                    for secret in redactions:
                        if secret:
                            safe_line = safe_line.replace(secret, "<redacted-url>")
                    logger.info("[ffmpeg:{}] {}", info.source_id, safe_line)
            except Exception as exc:
                logger.warning("FFmpeg log reader failed: {}", exc)

        threading.Thread(target=_reader, daemon=True).start()


ffmpeg_proxy_manager = FfmpegProxyManager()
