"""Stream EdgeTTS audio into Discord voice via an FFmpeg decode pipe."""
import asyncio
import queue
import subprocess
import threading

import discord

# 20 ms of 48 kHz stereo 16-bit PCM (discord.py voice frame size)
FRAME_SIZE = 3840


class EdgeTtsStreamSource(discord.AudioSource):
    """Feeds edge_tts MP3 chunks into FFmpeg and exposes decoded PCM to discord.py."""

    def __init__(
        self,
        text: str,
        voice: str,
        timer=None,
        e2e_timer=None,
    ):
        self._timer = timer
        self._e2e_timer = e2e_timer
        self._first_chunk_marked = False
        self._pcm_ready = threading.Event()
        self._queue: queue.Queue = queue.Queue(maxsize=400)
        self._feed_done = threading.Event()
        self._closed = False
        self._feed_error = None
        self._bytes_fed = 0

        self._ffmpeg = subprocess.Popen(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "mp3",
                "-i",
                "pipe:0",
                "-f",
                "s16le",
                "-ar",
                "48000",
                "-ac",
                "2",
                "pipe:1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        self._pcm_thread = threading.Thread(target=self._read_pcm_loop, daemon=True)
        self._pcm_thread.start()
        threading.Thread(
            target=self._feed_thread_entry, args=(text, voice), daemon=True
        ).start()

    @property
    def feed_error(self):
        return self._feed_error

    @property
    def bytes_fed(self) -> int:
        return self._bytes_fed

    def _feed_thread_entry(self, text: str, voice: str) -> None:
        try:
            asyncio.run(self._feed_edge_tts(text, voice))
        except Exception as err:
            self._feed_error = err
            print(f"[EdgeTTS] Feed thread error: {err}")
        finally:
            self._feed_done.set()

    async def _feed_edge_tts(self, text: str, voice: str) -> None:
        import edge_tts

        communicate = edge_tts.Communicate(text, voice)
        stream = communicate.stream()
        try:
            async for chunk in stream:
                if chunk["type"] != "audio":
                    continue
                if not self._first_chunk_marked:
                    self._first_chunk_marked = True
                    if self._timer:
                        self._timer.mark("first_chunk")
                    if self._e2e_timer:
                        self._e2e_timer.mark("first_chunk")
                        self._e2e_timer.mark("synthesize_done")
                if self._ffmpeg.stdin:
                    self._ffmpeg.stdin.write(chunk["data"])
                    self._ffmpeg.stdin.flush()
                    self._bytes_fed += len(chunk["data"])
        except Exception as err:
            if self._bytes_fed == 0:
                self._feed_error = err
                print(f"[EdgeTTS] Stream feed error: {err}")
            else:
                print(f"[EdgeTTS] Stream close notice: {err}")
        finally:
            if self._timer:
                self._timer.mark("stream_feed_done")
            try:
                if self._ffmpeg.stdin:
                    self._ffmpeg.stdin.close()
            except Exception:
                pass
            try:
                aclose = getattr(stream, "aclose", None)
                if aclose:
                    await aclose()
            except Exception:
                pass

    def _read_pcm_loop(self) -> None:
        try:
            while not self._closed and self._ffmpeg.stdout:
                data = self._ffmpeg.stdout.read(FRAME_SIZE)
                if not data:
                    break
                if len(data) < FRAME_SIZE:
                    data += b"\x00" * (FRAME_SIZE - len(data))
                self._pcm_ready.set()
                self._queue.put(data)
        finally:
            self._queue.put(None)

    def wait_for_pcm(self, timeout_s: float = 8.0) -> bool:
        return self._pcm_ready.wait(timeout=timeout_s)

    def read(self) -> bytes:
        try:
            data = self._queue.get(timeout=0.05)
        except queue.Empty:
            if self._feed_done.is_set():
                return b""
            return b"\x00" * FRAME_SIZE
        if data is None:
            self._feed_done.set()
            return b""
        return data

    def cleanup(self) -> None:
        self._closed = True
        self._feed_done.set()
        if self._ffmpeg.poll() is None:
            try:
                self._ffmpeg.terminate()
                self._ffmpeg.wait(timeout=2)
            except Exception:
                try:
                    self._ffmpeg.kill()
                except Exception:
                    pass
