from docker.types import LogConfig
import docker
from pathlib import Path


def get_video_duration(working_dir: Path, ffmpeg_image: str, work_volume: str) -> float:
    docker_client = docker.from_env()
    try:
        output = docker_client.containers.run(
            log_config=LogConfig(type="json-file"),
            image=ffmpeg_image,
            command=[
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(working_dir / "source_video")
            ],
            volumes={
                work_volume: {
                    "bind": "/shared-work",
                    "mode": "rw",
                }
            },
            network_mode="none",
            remove=True,
        )
    finally:
        docker_client.close()

    try:
        duration_seconds = float(output.decode("utf-8").strip())
    except (UnicodeDecodeError, ValueError) as error:
        raise RuntimeError(
            "FFprobe no pudo determinar la duración del video."
        ) from error

    if not duration_seconds > 0:
        raise RuntimeError("La duración del video no es válida.")

    return duration_seconds