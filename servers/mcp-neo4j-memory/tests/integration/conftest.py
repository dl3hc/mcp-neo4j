import asyncio
import os
import subprocess
import sys
from typing import Any

import pytest
import pytest_asyncio
from neo4j import GraphDatabase
from testcontainers.neo4j import Neo4jContainer

from mcp_neo4j_memory.server import Neo4jMemory, create_mcp_server

# Not "uv run": on Windows terminate() would only stop the uv wrapper and leave the server
# holding its port for the next test.
SERVER_COMMAND = (sys.executable, "-c", "from mcp_neo4j_memory import main; main()")

async def _wait_until_serving(process: asyncio.subprocess.Process) -> None:
    """Return once uvicorn reports that it listens; fail with the log if the server exits first."""
    log = []

    async def read_log():
        while line := await process.stderr.readline():
            log.append(line.decode(errors="replace"))
            if "Uvicorn running on" in log[-1]:
                return
        raise RuntimeError("Server failed to start:\n" + "".join(log))

    try:
        await asyncio.wait_for(read_log(), timeout=30)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise


# The servers started by the tests must not download a model.
os.environ["NEO4J_MEMORY_EMBEDDING_DEVICE"] = "off"

TEST_URI = os.environ.get("NEO4J_TEST_URI")


class ExternalNeo4j:
    """An already running, disposable Neo4j (with APOC), for machines without Docker.

    Selected with NEO4J_TEST_URI, plus NEO4J_TEST_USERNAME / NEO4J_TEST_PASSWORD.
    """

    def __init__(self, uri: str):
        self.uri = uri
        self.username = os.environ.get("NEO4J_TEST_USERNAME", "neo4j")
        self.password = os.environ.get("NEO4J_TEST_PASSWORD", "password")

    def get_connection_url(self) -> str:
        return self.uri

    def assert_disposable(self) -> None:
        """The tests delete every :Memory node, so refuse any database that has some."""
        with GraphDatabase.driver(self.uri, auth=(self.username, self.password)) as driver:
            count = driver.execute_query("MATCH (n:Memory) RETURN count(n) AS c").records[0]["c"]
        if count:
            pytest.exit(f"NEO4J_TEST_URI holds {count} :Memory nodes, refusing to run: the tests would delete them", 1)


def _make_container() -> Neo4jContainer:
    return (
        Neo4jContainer("neo4j:latest")
        .with_env("NEO4J_apoc_export_file_enabled", "true")
        .with_env("NEO4J_apoc_import_file_enabled", "true")
        .with_env("NEO4J_apoc_import_file_use__neo4j__config", "true")
        .with_env("NEO4J_PLUGINS", '["apoc"]')
    )


@pytest.fixture(scope="module", autouse=True)
def setup(request):
    if TEST_URI:
        neo4j = ExternalNeo4j(TEST_URI)
        neo4j.assert_disposable()
    else:
        neo4j = _make_container()
        neo4j.start()

        def remove_container():
            neo4j.get_driver().close()
            neo4j.stop()

        request.addfinalizer(remove_container)

    os.environ["NEO4J_URI"] = neo4j.get_connection_url()
    os.environ["NEO4J_USERNAME"] = neo4j.username
    os.environ["NEO4J_PASSWORD"] = neo4j.password

    yield neo4j

@pytest_asyncio.fixture(scope="function")
async def async_neo4j_driver(setup: Neo4jContainer):
    driver = GraphDatabase.driver(
        setup.get_connection_url(), auth=(setup.username, setup.password)
    )
    try:
        yield driver
    finally:
        await driver.close() 

@pytest.fixture
def memory(neo4j_driver):
    """Create a memory instance."""
    return Neo4jMemory(neo4j_driver)

@pytest.fixture
def mcp_server(neo4j_driver, memory):
    """Create an MCP server instance."""
    return create_mcp_server(neo4j_driver, memory)


@pytest_asyncio.fixture
async def sse_server(setup: Neo4jContainer):
    """Start the MCP server in SSE mode."""


    process = await asyncio.create_subprocess_exec(
        *SERVER_COMMAND,
        "--transport", "sse",
        "--server-host", "127.0.0.1",
        "--server-port", "8002",
        "--db-url", setup.get_connection_url(),
        "--username", setup.username,
        "--password", setup.password,
        "--database", "neo4j",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.getcwd()
    )

    await _wait_until_serving(process)

    yield process

    try:
        process.terminate()
        await asyncio.wait_for(process.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()


@pytest_asyncio.fixture
async def http_server(setup: Neo4jContainer):
    """Start the MCP server in HTTP mode."""

    # Start server process in HTTP mode using the installed binary
    process = await asyncio.create_subprocess_exec(
        *SERVER_COMMAND,
        "--transport",
        "http",
        "--server-host",
        "127.0.0.1",
        "--server-port",
        "8001",
        "--db-url",
        setup.get_connection_url(),
        "--username",
        setup.username,
        "--password",
        setup.password,
        "--database",
        "neo4j",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.getcwd(),
    )

    await _wait_until_serving(process)

    yield process

    # Cleanup
    try:
        process.terminate()
        await asyncio.wait_for(process.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()


@pytest_asyncio.fixture
async def http_server_restricted_cors(setup: Neo4jContainer):
    """Start the MCP server in HTTP mode with restricted CORS origins."""

    # Start server process in HTTP mode with restricted CORS
    process = await asyncio.create_subprocess_exec(
        *SERVER_COMMAND,
        "--transport",
        "http",
        "--server-host",
        "127.0.0.1",
        "--server-port",
        "8003",
        "--allow-origins",
        "http://localhost:3000,https://trusted-site.com",
        "--db-url",
        setup.get_connection_url(),
        "--username",
        setup.username,
        "--password",
        setup.password,
        "--database",
        "neo4j",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.getcwd(),
    )

    await _wait_until_serving(process)

    yield process

    # Cleanup
    try:
        process.terminate()
        await asyncio.wait_for(process.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()


@pytest_asyncio.fixture
async def http_server_custom_hosts(setup: Neo4jContainer):
    """Start the MCP server in HTTP mode with custom allowed hosts."""

    # Start server process in HTTP mode with custom allowed hosts
    process = await asyncio.create_subprocess_exec(
        *SERVER_COMMAND,
        "--transport",
        "http",
        "--server-host",
        "127.0.0.1",
        "--server-port",
        "8004",
        "--allowed-hosts",
        "example.com,test.local",
        "--db-url",
        setup.get_connection_url(),
        "--username",
        setup.username,
        "--password",
        setup.password,
        "--database",
        "neo4j",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.getcwd(),
    )

    await _wait_until_serving(process)

    yield process

    # Cleanup
    try:
        process.terminate()
        await asyncio.wait_for(process.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()