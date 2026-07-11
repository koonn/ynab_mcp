from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.server.fastmcp import FastMCP

from .client import YnabClient
from .config import load_settings


@dataclass
class AppContext:
    client: YnabClient


@asynccontextmanager
async def lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    client = YnabClient(load_settings())
    try:
        yield AppContext(client=client)
    finally:
        await client.aclose()


mcp = FastMCP("ynab-mcp", lifespan=lifespan)

from . import prompts, tools  # noqa: E402,F401


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
