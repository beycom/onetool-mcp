# Add servers

Each upstream MCP server is one named entry under `servers`. Copy its command or URL from the server's own documentation; the keys follow the `mcpServers` conventions most clients use. This page shows each kind of entry, then how to shape what the model sees. [The configuration reference](../reference/config.md) lists every key.

## A local server

OneTool starts a local server as a child process and talks to it over stdio:

```yaml
version: 4
servers:
  time:
    transport: stdio
    command: uvx
    args: [mcp-server-time]
    description: Current time and time-zone conversion
```

OneTool finds a bare command such as `uvx` on PATH. A command with a slash in it, and `cwd`, are relative to the config file's folder; a leading `~/` means your home folder. Arguments are passed as written, with no shell, `~` or glob expansion; only `${NAME}` references are replaced, so write `${HOME}/x` in an argument.

The child gets a small default environment (on macOS: HOME, PATH, SHELL, USER, LOGNAME and the terminal and locale variables) plus the entry's `env`. A value that belongs to your login session or computer rather than the config, such as `SSH_AUTH_SOCK`, `AWS_PROFILE`, `KUBECONFIG` or `HTTPS_PROXY`, is passed through by name with `inherit_env`; a listed name that is not set is left out, and the values are masked like secrets:

```yaml
version: 4
servers:
  git:
    transport: stdio
    command: mcp-server-git
    inherit_env: [SSH_AUTH_SOCK]
```

`inherit_env: true` passes OneTool's whole environment. On a [shared gateway](operations.md#one-gateway-for-every-client) these values come from the gateway's environment.

## A hosted server

A hosted server is a URL that speaks Streamable HTTP:

```yaml
version: 4
servers:
  github:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    description: GitHub repositories, issues and pull requests, read-only
    headers:
      Authorization: Bearer ${GITHUB_TOKEN}
    allow_tools: ["get_*", "list_*", "search_*"]
```

The URL must be HTTPS; plain HTTP is allowed only to a loopback address, for development. OneTool sends only the headers you configure. It never forwards your client's own credentials upstream.

## A local HTTP server OneTool starts

Give an HTTP entry a `command`, and OneTool starts that server itself on first use, then reaches it at `url`:

```yaml
version: 4
servers:
  playwright:
    transport: http
    url: http://localhost:18931/mcp
    description: Browser automation, one session per client
    command: playwright-mcp
    args: ["--port", "18931", "--headless", "--isolated"]
    share: client
```

OneTool does not choose ports: the port appears in both `url`, whose host must be `localhost`, `127.0.0.1` or `::1`, and `args`. If something already answers on the port before the start, OneTool refuses and starts nothing, so it only ever talks to a process it started. It waits up to `timeout_seconds` for the port to accept connections. The server stops with the gateway, even when the gateway is killed. If the server exits, calls in flight report an unknown outcome and the next call starts it again.

