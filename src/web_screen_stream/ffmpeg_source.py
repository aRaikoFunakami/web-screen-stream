"""FFmpeg → H.264 パイプラインソース.

Xvfb 仮想ディスプレイを FFmpeg でキャプチャし（FFmpegSource）、または MJPEG の URL を
読み（MjpegSource、iOS の WDA の画面など）、H.264 Annex-B raw ストリームを stdout パイプで読み取る。
"""

import asyncio
import logging
import signal
from collections.abc import AsyncIterator

from web_screen_stream.config import StreamConfig
from web_screen_stream.h264_extractor import H264UnitExtractor

logger = logging.getLogger(__name__)

# FFmpeg stdout 読み取りチャンクサイズ
READ_CHUNK_SIZE = 32 * 1024  # 32KB


class FFmpegSource:
    """FFmpeg x11grab プロセスを管理し、H.264 NAL unit を生成する.

    Usage:
        source = FFmpegSource(config)
        await source.start()
        async for nal_unit in source.stream():
            # nal_unit は Annex-B 形式の bytes
            ...
        await source.stop()
    """

    def __init__(self, config: StreamConfig):
        self._config = config
        self._process: asyncio.subprocess.Process | None = None
        self._extractor = H264UnitExtractor()
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def _input_args(self) -> list[str]:
        """FFmpeg の入力の引数（x11grab）。派生クラスはここだけを替える."""
        c = self._config
        return [
            "-f", "x11grab",
            "-video_size", f"{c.width}x{c.height}",
            "-framerate", str(c.framerate),
            "-draw_mouse", "1" if c.draw_mouse else "0",
            "-i", c.display,
        ]

    def _build_command(self) -> list[str]:
        """FFmpeg コマンドを構築する."""
        c = self._config
        return [
            "ffmpeg",
            "-nostdin",
            *self._input_args(),
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-profile:v", "baseline",
            "-level", "3.1",
            "-pix_fmt", "yuv420p",
            "-g", str(c.gop_size),
            "-keyint_min", str(c.gop_size),
            "-sc_threshold", "0",
            # Late-join / セッション切り替え時のデコーダ安定性のため、
            # キーフレームごとに SPS/PPS を必ず再送する。
            "-x264-params", "repeat-headers=1",
            "-b:v", c.bitrate,
            "-maxrate", c.maxrate,
            "-bufsize", c.bufsize,
            "-f", "h264",
            "-",
        ]

    async def start(self) -> None:
        """FFmpeg プロセスを起動する.

        Raises:
            RuntimeError: 既に起動中の場合
        """
        if self._running:
            raise RuntimeError("FFmpegSource is already running")

        cmd = self._build_command()
        logger.info("Starting FFmpeg: %s", " ".join(cmd))

        self._process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._running = True
        logger.info("FFmpeg started (PID=%d)", self._process.pid)

        # stderr を非同期でログ出力（FFmpeg の進捗/エラー）
        asyncio.create_task(self._log_stderr())

    async def _log_stderr(self) -> None:
        """FFmpeg stderr をログに出力する."""
        if not self._process or not self._process.stderr:
            return
        try:
            async for line in self._process.stderr:
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.debug("FFmpeg: %s", text)
        except Exception:
            pass

    async def stream(self) -> AsyncIterator[bytes]:
        """H.264 NAL unit を非同期で生成する.

        Yields:
            Annex-B 形式の NAL unit (bytes)
        """
        if not self._process or not self._process.stdout:
            raise RuntimeError("FFmpegSource is not started")

        try:
            while self._running:
                chunk = await self._process.stdout.read(READ_CHUNK_SIZE)
                if not chunk:
                    logger.info("FFmpeg stdout closed")
                    break

                nal_units = self._extractor.push(chunk)
                for nal in nal_units:
                    yield nal
        finally:
            # ストリーム終了時にバッファをフラッシュ
            remaining = self._extractor.flush()
            for nal in remaining:
                yield nal

    async def stop(self) -> None:
        """FFmpeg プロセスを停止する."""
        self._running = False
        if not self._process:
            return

        pid = self._process.pid
        logger.info("Stopping FFmpeg (PID=%d)", pid)

        try:
            # SIGTERM で graceful shutdown を試みる
            self._process.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
                logger.info("FFmpeg exited gracefully (PID=%d)", pid)
            except asyncio.TimeoutError:
                # タイムアウトしたら SIGKILL
                logger.warning("FFmpeg did not exit in 5s, sending SIGKILL (PID=%d)", pid)
                self._process.kill()
                await self._process.wait()
        except ProcessLookupError:
            logger.debug("FFmpeg already exited (PID=%d)", pid)
        finally:
            self._process = None


