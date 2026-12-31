## Next

### Fixed
* Fixed the fuzzy-duplicate warning in `_find_fuzzy_duplicates`: `apoc.text.jaroWinklerDistance` returns a distance (0 = identical) but was compared against the similarity threshold directly; the query now converts it with `1 - distance`.
* `search_memories` no longer returns every fulltext match with all observations and all edges: it returns only the best `limit` hits (best first), truncates observations to `max_observation_chars` and caps relationships at 50 (matches-to-matches first, edges to non-matches kept).
* `get_neighbors`: `direction` now applies to every entry of `edge_types` (previously only to one of them), returned relations respect `edge_types`, and nodes without the `:Memory` label are no longer traversed.
* `find_path`: invalid `edge_types` are rejected instead of silently searching all types, and a path from an entity to itself no longer raises an error.
* `acquire_lock`: concurrent calls could all acquire the same lock; the node is now write-locked before the ownership check.
* All write tools: locks and `expectedVersion` are now checked after taking Neo4j's write lock. Before, concurrent writes with the same `expectedVersion` could all succeed, and a write could slip past a lock acquired at the same moment.
* `search_memories`: searches that contain paths, questions or unbalanced brackets (`src/net.py: error`, `include/App/x.h`, `LQA?`, `timeout (TCP`) no longer fail or find nothing. Characters that are evidently not search syntax are taken literally, and a search that Lucene rejects is repeated as plain text.
* `add_observations`, `delete_observations`: with `expectedVersion`, a second item for the same entity in one call was dropped but reported as applied.
* `create_entities`: giving an existing entity another type left the label of the old type on the node.

### Changed
* All tools carry the mark `anthropic/alwaysLoad` in `_meta`. Claude Code then loads only `search_memories`, `find_memories_by_name`, `find_path` and `get_neighbors` at the start of a session and the others when they are needed, which saves about 14,000 tokens if the client is set to load the whole server.
* New dependency `neo4j-rust-ext`, compiled parts for the Neo4j driver from Neo4j. Large results load several times faster, above all the vectors for `find_similar`.
* `create_entities`, `add_observations`: the hint to split an entity from 5 observations on (`decomposeHint`) is replaced by `sizeHint`. It appears from 6000 characters on and advises to replace outdated observations and merge repetitions first.
* `search_memories`: returns only the 3 observations of each match that fit the query best, instead of all, and counts the others in `omittedObservations`. The new parameter `max_observations` changes the number (0 = all, as before).
* `find_path`: default depth raised from 5 to 10 and maximum from 5 to 25; the response echoes `maxDepth`, and `deeperSearchPossible` tells whether a search without result can be repeated with a larger `max_depth`.
* `get_neighbors`: with `include_observations`, observations are truncated to 300 characters by default (see `max_observation_chars`).
* Traversal tools return JSON instead of Python `repr` as text content.

### Added
* `NEO4J_MEMORY_LOG_LEVEL`: `debug`, `info`, `warning` (default) or `error`. Messages below warning were never printed before. From `info` on, there is one line per call with its duration and that of its steps.
* `NEO4J_MEMORY_USAGE_LOG`: log of all calls with the duration of their steps as JSON lines, without the text of observations, off by default. `python -m mcp_neo4j_memory.usage_report` summarizes it.
* Relations can carry `createdBy`, `runId` and `evidence`, so that relations created by a program can be recognised and undone by run. Existing relations are never changed, and `delete_relations` only deletes a relation whose values match the given ones.
* `apply_changes`: `change_types` changes the type of entities, including the label. The result lists `existingRelations` and `warnings`.
* `create_entities`: hint in `warnings` for an unusual entity type.
* `find_similar`: entities or observations with a similar meaning to given entities, from the stored embeddings. Only offered if embeddings are switched on.
* `search_memories` also finds similar meanings, across languages, with an embedding model inside the server. `NEO4J_MEMORY_EMBEDDING_DEVICE` selects `cpu` (default), `gpu` or `off`; `run.sh` installs the packages it needs. Without the model, searches go by words only as before, and `notice` says so.
* Date, author and source of every new observation, returned by `find_memories_by_name` as `observationInfo`. `create_entities` and `add_observations` accept an optional `source`. Existing observations are of unknown age.
* `supersede_observations`: replaces observations; the old texts leave searches and reads but stay available with the new parameter `include_superseded` of `find_memories_by_name` and `read_graph`.
* `apply_changes`: `supersede_observations`, `purge_superseded`, `move_superseded`, `restore_superseded` and `restore_info`. Moved observations keep their date and source.
* `NEO4J_MEMORY_OBSERVATION_HISTORY=false` switches the three points above off.
* `apply_changes`: several writes as one transaction, all or nothing. Locks and versions are always enforced, missing entities, observations and relations are errors, and repeating a `change_id` does not apply the change twice.
* `get_neighbors`: `distance` per node (nearest first), `truncated` flag and `max_observation_chars` parameter.
* `read_graph`, `search_memories`, `find_memories_by_name`: `version` per entity, to be passed as `expectedVersion` on a later write. It replaces the always empty `expectedVersion` field in these responses.
* `find_path`: `direction` and `avoid` (entities the path must not pass through, e.g. hubs) parameters.
* Integration tests can run without Docker against a disposable Neo4j via `NEO4J_TEST_URI`; a database that already contains `:Memory` nodes is refused.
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
