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
