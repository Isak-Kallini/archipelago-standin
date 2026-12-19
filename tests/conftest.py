from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from standin.client import StandinClient
from standin.config import Config

from .support import ABSENT, Generated, MultiServer, generate

PASSWORD = "hunter2"


@pytest.fixture(scope="session")
def generated(tmp_path_factory: pytest.TempPathFactory) -> Generated:
    return generate(tmp_path_factory.mktemp("gen"))


@pytest.fixture
def server(generated: Generated, tmp_path: Path) -> Iterator[MultiServer]:
    srv = MultiServer(generated.multidata, tmp_path / "server", password=PASSWORD)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def make_config(server: MultiServer, tmp_path: Path, slot: str = ABSENT, game: str = "TUNIC",
                **overrides) -> Config:
    values = dict(slot=slot, game=game, server=server.address, password=PASSWORD,
                  data_dir=tmp_path / f"data-{slot}")
    values.update(overrides)
    return Config(**values)


@contextlib.asynccontextmanager
async def running(client: StandinClient, synced: bool = True, timeout: float = 30) -> AsyncIterator[StandinClient]:
    task = asyncio.create_task(client.run())
    try:
        if synced:
            waiter = asyncio.create_task(client.synced.wait())
            done, _ = await asyncio.wait({task, waiter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                task.result()
            if waiter not in done:
                waiter.cancel()
                raise TimeoutError(f"client did not sync; last error: {client.last_error}")
        yield client
    finally:
        await client.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
async def standin(server: MultiServer, tmp_path: Path) -> AsyncIterator[StandinClient]:
    client = StandinClient(make_config(server, tmp_path), reconnect_delay=(0.2, 1.0))
    async with running(client):
        yield client
