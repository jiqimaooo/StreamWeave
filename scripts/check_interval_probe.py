"""Exercise real FFmpeg seeking/decoding against synthetic local media only."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace

import httpx

from internal.playback.interval_probe import ProbeBridge, _process, probe_personal_interval


async def check() -> dict:
    with tempfile.TemporaryDirectory(prefix="streamweave-interval-check-") as directory:
        path = Path(directory) / "video.mp4"
        code, _, _ = await _process(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
            "-i", "testsrc2=size=160x90:rate=25", "-t", "12", "-c:v", "libx264",
            "-threads", "1", "-movflags", "+faststart", str(path),
        )
        if code:
            raise RuntimeError("Could not create the synthetic video fixture")
        data = path.read_bytes()

        def upstream(request):
            start, end = map(int, request.headers["range"].split("=")[1].split("-"))
            return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"},
                                  content=data[start:end + 1])

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            bridge = ProbeBridge(client, "https://synthetic.invalid", {}, len(data))
            async with bridge.serve() as url:
                class Adapter:
                    async def get_playback_url(self, *args):
                        return SimpleNamespace(url=url, headers={})

                result = await probe_personal_interval(
                    Adapter(), SimpleNamespace(size=len(data), file_id="synthetic"),
                    SimpleNamespace(file_size=len(data)), 3, 9,
                )
        if result["status"] != "healthy" or not result["coverage"]["complete"] or result["decoded_frames"] != 150:
            raise RuntimeError(f"Synthetic interval diagnosis failed: {result}")
        return result


if __name__ == "__main__":
    print(json.dumps(asyncio.run(check()), ensure_ascii=False))
