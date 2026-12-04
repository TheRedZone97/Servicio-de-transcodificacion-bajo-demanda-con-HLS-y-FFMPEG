# HLS playback access

The worker adds anonymous, read-only access for objects under `jobs/` in the
configured S3 bucket so the browser player can fetch HLS playlists and
segments. SeaweedFS CORS is restricted to the local app origins
`http://localhost:8000` and `http://127.0.0.1:8000`.

The Compose file binds SeaweedFS to `127.0.0.1:8333`; keep that binding
loopback-only unless the access policy and network exposure are reviewed.

## Live low-latency HLS

UDP/SRT captures can optionally be published as LL-HLS while they are being
transcoded. The worker sends a live RTMP feed to MediaMTX, which serves LL-HLS
parts from `http://localhost:8890`; the finished capture is also saved as
regular HLS in SeaweedFS. Select **Transmitir en baja latencia (LL-HLS)** in
the form to enable it. Leave it unchecked for the existing HLS-only workflow.

The jobs table lets you stop queued or active UDP/SRT captures. Stopping an
active capture finalizes and saves the media received so far when at least one
HLS segment has been produced. HTTP video jobs are not cancellable.