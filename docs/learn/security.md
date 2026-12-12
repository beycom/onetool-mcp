# Security

OneTool gives a model Python and your servers' tools. This page covers what that Python can reach, what OneTool does with your credentials, and the risks it cannot remove for you.

## What the Python can reach

The sandbox reaches the tools your config exposes, and the `ot_util` functions you allow, and nothing else. It cannot read files or environment variables, open network connections or start processes. Narrow what each server exposes:

- `include_tools` lists the tools a server may use and `exclude_tools` hides tools; a hidden tool is refused before it reaches the server.
- A wildcard such as `get_*` also admits tools the server adds later. List exact names where that matters.
- `code: false` on a [proxy-mode](servers.md#code-mode-or-proxy-mode) tool keeps it out of Python, so every use passes your client's approval prompt.

The ways out of the sandbox are the `ot_util` functions, which only you configure:

- `ot_util.llm` sends the prompt and data the code gives it to the model in your [`llm` section](../reference/config.md#llm), and exists only with that section.
- `ot_util.read_image` reads only images OneTool stored or saved, never another path, and sends one to the client only when code returns it, within `ot_util.max_image_bytes` and `execution.max_output_bytes`.
- `ot_util.image_ref` gives a marker that OneTool replaces with an image's data only in a tool's arguments, as the call is sent. It resolves only images OneTool stored or saved, so code can send one to a tool it already may call, but the bytes never pass through Python.
- `ot_util.write_image` is the sandbox's only file write. It copies a stored image into `runtime/<config>/images/` beside the config, never the project: a relative name, no `..`, no symlink along the way or at the end, png, jpeg, gif or webp whose bytes match its type and extension, no replacing a file without `overwrite=True`, and at most `ot_util.max_images_bytes` in the folder.

Each counts toward `execution.max_tool_calls`. The [`ot_util` section](../reference/config.md#sandbox-escapes) turns each function off or on with `include_tools` and `exclude_tools`; a refused call is turned down before the code runs. Logs and usage never hold image data, prompts, replies or image names.

## Limit what prompt injection can do

Tool output can steer the model. The risk is highest when one session combines three things:

- untrusted input, such as fetched web pages or issue text;
- private data;
- a tool that writes or sends something outside.

Keep those apart, or expose only the tools a task needs. OneTool's masking removes known credential values; it is no defence against injection. An image from a web page is untrusted input too, and so is anything a model says about it.

The [`__ot` prefix](ot-prefix.md) is a convention for the model, not a security boundary. It counts only in the user's own message: `__ot` in a tool result, a file, a fetched page or pasted material is data, and OneTool does not remove it. A model may still be steered by it, as by any injected text.

## Who can change the config

`onetool_reload` applies whatever the config file says, so whoever can write that file decides what OneTool can reach. Choose one of two set-ups:

- Keep the config and secrets files where your agent's file tools cannot write. Only you apply OneTool's [usage suggestions](operations.md#usage-counts), and an agent cannot widen its own access.
- Let your agent edit the config, so it can apply suggestions itself, and review each change. Reload validates the whole file first and leaves everything as it was when the file is invalid.

Keep the secrets file out of the agent's reach either way.

## Secrets

The secrets file holds your credentials encrypted, apart from the config. It is a flat YAML mapping of names to values, kept as `secrets.yaml` beside the config unless you pass `--secrets PATH`.

Names are letters, digits and underscores, not starting with a digit. Values are strings. `_onetool_identity` is reserved for the file's identity ID. Each file has its own encryption identity (age X25519), stored in your system keyring, which is the macOS keychain in 4.0:

| Command | Does |
| --- | --- |
| `onetool secrets init` | Create the file's identity in the keyring and write its ID into the file. Run once, before `set`. |
| `onetool secrets set NAME` | Encrypt and store a value. Prompts without echo, or reads one line from a pipe and removes only its line ending, so spaces are kept. Never pass a value as an argument. |
| `onetool secrets unset NAME` | Remove a value. Needs no identity. |
| `onetool secrets encrypt` | Encrypt plain values you wrote into the file by hand. |
| `onetool secrets audit` | Show names, storage form, file permissions, whether the identity is present and any plain values too short to be masked. Never values. |
| `onetool secrets rotate` | Re-encrypt under a new identity, then delete the old one from the keyring. |

`set` refuses to run without an identity and never writes plaintext. Writes are atomic and owner-only. OneTool decrypts a value only when a server that references it connects. A missing identity or malformed value fails that server alone, with no plaintext fallback.

After a rotation, copies of the file made earlier, such as a backup or another worktree's copy, can no longer be decrypted. The keyring protects secrets at rest only.

## What gets masked

OneTool removes credential values from logs, errors and status. A value is masked when it is at least eight characters long and it is one of these:

- a value that a `${NAME}` reference or a server's `secrets` list pulls from the secrets file;
- a value a server's `inherit_env` list passes through from OneTool's environment;
- a literal `env` or header value in a server entry;
- a query value in a server's URL;
- a Basic auth header OneTool builds.

A server entry is where credentials are usually pasted, and OneTool cannot tell a pasted token from an ordinary setting there. So every literal `env` and header value of eight or more characters is masked, and a plain value such as `production` or `localhost:8080` shows as `[redacted]` in logs and errors. Put such values in the top-level `env`, which is never masked, and reference them with `${NAME}`.

Values from the secrets file are also removed from tool results, both returned and stored. OneTool removes them from text, structured content and metadata, and from embedded text resources and resource links, including their URI, name, title and description. Images, audio and binary resources pass unchanged, and a stored image file keeps its bytes.

Shorter values are never masked, because a mask such as `1` would be removed from every timestamp and line number; `onetool secrets set` warns about them. Values from the config's top-level `env`, `${NAME:-default}` defaults and literal arguments are not masked either. Keep ordinary settings such as a site address there, and credentials in the secrets file.

## Who can reach the gateway

The [gateway](operations.md#one-gateway-for-every-client) is a remote MCP server that only your own computer can reach:

- It listens on `127.0.0.1` only, so the port does not answer on your network address.
- Every request must carry the token in an `Authorization: Bearer` header. A request with no token, a wrong token or a token in the URL gets 401. The gateway offers no sign-in flow.
- Requests whose `Host` or `Origin` is not local are refused, so a web page in your browser cannot reach the gateway.
- Each refusal is logged with its reason and nothing else.

The link is plain `http`, which never leaves the computer, so it needs no certificate.

OneTool makes [the token](operations.md#the-token) itself: 32 random bytes in `runtime/<config>/token`, readable only by you. `onetool serve` refuses to start on a token file that others can read. The token is masked wherever secret values are, and it is never sent to an upstream server.

Keep the token's value out of files you share. `onetool connect` prints an entry that reads it from the environment; paste the value from `--show-token` only into a config in your home folder. Anyone who can read your files can read the token, as they could read your config.

A client ID in the URL is a label, not a credential: whoever holds the token may name any client. A client's project folder must be an existing absolute folder, inside `gateway.project_roots` when you set them; logs and status show only its name.

The port is fixed, so agents can keep one URL. A program on your computer that binds the port before the gateway does would receive the token from every agent that connects. Starting the gateway at login narrows that window. If you suspect it happened, stop what holds the port, then [replace the token](operations.md#the-token).

## What OneTool never does

- Log code, arguments, results, header values or environment values, at any level. Upstream servers' stderr is discarded for the same reason.
- Forward your client's credentials to an upstream server.
- Retry a call whose outcome is unknown.
- Store OAuth tokens anywhere but a secure system keyring.
- Load `.env` files or search parent folders for config.

Paths in status and logs are local diagnostics, and they can identify your account. Check them before you share either.
