# Add servers

Each upstream MCP server is one named entry under `servers`. Copy its command or URL from the server's own documentation: the keys follow the `mcpServers` conventions most clients use. This page shows each kind of entry, then how to shape what the model sees. [The configuration reference](../reference/config.md) lists every key.

## A local server

An entry with a `command` is a local server: OneTool starts it as a child process and talks to it over stdio:

```yaml
version: 4
servers:
  time:
    command: uvx
    args: [mcp-server-time]
    description: Current time and time-zone conversion
```

`uvx` is the quickest way to try a server; for one you keep, [install it as a command](#installed-commands). OneTool reads the entry like this:

- A bare command such as `uvx` is found on PATH.
- A command with a slash in it, and `cwd`, are relative to the config file's folder. A leading `~/` means your home folder.
- Arguments are passed as written, with no shell, so `~` and globs are not expanded. Write a full path, or set the folder once in the top-level `env` and write `${NAME}/x`.
- Only `${NAME}` references are replaced, from the secrets file or the config's `env`, never from OneTool's environment.

The child gets a small default environment plus the entry's `env`. On macOS the default is HOME, PATH, SHELL, USER, LOGNAME and the terminal and locale variables.

Some values belong to your login session or computer rather than the config, such as `SSH_AUTH_SOCK`, `AWS_PROFILE`, `KUBECONFIG` or `HTTPS_PROXY`. Pass them through by name with `inherit_env`. A listed name that is not set is left out, and the values are masked like secrets:

```yaml
version: 4
servers:
  git:
    command: mcp-server-git
    inherit_env: [SSH_AUTH_SOCK]
```

`inherit_env: true` passes OneTool's whole environment. On a [shared gateway](operations.md#one-gateway-for-every-client) these values come from the gateway's environment.

### Installed commands

A server's README usually starts it with a launcher: `npx -y package@latest` or `uvx package`. The launcher stays running as the server's parent for as long as the server does, and every OneTool process pays for it again: [77 to 95 MiB per `npm exec` and 20 to 30 MiB per `uvx`](../results/benchmarks.md#launchers). `@latest` also changes the server's version, unannounced, whenever it starts.

Install the server once instead and run its command directly:

```bash
pnpm add -g @playwright/mcp      # or: npm install -g @playwright/mcp
uv tool install mcp-server-time
```

A client started from a desktop app does not get your shell's PATH, so give the full path. `pnpm bin -g` and `uv tool dir --bin` print the folders:

```yaml
version: 4
servers:
  playwright:
    command: ~/Library/pnpm/bin/playwright-mcp
  time:
    command: ~/.local/bin/mcp-server-time
```

An installed server stays at its version until you update it: `pnpm update -g` (or `npm update -g`) and `uv tool upgrade --all`.

## A hosted server

A hosted server is a URL that speaks Streamable HTTP:

```yaml
version: 4
servers:
  github:
    url: https://api.githubcopilot.com/mcp/
    description: GitHub repositories, issues and pull requests, read-only
    headers:
      Authorization: Bearer ${GITHUB_TOKEN}
    include_tools: ["get_*", "list_*", "search_*"]
```

The URL must be HTTPS; plain HTTP is allowed only to a loopback address, for development. OneTool sends only the headers you configure. It never forwards your client's own credentials upstream.

## A local HTTP server OneTool starts

Give an HTTP entry a `command`, and OneTool starts that server itself on first use, then reaches it at `url`:

```yaml
version: 4
servers:
  playwright:
    url: http://localhost:${ONETOOL_PORT}/mcp
    description: Browser automation, one session per client
    command: playwright-mcp
    args: ["--port", "${ONETOOL_PORT}", "--headless", "--isolated"]
    share: client
```

`${ONETOOL_PORT}` is a free loopback port OneTool chooses when it starts the server, the same in `url` and `args`. Two gateways with one config, or a shared gateway beside a private one, never collide. A fixed port works too.

OneTool only ever talks to a process it started:

- The host in `url` must be `localhost`, `127.0.0.1` or `::1`.
- If something already answers on the port before the start, OneTool refuses and starts nothing.
- It waits up to `timeout_seconds` for the port to accept connections.
- The server stops with the gateway, even when the gateway is killed.
- If the server exits, calls in flight report an unknown outcome and the next call starts it again.

On a [shared gateway](operations.md#one-gateway-for-every-client), one process serves every client, and `share: client` gives each client its own MCP session. Playwright MCP, for one, keeps each session's tabs, pages and cookies apart in one browser. Files the server writes, such as screenshots, still go to its one folder. With no `cwd`, that is `runtime/<config>/started/<server>/`, removed when the server stops.

## Browser servers

A browser holds one agent's pages, tabs and cookies, so each agent needs its own. These configs give each agent its own browser and work the same with sharing on or off. They are tested with Playwright MCP 0.0.86, agent-browser 0.45.0 and chrome-devtools-mcp 1.15.0, headless, with throwaway profiles:

```yaml
version: 4
servers:
  playwright:
    url: http://localhost:${ONETOOL_PORT}/mcp
    command: playwright-mcp
    args: ["--port", "${ONETOOL_PORT}", "--headless", "--isolated"]
    share: client
  agent_browser:
    command: agent-browser
    args: ["mcp"]
    env:
      AGENT_BROWSER_SESSION: ${ONETOOL_CLIENT}   # implies share: client
    on_close: ["close"]
  devtools:
    command: chrome-devtools-mcp
    args: ["--isolated", "--headless"]
    share: client
```

| Server | Shared gateway | Private gateways, same config |
| --- | --- | --- |
| Playwright | One server and one browser; each agent has its own MCP session, so its own browser context | Each gateway starts its own server on its own free port |
| agent-browser | One copy per agent, each driving its own browser session, named by the agent's client ID; `close` ends that session when the agent's copy closes | One copy per gateway with its own session, closed when the gateway exits |
| Chrome DevTools | One copy per agent, each with its own temporary profile | One copy per gateway, as without sharing |

Files stay apart too. A `share: client` stdio server runs in its own temporary folder per agent, under `runtime/<config>/work/`, so screenshots and snapshots it writes there never mix. The folder goes when the agent's copy closes. Playwright is one process for every agent, so its output, `.playwright-mcp/`, goes to its one folder, `runtime/<config>/started/playwright/`, removed when it stops; `--output-max-size` caps it.

agent-browser keeps its browsers in a daemon that outlives the MCP process, and without `AGENT_BROWSER_SESSION` every copy drives the one session called `default`. That is why its entry names the session after the client and closes it with `on_close`. A tool call's own `session=` argument overrides `AGENT_BROWSER_SESSION`, so an agent that passes one leaves its own browser.

`on_close` runs the server's own `command` with those arguments when OneTool closes an instance normally: on idle close, restart, disable, reload, a lost connection, the client leaving a shared gateway, or the gateway's exit. It runs with the instance's environment and folder, without a shell, for at most 10 seconds, and only its outcome is logged. It is for stdio servers only. It does not run after OneTool is killed.

## Keep tokens out of the config

Write `${NAME}` where a token goes, in an argument, an `env` value, a header or the URL, then store the value in the secrets file beside the config:

```sh
onetool secrets init               # once per secrets file: creates its key in your system keyring
onetool secrets set GITHUB_TOKEN   # prompts without echo, stores the value encrypted
onetool check-config               # confirms every reference resolves
```

Most local servers read their key from an environment variable with the key's own name. `secrets` passes each named secret to the server under that name, so the server sees only the secrets it lists:

```yaml
version: 4
servers:
  brave:
    command: brave-search-mcp-server
    secrets: [BRAVE_API_KEY]
```

Use `env` instead when the server wants a different name, or a value built from one: `env: {API_URL: "https://${HOST}/api"}`. A name in both is a config error.

A reference is looked up in the secrets file first, then the config's top-level `env`; `${NAME:-fallback}` supplies a default. OneTool never reads its own environment, so a config and its secrets file behave the same whichever shell or client starts OneTool. A missing value fails by name, and the error says how to set it. [Security](security.md#secrets) explains the encryption, rotation and which values are masked.

## Servers that sign in

A server that signs in through the browser uses OAuth:

```yaml
version: 4
servers:
  notion:
    url: https://mcp.notion.com/mcp
    description: Notion pages and databases
    auth: oauth
```

`auth: oauth` asks for the server's default scopes; write `auth: {type: oauth, scopes: [read, write]}` to choose them.

Until you have signed in, the server's state is `needs_login`. Search and tool calls skip it, and nothing opens a browser on its own. When you want to sign in, call `onetool_manage_servers` with `"action": "enable"` and the server's name. The browser login starts, with 300 seconds to finish. OneTool stores the token in the macOS Keychain and refuses plaintext storage.

Each server entry keeps its own login, under its name. Two entries for one URL, such as a dev and a prod account, sign in separately, and signing in to one leaves the other alone. Every OneTool process on your computer shares an entry's stored login: when one refreshes the token, the others use the new one. If a stored login later needs the browser again, the server goes back to `needs_login` until you enable it. Logins stored by an earlier OneTool build are not carried over, so each OAuth server asks for one new sign-in.

Servers that want an email and an API token, such as Atlassian's, use Basic auth. OneTool builds the `Authorization` header and masks it:

```yaml
version: 4
servers:
  confluence:
    url: https://mcp.atlassian.com/v1/sse
    auth:
      type: basic
      username: ${ATLASSIAN_EMAIL}
      password: ${ATLASSIAN_TOKEN}
```

## Connect the same server twice

Give each instance its own name and its own variables, such as a work and a personal GitHub account. The name is the namespace, so tools and usage counts stay apart:

```yaml
version: 4
servers:
  gh_work:
    url: https://api.githubcopilot.com/mcp/
    description: Work GitHub
    headers:
      Authorization: Bearer ${GITHUB_WORK_TOKEN}
  gh_home:
    url: https://api.githubcopilot.com/mcp/
    description: Personal GitHub
    headers:
      Authorization: Bearer ${GITHUB_HOME_TOKEN}
```

## Tell the model what each server is for

OneTool's instructions to the client list every enabled server on one line with its `description`. That line is often all the model reads before it chooses where to search, so make it say what the server is for. Add `instructions` for usage rules the model should follow; they appear under the server's own heading. `source` records where the server comes from, for you.

## Choose which tools the model sees

**Keep only what the task needs.** `include_tools` lists tool names or `*` patterns to keep; without it every tool is kept. `exclude_tools` then hides the tools it matches. A hidden tool is left out of search and refused if called; nothing is sent upstream. A pattern also matches tools the server adds later, so list exact names where that matters.

```yaml
version: 4
servers:
  notion:
    url: https://mcp.notion.com/mcp
    description: Notion pages and databases
    auth: oauth
    include_tools: [search, fetch, "get_*", "list_*"]
    exclude_tools: ["*session*", get_file_download_urls]
```

**Rewrite what misleads.** The `tools` mapping changes one tool, or every tool a pattern matches. A `description` you write replaces the server's text everywhere the model sees it, in full. Each argument can get a new description, a fixed `default` with `hide: true` so the model never sets it, `required: true` or `examples`:

```yaml
version: 4
servers:
  alpha:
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

**Fix awkward names.** A tool's name is the name the server publishes, cleaned so Python can call it: hyphens become underscores and `getPage` becomes `get_page`. It depends on nothing else, so a tool the server adds never changes another tool's name. `rename_tools` maps a published name or pattern to a new one before cleaning; the first match wins and `*` carries the matched part across. Write rules in the server's own spelling, hyphens and capitals included:

```yaml
version: 4
servers:
  conf:
    command: uvx
    args: [mcp-atlassian]
    description: Confluence pages and search, read-only
    rename_tools:
      "confluence-get-page-*": "page_*"   # confluence-get-page-children -> conf.page_children()
      "confluence-*": "*"                 # confluence-search-comments -> conf.search_comments()
    include_tools: [search, "get_*", "page_*"]
```

The server key is the namespace, so a server whose tools all share a prefix needs one line such as `"browser_*": "*"` to drop it. A new name must be a Python name and not a keyword. Every other key (`include_tools`, `exclude_tools`, `tools` and `proxy_tools`) matches the final name, the one you call.

A rule or pattern that matches no tool is a status warning. Two tools that end up with one name fail, with both published names in the message, until a rule renames one or a filter hides the name. Calling a tool by another spelling fails with its name in the error, unless `accept_upstream_tool_names` is on.

**Accept the names models guess.** Models often write a tool's upstream name, such as `conf.confluence_search_comments`. Set `accept_upstream_tool_names: true` at the top level of the config, and a Python call runs when its name means exactly one tool. That name can be the tool's upstream name in its cleaned spelling, or the server's name written again before it. The reply starts with a notice naming the call to write, and preflight checks the arguments against the tool, so they are never guessed. A name that could mean two tools, or none, fails as before. It is off by default.

## Code mode or proxy mode

In code mode, the default, the client sees only OneTool's own tools, and the model reaches every server tool from Python in `execute`. That keeps the context small and lets one call do many things.

Proxy mode also lists a server's tools to the client, so the model can call them directly. Use it when a direct call matters:

- The tool returns images and your client cannot read local files. Through `execute` an image is a [stored file](python.md#images-resources-and-prompts) with a placeholder; a direct call shows the picture.
- You want your client's approval prompt on each call to that tool.
- The agent calls one tool so often that a direct call saves a step. [Usage counts](operations.md#usage-counts) suggest these for you.

`proxy_tools` lists the tools to show, by name or pattern, and puts the server in proxy mode. Every kept tool stays callable from Python as well. Two settings under `tools` shape the rest:

- `listing` sets how much of each tool the client loads: `compact`, the default, is the first sentence and the argument names; `full` is everything the server sends; `name` is the name alone.
- `code: false` keeps a tool out of Python, so its every use passes your client's approval.

```yaml
version: 4
servers:
  gh:
    url: https://api.githubcopilot.com/mcp/
    description: Work GitHub
    proxy_tools: [get_latest_release, "search_*"]
    tools:
      get_latest_release:
        listing: full
      "delete_*":
        code: false
```

`mode: proxy` at the top level applies to every server without its own `mode`. `examples/code-mode.yaml` and `examples/proxy-mode.yaml` in the checkout are complete set-ups to copy.

## When to connect a server directly instead

One kind of tool doesn't work through `execute`: a tool that asks the user a question (elicitation) or asks your client's model (sampling) cannot do so from inside Python on connections that use MCP protocol version 2026-07-28. These have not been tested through direct proxy calls either, so connect a server that depends on them to your client directly.
