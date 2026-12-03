# Documentation writing

User instructions belong in `README.md` and `docs/`; implementation practice belongs in `dev-guides/`. Intent, findings and task history belong in planning. Describe what ships and what was tested, never a proposal as though it shipped. The changelog lists what each release contains, without comparing it to earlier versions.

## The site

`docs/` is a MkDocs Material site configured in `mkdocs.yml`, with the look carried over from the earlier OneTool site in `docs/stylesheets/extra.css`. `just docs-serve` previews it at http://127.0.0.1:8000 and `just docs-build` builds `build/site` with `--strict`, so a broken link, anchor or snippet fails. Add every new page to `nav`.

## One home per fact

| Page | Owns |
| --- | --- |
| `README.md` | What OneTool is on GitHub, one real example, the quick start, the page map |
| `docs/index.md` | The site's home: the problem, the example and feature cards |
| `docs/learn/quickstart.md` | Install, first config, connecting clients, the first call |
| `docs/learn/servers.md` | Server entries, credentials, sign-in, curation, code and proxy mode |
| `docs/learn/python.md` | Search, calls, return shapes, batches, the session, the subset, large results |
| `docs/learn/operations.md` | Status, server controls, reload, fast start, usage counts, logs |
| `docs/learn/security.md` | Sandbox reach, prompt injection, the secrets file, masking |
| `docs/learn/troubleshooting.md` | Symptoms and fixes, failure categories |
| `docs/reference/cli.md` | Commands, options, exit codes, environment |
| `docs/reference/config.md` | Every key, default and limit, in tables |
| `docs/reference/tools.md` | Includes the generated `skills/ot/reference.md`; never copy from it |
| `docs/results/benchmarks.md` | Every measured number, its method and how to rerun it |
| `docs/about/changelog.md` | Includes `CHANGELOG.md` |

State a fact once, on its owning page, and link to it elsewhere. Pages pull in files from outside `docs/` with a snippet line (`--8<-- "path"`), never a copy. The site cannot link outside `docs/`, so name checkout files such as `examples/fixtures.yaml` as code instead. Code strings name docs pages too (`initialize.py` names `docs/reference/config.md`, `sandbox.py` names `docs/learn/python.md`), so check them when moving content.

## Write for the reader in front of the page

- Open each page with one or two sentences on what it gets the reader. Show a real example before the rules.
- Guides walk through a task in order. Reference pages are tables. Troubleshooting starts from what the reader sees.
- Say why before how when the reason changes what the reader does: "the description is what the model reads first, so say what the server is for."
- Keep paragraphs to about four sentences. Use a table when the reader will look something up, and a list when the items are parallel.
- Leave out how OneTool is built: module names, ContextVars, planning IDs, POC numbers and test-suite details belong in the developer guides or planning.

## Plain style

- Use the plain word: "use", not "leverage" or "utilize"; "is", not "serves as".
- Prefer active voice and name the actor: "OneTool masks the value", not "the value is masked".
- One idea per sentence. If a sentence needs rereading, split it.
- Say what it does, with a mechanism or a number, not how it feels. If a sentence could appear unchanged in another project's docs, cut it.
- Use sentence-case headings, second person, straight quotes and no emoji. Material icons such as `:material-lock:` belong only on the home page's cards.
- Use an admonition (`!!! warning`, `!!! tip`) for the one thing a reader must not miss on a page, not for decoration.
- No em dashes. Use a colon only before a list or an example, not to join two clauses. Write "read, grep and query", not "read/grep/query".
- A bold lead-in is fine when it names the item, ends with a period and is followed by new detail. Don't bold to emphasise.
- Avoid puffery, hedges and filler: "seamless", "robust", "it is important to note", "could potentially".

The `ps-unslop` skill in planning has the longer checklist. Apply its pattern list; its advice on opinions and first person suits essays more than reference docs.

## Numbers

Every number must come from a test or a measurement someone can repeat. Speed, size, token and memory figures come from `just bench` (`scripts/bench.py`) and live in `docs/benchmarks.md` with the date, machine and versions. Other pages quote a figure and link there. A one-off live measurement, such as the README example, says it was a real run. Rerun the benchmark and update every quoted figure when a change could move it. Don't quote tool counts that will drift, except as a measurement.

## Examples are tested

`tests/test_docs.py` runs examples in the README, changelog, `docs/`, `dev-guides/` and `skills/ot/SKILL.md`:

| Fence | Treated as |
| --- | --- |
| `python` | CodeMode programs, run in order in one session against the `alpha` and `beta` fixtures |
| `json` | MCP requests `{"tool": ..., "arguments": ...}`, which must succeed; re-enable anything you disable |
| `yaml` | Whole configs (`version: 4` and `servers`), validated with fixture variable values |
| `py` | Python against real servers, not run; run it by hand before publishing |
| `jsonc`, `toml`, `sh`, `text` | Not run: client configs, commands and output |

Link checks resolve local paths and heading anchors. The checker drops `_` from anchors where GitHub keeps it, so don't link to a heading that contains an underscore. `tests/test_guidance.py` checks that `docs/python.md` names every unsupported Python feature.

Never use credentials, `example.com`, invented tools or stale commands. Check each command against `justfile`, `pyproject.toml` or the code.

## Checking a docs change

Run `just test tests/test_docs.py tests/test_skill.py tests/test_guidance.py`, then `just docs-build`. Repair incoming links when you move or rename a heading. `scripts/release.py` counts user lines (README, changelog and `docs/`) and developer lines (AGENTS.md and `dev-guides/`); report both.
