## Next

### Fixed
* Fixed the fuzzy-duplicate warning in `_find_fuzzy_duplicates`: `apoc.text.jaroWinklerDistance` returns a distance (0 = identical) but was compared against the similarity threshold directly; the query now converts it with `1 - distance`.
* `search_memories` no longer returns every fulltext match with all observations and all edges: it returns only the best `limit` hits (best first), truncates observations to `max_observation_chars` and caps relationships at 50 (matches-to-matches first, edges to non-matches kept).

### Changed

### Added
* `search_memories`: new optional parameters `limit` (1-50, default 8) and `max_observation_chars` (0-10000, default 300, 0 = no truncation). Full, exact observation texts (needed as input to `delete_observations`) remain available via `find_memories_by_name`.

## v0.4.5

### Changed
* Security upgrade python from 3.11-slim to 3.13.8-slim
* Change default MCP server endpoint from /api/mcp/ to /mcp/
* Lock FastMCP version to <3.x

## v0.4.4

### Changed
* Removed `dependencies=...` from server constructor. This was removed from FastMCP.

## v0.4.3

### Fixed
* Fix bug in Dockerfile where build would fail due to `LABEL` statement coming before `FROM` statement

### Changed
* Updated `Entity.type` and `Relation.relationType` Pydantic model fields to have regex checks.

## v0.4.2

### Added
* Add config and Github workflow to add server to Github MCP Registry

## v0.4.1

### Changed
* Updated tool docstrings to better describe their function, inputs and outputs

### Added
* Add namespacing support for multi-tenant deployments with `--namespace` CLI argument and `NEO4J_NAMESPACE` environment variable

## v0.4.0

### Changed
* Change default transport to `stdio` in Dockerfile

### Added
* Add env variable `NEO4J_MCP_SERVER_ALLOW_ORIGINS` and cli variable `--allow-origins` to configure CORS Middleware for remote deployments
* Add env variable `NEO4J_MCP_SERVER_ALLOWED_HOSTS` and cli variable `--allowed-hosts` to configure Trusted Hosts Middleware for remote deployments
* Update HTTP and SSE transports to use security middleware
* Add comprehensive HTTP transport integration tests with security middleware testing

## v0.3.0

### Changed
* Update tool return type hints for structured output
* Move `Neo4jMemory` class and related classes to separate file
* Change tool responses to return the `ToolResponse` object
* Updated tool argument types with Pydantic models

### Added
* Add structured output to tool responses
* Add error handling to catch Neo4j specific errors and improve error responses
* Implement `ToolError` class from FastMCP
* Add tool annotations
* Add clear warnings for config declaration via cli and env variables

## v0.2.0

### Fixed
* Fix bug in `search_nodes` method where query arg wasn't passed properly
* Fix bug where stdio transport was always selected
* Fixed argument parsing in server init

### Changed
* Implement FastMCP with function decorators to simplify server code
* Add HTTP transport option
* Migrate to FastMCP v2.x
* rename tools to be more clear - `search_nodes` into `search_memories` and `find_nodes` into `find_memories_by_name`
* Update underlying Pydantic class `ObservationAddition` to have `observations` field to be consistent with `ObservationDeletion` class
* Update Dockerfile to include `NEO4J_DATABASE`, `NEO4J_TRANSPORT`, `NEO4J_MCP_SERVER_HOST`, `NEO4J_MCP_SERVER_PORT` and `NEO4J_MCP_SERVER_PATH` env variables

### Added
* Add compatibility for NEO4J_URI and NEO4J_URL env variables
* Command in Makefile to easily build and deploy Docker image locally

## v0.1.5

### Fixed
* Remove use of dynamic node labels and relationship types to be compatible with Neo4j versions < 5.26

## v0.1.4

* Create, Read, Update and Delete semantic memories