On a [shared gateway](operations.md#one-gateway-for-every-client), one process serves every client, and `share: client` gives each client its own MCP session. Playwright MCP, for one, keeps each session's tabs, pages and cookies apart in one browser. Files the server writes, such as screenshots, still go to its one output folder. Started servers need macOS or Linux.

## Credentials

Keep tokens out of the config. Write `${NAME}` where the value goes, in an argument, an `env` value, a header or the URL, then store the value in the secrets file beside the config:

```sh
onetool secrets init               # once per secrets file: creates its key in your system keyring
onetool secrets set GITHUB_TOKEN   # prompts without echo, stores the value encrypted
onetool check-config               # confirms every reference resolves
```

A reference is looked up in the secrets file first, then the config's top-level `env`; `${NAME:-fallback}` supplies a default. OneTool's own environment is never read, so a config and its secrets file behave the same on any computer, in any shell and under any client. A missing value fails by name, and the error says how to set it. [Security](security.md#secrets) explains the encryption, rotation and which values are masked.

## Sign-in servers

A server that signs in through the browser uses OAuth:

```yaml
version: 4
servers:
  notion:
    transport: http
    url: https://mcp.notion.com/mcp
    description: Notion pages and databases
    auth:
      type: oauth
```

Until you have signed in, the server's state is `needs_login`. Search and tool calls skip it and nothing opens a browser on its own. When you want to sign in, call `onetool_servers` with `"action": "enable"` and the server's name; the browser login starts, with 300 seconds to finish. OneTool stores the token in your system keyring (macOS Keychain, Windows Credential Manager, Secret Service or KWallet) and refuses plaintext storage. Each server entry keeps its own login, under its name: two entries for one URL, such as a dev and a prod account, sign in separately, and signing in to one leaves the other alone. Logins stored by an earlier OneTool build are not carried over, so each OAuth server asks for one new sign-in. Every OneTool process on your computer shares an entry's stored login: when one refreshes the token, the others use the new one. If a stored login later needs the browser again, the server goes back to `needs_login` until you enable it. Windows limits a stored value to 2,560 bytes, and a larger token record fails.

Servers that want an email and an API token, such as Atlassian's, use Basic auth. OneTool builds the `Authorization` header and masks it:

```yaml
version: 4
servers:
  confluence:
    transport: http
    url: https://mcp.atlassian.com/v1/sse
    auth:
      type: basic
      username: ${ATLASSIAN_EMAIL}
      password: ${ATLASSIAN_TOKEN}
```

## The same server twice

Give each instance its own name and its own variables, such as a work and a personal GitHub account. The name is the namespace, so tools and usage counts stay apart:

```yaml
version: 4
servers:
  gh_work:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    description: Work GitHub
    headers:
      Authorization: Bearer ${GITHUB_WORK_TOKEN}
  gh_home:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    description: Personal GitHub
    headers:
      Authorization: Bearer ${GITHUB_HOME_TOKEN}
```

## Tell the model what each server is for

OneTool's instructions to the client list every enabled server on one line with its `description`. That line is often all the model reads before it chooses where to search, so make it say what the server is for. Add `instructions` for usage rules the model should follow; they appear under the server's own heading. `source` records where the server comes from, for you.

## Choose which tools the model sees

**Allow only what the task needs.** `allow_tools` lists tool names or `*` patterns. Every other tool is hidden from search and refused if called; nothing is sent upstream. A pattern also admits tools the server adds later, so list exact names where that matters.

**Rewrite what misleads.** The `tools` mapping changes one tool, or every tool a pattern matches. A `description` you write replaces the server's text everywhere the model sees it, in full. `enabled: false` hides one tool. Each argument can get a new description, a fixed `default` with `hide: true` so the model never sets it, `required: true` or `examples`:

```yaml
version: 4
servers:
  alpha:
    transport: stdio
    command: python
    args: [tests/fixtures/fixture_server.py]
    description: Fixture arithmetic
    instructions: Use keyword arguments.
    tools:
      add:
        description: Add two integers.
        arguments:
          b:
            default: 7
            hide: true
```

**Fix awkward names.** OneTool cleans every name so it can be called from Python: hyphens become underscores, `getPage` becomes `get_page`, and a prefix every tool on a server shares is dropped (`confluence_search` becomes `search`). `naming: as_is` keeps the server's names apart from the hyphens. `rename` maps a name or pattern to a new one, and `*` carries the matched part across:

```yaml
version: 4
servers:
  cnf:
    transport: stdio
    command: uvx
    args: [mcp-atlassian]
    description: Confluence pages and search, read-only
    rename:
      "get_page_*": "page_*"     # get_page_children -> page_children
      get_space_page_tree: tree
    allow_tools: [search, "get_*", "page_*", tree]
```

Renaming happens first, then `allow_tools`, and patterns match either the new name or the server's own. Calling a tool by its old name fails with the new name in the error.

Models often write a tool's upstream name, such as `confluence.confluence_search`. With `fuzzy_rename: true` at the top level of the config, a Python call runs when its wrong name means exactly one tool: an earlier spelling of that tool (its upstream or cleaned name) or the server's name written again before it. The reply starts with a notice naming the call to write, and preflight checks the arguments against the tool, so they are never guessed. A name that could mean two tools, or none, fails as before. It is off by default.

## Code mode or proxy mode

In code mode, the default, the client sees only OneTool's own tools, and the model reaches every server tool from Python in `execute`. That keeps the context small and lets one call do many things.

Proxy mode also lists a server's tools to the client, so the model can call them directly. Use it when a direct call matters:

- The tool returns images. Through `execute` an image becomes base64 text; a direct call shows the picture.
- You want your client's approval prompt on each call to that tool.
- The agent calls one tool so often that a direct call saves a step. [Usage counts](operations.md#usage-counts) suggest these for you.

`proxy` lists the tools to show, by name or pattern, and puts the server in proxy mode. Everything allowed stays callable from Python as well. `listing` sets how much of each tool the client loads: `compact`, the default, is the first sentence and the argument names; `full` is everything the server sends; `name` is the name alone. `code: false` keeps a tool out of Python, so its every use passes your client's approval:

```yaml
version: 4
servers:
  gh:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    description: Work GitHub
    mode: proxy
    proxy: [get_latest_release, "search_*"]
    tools:
      get_latest_release:
        listing: full
      "delete_*":
        code: false
```

`mode: proxy` at the top level applies to every server without its own `mode`. `examples/code-mode.yaml` and `examples/proxy-mode.yaml` in the checkout are complete set-ups to copy.

## When to connect a server directly instead

Two kinds of tool don't work through `execute`. A tool that returns images gives Python base64 text; use proxy mode for it. A tool that asks the user a question (elicitation) or asks your client's model (sampling) cannot do so from inside Python on 2026-07-28 connections, and these have not been tested through direct proxy calls either. Connect a server that depends on them to your client directly.
