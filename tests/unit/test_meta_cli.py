import json
import re
import sqlite3

import pytest

from pkit.lib.cli import EXIT_ERROR, EXIT_OK, EXIT_USAGE
from pkit.meta import config as meta_config
from pkit.meta import gui
from pkit.meta.cli import main
from pkit.meta.db import MetaDB
from pkit.meta.models import File, Person, Text

ID = "sha256:" + "a" * 64


def test_no_args_is_help(capsys):
    assert main([]) == EXIT_USAGE
    assert "dump" in capsys.readouterr().out


def test_help_lists_commands(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])

    assert exc.value.code == EXIT_OK
    out = capsys.readouterr().out
    assert (
        "dump" in out and "load" in out and "migrate" in out and "validate" in out and "find" in out
    )


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])

    assert exc.value.code == EXIT_OK
    assert "pkit meta" in capsys.readouterr().out


def test_dump_prints_count(run_cli, db_path, tmp_path):
    repo = tmp_path / "repo"
    with MetaDB(db_path) as meta:
        meta.put(File(id=ID, size=3, locations=["ia:item/a"]))

    code, out, err = run_cli(main, ["dump", str(repo)])

    assert code == EXIT_OK, err
    assert out.strip() == "1"
    assert json.loads((repo / "files.json").read_text())[0]["id"] == ID


def test_load_prints_count_and_restores(run_cli, db_path, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "persons.json").write_text(
        json.dumps([{"id": "p1", "type": "person", "name": "Jun"}]) + "\n",
        encoding="utf-8",
    )

    code, out, err = run_cli(main, ["load", str(repo)])

    assert code == EXIT_OK, err
    assert out.strip() == "1"
    with MetaDB(db_path) as meta:
        record = meta.get("p1")
    assert isinstance(record, Person)
    assert record.name == "Jun"


def test_dump_load_round_trip(run_cli, db_path, tmp_path):
    repo = tmp_path / "repo"
    with MetaDB(db_path) as meta:
        meta.put(File(id=ID, size=1, locations=["ia:item/a"]))

    code, out, err = run_cli(main, ["dump", str(repo)])
    assert code == EXIT_OK, err
    assert out.strip() == "1"

    db_path.unlink()
    code, out, err = run_cli(main, ["load", str(repo)])
    assert code == EXIT_OK, err
    assert out.strip() == "1"

    with MetaDB(db_path) as meta:
        record = meta.get(ID)
    assert isinstance(record, File)
    assert record.locations == ["ia:item/a"]


