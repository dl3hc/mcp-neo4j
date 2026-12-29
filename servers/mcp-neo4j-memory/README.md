# 🧠🕸️ Neo4j Knowledge Graph Memory MCP Server

mcp-name: io.github.neo4j-contrib/mcp-neo4j-memory

## 🌟 Overview

A Model Context Protocol (MCP) server implementation that provides persistent memory capabilities through Neo4j graph database integration.

By storing information in a graph structure, this server maintains complex relationships between entities as memory nodes and enables long-term retention of knowledge that can be queried and analyzed across multiple conversations or sessions.

With [Neo4j Aura](https://console.neo4j.io) you can host your own database server for free or share it with your collaborators. Otherwise you can run your own Neo4j server locally.

The MCP server leverages Neo4j's graph database capabilities to create an interconnected knowledge base that serves as an external memory system. Through Cypher queries, it allows exploration and retrieval of stored information, relationship analysis between different data points, and generation of insights from the accumulated knowledge. This memory can be further enhanced with Claude's capabilities.

### 🕸️ Graph Schema

* `Memory` - A node representing an entity with a name, type, and observations.
* `Relationship` - A relationship between two entities with a type.

The server also keeps internal nodes. They have no relationships on purpose and never appear in the results of searches or traversals, you only see them when you look into the database directly:

* `MemoryObservation` - Date, author and source of one observation, and the text of observations that have been replaced. It shows how old a fact is, where it comes from and what was true before. Deleting these nodes loses that history, but no current observation.
* `MemoryChange` - Receipt of one `apply_changes` call. If a client repeats a call after a lost connection, the server recognizes its `change_id` and does not apply it twice. Receipts older than 30 days are deleted by the next `apply_changes`.
* `MemoryEmbedding` - Vector of one observation for the search by meaning, see `search_memories`. The server recomputes missing ones.

To see only the knowledge itself, for example in Neo4j Browser:

```cypher
MATCH (n:Memory) OPTIONAL MATCH (n)-[r]->(m:Memory) RETURN n, r, m
```

### 🔍 Usage Example

```
Let's add some memories 
I, Michael, living in Dresden, Germany work at Neo4j which is headquartered in Sweden with my colleagues Andreas (Cambridge, UK) and Oskar (Gothenburg, Sweden)
I work in Product Management, Oskar in Engineering and Andreas in Developer Relations.
```

Results in Claude calling the create_entities and create_relations tools.

![](./docs/images/employee_create_entities_and_relations.png)

![](./docs/images/employee_graph.png)

## 📦 Components

### 🔧 Tools

The server offers these core tools:

#### 🔎 Query Tools
- `read_graph`
   - Read the entire knowledge graph
   - Input:
     - `include_superseded` (bool, default false): Also return `superseded` and `observationInfo` per entity, see [Replacing observations](#-replacing-observations)
   - Returns: Complete graph with entities and relations

- `search_memories`
   - Search for memories based on a query; returns the best matches first
   - Input:
     - `query` (string): Keywords or a whole question, in any language. Finds the same words and similar meanings, see [Search by meaning](#-search-by-meaning). Lucene syntax works (`jon*`, `"exact phrase"`, `name:Neo4j`, `-word`); paths, questions and other special characters are taken literally
     - `limit` (integer, 1-50, default 8): Maximum number of best matches to return
     - `max_observation_chars` (integer, 0-10000, default 300): Truncate each observation to this length (0 = no truncation); use `find_memories_by_name` for the full, exact observation text
     - `max_observations` (integer, 0-100, default 3): Return only the observations of each match that fit the query best (0 = all)
   - Returns: Matching subgraph, best matches first, observations truncated. `omittedObservations` tells how many observations of a match were left out

- `find_memories_by_name`
   - Find specific nodes by name
   - Input:
     - `names` (array of strings): Entity names to retrieve
     - `include_superseded` (bool, default false): Also return observations that have been replaced
   - Returns: Subgraph with specified nodes

#### ♟️ Entity Management Tools
- `create_entities`
   - Create multiple new entities in the knowledge graph
   - Input:
     - `entities`: Array of objects with:
       - `name` (string): Name of the entity
       - `type` (string): Type of the entity. An unusual one is accepted with a hint in `warnings`. For an existing entity it replaces the type
       - `observations` (array of strings): Initial observations about the entity
       - `source` (string, optional): What the observations are based on, e.g. repo and commit
   - Returns: Created entities

- `delete_entities` 
   - Delete multiple entities and their associated relations
   - Input:
     - `entityNames` (array of strings): Names of entities to delete
   - Returns: Success confirmation

#### 🔗 Relation Management Tools
- `create_relations`
   - Create multiple new relations between entities
   - Input:
     - `relations`: Array of objects with:
       - `source` (string): Name of source entity
       - `target` (string): Name of target entity
       - `relationType` (string): Type of relation
       - `createdBy`, `runId`, `evidence` (string, optional): Only for programs that create relations on their own: their name, the run, and the literal text the relation is based on. An existing relation stays as it is
   - Returns: Created relations
   - `find_memories_by_name` and `read_graph` return these three fields where they exist, `get_neighbors` returns `evidence` only with `include_observations`

- `delete_relations`
   - Delete multiple relations from the graph
   - Input:
     - `relations`: Array of objects with same schema as create_relations. If `createdBy`, `runId` or `evidence` is given, only a relation with the same value is deleted
   - Returns: Success confirmation

#### 📝 Observation Management Tools
- `add_observations`
   - Add new observations to existing entities
   - Input:
     - `observations`: Array of objects with:
       - `entityName` (string): Entity to add to
       - `observations` (array of strings): Observations to add
       - `source` (string, optional): What the observations are based on, e.g. repo and commit
   - Returns: Added observation details

- `delete_observations`
   - Delete specific observations from entities
   - Input:
     - `deletions`: Array of objects with:
       - `entityName` (string): Entity to delete from
       - `observations` (array of strings): Observations to remove
   - Returns: Success confirmation

#### 🕰️ Replacing observations

The server records when each observation was written, by whom (`agent_id`) and based on what (`source`). `find_memories_by_name` returns this as `observationInfo`: a list of `index` (position in `observations`), `createdAt`, `agent` and `source`. Observations without an entry are of unknown age.

- `supersede_observations`
   - Replace observations that are no longer current. Reads and searches then return only the new text; the old one stays available with `include_superseded`
   - Input:
     - `supersessions`: Array of objects with:
       - `entityName` (string)
       - `oldObservations` (array of strings): Exact texts that are no longer current
       - `newObservations` (array of strings): Texts that replace them, may already exist
       - `reason`, `source` (string, optional), `expectedVersion` (int, optional)
   - Returns: New version, superseded and added observations per entity
   - If an entity or an old text is not found, nothing is changed
   - To undo it, delete the new observation and add the old one again: it gets back its original date and source

`superseded` lists the replaced texts with `text`, `createdAt`, `agent`, `source`, `supersededAt`, `supersededBy` and `reason`. The server never deletes them on its own.

Set `NEO4J_MEMORY_OBSERVATION_HISTORY=false` to switch all of this off. Data recorded so far is kept, but not maintained.

#### 🔎 Search by meaning

`search_memories` merges two rankings: the fulltext index (same words) and embeddings of every observation (similar meaning, also across languages). The embedding model ([granite-embedding-311m-multilingual-r2](https://huggingface.co/ibm-granite/granite-embedding-311m-multilingual-r2), Apache 2.0) runs inside the server. It is downloaded once on the first start; texts and searches never leave the machine.

- An entity whose name is exactly the search comes first.
- A single word is looked up literally; similar meanings are only searched if it is not found.
- Search syntax (`"exact phrase"`, `-word`, `wor*`, `name:word`, `AND`) is taken literally, without similar meanings.
- Vectors are computed in the background, about 2 seconds after a write. If the model is not available, searches go by words only, and the response says so in `notice`.

`NEO4J_MEMORY_EMBEDDING_DEVICE` selects where the model runs. Restart the server after changing it; all vectors are then computed again, because the two versions of the model are never mixed.

| Value | Packages | Download | Memory | 1600 observations |
|---|---|---|---|---|
| `cpu` (default) | extra `cpu` | 350 MB | main memory | 2 minutes |
| `gpu` | extra `gpu`, about 2 GB, NVIDIA driver 580 or newer | 1.3 GB | about 2.6 GB of GPU memory, permanently | 10 seconds |
| `off` | none | - | - | - |

Both find the same. Single searches hardly get faster on the GPU, so it is only worth it if a lot is written. If the model does not run on the GPU, the CPU is used and a warning is logged.

`run.sh` installs the right extra. Without it (`pip install mcp-neo4j-memory`, Docker image), searches go by words only, unless the extra is installed: `pip install "mcp-neo4j-memory[cpu]"`.

Vectors are stored in `:MemoryEmbedding` nodes without relations. Deleting them loses nothing: `MATCH (v:MemoryEmbedding) DELETE v`.

#### 📈 Measuring whether agents find what they need

Set `NEO4J_MEMORY_USAGE_LOG` to a file, and the server appends one JSON line for every call, reads and writes. It is off by default. To only watch what happens right now, see [Watching the server](#-watching-the-server).

```json
{"time": "2026-12-28T17:49:07.456Z", "client": "claude-code/2.1.356 (sdk-cli)", "tool": "search_memories", "args": {"query": "When is the shop closed that repairs my bike?"}, "ms": 49, "hitCount": 2, "hits": ["Miller's Workshop", "Bike"], "scoreBy": "meaning", "scores": [0.95, 0.899], "steps": {"words": 6, "embed": 28, "compare": 7, "load": 6}}
{"time": "2026-12-28T17:50:11.020Z", "client": "claude-code/2.1.356 (sdk-cli)", "tool": "add_observations", "args": {"agent_id": "agent-a"}, "ms": 12, "changes": {"add_observations": 2}, "entities": ["Bike"]}
```

| Field | Meaning |
|---|---|
| `client` | Program that called: its `User-Agent` over HTTP, otherwise the name it introduced itself with |
| `args` | Inputs, texts cut to 500 characters and lists to 50 entries. Of a write only `agent_id` and `change_id` |
| `ms`, `steps` | Duration of the call in the server and of its parts, see below |
| `hits`, `hitCount` | Names of the entities found (at most 50) and their full number. Only the number for `read_graph` and `get_map` |
| `changes`, `entities` | Only writes: how much was to be changed per kind of change (entities, relations or texts), and the names of the entities concerned. With an `error`, not all of it was written |
| `refused` | Only `acquire_lock`, `release_lock`: entities for which it failed |
| `missing` | Names asked for that do not exist (for `find_similar` also those without vectors yet) |
| `scores`, `scoreBy` | Only `search_memories`, per hit. `meaning`: similarity of its best observation, up to 1. `words`: score of the fulltext index, only comparable within one search |
| `wordsOnly` | The embeddings were not available |
| `error` | Type and code of the error, without its message |

| Step | Tools | Meaning |
|---|---|---|
| `words` | `search_memories` | Fulltext index |
| `embed` | `search_memories` | The model turns the search into a vector |
| `compare` | `search_memories`, `find_similar` | Comparing the vectors |
| `load` | `search_memories` | Loading the hits with their relations |
| `words and load` | `search_memories` | Fulltext index and loading the hits in one query, if meaning plays no part |
| `load vectors`, `relations` | `find_similar` | Reading all vectors, and which hits are already related |
| `write`, `duplicates` | `create_entities` | Writing, and looking for entities with a similar name |
| `wait for locks`, `write` | `apply_changes`, `supersede_observations` | Waiting for other writes to the same entities, and writing |

The other tools are a single query. What `ms` has in excess of the steps is the rest: checks, reading before a write, the commit, building the answer.

- **Private:** Texts of observations are never logged, but searches are, word for word. An agent that searches for a sentence it is about to store thereby logs it. The file is created readable for its owner only.
- **Never in the way:** A separate thread writes the file. If that fails, the server logs one warning and answers as usual.
- **Entries older than 90 days** are deleted at the start and once a day. If you switch the log off, delete the file yourself.
- **Not logged:** calls whose inputs have a wrong type or are out of range, e.g. `limit: 100`. The MCP library rejects them before they reach the server's code.

For a summary, run this in the folder of the server:

```bash
.venv/bin/python -m mcp_neo4j_memory.usage_report ~/memory-usage.jsonl --searches 20
```

It counts per client what became of the searches, and lists the last 20 of them (invented example, times in UTC):

```text
claude-code: 8 calls, lookups in 4 groups, 2027-01-04 to 2027-01-05
  find_memories_by_name: 3, 0 errors, 1 asked for unknown names, median 29 ms, max 31 ms
  search_memories: 5, 0 errors, 0 asked for unknown names, median 55 ms, max 61 ms
    median of the steps: words 7 ms, embed 31 ms, compare 8 ms, load 7 ms
  searches: 2 opened (40%), 1 left (20%), 1 again (20%), 1 nothing (20%), 0 error (0%)
  first opened hit: on average at place 1.0
    2027-01-04T09:10 opened  "Wann hat die Fahrradwerkstatt zu?" -> Werkstatt Huber
    2027-01-04T14:02 again   "Filter wechseln"
    2027-01-04T14:03 opened  "Wann wird der Filter der Heizung gewechselt?" -> Heizung
    2027-01-05T10:30 left    "Wie oft Kaffeemaschine entkalken?"
    2027-01-05T16:46 nothing "Backup"
```

| Outcome | Meaning |
|---|---|
| `opened` | A hit was asked for by name afterwards: found |
| `left` | Neither opened nor searched again. The answer of the search was enough, or was no help |
| `again` | The next lookup was another search: the same question in other words, or a new one |
| `nothing`, `error` | No hit, or no answer |

What to look at:

- **Many `again`:** Read the list. Is the same question asked again in other words, the first search did not find it: look at the name and the texts of the entity that was opened in the end. New questions are harmless.
- **`nothing`, or many unknown names:** The knowledge is missing, or agents expect it under another name. `grep '"missing"' FILE` shows which names.
- **First opened hit far from place 1:** The right entity is found, but others are ranked before it.
- **Errors:** `grep '"error"' FILE` shows their type and time, the log of the server at that time shows the details.

The server cannot tell sessions apart, over HTTP every request stands alone. Calls of a client belong together until it pauses for more than 10 minutes (`--gap`). Agents that work at the same time with the same program are mixed, so compare the numbers over weeks and do not rely on a single one.

#### 👀 Watching the server

`NEO4J_MEMORY_LOG_LEVEL` sets what the server writes to its log (stderr, with systemd: `journalctl -u mcp-neo4j-memory -f`).

| Value | Content |
|---|---|
| `warning` (default), `error` | Only problems |
| `info` | Also the start of the server, every call, and one line with its duration when it is done |
| `debug` | Also the whole entry of the usage log for every call |

```text
INFO: search_memories: 49 ms (words 6, embed 28, compare 7, load 6), 2 hits
INFO: add_observations: 12 ms, add_observations 2
```

From `info` on, the log contains searches word for word and names of entities, but no observations, except where an error message of Neo4j quotes them.

#### 🔒 Detecting concurrent changes

Every entity has a `version` that each write to it increments. The read tools return it. Pass it back as `expectedVersion` in `create_entities`, `add_observations` or `delete_observations`, and the write is rejected if the entity has changed since.

This only blocks writes when the server runs with `NEO4J_MEMORY_ENFORCE_LOCKS=true` (or `--enforce-locks`). By default, version mismatches and foreign locks are logged and the write goes through.

#### 📦 Changes that belong together

- `apply_changes`
   - Apply several changes in one transaction, either all or none, e.g. to merge two entities
   - Input:
     - `change_id` (string): Unique id you choose. Repeating a call with the same id and content does not apply it twice (remembered for 30 days)
     - `agent_id` (string): Your identifier
     - `expected_versions` (object): Entity name -> version. Required for every entity whose observations or type change or that is deleted
     - `create_entities`, `add_observations`, `create_relations`, `delete_relations`, `delete_observations`, `delete_entities`: same shapes as in the individual tools
     - `change_types` (object): Entity name -> new type. Replaces the label of the old type, too
     - `supersede_observations`: same shape as in the individual tool, without `expectedVersion`
     - `purge_superseded`: Array of `entityName` and `observations`, deletes superseded texts permanently
     - `move_superseded` (object): Deleted entity -> entity that takes over its superseded texts
     - `restore_superseded` (array of `entityName` and `superseded`), `restore_info` (array of `entityName` and `observations` with `text`, `createdAt`, `agent`, `source`): Only to undo a deletion, with the entries as returned by a read
   - Returns: New version of every written entity, `existingRelations` if relations to create already existed, and `warnings` about unusual types
   - Locks and versions are always enforced, regardless of `NEO4J_MEMORY_ENFORCE_LOCKS`. Nothing is skipped silently: a missing entity, observation or relation, an entity to create that already exists, and an entity to delete with relations or superseded texts that the change does not list all reject the whole change. The error lists every reason.
   - An observation that is deleted from one entity and added to another with the same text keeps its date and source.
   - A relation to delete with a `runId` (or `createdBy`, `evidence`) that differs from the stored one rejects the change. To undo a run, pass its relations as `read_graph` returns them.
   - If an entity is deleted and its relation is created again with another entity in its place, the relation keeps its `createdBy`, `runId` and `evidence`, unless the change gives its own.

#### 🧭 Traversal Tools

Require the [APOC](https://neo4j.com/docs/apoc/current/) plugin, like `create_entities` and `apply_changes`.

- `get_neighbors`
   - Neighborhood around one or more entities, up to 4 hops
   - Input:
     - `names` (array of strings): Seed entities
     - `depth` (int, default 2)
     - `edge_types` (array of strings, optional): Only follow and return these relation types
     - `direction` (`any` | `outgoing` | `incoming`, default `any`)
     - `include_observations` (bool, default false), `max_observation_chars` (int, default 300, 0 = full text)
   - Returns: Per seed the reachable nodes with hop `distance` (nearest first), the relations between them, and `truncated` if more than 200 nodes were in range

- `find_path`
   - Shortest path between two entities, up to 10 hops
   - Input:
     - `from_entity`, `to_entity` (string)
     - `max_depth` (int, default 10, max 25), `edge_types`, `direction`: as above
     - `avoid` (array of strings, optional): Entities the path must not pass through. Useful for hubs that connect everything without explaining anything
   - Returns: Ordered nodes and typed relations; `found: false` means no path within `maxDepth` under the given filters, and `deeperSearchPossible: true` that a retry with a larger `max_depth` is allowed

- `find_similar`
   - Entities, or single observations, with a similar meaning, whatever their words or language. For finding candidates: a missing relation, a duplicate, a text that repeats or contradicts another. Only available with embeddings, see [Search by meaning](#-search-by-meaning)
   - Input:
     - `names` (array of strings): Entities to find similar ones for
     - `level` (`entities` | `observations`, default `entities`): Compare whole entities, or single texts with those of other entities
     - `limit` (int, default 5, max 50): Hits per name
     - `min_score` (float, default 0.3): Unrelated entities score around 0, the same topic from about 0.4, two entities about the same thing mostly above 0.65
     - `max_observation_chars` (int, default 300, 0 = full text)
   - Returns: Per name the hits with `score` and whether they are already `connected` (best first), and in `missing` the names that do not exist or have no vectors yet

- `get_map`
   - Names, types and relations of the whole graph, without observations

## 🔧 Usage with Claude Desktop

### 💾 Installation

```bash
pip install mcp-neo4j-memory
```

### ⚙️ Configuration

Add the server to your `claude_desktop_config.json` with configuration of:

```json
"mcpServers": {
  "neo4j": {
    "command": "uvx",
    "args": [
      "mcp-neo4j-memory@0.4.5",
      "--db-url",
      "neo4j+s://xxxx.databases.neo4j.io",
      "--username",
      "<your-username>",
      "--password",
      "<your-password>"
    ]
  }
}
```

Alternatively, you can set environment variables:

```json
"mcpServers": {
  "neo4j": {
    "command": "uvx",
    "args": [ "mcp-neo4j-memory@0.4.5" ],
    "env": {
      "NEO4J_URL": "neo4j+s://xxxx.databases.neo4j.io",
      "NEO4J_USERNAME": "<your-username>",
      "NEO4J_PASSWORD": "<your-password>"
    }
  }
}
```

#### Namespacing
For multi-tenant deployments, add `--namespace` to prefix tool names:
```json
"args": [ "mcp-neo4j-memory@0.4.5", "--namespace", "myapp", "--db-url", "..." ]
```
Tools become: `myapp-read_graph`, `myapp-create_entities`, etc.

Can also use `NEO4J_NAMESPACE` environment variable.

### 🌐 HTTP Transport Mode

The server supports HTTP transport for web-based deployments and microservices:

```bash
# Basic HTTP mode (defaults: host=127.0.0.1, port=8000, path=/mcp/)
mcp-neo4j-memory --transport http

# Custom HTTP configuration
mcp-neo4j-memory --transport http --host 127.0.0.1 --port 8080 --path /mcp/
```

Environment variables for HTTP configuration:

```bash
export NEO4J_TRANSPORT=http
export NEO4J_MCP_SERVER_HOST=127.0.0.1
export NEO4J_MCP_SERVER_PORT=8080
export NEO4J_MCP_SERVER_PATH=/mcp/
export NEO4J_NAMESPACE=myapp
mcp-neo4j-memory
```

### 🔄 Transport Modes

The server supports three transport modes:

- **STDIO** (default): Standard input/output for local tools and Claude Desktop
- **SSE**: Server-Sent Events for web-based deployments  
- **HTTP**: Streamable HTTP for modern web deployments and microservices

### 🐳 Using with Docker

```json
"mcpServers": {
  "neo4j": {
    "command": "docker",
    "args": [
      "run",
      "--rm",
      "-e", "NEO4J_URL=neo4j+s://xxxx.databases.neo4j.io",
      "-e", "NEO4J_USERNAME=<your-username>",
      "-e", "NEO4J_PASSWORD=<your-password>",
      "mcp/neo4j-memory:0.4.5"
    ]
  }
}
```

## 🔒 Security Protection

The server includes comprehensive security protection with **secure defaults** that protect against common web-based attacks while preserving full MCP functionality when using HTTP transport.

### 🛡️ DNS Rebinding Protection

**TrustedHost Middleware** validates Host headers to prevent DNS rebinding attacks:

**Secure by Default:**
- Only `localhost` and `127.0.0.1` hosts are allowed by default

**Environment Variable:**
```bash
export NEO4J_MCP_SERVER_ALLOWED_HOSTS="example.com,www.example.com"
```

### 🌐 CORS Protection

**Cross-Origin Resource Sharing (CORS)** protection blocks browser-based requests by default:

**Environment Variable:**
```bash
export NEO4J_MCP_SERVER_ALLOW_ORIGINS="https://example.com,https://app.example.com"
```

### 🔧 Complete Security Configuration

**Development Setup:**
```bash
mcp-neo4j-memory --transport http \
  --allowed-hosts "localhost,127.0.0.1" \
  --allow-origins "http://localhost:3000"
```

**Production Setup:**
```bash
mcp-neo4j-memory --transport http \
  --allowed-hosts "example.com,www.example.com" \
  --allow-origins "https://example.com,https://app.example.com"
```

### 🚨 Security Best Practices

**For `allow_origins`:**
- Be specific: `["https://example.com", "https://example.com"]`
- Never use `"*"` in production with credentials
- Use HTTPS origins in production

**For `allowed_hosts`:**
- Include your actual domain: `["example.com", "www.example.com"]`
- Include localhost only for development
- Never use `"*"` unless you understand the risks

## 🐳 Docker Deployment

The Neo4j Memory MCP server can be deployed using Docker for remote deployments. Docker deployment should use HTTP transport for web accessibility. In order to integrate this deployment with applications like Claude Desktop, you will have to use a proxy in your MCP configuration such as `mcp-remote`.

### 📦 Using Your Built Image

After building locally with `docker build -t mcp-neo4j-memory:latest .`:

```bash
# Run with http transport (default for Docker)
docker run --rm -p 8000:8000 \
  -e NEO4J_URI="bolt://host.docker.internal:7687" \
  -e NEO4J_USERNAME="neo4j" \
  -e NEO4J_PASSWORD="password" \
  -e NEO4J_DATABASE="neo4j" \
  -e NEO4J_TRANSPORT="http" \
  -e NEO4J_MCP_SERVER_HOST="0.0.0.0" \
  -e NEO4J_MCP_SERVER_PORT="8000" \
  -e NEO4J_MCP_SERVER_PATH="/mcp/" \
  mcp/neo4j-memory:latest

# Run with security middleware for production
docker run --rm -p 8000:8000 \
  -e NEO4J_URI="bolt://host.docker.internal:7687" \
  -e NEO4J_USERNAME="neo4j" \
  -e NEO4J_PASSWORD="password" \
  -e NEO4J_DATABASE="neo4j" \
  -e NEO4J_TRANSPORT="http" \
  -e NEO4J_MCP_SERVER_HOST="0.0.0.0" \
  -e NEO4J_MCP_SERVER_PORT="8000" \
  -e NEO4J_MCP_SERVER_PATH="/mcp/" \
  -e NEO4J_MCP_SERVER_ALLOWED_HOSTS="example.com,www.example.com" \
  -e NEO4J_MCP_SERVER_ALLOW_ORIGINS="https://example.com" \
  mcp/neo4j-memory:latest
```

### 🔧 Environment Variables

| Variable                           | Default                                 | Description                                        |
| ---------------------------------- | --------------------------------------- | -------------------------------------------------- |
| `NEO4J_URI`                        | `bolt://localhost:7687`                 | Neo4j connection URI                               |
| `NEO4J_USERNAME`                   | `neo4j`                                 | Neo4j username                                     |
| `NEO4J_PASSWORD`                   | `password`                              | Neo4j password                                     |
| `NEO4J_DATABASE`                   | `neo4j`                                 | Neo4j database name                                |
| `NEO4J_TRANSPORT`                  | `stdio` (local), `http` (remote)        | Transport protocol (`stdio`, `http`, or `sse`)     |
| `NEO4J_MCP_SERVER_HOST`            | `127.0.0.1` (local)                     | Host to bind to                                    |
| `NEO4J_MCP_SERVER_PORT`            | `8000`                                  | Port for HTTP/SSE transport                        |
| `NEO4J_MCP_SERVER_PATH`            | `/mcp/`                                 | Path for accessing MCP server                      |
| `NEO4J_MCP_SERVER_ALLOW_ORIGINS`   | _(empty - secure by default)_           | Comma-separated list of allowed CORS origins       |
| `NEO4J_MCP_SERVER_ALLOWED_HOSTS`   | `localhost,127.0.0.1`                   | Comma-separated list of allowed hosts (DNS rebinding protection) |
| `NEO4J_MEMORY_OBSERVATION_HISTORY` | `true`                                  | Record date and source of observations and keep replaced texts |
| `NEO4J_MEMORY_EMBEDDING_DEVICE`    | `cpu`                                   | Where the embedding model for `search_memories` runs: `cpu`, `gpu` or `off` |
| `NEO4J_MEMORY_LOG_LEVEL`           | `warning`                               | Log of the server: `debug`, `info`, `warning` or `error`, see [Watching the server](#-watching-the-server) |
| `NEO4J_MEMORY_USAGE_LOG`           | _(empty - off)_                         | File for the log of all calls, see [Measuring whether agents find what they need](#-measuring-whether-agents-find-what-they-need) |
| `NEO4J_NAMESPACE`                  | _(empty - no prefix)_                   | Namespace prefix for tool names (e.g., `myapp-read_graph`) |

### 🌐 SSE Transport for Legacy Web Access

When using SSE transport (for legacy web clients), the server exposes an HTTP endpoint:

```bash
# Start the server with SSE transport
docker run -d -p 8000:8000 \
  -e NEO4J_URI="neo4j+s://demo.neo4jlabs.com" \
  -e NEO4J_USERNAME="recommendations" \
  -e NEO4J_PASSWORD="recommendations" \
  -e NEO4J_DATABASE="neo4j" \
  -e NEO4J_TRANSPORT="sse" \
  -e NEO4J_MCP_SERVER_HOST="0.0.0.0" \
  -e NEO4J_MCP_SERVER_PORT="8000" \
  --name neo4j-memory-mcp-server \
  mcp-neo4j-memory:latest

# Test the SSE endpoint
curl http://localhost:8000/sse

# Use with MCP Inspector
npx @modelcontextprotocol/inspector http://localhost:8000/sse
```

## 🚀 Development

### 📦 Prerequisites

1. Install `uv` (Universal Virtualenv):
```bash
# Using pip
pip install uv

# Using Homebrew on macOS
brew install uv

# Using cargo (Rust package manager)
cargo install uv
```

2. Clone the repository and set up development environment:
```bash
# Clone the repository
git clone https://github.com/yourusername/mcp-neo4j-memory.git
cd mcp-neo4j-memory

# Create and activate virtual environment using uv
uv venv
source .venv/bin/activate  # On Unix/macOS
.venv\Scripts\activate     # On Windows

# Install dependencies including dev dependencies
uv pip install -e ".[dev]"
```

### 🐳 Docker

Build and run the Docker container:

```bash
# Build the image
docker build -t mcp/neo4j-memory:latest .

# Run the container
docker run -e NEO4J_URL="neo4j+s://xxxx.databases.neo4j.io" \
          -e NEO4J_USERNAME="your-username" \
          -e NEO4J_PASSWORD="your-password" \
          mcp/neo4j-memory:latest
```

## 📄 License

This MCP server is licensed under the MIT License. This means you are free to use, modify, and distribute the software, subject to the terms and conditions of the MIT License. For more details, please see the LICENSE file in the project repository.
