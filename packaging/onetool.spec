# PyInstaller one-folder build of the `onetool` executable. Run with `just package`.
# The Monty worker is a separate executable; it ships beside the Python runtime in
# _internal/, where onetool.sandbox.monty_binary() finds it when frozen.
import sys
import sysconfig
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

ROOT = Path(SPECPATH).parent
worker = Path(sysconfig.get_path("scripts")) / ("monty.exe" if sys.platform == "win32" else "monty")
if not worker.is_file():
    raise SystemExit(f"Monty worker not found at {worker}; run just install-locked first")

analysis = Analysis(
    [str(ROOT / "packaging/entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=[(str(worker), ".")],
    # pydantic_monty imports its binary resolver dynamically, and any_llm each provider;
    # only the providers an `llm` type names. Status reads these versions.
    hiddenimports=collect_submodules("pydantic_monty")
    + collect_submodules("onetool")
    + [
        module
        for provider in ("openai", "anthropic", "openrouter")
        for module in collect_submodules(f"any_llm.providers.{provider}")
    ],
    datas=[
        *copy_metadata("onetool-mcp"),
        *copy_metadata("fastmcp"),
        *copy_metadata("mcp"),
    ],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(analysis.pure)
executable = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="onetool",
    console=True,
    upx=False,
)
COLLECT(executable, analysis.binaries, analysis.datas, name="onetool", upx=False)
