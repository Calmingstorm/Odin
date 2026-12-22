"""run_script's temporary file keeps a real extension (#900).

Node runs `import` and top-level await only in a file whose extension it knows,
and the random part of the name used to be the extension.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from src.config.schema import ToolHost, ToolsConfig
from src.tools.executor import ToolExecutor


def _node_reads_modules() -> bool:
    """Node tells a module in a .js file by its syntax since 20.19 and 22.7."""
    node = shutil.which("node")
    if node is None:
        return False
    version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout
    major, minor = map(int, version.strip().lstrip("v").split(".")[:2])
    return (major, minor) >= (22, 7) or (major == 20 and minor >= 19)


async def _run(tmp_path, script, **inp):
    tools = ToolExecutor(ToolsConfig(
        hosts={"localhost": ToolHost(address="127.0.0.1")}, local_working_dir=str(tmp_path)))
    return await tools.execute("run_script", {"host": "localhost", "script": script, **inp})


@pytest.mark.parametrize("script", [
    "import fs from 'node:fs'; console.log('ran', typeof fs.readFileSync)",
    "const n = await Promise.resolve(5); console.log('ran', n)",
    "const fs = require('fs'); console.log('ran', typeof fs.readFileSync)",
])
@pytest.mark.skipif(not _node_reads_modules(), reason="needs Node.js 20.19, 22.7 or newer")
async def test_node_runs_modules_and_commonjs(tmp_path, script):
    result = await _run(tmp_path, script, interpreter="node")
    assert result.ok and "ran" in result.output


@pytest.mark.parametrize("filename, extension", [
    ("script.json", ".js"), ("script.node", ".js"), ("report.txt", ".js"), ("a", ".js"),
    ("a.mjs", ".mjs"), ("a.cjs", ".cjs"),
])
@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
async def test_node_runs_the_script_whatever_it_is_called(tmp_path, filename, extension):
    result = await _run(tmp_path, "console.log(process.argv[1])",
                        interpreter="node", filename=filename)
    assert result.ok, result.output
    assert Path(result.output.strip()).suffix == extension


@pytest.mark.parametrize("inp, start, extension", [
    ({}, "odin_script.", ".sh"),
    ({"filename": "check.bash"}, "check.", ".bash"),
    ({"filename": "folder/two words.sh"}, "two words.", ".sh"),
    ({"filename": "it's"}, "it's.", ".sh"),
    ({"filename": ""}, "odin_script.", ".sh"),
    ({"interpreter": "python3"}, "odin_script.", ".py"),
    ({"interpreter": "python3", "filename": "report"}, "report.", ".py"),
])
async def test_the_script_file_is_named_and_removed(tmp_path, inp, start, extension):
    script = 'echo "$0"' if inp.get("interpreter") != "python3" else "print(__file__)"
    path = Path((await _run(tmp_path, script, **inp)).output.strip())
    assert path.parent == Path("/tmp")
    assert path.name.startswith(start) and path.suffix == extension
    assert not path.exists() and not path.with_suffix("").exists()


async def test_a_failing_script_is_removed_and_keeps_its_exit_status(tmp_path):
    result = await _run(tmp_path, 'echo "$0"; exit 7')
    assert not result.ok and "Script failed (exit 7)" in result.output
    assert not Path(result.output.strip().splitlines()[-1]).exists()
