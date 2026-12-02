import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from API.main import CreateJobRequest, validate_source_request
from Worker import worker


class SourceValidationTests(unittest.TestCase):
    def test_udp_source_uses_configured_port_and_duration(self):
        request = CreateJobRequest(
            video_url="udp://@:1236",
            capture_duration_minutes=30,
        )

        self.assertEqual(
            validate_source_request(request),
            ("udp://@:1236", "udp", 1800),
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

    def test_capture_duration_is_limited_to_thirty_minutes(self):
        for duration in (0, 31):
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
                return iter([b"out_time=00:30:00.000\n"])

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
                    1800,
                )
            playlist_exists = playlist.is_file()

        options = docker_client.containers.options
        self.assertTrue(playlist_exists)
        self.assertEqual(options["network_mode"], "bridge")
        self.assertEqual(options["ports"], {"1236/udp": 1236})
        self.assertEqual(options["command"][0], "timeout")
        self.assertIn("udp://@:1236", options["command"])
        duration_index = options["command"].index("-t")
        self.assertEqual(options["command"][duration_index + 1], "1800")
        self.assertEqual(progress_updates[-1][1], 99)

    def test_udp_capture_rejects_duration_over_thirty_minutes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(ValueError):
                worker.transcode_udp_stream_to_hls(
                    Path(temp_dir),
                    "job-id",
                    None,
                    1801,
                )


if __name__ == "__main__":
    unittest.main()
