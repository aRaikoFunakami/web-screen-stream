"""FFmpegSource / MjpegSource の FFmpeg コマンドのテスト."""

from web_screen_stream import FFmpegSource, MjpegSource, StreamConfig


def _encoder_args(cmd: list[str]) -> list[str]:
    return cmd[cmd.index("-c:v"):]


def test_ffmpeg_source_input_is_x11grab():
    """FFmpegSource の入力は x11grab のまま."""
    cmd = FFmpegSource(StreamConfig(display=":5", width=800, height=600, framerate=5))._build_command()
    assert cmd[: cmd.index("-c:v")] == [
        "ffmpeg", "-nostdin",
        "-f", "x11grab", "-video_size", "800x600", "-framerate", "5", "-draw_mouse", "0", "-i", ":5",
    ]


def test_mjpeg_source_replaces_only_input():
    """MjpegSource は入力だけを MJPEG に替え、エンコードの引数は FFmpegSource と同じ."""
    url = "http://127.0.0.1:9100"
    src = MjpegSource(url)
    cmd = src._build_command()
    assert cmd[: cmd.index("-c:v")] == [
        "ffmpeg", "-nostdin",
        "-f", "mjpeg", "-use_wallclock_as_timestamps", "1", "-i", url, "-vf", "scale=-2:1280", "-r", "10",
    ]
    enc = _encoder_args(cmd)
    assert enc == _encoder_args(FFmpegSource(StreamConfig(framerate=10, gop_size=10))._build_command())
    # baseline・zerolatency・SPS/PPS の再送・キーフレーム 1 秒ごと（10fps で GOP 10）
    assert enc[enc.index("-profile:v") + 1] == "baseline"
    assert enc[enc.index("-tune") + 1] == "zerolatency"
    assert enc[enc.index("-x264-params") + 1] == "repeat-headers=1"
    assert enc[enc.index("-g") + 1] == "10"
