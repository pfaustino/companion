"""Quick EdgeTTS latency benchmark — run: python bench_edgetts.py"""
import asyncio
import time
import edge_tts

SHORT = "Hello! Great to hear from you."
LONG = SHORT + " " + ("This is a typical assistant reply with several sentences. " * 15)


async def bench_save(text: str, label: str) -> None:
    voice = "en-US-GuyNeural"
    t0 = time.perf_counter()
    await edge_tts.Communicate(text, voice).save("_bench.mp3")
    print(f"{label:5} save(all)={time.perf_counter() - t0:.2f}s  chars={len(text)}")


async def bench_stream_first_chunk(text: str, label: str) -> None:
    voice = "en-US-GuyNeural"
    t0 = time.perf_counter()
    async for chunk in edge_tts.Communicate(text, voice).stream():
        if chunk["type"] == "audio":
            print(f"{label:5} first_chunk={time.perf_counter() - t0:.2f}s  chars={len(text)}")
            return


async def main():
    print("Old path (communicate.save) vs new path (first stream chunk):\n")
    await bench_save(SHORT, "short")
    await bench_stream_first_chunk(SHORT, "short")
    print()
    await bench_save(LONG, "long")
    await bench_stream_first_chunk(LONG, "long")


if __name__ == "__main__":
    asyncio.run(main())
