import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from API import main as api_main
from API.main import CreateJobRequest, validate_source_request
from Worker import worker


class HlsBucketPolicyTests(unittest.TestCase):
    def test_public_read_is_limited_to_jobs_and_preserves_other_statements(self):
        class FakeS3Client:
            def __init__(self):
                self.policy = {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Sid": "ExistingStatement",
                            "Effect": "Allow",
                            "Principal": {"AWS": "existing-user"},
                            "Action": "s3:PutObject",
                            "Resource": "arn:aws:s3:::hls-output/*",
                        }
                    ],
                }

            def get_bucket_policy(self, bucket_name):
                self.bucket_name = bucket_name
                return json.dumps(self.policy)

            def set_bucket_policy(self, bucket_name, policy):
                self.bucket_name = bucket_name
                self.policy = json.loads(policy)

        s3_client = FakeS3Client()

        worker.ensure_public_hls_read_policy(s3_client, "hls-output")

        self.assertEqual(s3_client.bucket_name, "hls-output")
        statements = s3_client.policy["Statement"]
        self.assertEqual(statements[0]["Sid"], "ExistingStatement")
        self.assertEqual(
            statements[1],
            {
                "Sid": "PublicHlsReadOnly",
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "arn:aws:s3:::hls-output/jobs/*",
            },
        )


class SourceValidationTests(unittest.TestCase):
    def test_udp_source_uses_configured_port_and_duration(self):
        request = CreateJobRequest(
            video_url="udp://@:1236",
            capture_duration_minutes=60,
        )

        self.assertEqual(
            validate_source_request(request),
            ("udp://@:1236", "udp", 3600),
        )

    def test_udp_source_rejects_another_port_or_missing_duration(self):
        invalid_requests = (
            CreateJobRequest(
                video_url="udp://@:1237",
                capture_duration_minutes=1,
            ),
            CreateJobRequest(video_url="udp://@:1236"),
        )

        for request in invalid_requests:
            with self.subTest(video_url=request.video_url):
                with self.assertRaises(HTTPException):
                    validate_source_request(request)

    def test_srt_source_uses_configured_port_and_duration(self):
        request = CreateJobRequest(
            video_url="srt://192.168.8.50:8250",
            capture_duration_minutes=60,
        )

        with patch.object(api_main, "SRT_LISTENER_HOST", "192.168.8.50"):
            self.assertEqual(
                validate_source_request(request),
                ("srt://192.168.8.50:8250", "srt", 3600),
            )

    def test_srt_source_rejects_another_port_or_missing_duration(self):
        invalid_requests = (
            CreateJobRequest(
                video_url="srt://192.168.8.50:8251",
                capture_duration_minutes=1,
            ),
            CreateJobRequest(video_url="srt://192.168.8.51:8250"),
            CreateJobRequest(video_url="srt://192.168.8.50:8250"),
        )

        with patch.object(api_main, "SRT_LISTENER_HOST", "192.168.8.50"):
            for request in invalid_requests:
                with self.subTest(video_url=request.video_url):
                    with self.assertRaises(HTTPException):
                        validate_source_request(request)

    def test_capture_duration_is_limited_to_one_hour(self):
        for duration in (0, 61):
            with self.subTest(duration=duration):
                with self.assertRaises(ValidationError):
                    CreateJobRequest(
                        video_url="udp://@:1236",
                        capture_duration_minutes=duration,
                    )

    def test_http_source_rejects_capture_duration(self):
        request = CreateJobRequest(
            video_url="https://example.com/video.mp4",
            capture_duration_minutes=1,
        )

        with self.assertRaises(HTTPException):
            validate_source_request(request)

    def test_http_source_remains_supported(self):
        request = CreateJobRequest(
            video_url="https://example.com/video.mp4",
        )

        self.assertEqual(
            validate_source_request(request),
            ("https://example.com/video.mp4", "http", None),
        )


