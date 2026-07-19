import asyncio
import time


class TtsTimer:
    """Wall-clock timer for the voice playback pipeline."""

    def __init__(self, agent_id: str, provider: str, text_len: int, label: str = "tts"):
        self.agent_id = agent_id
        self.provider = provider
        self.text_len = text_len
        self.label = label
        self._t0 = time.perf_counter()
        self.marks: dict[str, int] = {}

    def mark(self, name: str) -> None:
        self.marks[name] = round((time.perf_counter() - self._t0) * 1000)

    def elapsed_ms(self) -> int:
        return round((time.perf_counter() - self._t0) * 1000)

    def report(self, extra: str = "") -> None:
        phases = " | ".join(f"{k}={v}ms" for k, v in self.marks.items())
        suffix = f" | {extra}" if extra else ""
        print(
            f"[TTS Timing] {self.label} agent={self.agent_id[:8]} "
            f"provider={self.provider} chars={self.text_len} | "
            f"{phases}{suffix} | total={self.elapsed_ms()}ms"
        )


async def wait_for_playback_start(voice_client, timeout_s: float = 10.0) -> int | None:
    """Return ms from call until voice_client.is_playing(), or None on timeout."""
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        if voice_client.is_playing():
            return round((time.perf_counter() - t0) * 1000)
        await asyncio.sleep(0.01)
    return None
