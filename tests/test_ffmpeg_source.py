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
        "-f", "mjpeg", "-use_wallclock_as_timestamps", "1", "-i", url, "-vf", "scale='if(gt(iw,ih),1280,-2)':'if(gt(iw,ih),-2,1280)'", "-r", "10",
    ]
    enc = _encoder_args(cmd)
    assert enc == _encoder_args(FFmpegSource(StreamConfig(framerate=10, gop_size=10))._build_command())
    # baseline・zerolatency・SPS/PPS の再送・キーフレーム 1 秒ごと（10fps で GOP 10）
    assert enc[enc.index("-profile:v") + 1] == "baseline"
    assert enc[enc.index("-tune") + 1] == "zerolatency"
    assert enc[enc.index("-x264-params") + 1] == "repeat-headers=1"
    assert enc[enc.index("-g") + 1] == "10"


# --- 回転（MJPEG の画像の大きさが途中で変わる）---

import asyncio
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def _jpeg(size: str) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=s={size}", "-frames:v", "1", "-f", "mjpeg", "-"],
        check=True, capture_output=True,
    ).stdout


def _with_exif_orientation(jpeg: bytes, orientation: int) -> bytes:
    """JPEG に EXIF の Orientation だけを足す（WDA は回転をこれで知らせることがある。画像の大きさは縦のまま）."""
    ifd = b"\x01\x00" + b"\x12\x01\x03\x00\x01\x00\x00\x00" + bytes([orientation, 0, 0, 0]) + b"\x00\x00\x00\x00"
    exif = b"Exif\x00\x00" + b"II*\x00\x08\x00\x00\x00" + ifd
    return jpeg[:2] + b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif + jpeg[2:]


def _frame_sizes(h264: bytes) -> list[str]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-f", "h264", "-i", "-", "-show_entries", "frame=width,height", "-of", "csv=p=0:s=x"],
        input=h264, check=True, capture_output=True,
    ).stdout.decode()
    return [s.strip(",") for s in out.split()]


def _rotating_server(portrait: bytes, landscape: bytes):
    connections = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # WDA と同じ multipart/x-mixed-replace。最初の接続は縦を 2 秒、そのあと横。次の接続からは横だけ
            connections.append(self.path)
            first = len(connections) == 1
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=b")
            self.end_headers()
            try:
                for i in range(60):
                    img = portrait if first and i < 20 else landscape
                    self.wfile.write(b"--b\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(img) + img + b"\r\n")
                    threading.Event().wait(0.1)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, connections


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg が無い")
async def test_mjpeg_source_follows_rotation():
    """縦（588x1280）の途中で横（1280x588）に変わったら、横の画面を歪めずに横長の H.264 で出す."""
    server, connections = _rotating_server(_jpeg("588x1280"), _jpeg("1280x588"))
    src = MjpegSource(f"http://127.0.0.1:{server.server_address[1]}")
    nals: list[bytes] = []

    async def read():
        async for nal in src.stream():
            nals.append(nal)

    try:
        await src.start()
        task = asyncio.create_task(read())
        await asyncio.sleep(5)
        await src.stop()
        await asyncio.wait_for(task, 10)
    finally:
        server.shutdown()

    sizes = _frame_sizes(b"".join(nals))
    assert "588x1280" in sizes
    assert "1280x588" in sizes
    assert len(connections) == 2  # 大きさが変わったところで 1 回だけ起動し直す


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg が無い")
async def test_mjpeg_source_follows_exif_rotation():
    """画像の大きさは縦のまま EXIF の Orientation で横を知らせる MJPEG でも、横長の H.264 で出し直す."""
    portrait = _jpeg("588x1280")
    server, connections = _rotating_server(portrait, _with_exif_orientation(portrait, 6))
    src = MjpegSource(f"http://127.0.0.1:{server.server_address[1]}")
    nals: list[bytes] = []

    async def read():
        async for nal in src.stream():
            nals.append(nal)

    try:
        await src.start()
        task = asyncio.create_task(read())
        await asyncio.sleep(5)
        await src.stop()
        await asyncio.wait_for(task, 10)
    finally:
        server.shutdown()

    sizes = _frame_sizes(b"".join(nals))
    assert "588x1280" in sizes
    assert "1280x588" in sizes
    assert len(connections) == 2


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg が無い")
async def test_mjpeg_source_stop_during_restart_leaves_no_ffmpeg(monkeypatch):
    """起動し直している最中に止められても（BrowserStreamSession.stop と同じ順: stop → 読む task の cancel）、FFmpeg を残さない."""
    from web_screen_stream.ffmpeg_source import FFmpegSource

    server, _ = _rotating_server(_jpeg("588x1280"), _jpeg("1280x588"))
    src = MjpegSource(f"http://127.0.0.1:{server.server_address[1]}")
    processes = []
    restarting = asyncio.Event()
    orig_start, orig_stop = MjpegSource.start, FFmpegSource.stop

    async def start(self):
        await orig_start(self)
        processes.append(self._process)

    async def stop(self):
        if self._resized and not restarting.is_set():  # 起動し直すための停止。ここで外から止められる
            restarting.set()
            await asyncio.sleep(0.5)
        await orig_stop(self)

    monkeypatch.setattr(MjpegSource, "start", start)
    monkeypatch.setattr(FFmpegSource, "stop", stop)

    async def read():
        async for _ in src.stream():
            pass

    try:
        await src.start()
        task = asyncio.create_task(read())
        await asyncio.wait_for(restarting.wait(), 10)
        await src.stop()
        await asyncio.sleep(1)  # 起動し直しが stop の後に走る時間
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    finally:
        server.shutdown()

    for p in processes:
        await asyncio.wait_for(p.wait(), 3)  # 残っていれば終わらずに TimeoutError


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg が無い")
async def test_mjpeg_source_stop_while_restarting_ffmpeg_ends_stream(monkeypatch):
    """起動し直しの FFmpeg を作っている間に stop() されても、stream() は自分で終わり、FFmpeg を残さない."""
    server, _ = _rotating_server(_jpeg("588x1280"), _jpeg("1280x588"))
    src = MjpegSource(f"http://127.0.0.1:{server.server_address[1]}")
    processes = []
    orig_start = MjpegSource.start

    async def start(self):
        if processes:  # 起動し直し。FFmpeg を作る前に stop() が来る
            await self.stop()
        await orig_start(self)
        processes.append(self._process)

    monkeypatch.setattr(MjpegSource, "start", start)

    async def read():
        async for _ in src.stream():
            pass

    try:
        await src.start()
        await asyncio.wait_for(read(), 5)  # サーバーが接続を閉じる（約 8 秒）までに自分で終わらなければ TimeoutError
    finally:
        server.shutdown()
    for p in processes:
        await asyncio.wait_for(p.wait(), 3)
