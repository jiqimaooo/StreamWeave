from __future__ import annotations

from internal.playback.health import assess_emby_media_info


def _info(average: float, real: float):
    return {
        "MediaStreams": [
            {
                "Type": "Video",
                "Codec": "h264",
                "Width": 3840,
                "Height": 2160,
                "AverageFrameRate": average,
                "RealFrameRate": real,
            },
            {"Type": "Audio", "Codec": "aac"},
        ]
    }


def test_passive_health_flags_material_frame_rate_mismatch():
    result = assess_emby_media_info(_info(23.412365, 25))

    assert result["status"] == "warning"
    assert result["reasons"] == ["frame_rate_mismatch"]
    assert result["video"]["frame_rate_deviation_percent"] == 6.35
    assert "画面间歇停顿" in result["summary"]


def test_passive_health_accepts_normal_rounding_difference():
    result = assess_emby_media_info(_info(25.002228, 25))

    assert result["status"] == "healthy"
    assert result["reasons"] == []


def test_passive_health_without_rate_or_duration_is_unknown():
    result = assess_emby_media_info({"MediaStreams": [{"Type": "Video", "Codec": "h264"}]})
    assert result["status"] == "unknown"


def test_passive_health_unprobed_empty_streams_is_unknown_not_warning():
    unprobed = assess_emby_media_info({"MediaStreams": [], "MediaSources": [{"MediaStreams": []}]})
    assert unprobed["status"] == "unknown"
    assert unprobed["reasons"] == []

    from_source = assess_emby_media_info({
        "MediaStreams": [],
        "MediaSources": [{"MediaStreams": _info(25.0, 25.0)["MediaStreams"]}],
    })
    assert from_source["status"] == "healthy"

    audio_only = assess_emby_media_info({"MediaStreams": [{"Type": "Audio", "Codec": "aac"}]})
    assert audio_only["status"] == "warning"
    assert audio_only["reasons"] == ["missing_video_stream"]


def test_video_gap_is_not_hidden_by_audio_packets():
    from internal.playback.health import _assess_packet_windows
    packets = [{"stream_index": 0, "pts_time": str(frame / 25)}
               for frame in range(60) if not 10 <= frame <= 17]
    packets += [{"stream_index": 1, "pts_time": str(frame / 50)} for frame in range(120)]
    result = _assess_packet_windows([{"packets": packets}], 0)
    assert result["complete"]
    assert result["timestamp_gap_count"] == 1
    assert result["largest_timestamp_gap_seconds"] == 0.36


def test_separate_probe_windows_do_not_create_false_boundary_gaps():
    from internal.playback.health import _assess_packet_windows
    windows = [{"packets": [{"stream_index": 0, "pts_time": str(offset + frame / 25)}
                             for frame in range(30)]} for offset in (0, 600, 1200)]
    result = _assess_packet_windows(windows, 0)
    assert result["complete"]
    assert result["timestamp_gap_count"] == 0
    # A large gap inside one window remains evidence; it is not discarded as
    # an assumed seek boundary as in the previous combined packet algorithm.
    merged = _assess_packet_windows([{"packets": windows[0]["packets"] + windows[1]["packets"]}], 0)
    assert merged["timestamp_gap_count"] == 1


def test_missing_video_samples_are_not_healthy_evidence():
    from internal.playback.health import _assess_packet_windows
    result = _assess_packet_windows([
        {"packets": [{"stream_index": 1, "pts_time": str(i / 25)} for i in range(100)]},
        {"packets": []},
    ], 0)
    assert result["complete"] is False
    assert result["sampled_windows"] == 0
    assert result["requested_windows"] == 2


async def test_deep_probe_with_missing_packet_windows_returns_unknown(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from internal.playback import health
    async def ffprobe(path, *, intervals=None):
        if intervals is None:
            return {"format": {"duration": "120"}, "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264",
                 "avg_frame_rate": "25/1", "r_frame_rate": "25/1"},
            ]}
        return {"packets": []}
    async def read_range(client, url, headers, start, end):
        return b"0" * (end - start + 1)
    monkeypatch.setattr(health, "_run_ffprobe", ffprobe)
    monkeypatch.setattr(health, "_read_range", read_range)
    adapter = SimpleNamespace(get_playback_url=AsyncMock(return_value=SimpleNamespace(
        url="https://example.invalid/video", headers={},
    )))
    result = await health.deep_probe_personal_file(
        adapter, SimpleNamespace(size=4096, file_id="synthetic-file"),
        SimpleNamespace(file_size=4096, filename="sample.mp4"),
    )
    assert result["status"] == "unknown"
    assert result["sampled_windows"] == 0 and result["requested_windows"] == 3
    assert result["sampled_bytes"] <= health.MAX_SAMPLE_BYTES