class UdpTranscodeTests(unittest.TestCase):
    def test_udp_capture_publishes_port_and_builds_hls(self):
        class FakeContainer:
            def logs(self, stream, follow):
                assert stream and follow
                return iter([b"out_time=01:00:00.000\n"])

            def wait(self):
                return {"StatusCode": 124}

            def remove(self, force):
                self.was_removed = force

        class FakeContainers:
            options = None

            def run(self, **options):
                self.options = options
                playlist_path = Path(options["command"][-1])
                playlist_path.write_text("#EXTM3U\n", encoding="utf-8")
                return FakeContainer()

        class FakeDockerClient:
            def __init__(self):
                self.containers = FakeContainers()

            def close(self):
                pass

        docker_client = FakeDockerClient()
        progress_updates = []

        class FakeRedis:
            def hset(self, key, mapping):
                progress_updates.append((key, mapping["progress"]))

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(worker.docker, "from_env", return_value=docker_client):
                playlist = worker.transcode_udp_stream_to_hls(
                    Path(temp_dir),
                    "job-id",
                    FakeRedis(),
                    3600,
                )
            playlist_exists = playlist.is_file()

        options = docker_client.containers.options
        self.assertTrue(playlist_exists)
        self.assertEqual(options["network_mode"], "bridge")
        self.assertEqual(options["ports"], {"1236/udp": 1236})
        self.assertEqual(options["command"][0], "timeout")
        self.assertIn(
            "udp://@:1236?fifo_size=65536&overrun_nonfatal=1",
            options["command"],
        )
        duration_index = options["command"].index("-t")
        self.assertEqual(options["command"][duration_index + 1], "3600")
        self.assertEqual(progress_updates[-1][1], 99)

    def test_srt_capture_calls_configured_host_without_publishing_port(self):
        class FakeContainer:
            def logs(self, stream, follow):
                assert stream and follow
                return iter([])

            def wait(self):
                return {"StatusCode": 124}

            def remove(self, force):
                self.was_removed = force

        class FakeContainers:
            options = None

            def run(self, **options):
                self.options = options
                playlist_path = Path(options["command"][-1])
                playlist_path.write_text("#EXTM3U\n", encoding="utf-8")
                return FakeContainer()

        class FakeDockerClient:
            def __init__(self):
                self.containers = FakeContainers()

            def close(self):
                pass

        docker_client = FakeDockerClient()
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(worker.docker, "from_env", return_value=docker_client),
                patch.object(worker, "SRT_LISTENER_HOST", "192.168.8.50"),
                patch.object(worker, "SRT_LISTENER_PORT", 8250),
                patch.object(worker, "SRT_PASSPHRASE", ""),
            ):
                playlist = worker.transcode_srt_stream_to_hls(
                    Path(temp_dir),
                    "job-id",
                    None,
                    3600,
                )
            playlist_exists = playlist.is_file()

        options = docker_client.containers.options
        self.assertTrue(playlist_exists)
        self.assertEqual(options["network_mode"], "bridge")
        self.assertIsNone(options["ports"])
        self.assertIn(
            "srt://192.168.8.50:8250?mode=caller&transtype=live&latency=1000000",
            options["command"],
        )
        duration_index = options["command"].index("-t")
        self.assertEqual(options["command"][duration_index + 1], "3600")

    def test_srt_caller_encodes_and_redacts_passphrase(self):
        passphrase = "secret!pass&phrase"
        with (
            patch.object(worker, "SRT_LISTENER_HOST", "192.168.8.50"),
            patch.object(worker, "SRT_LISTENER_PORT", 8250),
            patch.object(worker, "SRT_PASSPHRASE", passphrase),
            patch.object(worker, "SRT_PBKEYLEN", "16"),
        ):
            srt_url = worker.build_srt_caller_url()
            redacted_url = worker.redact_srt_passphrase(srt_url)

        self.assertIn("passphrase=secret%21pass%26phrase", srt_url)
        self.assertNotIn(passphrase, srt_url)
        self.assertNotIn(passphrase, redacted_url)
        self.assertNotIn("secret%21pass%26phrase", redacted_url)
        self.assertIn("passphrase=[redacted]", redacted_url)

    def test_srt_caller_rejects_invalid_encryption_settings(self):
        with (
            patch.object(worker, "SRT_LISTENER_HOST", "192.168.8.50"),
            patch.object(worker, "SRT_PASSPHRASE", "short"),
        ):
            with self.assertRaises(ValueError):
                worker.build_srt_caller_url()

    def test_udp_capture_rejects_duration_over_one_hour(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(ValueError):
                worker.transcode_udp_stream_to_hls(
                    Path(temp_dir),
                    "job-id",
                    None,
                    3601,
                )


if __name__ == "__main__":
    unittest.main()
