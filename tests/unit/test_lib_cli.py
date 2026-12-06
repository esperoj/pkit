"""lib.cli: exit codes, stdin line, emit, and the one main-loop."""

import argparse
import json
from dataclasses import dataclass

import pytest

from pkit.lib.cli import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TEMPFAIL,
    EXIT_USAGE,
    emit,
    exit_code_for,
    fail,
    read_stdin_line,
    run_tool,
)
from pkit.lib.errors import PkitError, TransientError
from pkit.lib.http import HttpError
from pkit.lib.shell import CommandNotFound, ShellError


@dataclass
class Dummy:
    ok: bool
    message: str


def _parser_with_command(handler) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tool")
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("cmd")
    cmd.set_defaults(func=handler)
    return parser


# --- exit_code_for: the shared mapping every tool CLI answers with -------------


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (ValueError("bad input"), EXIT_USAGE),
        (OSError("no such file"), EXIT_USAGE),
        (CommandNotFound("rclone is missing"), EXIT_USAGE),
        (TransientError("hiccup"), EXIT_TEMPFAIL),
        (HttpError("no response"), EXIT_TEMPFAIL),
        (HttpError("HTTP 429: slow down", status_code=429), EXIT_TEMPFAIL),
        (HttpError("HTTP 503: down", status_code=503), EXIT_TEMPFAIL),
        (HttpError("HTTP 401: denied", status_code=401), EXIT_USAGE),
        (HttpError("HTTP 403: forbidden", status_code=403), EXIT_USAGE),
        (HttpError("HTTP 404: gone", status_code=404), EXIT_ERROR),
        (ShellError("exited 3"), EXIT_ERROR),
        (PkitError("permanent"), EXIT_ERROR),
        (RuntimeError("boom"), EXIT_ERROR),
    ],
)
def test_exit_code_for(exc: Exception, code: int) -> None:
    assert exit_code_for(exc) == code


def test_read_stdin_line_tty(fake_stdin):
    fake_stdin("ignored", is_tty=True)

    assert read_stdin_line() is None


def test_read_stdin_line_first_non_empty(fake_stdin):
    fake_stdin("\n   \nhttp://one\nhttp://two\n")

    assert read_stdin_line() == "http://one"


def test_read_stdin_line_blank(fake_stdin):
    fake_stdin("   \n")

    assert read_stdin_line() is None


def test_emit_json_dataclass(capsys):
    emit(Dummy(True, "done"), "ignored", json_output=True)

    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": True, "message": "done"}


def test_emit_json_non_dataclass(capsys):
    emit({"a": 1}, "ignored", json_output=True)

    payload = json.loads(capsys.readouterr().out)
    assert payload == {"a": 1}


def test_emit_json_sequence_of_dataclasses(capsys):
    emit([Dummy(True, "a"), Dummy(False, "b")], "ignored", json_output=True)

    payload = json.loads(capsys.readouterr().out)
    assert payload == [{"ok": True, "message": "a"}, {"ok": False, "message": "b"}]


def test_emit_plain(capsys):
    emit(Dummy(True, "done"), "done", json_output=False)

    assert capsys.readouterr().out == "done\n"


def test_emit_plain_no_text_prints_nothing(capsys):
    emit(Dummy(True, "done"), None, json_output=False)
    emit(Dummy(True, "done"), "", json_output=False)

    assert capsys.readouterr().out == ""


def test_fail_returns_exit_code(capsys):
    assert fail("bad input") == EXIT_ERROR

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error: bad input" in captured.err


def test_fail_usage_exit_code(capsys):
    assert fail("bad input", exit_code=EXIT_USAGE) == EXIT_USAGE

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error: bad input" in captured.err


def test_run_tool_no_args_prints_help_and_returns_usage(capsys):
    parser = _parser_with_command(lambda args: 0)

    assert run_tool(parser, []) == EXIT_USAGE
    assert "usage: tool" in capsys.readouterr().out


def test_run_tool_dispatches(capsys):
    parser = _parser_with_command(lambda args: EXIT_OK)

    assert run_tool(parser, ["cmd"]) == EXIT_OK


def test_run_tool_maps_unexpected_errors_to_one(capsys):
    def handler(args):
        raise RuntimeError("boom")

    parser = _parser_with_command(handler)

    assert run_tool(parser, ["cmd"]) == EXIT_ERROR
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error: boom" in captured.err


def test_run_tool_uses_sys_argv_by_default(capsys, monkeypatch):
    parser = _parser_with_command(lambda args: EXIT_OK)
    monkeypatch.setattr("sys.argv", ["pkit-tool", "cmd"])

    assert run_tool(parser) == EXIT_OK


def test_run_tool_usage_error_exits_two():
    parser = _parser_with_command(lambda args: EXIT_OK)

    with pytest.raises(SystemExit) as exc:
        run_tool(parser, ["nope"])

    assert exc.value.code == EXIT_USAGE
