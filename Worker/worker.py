import json
import os
import time
import redis
import ipaddress
import socket
from urllib.parse import quote, urlsplit
from pathlib import Path
import requests
from tempfile import TemporaryDirectory
import docker
from minio import Minio
from minio.error import MinioException, S3Error
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from dotenv import load_dotenv
from docker.types import LogConfig


load_dotenv(Path(__file__).resolve().parents[1] / ".env")

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
QUEUE_NAME = os.getenv("REDIS_QUEUE", "transcode_jobs")
MAX_DOWNLOAD_BYTES = 1_000_000_000
FFMPEG_IMAGE = "local/ffmpeg-transcoder:dev"
S3_ENDPOINT = os.getenv("S3_ENDPOINT", "127.0.0.1:8333")
S3_PUBLIC_URL = os.getenv("S3_PUBLIC_URL", f"http://{S3_ENDPOINT}")
S3_ACCESS_KEY = os.getenv("AWS_ACCESS_KEY_ID")
S3_SECRET_KEY = os.getenv("AWS_SECRET_ACCESS_KEY")
S3_BUCKET = os.getenv("S3_BUCKET", "hls-output")
WORK_VOLUME = os.getenv("WORK_VOLUME", "transcoder_work")
UDP_INPUT_PORT = int(os.getenv("UDP_INPUT_PORT", "1236"))
UDP_FIFO_SIZE_PACKETS = 65_536
SRT_LATENCY_MICROSECONDS = 1_000_000
SRT_LISTENER_HOST = os.getenv("SRT_LISTENER_HOST", "").strip()
SRT_LISTENER_PORT = int(os.getenv("SRT_LISTENER_PORT", "8250"))
SRT_PASSPHRASE = os.getenv("SRT_PASSPHRASE", "")
SRT_PBKEYLEN = os.getenv("SRT_PBKEYLEN", "16")
MAX_CAPTURE_DURATION_SECONDS = 60 * 60

if not 1 <= UDP_INPUT_PORT <= 65535:
    raise ValueError("UDP_INPUT_PORT debe estar entre 1 y 65535.")
if not 1 <= SRT_LISTENER_PORT <= 65535:
    raise ValueError("SRT_LISTENER_PORT debe estar entre 1 y 65535.")


def redact_srt_passphrase(value: str) -> str:
    if not SRT_PASSPHRASE:
        return value
    encoded_passphrase = quote(SRT_PASSPHRASE, safe="")
    return value.replace(encoded_passphrase, "[redacted]").replace(
        SRT_PASSPHRASE,
        "[redacted]",
    )


def build_srt_caller_url() -> str:
    if not SRT_LISTENER_HOST:
        raise ValueError("Configura SRT_LISTENER_HOST en .env.")

    srt_url = (
        f"srt://{SRT_LISTENER_HOST}:{SRT_LISTENER_PORT}"
        f"?mode=caller&transtype=live"
        f"&latency={SRT_LATENCY_MICROSECONDS}"
    )
    if not SRT_PASSPHRASE:
        return srt_url
    if not 10 <= len(SRT_PASSPHRASE) <= 79:
        raise ValueError(
            "SRT_PASSPHRASE debe tener entre 10 y 79 caracteres."
        )
    if SRT_PBKEYLEN not in {"16", "24", "32"}:
        raise ValueError("SRT_PBKEYLEN debe ser 16, 24 o 32.")

    return (
        f"{srt_url}&passphrase={quote(SRT_PASSPHRASE, safe='')}"
        f"&pbkeylen={SRT_PBKEYLEN}"
    )

def validate_public_video_url(video_url: str) -> None:
    parsed_url = urlsplit(video_url)

    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
        raise ValueError("La URL debe ser HTTP o HTTPS.")

    addresses = socket.getaddrinfo(
        parsed_url.hostname,
        None,
        type=socket.SOCK_STREAM,
    )

    if not addresses:
        raise ValueError("No se pudo resolver el host de la URL.")

    for address in addresses:
        ip_address = ipaddress.ip_address(address[4][0])
        if not ip_address.is_global:
            raise ValueError("La URL debe apuntar a una dirección pública.")
