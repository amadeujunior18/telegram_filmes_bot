import asyncio
import json
import logging
import os
from pathlib import Path
import time
from typing import Awaitable, Callable, Optional

from utils.text_tools import format_time

logger = logging.getLogger("ZumbiBot")

UHD_MIN_WIDTH = 3840
UHD_MIN_HEIGHT = 2160
DEFAULT_CRF = 22
DEFAULT_PRESET = "medium"
DEFAULT_AUDIO_BITRATE = "192k"

ProgressCallback = Callable[[int, float, str], Awaitable[None]]


async def get_video_info(file_path: str) -> dict:
    """Usa ffprobe para extrair resolução, codec e duração do stream de vídeo."""
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_streams",
        "-select_streams", "v:0",
        file_path,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        data = json.loads(stdout.decode())
        stream = data.get("streams", [{}])[0]
        return {
            "width": int(stream.get("width", 0)),
            "height": int(stream.get("height", 0)),
            "codec": stream.get("codec_name", ""),
            "duration": float(stream.get("duration", 0)),
        }
    except (FileNotFoundError, json.JSONDecodeError, IndexError, ValueError) as e:
        logger.warning(f"⚠️ get_video_info falhou para {file_path}: {e}")
        return {"width": 0, "height": 0, "codec": "", "duration": 0.0}


def is_4k(width: int, height: int) -> bool:
    return width >= UHD_MIN_WIDTH or height >= UHD_MIN_HEIGHT


def _output_path_1080p(input_path: str) -> str:
    """Gera caminho de saída com sufixo _1080p antes da extensão."""
    path = Path(input_path)
    return str(path.parent / f"{path.stem}_1080p{path.suffix}")


async def transcode_to_1080p(
    input_path: str,
    output_path: Optional[str] = None,
    progress_callback: Optional[ProgressCallback] = None,
    crf: int = DEFAULT_CRF,
) -> str:
    """
    Transcodifica o vídeo para 1080p H.265 com áudio AAC.
    Retorna o caminho do arquivo de saída.
    """
    if output_path is None:
        output_path = _output_path_1080p(input_path)

    info = await get_video_info(input_path)
    total_duration = info.get("duration", 0.0)

    cmd = [
        "ffmpeg", "-y",
        "-i", input_path,
        "-c:v", "libx265",
        "-crf", str(crf),
        "-preset", DEFAULT_PRESET,
        "-vf", "scale=-2:1080",
        "-c:a", "aac",
        "-b:a", DEFAULT_AUDIO_BITRATE,
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        output_path,
    ]

    logger.info(f"🎬 Transcodificando: {os.path.basename(input_path)} → {os.path.basename(output_path)}")
    logger.info(f"   Comando: crf={crf} preset={DEFAULT_PRESET} scale=-2:1080")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    start_time = time.monotonic()
    current_time = 0.0
    fps = 0.0

    while True:
        line_bytes = await proc.stdout.readline()
        if not line_bytes:
            break
        line = line_bytes.decode(errors="ignore").strip()

        if line.startswith("out_time_ms="):
            try:
                current_time = int(line.split("=", 1)[1]) / 1_000_000
            except ValueError:
                pass
        elif line.startswith("fps="):
            try:
                fps = float(line.split("=", 1)[1])
            except ValueError:
                pass
        elif line == "progress=end":
            if progress_callback:
                await progress_callback(100, fps, "00:00")
            break
        elif line == "progress=continue" and progress_callback and total_duration > 0:
            percent = min(int(current_time / total_duration * 100), 99)
            elapsed = time.monotonic() - start_time
            if current_time > 0:
                remaining_sec = elapsed * (total_duration - current_time) / current_time
            else:
                remaining_sec = 0.0
            await progress_callback(percent, fps, format_time(remaining_sec))

    await proc.wait()

    if proc.returncode != 0:
        stderr = await proc.stderr.read()
        raise RuntimeError(
            f"ffmpeg falhou (código {proc.returncode}): {stderr.decode(errors='ignore')[-500:]}"
        )

    out_size = os.path.getsize(output_path) / (1024 ** 3)
    in_size = os.path.getsize(input_path) / (1024 ** 3)
    reduction = (1 - out_size / in_size) * 100 if in_size > 0 else 0.0
    logger.info(
        f"✅ Transcodificação concluída: {in_size:.2f}GB → {out_size:.2f}GB ({reduction:.0f}% menor)"
    )
    return output_path
