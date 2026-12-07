from pathlib import Path
from typing import Callable

import docker
import redis


def run_ffmpeg_to_hls(
    working_dir: Path,
    job_id: str,
    redis_client: redis.Redis,
    input_source: str,
    duration_seconds: float,
    live_input: bool = False,
    publish_udp_port: bool = False,
    *,
    ffmpeg_image: str,
    work_volume: str,
    udp_input_port: int,
    redact_passphrase: Callable[[str], str],
) -> Path:
    output_dir = working_dir / "hls"
    output_dir.mkdir()

    docker_client = docker.from_env()
    container = None
    last_progress = -1

    try:
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "info",
            "-nostats",
            "-progress",
            "pipe:1",
            "-stats_period",
            "1",
            "-y",
            "-i",
            input_source,
        ]
        if live_input:
            command.extend(["-t", str(duration_seconds)])
            # Bound wall-clock time too, in case the live input stalls.
            command = [
                "timeout",
                "--signal=INT",
                "--kill-after=10s",
                f"{duration_seconds}s",
                *command,
            ]
        command.extend([
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-f",
            "hls",
            "-hls_time",
            "10",
            "-hls_list_size",
            "0",
            "-hls_segment_filename",
            str(output_dir / "segment_%03d.ts"),
            str(output_dir / "playlist.m3u8"),
        ])

        container = docker_client.containers.run(
            image=ffmpeg_image,
            command=command,
            volumes={
                work_volume: {
                    "bind": "/shared-work",
                    "mode": "rw",
                }
            },
            network_mode="bridge" if live_input else "none",
            ports=(
                {f"{udp_input_port}/udp": udp_input_port}
                if publish_udp_port
                else None
            ),
            detach=True,
        )

        for output in container.logs(stream=True, follow=True):
            for line in output.decode("utf-8", errors="replace").splitlines():
                if not line.startswith("out_time="):
                    if line and "=" not in line:
                        print(
                            f"FFmpeg {job_id}: "
                            f"{redact_passphrase(line)}"
                        )
                    continue

                timestamp = line.partition("=")[2]
                try:
                    hours, minutes, seconds = timestamp.split(":")
                    elapsed_seconds = (
                        int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                    )
                except ValueError:
                    continue

                progress = max(
                    0,
                    min(99, int(elapsed_seconds / duration_seconds * 100)),
                )
                if progress > last_progress:
                    redis_client.hset(
                        f"job:{job_id}",
                        mapping={"progress": progress},
                    )
                    last_progress = progress

        result = container.wait()
        expected_exit_codes = {0, 124} if live_input else {0}
        if result.get("StatusCode") not in expected_exit_codes:
            raise RuntimeError(
                f"FFmpeg terminó con código {result.get('StatusCode')}."
            )
    finally:
        try:
            if container is not None:
                container.remove(force=True)
        finally:
            docker_client.close()

    playlist_path = output_dir / "playlist.m3u8"
    if not playlist_path.is_file():
        raise RuntimeError("FFmpeg no generó la playlist HLS.")

    return playlist_path