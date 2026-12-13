"""meta CLI: one fetch command, stdin source, --lang, and --json.

The transport belongs to the integration tests; here fetch is a seam so the
CLI contract (source selection, output shape, exit codes) is the subject.
"""

import json

import pytest

from pkit.lib.cli import EXIT_ERROR, EXIT_OK, EXIT_TEMPFAIL, EXIT_USAGE
from pkit.lib.http import HttpError
from pkit.meta import config as meta_config
from pkit.meta.cli import main
from pkit.meta.models import Text


def _record() -> Text:
    return Text(
        title="Pandora Hearts",
        kind="manga",
        publication_date="2006-06-26",
        authors=["Jun Mochizuki"],
        identifiers=["wikidata:Q4001"],
    )


def test_no_args_is_help(capsys):
    assert main([]) == EXIT_USAGE
    assert "fetch" in capsys.readouterr().out


def test_help_lists_the_fetch_command(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])

    assert exc.value.code == EXIT_OK
    out = capsys.readouterr().out
    assert "fetch" in out
    assert "dump" not in out and "load" not in out and "validate" not in out


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])

    assert exc.value.code == EXIT_OK
    assert "pkit meta" in capsys.readouterr().out


def test_fetch_prints_markdown_frontmatter(run_cli, monkeypatch):
    monkeypatch.setattr("pkit.meta.cli.fetch", lambda source, *, lang: _record())

    code, out, err = run_cli(main, ["fetch", "wikidata:Q4001"])

    assert code == EXIT_OK, err
    assert out == (
        "---\n"
        "type: text\n"
        "title: Pandora Hearts\n"
        "kind: manga\n"
        'publication_date: "2006-06-26"\n'
        "authors:\n"
        "  - Jun Mochizuki\n"
        "identifiers:\n"
        '  - "wikidata:Q4001"\n'
        "---\n"
    )
    assert err == ""


def test_fetch_json_uses_the_same_fields(run_cli, monkeypatch):
    monkeypatch.setattr("pkit.meta.cli.fetch", lambda source, *, lang: _record())

    code, out, err = run_cli(main, ["fetch", "wikidata:Q4001", "--json"])

    assert code == EXIT_OK, err
    row = json.loads(out)
    assert row["title"] == "Pandora Hearts"
    assert row["authors"] == ["Jun Mochizuki"]
    assert row["publication_date"] == "2006-06-26"


def test_fetch_reads_a_source_from_stdin(run_cli, monkeypatch):
    seen: list[tuple[str, str | None]] = []

    def fake_fetch(source, *, lang):
        seen.append((source, lang))
        return _record()

    monkeypatch.setattr("pkit.meta.cli.fetch", fake_fetch)

    code, out, err = run_cli(main, ["fetch"], input="wikidata:Q4001\n")

    assert code == EXIT_OK, err
    assert "title: Pandora Hearts" in out
    assert seen == [("wikidata:Q4001", None)]


def test_fetch_dash_reads_stdin_too(run_cli, monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(
        "pkit.meta.cli.fetch", lambda source, *, lang: seen.append(source) or _record()
    )

    code, _out, err = run_cli(main, ["fetch", "-"], input="https://www.wikidata.org/wiki/Q42\n")

    assert code == EXIT_OK, err
    assert seen == ["https://www.wikidata.org/wiki/Q42"]


def test_fetch_passes_lang_flag(run_cli, monkeypatch):
    seen: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "pkit.meta.cli.fetch",
        lambda source, *, lang: seen.append((source, lang)) or _record(),
    )

    code, _out, err = run_cli(main, ["fetch", "--lang", "zh", "wikidata:Q4001"])

    assert code == EXIT_OK, err
    assert seen == [("wikidata:Q4001", "zh")]


def test_fetch_without_a_source_is_usage_error(run_cli):
    code, out, err = run_cli(main, ["fetch"])

    assert code == EXIT_USAGE
    assert "no source" in err
    assert out == ""


def test_fetch_invalid_lang_flag_is_usage_error(run_cli):
    code, out, err = run_cli(main, ["fetch", "--lang", "fr", "wikidata:Q42"])

    assert code == EXIT_USAGE
    assert out == ""
    assert "invalid choice" in err


def test_fetch_unsupported_url_is_usage_error(run_cli):
    code, out, err = run_cli(main, ["fetch", "https://example.com/x"])

    assert code == EXIT_USAGE
    assert "unsupported source" in err
    assert out == ""


def test_fetch_http_error_maps_to_tempfail(run_cli, monkeypatch):
    def explode(source, *, lang):
        raise HttpError("HTTP 500: upstream exploded", status_code=500)

    monkeypatch.setattr("pkit.meta.cli.fetch", explode)

    code, out, err = run_cli(main, ["fetch", "wikidata:Q42"])

    assert code == EXIT_TEMPFAIL
    assert "HTTP 500" in err
    assert out == ""


def test_fetch_unexpected_error_is_one(run_cli, monkeypatch):
    def explode(source, *, lang):
        raise RuntimeError("boom")

    monkeypatch.setattr("pkit.meta.cli.fetch", explode)

    code, out, err = run_cli(main, ["fetch", "wikidata:Q42"])

    assert code == EXIT_ERROR
    assert "Error: boom" in err
    assert out == ""


def test_removed_commands_are_usage_errors(run_cli):
    for command in ("dump", "load", "migrate", "validate", "find", "gui"):
        code, out, err = run_cli(main, [command])
        assert code == EXIT_USAGE, command
        assert "invalid choice" in err
        assert out == ""


def test_config_lang_toml_and_env_precedence(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[meta]\nlang = "vi"\n', encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(cfg_file))
    monkeypatch.delenv("PKIT_META_LANG", raising=False)

    assert meta_config.load().lang == "vi"

    monkeypatch.setenv("PKIT_META_LANG", "zh")
    assert meta_config.load().lang == "zh"


def test_invalid_toml_lang_is_usage_error(run_cli, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[meta]\nlang = "bogus"\n', encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(cfg_file))

    code, out, err = run_cli(main, ["fetch", "wikidata:Q42"])

    assert code == EXIT_USAGE
    assert "unsupported language" in err
    assert out == ""
