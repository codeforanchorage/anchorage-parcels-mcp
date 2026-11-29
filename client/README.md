# Stdio client

A small Go program that lets an MCP client which only speaks stdio
talk to this server over HTTP. It is the OpenContext client, unchanged.

Most people do not need it. Claude (claude.ai and Claude Desktop) and
Claude Code connect to the server's URL directly; see the
[README](../README.md#connect). Use this client when your MCP host can
only launch a local command.

## Build

Requires Go 1.21 or later.

```bash
cd client
make build        # this platform: ./opencontext-client
make build-all    # macOS, Linux and Windows binaries
make test
```

Prebuilt binaries of the same client are published on the upstream
[OpenContext releases](https://github.com/thealphacubicle/OpenContext/releases)
page.

## Use

Pass the server URL as the argument, or set `OPENCONTEXT_LAMBDA_URL`.
The client adds `/mcp` if the URL does not already end with it.

```bash
./opencontext-client https://anchorage-parcels.codeforanchorage.org/mcp
```

In a host that takes a command, for example Claude Desktop's
`claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "anchorage-parcels": {
      "command": "/path/to/opencontext-client",
      "args": ["https://anchorage-parcels.codeforanchorage.org/mcp"]
    }
  }
}
```

| Environment variable | Meaning |
| -------------------- | ------- |
| `OPENCONTEXT_LAMBDA_URL` | Server URL, when not given as the argument |
| `OPENCONTEXT_TIMEOUT` | HTTP timeout in seconds (default 30) |

## How it works

It reads JSON-RPC messages from stdin, sends each to the server's
`/mcp` endpoint with an HTTP POST, and writes the responses to stdout.
`stdio_bridge.py` in the repository root does the same job in Python.