class MjpegSource(FFmpegSource):
    """MJPEG の URL（例: WDA の http://127.0.0.1:9100）を入力にし、FFmpegSource と同じ H.264 を出す.

    エンコードの引数と NAL unit の切り出しは FFmpegSource のまま。長い辺を 1280 に縮めるのは
    iPhone の画面を縦でも横でも H.264 baseline の level 3.1 に収めるため(iPad の画面は収まらない。
    config の width/height は使わない)。MJPEG はフレームの時刻を持たないので、受け取った時刻を使う。
    config の既定は 10fps・GOP 10（キーフレームが 1 秒ごと）。

    回転などで画像の大きさや EXIF の Orientation が変わると、FFmpeg は最初の大きさに引き伸ばし続ける
    (エンコーダの大きさは途中で変えられない)。そのため、FFmpeg が大きさの変化を知らせたら FFmpeg を起動し直し、新しい
    大きさの SPS から出し直す。stream() はその間も終わらない。
    """

    def __init__(self, mjpeg_url: str, config: StreamConfig | None = None):
        super().__init__(config or StreamConfig(framerate=10, gop_size=10))
        self._mjpeg_url = mjpeg_url
        self._resized = False
        self._closed = False

    def _input_args(self) -> list[str]:
        return [
            "-f", "mjpeg",
            "-use_wallclock_as_timestamps", "1",
            "-i", self._mjpeg_url,
            "-vf", "scale='if(gt(iw,ih),1280,-2)':'if(gt(iw,ih),-2,1280)'",
            "-r", str(self._config.framerate),
        ]

    async def _log_stderr(self) -> None:
        """FFmpeg が入力の大きさの変化を知らせたら、その FFmpeg を終わらせる(stream() が起動し直す)."""
        process = self._process
        if not process or not process.stderr:
            return
        try:
            async for line in process.stderr:
                text = line.decode("utf-8", errors="replace").rstrip()
                if _RESIZED in text and self._running:
                    logger.info("MJPEG の画像の大きさが変わったので FFmpeg を起動し直す: %s", text)
                    self._resized = True
                    process.terminate()
                elif text:
                    logger.debug("FFmpeg: %s", text)
        except Exception:
            pass

    async def stop(self) -> None:
        self._closed = True
        await super().stop()

    async def stream(self) -> AsyncIterator[bytes]:
        try:
            while True:
                self._resized = False
                async for nal in super().stream():
                    yield nal
                if not self._resized or self._closed:
                    return
                await super().stop()
                if self._closed:
                    return
                await self.start()
                if self._closed:  # FFmpeg を作っている間に stop() が来た
                    return
        finally:
            # 起動し直している間に stop() が済んでいたら、そのあと起動した FFmpeg を止める
            if self._closed and self._process:
                await super().stop()


# FFmpeg 7.1・9.1 が入力の変化で出す行の頭(既定のログの水準で出る)。画像の大きさ・形式の変化は
# 「video parameters changed」、EXIF の Orientation の変化は「display matrix changed」が続く。
# WDA は回転を、画像の大きさで知らせることも、EXIF の Orientation で知らせることもある
_RESIZED = "Reconfiguring filter graph because"
