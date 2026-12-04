from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from mcp.server.fastmcp import FastMCP

from .client import YnabClient
from .config import load_settings
from .writes import PendingStore


@dataclass
class AppContext:
    client: YnabClient
    pending: PendingStore = field(default_factory=PendingStore)


@asynccontextmanager
async def lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    client = YnabClient(load_settings())
    try:
        yield AppContext(client=client)
    finally:
        await client.aclose()


mcp = FastMCP("ynab-mcp", lifespan=lifespan)

from . import create_tools, edit_tools, prompts, tools, write_tools  # noqa: E402,F401


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
