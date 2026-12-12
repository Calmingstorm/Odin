"""#802: a tool result keeps the indentation of its first line. Blank lines
before the output and whitespace after it are still removed."""

from __future__ import annotations

from src.tools.command_shell import format_command_result
from src.tools.output_delivery import deliver
from src.tools.result_validator import trim_output, validate_tool_result


def _shown(raw: str) -> str:
    v = validate_tool_result("run_command", format_command_result(0, raw))
    return deliver(v.normalized, tool="run_command")


def test_git_porcelain_first_row_keeps_its_status_column():
    assert _shown(" M app.py\n M later.py\n") == " M app.py\n M later.py"


def test_indented_code_keeps_its_first_line_indentation():
    assert _shown("    def f(x):\n        return x\n") == "    def f(x):\n        return x"


def test_tsv_keeps_an_empty_first_field():
    assert _shown("\tParis\tFR\n119\tOslo\tNO\n") == "\tParis\tFR\n119\tOslo\tNO"


def test_leading_blank_lines_and_trailing_whitespace_are_removed():
    assert trim_output("\n  \n\n  x\n y  \n\n") == "  x\n y"


def test_whitespace_only_output_is_still_empty():
    assert trim_output("   \n \t \n") == ""
    assert _shown("   \n \t \n") == "(no output)"