def test_dump_repo_path_is_a_file_is_usage_error(run_cli, db_path, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    code, out, err = run_cli(main, ["dump", str(blocker)])

    assert code == EXIT_USAGE
    assert "Error:" in err
    assert out == ""


def test_load_missing_repo_is_usage_error(run_cli, db_path, tmp_path):
    code, out, err = run_cli(main, ["load", str(tmp_path / "nope")])

    assert code == EXIT_USAGE
    assert "no record repo" in err
    assert out == ""


def test_load_passes_lang_flag(run_cli, db_path, monkeypatch):
    seen: list[tuple[str | None, bool, str | None]] = []

    def fake_load(source=None, *, refresh=False, lang=None):
        seen.append((source, refresh, lang))
        return 1

    monkeypatch.setattr("pkit.meta.cli.load.load", fake_load)

    code, out, err = run_cli(main, ["load", "--lang", "zh", "wikidata:Q42"])

    assert code == EXIT_OK, err
    assert out.strip() == "1"
    assert seen == [("wikidata:Q42", False, "zh")]


def test_load_invalid_lang_flag_is_usage_error(run_cli, db_path):
    code, out, err = run_cli(main, ["load", "--lang", "fr", "wikidata:Q42"])

    assert code == EXIT_USAGE
    assert out == ""
    assert "invalid choice" in err


def test_config_lang_toml_and_env_precedence(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[meta]\nlang = "vi"\n', encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(cfg_file))
    monkeypatch.delenv("PKIT_META_LANG", raising=False)

    assert meta_config.load().lang == "vi"

    monkeypatch.setenv("PKIT_META_LANG", "zh")
    assert meta_config.load().lang == "zh"


def test_load_invalid_toml_lang_is_usage_error(run_cli, db_path, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[meta]\nlang = "bogus"\n', encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(cfg_file))

    code, out, err = run_cli(main, ["load", "wikidata:Q42"])

    assert code == EXIT_USAGE
    assert "unsupported language" in err
    assert out == ""


def test_validate_clean_database_is_silent(run_cli, db_path):
    with MetaDB(db_path) as meta:
        meta.put(File(id=ID, size=3))

    code, out, err = run_cli(main, ["validate"])

    assert code == EXIT_OK, err
    assert out == ""


def test_validate_reports_orphans(run_cli, db_path):
    with MetaDB(db_path) as meta:
        meta.put(Text(id="t1", title="x", author_ids=["ghost"]))

    code, out, _err = run_cli(main, ["validate"])

    assert code == EXIT_ERROR
    assert "text_authors.person_id 'ghost' does not exist" in out


def test_unexpected_error_is_one(run_cli, db_path, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("pkit.meta.cli.MetaDB", explode)

    code, _out, err = run_cli(main, ["validate"])

    assert code == EXIT_ERROR
    assert "Error: boom" in err


def test_migrate_prints_applied_names(run_cli, db_path):
    code, out, err = run_cli(main, ["migrate"])

    assert code == EXIT_OK, err
    assert out.splitlines() == [
        "0001_files.sql",
        "0002_persons.sql",
        "0003_texts.sql",
        "0004_text_authors.sql",
        "0005_software.sql",
        "0006_videos.sql",
        "0007_sounds.sql",
    ]


def test_migrate_is_silent_when_current(run_cli, db_path):
    with MetaDB(db_path):
        pass

    code, out, err = run_cli(main, ["migrate"])

    assert code == EXIT_OK, err
    assert out == ""


def test_validate_unreachable_database_is_usage_error(run_cli, db_path, tmp_path, monkeypatch):
    """A database path the user must fix exits 2, like dump and load."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("PKIT_META_DB_PATH", str(blocker / "records.db"))

    code, out, err = run_cli(main, ["validate"])

    assert code == EXIT_USAGE
    assert "Error:" in err
    assert out == ""


def test_migrate_unreachable_database_is_usage_error(run_cli, db_path, tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("PKIT_META_DB_PATH", str(blocker / "records.db"))

    code, out, err = run_cli(main, ["migrate"])

    assert code == EXIT_USAGE
    assert "Error:" in err
    assert out == ""


def test_validate_and_dump_use_readonly_connections(run_cli, db_path, monkeypatch):
    """Read-only commands must not write even on connect (parallel sweeps)."""
    with MetaDB(db_path) as meta:
        meta.put(File(id=ID, size=3))

    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    code, _out, err = run_cli(main, ["validate"])
    assert code == EXIT_OK, err

    repo = db_path.parent / "repo"
    code, _out, err = run_cli(main, ["dump", str(repo)])
    assert code == EXIT_OK, err

    writes = [
        statement
        for statement in statements
        if re.match(
            r"\s*(BEGIN|COMMIT|ROLLBACK|CREATE|INSERT|UPDATE|DELETE|DROP|ALTER)\b",
            statement,
            re.IGNORECASE,
        )
    ]
    assert writes == []


def test_find_prints_one_json_per_line(run_cli, db_path):
    with MetaDB(db_path) as meta:
        meta.put(Text(id="t1", title="Pandora Hearts", kind="manga"))
        meta.put(Text(id="t2", title="Vanitas", kind="manga"))
        meta.put(Person(id="p1", name="Jun"))

    code, out, err = run_cli(main, ["find", "text"])

    assert code == EXIT_OK, err
    lines = out.splitlines()
    assert len(lines) == 2
    assert [json.loads(line)["id"] for line in lines] == ["t2", "t1"]  # newest first
    assert json.loads(lines[0])["title"] == "Vanitas"


def test_find_where_filters_and_commas_make_lists(run_cli, db_path):
    with MetaDB(db_path) as meta:
        meta.put(Text(id="t1", title="Pandora Hearts", genres=["dark fantasy", "fantasy"]))
        meta.put(Text(id="t2", title="Vanitas", genres=["fantasy"]))
        meta.put(Text(id="t3", title="No genre"))

    code, out, err = run_cli(main, ["find", "text", "--where", "genres=fantasy"])
    assert code == EXIT_OK, err
    assert [json.loads(line)["id"] for line in out.splitlines()] == ["t2", "t1"]

    code, out, err = run_cli(main, ["find", "text", "--where", "kind=manga"])
    assert code == EXIT_OK, err
    assert out == ""

    code, out, err = run_cli(main, ["find", "text", "--where", "title=Pandora Hearts"])
    assert code == EXIT_OK, err
    assert [json.loads(line)["id"] for line in out.splitlines()] == ["t1"]


def test_find_sort_limit_offset(run_cli, db_path):
    with MetaDB(db_path) as meta:
        meta.put(Text(id="t1", title="Alpha"))
        meta.put(Text(id="t2", title="Beta"))
        meta.put(Text(id="t3", title="Gamma"))

    code, out, err = run_cli(main, ["find", "text", "--sort", "title"])
    assert code == EXIT_OK, err
    assert [json.loads(line)["id"] for line in out.splitlines()] == ["t1", "t2", "t3"]

    code, out, err = run_cli(main, ["find", "text", "--sort", "title", "--limit", "1"])
    assert [json.loads(line)["id"] for line in out.splitlines()] == ["t1"]

    code, out, err = run_cli(main, ["find", "text", "--sort", "title", "--offset", "1"])
    assert [json.loads(line)["id"] for line in out.splitlines()] == ["t2", "t3"]


def test_find_json_prints_one_array(run_cli, db_path):
    with MetaDB(db_path) as meta:
        meta.put(Text(id="t1", title="Pandora Hearts"))

    code, out, err = run_cli(main, ["find", "text", "--json"])

    assert code == EXIT_OK, err
    records = json.loads(out)
    assert isinstance(records, list)
    assert records[0]["id"] == "t1"
    assert records[0]["title"] == "Pandora Hearts"


def test_find_unknown_type_is_usage_error(run_cli, db_path):
    code, out, err = run_cli(main, ["find", "bogus"])

    assert code == EXIT_USAGE
    assert "invalid choice" in err
    assert out == ""


def test_find_unknown_field_is_usage_error(run_cli, db_path):
    with MetaDB(db_path) as meta:
        meta.put(Text(id="t1", title="x"))

    code, out, err = run_cli(main, ["find", "text", "--where", "bogus=x"])

    assert code == EXIT_USAGE
    assert "not a queryable field" in err
    assert out == ""


def test_find_bad_sort_is_usage_error(run_cli, db_path):
    with MetaDB(db_path) as meta:
        meta.put(Text(id="t1", title="x"))

    code, out, err = run_cli(main, ["find", "text", "--sort", "bogus"])

    assert code == EXIT_USAGE
    assert "unknown sort" in err
    assert out == ""


@pytest.mark.parametrize("pair", ["nokey", "=x", "kind=", "kind"])
def test_find_bad_where_syntax_is_usage_error(run_cli, db_path, pair):
    with MetaDB(db_path) as meta:
        meta.put(Text(id="t1", title="x"))

    code, out, err = run_cli(main, ["find", "text", "--where", pair])

    assert code == EXIT_USAGE, pair
    assert "not a KEY=VALUE filter" in err
    assert out == ""


def test_find_empty_result_is_silent(run_cli, db_path):
    with MetaDB(db_path):
        pass

    code, out, err = run_cli(main, ["find", "text"])

    assert code == EXIT_OK, err
    assert out == ""


def test_gui_passes_options(run_cli, monkeypatch, db_path):
    """The thin shell: options in, one gui() call out."""
    calls: dict[str, object] = {}
    monkeypatch.setattr(gui, "gui", lambda **kwargs: calls.update(kwargs) or 0)

    code, _out, err = run_cli(
        main,
        ["gui", "--host", "127.0.0.2", "--port", "9001", "--plugins-dir", "/plugins"],
    )

    assert code == EXIT_OK, err
    assert calls == {"host": "127.0.0.2", "port": 9001, "plugins_dir": "/plugins"}


def test_gui_without_datasette_is_a_usage_error(run_cli, monkeypatch, db_path):
    monkeypatch.setattr(gui.shutil, "which", lambda name: None)

    code, out, err = run_cli(main, ["gui"])

    assert code == EXIT_USAGE
    assert "not installed or not on PATH" in err
    assert out == ""
