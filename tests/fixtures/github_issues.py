"""A stand-in for the GitHub MCP server's list_issues, in its reply shape, for the docs
recipe: two open issues per repository."""

from fastmcp import FastMCP

server = FastMCP("github")


@server.tool
def list_issues(
    owner: str,
    repo: str,
    state: str | None = None,
    fields: list[str] | None = None,
    perPage: int | None = None,  # noqa: N803 - the GitHub server's own name.
) -> dict:
    issues = [{"number": number, "title": f"{repo} issue {number}"} for number in (1, 2)]
    return {"issues": issues, "totalCount": 2, "pageInfo": {"hasNextPage": False}}


if __name__ == "__main__":
    server.run(show_banner=False)
