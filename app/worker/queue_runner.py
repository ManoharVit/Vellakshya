"""Standalone conversion queue consumer with a running event loop."""

from __future__ import annotations

import asyncio
import signal

from app.services.queue import queue_instance


async def serve() -> None:
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    queue_instance.start_worker()
    try:
        await stopped.wait()
    finally:
        await queue_instance.stop_worker()


if __name__ == "__main__":
    asyncio.run(serve())
