import json
from pathlib import Path
from minio import Minio
from minio.error import S3Error


def upload_hls_to_storage(bucket_name: str, public_url: str,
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
            bucket_name,
            f"{object_prefix}{segment_path.name}",
            str(segment_path),
            content_type="video/mp2t",
        )

    s3_client.fput_object(
        bucket_name,
        f"{object_prefix}{playlist_path.name}",
        str(playlist_path),
        content_type="application/vnd.apple.mpegurl",
    )

    return (
        f"{public_url.rstrip('/')}/{bucket_name}/"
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
