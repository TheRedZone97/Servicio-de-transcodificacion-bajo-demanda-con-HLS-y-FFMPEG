import json
import os
import time
import redis
from urllib.parse import quote
from pathlib import Path
from tempfile import TemporaryDirectory
import docker
from minio import Minio
from minio.error import MinioException
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from dotenv import load_dotenv
from .storage import ensure_public_hls_read_policy, upload_hls_to_storage
from .downloader import download_video
from .probe import get_video_duration as _get_video_duration
from .transcoder import run_ffmpeg_to_hls as _run_ffmpeg_to_hls


load_dotenv(Path(__file__).resolve().parents[1] / ".env")

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
QUEUE_NAME = os.getenv("REDIS_QUEUE", "transcode_jobs")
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
def get_video_duration(working_dir: Path) -> float:
    return _get_video_duration(working_dir, FFMPEG_IMAGE, WORK_VOLUME)

def run_ffmpeg_to_hls(
    working_dir: Path,
    job_id: str,
    redis_client: redis.Redis,
    input_source: str,
    duration_seconds: float,
    live_input: bool = False,
    publish_udp_port: bool = False,
) -> Path:
    return _run_ffmpeg_to_hls(
        working_dir,
        job_id,
        redis_client,
        input_source,
        duration_seconds,
        live_input=live_input,
        publish_udp_port=publish_udp_port,
        ffmpeg_image=FFMPEG_IMAGE,
        work_volume=WORK_VOLUME,
        udp_input_port=UDP_INPUT_PORT,
        redact_passphrase=redact_srt_passphrase,
    )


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
                    S3_BUCKET,
                    S3_PUBLIC_URL,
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