def download_video(video_url: str, destination: Path) -> int:
    validate_public_video_url(video_url)
    downloaded_bytes = 0

    with requests.get(
        video_url,
        stream=True,
        timeout=(5, 30),
        allow_redirects=False,
    ) as response:
        if 300 <= response.status_code < 400:
            raise ValueError("No se permiten redirecciones.")

        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
        if not (
            content_type.startswith("video/")
            or content_type == "application/octet-stream"
        ):
            raise ValueError("La URL no devolvió un archivo de video.")

        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > MAX_DOWNLOAD_BYTES:
            raise ValueError("El video supera el límite de 1 GB.")

        with destination.open("wb") as video_file:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue

                downloaded_bytes += len(chunk)
                if downloaded_bytes > MAX_DOWNLOAD_BYTES:
                    raise ValueError("El video supera el límite de 1 GB.")

                video_file.write(chunk)

    return downloaded_bytes

def get_video_duration(working_dir: Path) -> float:
    docker_client = docker.from_env()
    try:
        output = docker_client.containers.run(
            log_config=LogConfig(type="json-file"),
            image=FFMPEG_IMAGE,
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
                WORK_VOLUME: {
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

def run_ffmpeg_to_hls(
    working_dir: Path,
    job_id: str,
    redis_client: redis.Redis,
    input_source: str,
    duration_seconds: float,
    live_input: bool = False,
    publish_udp_port: bool = False,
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
            image=FFMPEG_IMAGE,
            command=command,
            volumes={
                WORK_VOLUME: {
                    "bind": "/shared-work",
                    "mode": "rw",
                }
            },
            network_mode="bridge" if live_input else "none",
            ports=(
                {f"{UDP_INPUT_PORT}/udp": UDP_INPUT_PORT}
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
                            f"{redact_srt_passphrase(line)}"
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


def transcode_to_hls(
    working_dir: Path,
    job_id: str,
    redis_client: redis.Redis,
) -> Path:
    duration_seconds = get_video_duration(working_dir)
    return run_ffmpeg_to_hls(
        working_dir,
        job_id,
        redis_client,
        str(working_dir / "source_video"),
        duration_seconds,
    )


def transcode_udp_stream_to_hls(
    working_dir: Path,
    job_id: str,
    redis_client: redis.Redis,
    duration_seconds: int,
) -> Path:
    if not 60 <= duration_seconds <= MAX_CAPTURE_DURATION_SECONDS:
        raise ValueError("La captura UDP debe durar entre 1 y 60 minutos.")

    return run_ffmpeg_to_hls(
        working_dir,
        job_id,
        redis_client,
        (
            f"udp://@:{UDP_INPUT_PORT}"
            f"?fifo_size={UDP_FIFO_SIZE_PACKETS}&overrun_nonfatal=1"
        ),
        duration_seconds,
        live_input=True,
        publish_udp_port=True,
    )


def transcode_srt_stream_to_hls(
    working_dir: Path,
    job_id: str,
    redis_client: redis.Redis,
    duration_seconds: int,
) -> Path:
    if not 60 <= duration_seconds <= MAX_CAPTURE_DURATION_SECONDS:
        raise ValueError("La captura SRT debe durar entre 1 y 60 minutos.")

    return run_ffmpeg_to_hls(
        working_dir,
        job_id,
        redis_client,
        build_srt_caller_url(),
        duration_seconds,
        live_input=True,
    )


def upload_hls_to_storage(
    s3_client: Minio,
    hls_dir: Path,
    job_id: str,
) -> str:
    playlist_path = hls_dir / "playlist.m3u8"
    segment_paths = sorted(hls_dir.glob("segment_*.ts"))

    if not playlist_path.is_file():
        raise RuntimeError("No se encontró la playlist HLS.")
    if not segment_paths:
        raise RuntimeError("No se encontraron segmentos HLS.")

    object_prefix = f"jobs/{job_id}/"

    for segment_path in segment_paths:
        s3_client.fput_object(
            S3_BUCKET,
            f"{object_prefix}{segment_path.name}",
            str(segment_path),
            content_type="video/mp2t",
        )

    s3_client.fput_object(
        S3_BUCKET,
        f"{object_prefix}{playlist_path.name}",
        str(playlist_path),
        content_type="application/vnd.apple.mpegurl",
    )

    return (
        f"{S3_PUBLIC_URL.rstrip('/')}/{S3_BUCKET}/"
        f"{object_prefix}{playlist_path.name}"
    )


def ensure_public_hls_read_policy(s3_client: Minio, bucket_name: str) -> None:
    try:
        policy = json.loads(s3_client.get_bucket_policy(bucket_name))
    except S3Error as error:
        if error.code != "NoSuchBucketPolicy":
            raise
        policy = {}

    statements = policy.get("Statement", [])
    if isinstance(statements, dict):
        statements = [statements]
    if not isinstance(statements, list):
        raise ValueError(f"Política S3 inválida para el bucket {bucket_name}.")

    statements = [
        statement
        for statement in statements
        if statement.get("Sid") != "PublicHlsReadOnly"
    ]
    statements.append(
        {
            "Sid": "PublicHlsReadOnly",
            "Effect": "Allow",
            "Principal": "*",
            "Action": "s3:GetObject",
            "Resource": f"arn:aws:s3:::{bucket_name}/jobs/*",
        }
    )
    policy["Version"] = policy.get("Version", "2012-10-17")
    policy["Statement"] = statements
    s3_client.set_bucket_policy(bucket_name, json.dumps(policy))


def main():
    client = redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        decode_responses=True,
        socket_timeout=None,
    )
    client.ping()
    if not S3_ACCESS_KEY or not S3_SECRET_KEY:
        raise RuntimeError(
            "Configura AWS_ACCESS_KEY_ID y AWS_SECRET_ACCESS_KEY en .env."
        )

    s3_client = Minio(
        S3_ENDPOINT,
        access_key=S3_ACCESS_KEY,
        secret_key=S3_SECRET_KEY,
        secure=False,
    )

    if not s3_client.bucket_exists(S3_BUCKET):
        raise RuntimeError(f"No existe el bucket S3: {S3_BUCKET}")
    ensure_public_hls_read_policy(s3_client, S3_BUCKET)
    print(f"Worker escuchando la cola {QUEUE_NAME}")


    while True:
        try:
            job_item = client.blpop(QUEUE_NAME, timeout=0)
        except (redis.exceptions.TimeoutError, redis.exceptions.ConnectionError) as error:
            print(f"Conexión con Redis interrumpida: {error}. Reintentando en 2 segundos.")
            time.sleep(2)
            continue

        _, raw_job = job_item
        job = json.loads(raw_job)
        job_id = job["job_id"]

        client.hset(f"job:{job_id}", mapping={"status": "processing"})
        print(f"Trabajo recibido: {job_id}")

        try:
            with TemporaryDirectory(dir="/shared-work") as temp_dir:
                working_dir = Path(temp_dir)
                source_type = job.get("source_type", "http")
                if source_type == "udp":
                    duration_seconds = job.get("capture_duration_seconds")
                    if not isinstance(duration_seconds, int):
                        raise ValueError(
                            "El trabajo UDP no tiene una duración de captura válida."
                        )
                    playlist_path = transcode_udp_stream_to_hls(
                        working_dir,
                        job_id,
                        client,
                        duration_seconds,
                    )
                elif source_type == "srt":
                    duration_seconds = job.get("capture_duration_seconds")
                    if not isinstance(duration_seconds, int):
                        raise ValueError(
                            "El trabajo SRT no tiene una duración de captura válida."
                        )
                    playlist_path = transcode_srt_stream_to_hls(
                        working_dir,
                        job_id,
                        client,
                        duration_seconds,
                    )
                elif source_type == "http":
                    destination = working_dir / "source_video"
                    downloaded_bytes = download_video(
                        job["video_url"],
                        destination,
                    )
                    print(f"Descarga terminada: {downloaded_bytes} bytes.")
                    playlist_path = transcode_to_hls(
                        working_dir,
                        job_id,
                        client,
                    )
                else:
                    raise ValueError(f"Tipo de fuente no soportado: {source_type}")
                print(f"Playlist HLS generada: {playlist_path.name}")
                playlist_url = upload_hls_to_storage(
                    s3_client,
                    playlist_path.parent,
                    job_id,
                )
                print(f"Playlist HLS almacenada: {playlist_url}")
            client.hset(
                f"job:{job_id}",
                mapping={
                    "status": "completed",
                    "progress": 100,
                    "playlist_url": playlist_url,
                },
            )
        except (requests.RequestException,
            docker.errors.DockerException,
            MinioException,
            Urllib3HTTPError,
            ValueError,
            OSError,
            RuntimeError,) as error:
            
            client.hset(f"job:{job_id}", mapping={"status": "failed"})
            if isinstance(error, docker.errors.APIError):
                detail = str(error)
            elif isinstance(error, requests.RequestException):
                detail = type(error).__name__
            else:
                detail = str(error)
            detail = redact_srt_passphrase(detail)
            print(f"Trabajo {job_id} falló: {detail}")
            continue


if __name__ == "__main__":
    main()