"""Smoke tests for the scripts/ helpers.

Cover shell syntax, argument validation, clean fallbacks when optional
binaries (age, parallel) are missing, archive-pack's contract, and
batch-run's joblog/resume/retry/shard contract over GNU parallel.
Interactive flows: see docs/scripts.org.
"""

import os
import random
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

from pkit.lib import shell

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BASH = shutil.which("bash") or "/bin/bash"
ALL_SCRIPTS = ("archive-pack", "batch-run")
needs_zip = pytest.mark.skipif(
    shutil.which("zip") is None or shutil.which("unzip") is None,
    reason="zip / unzip not installed",
)
needs_age = pytest.mark.skipif(
    shutil.which("age") is None or shutil.which("age-keygen") is None,
    reason="age / age-keygen not installed",
)
needs_parallel = pytest.mark.skipif(
    shutil.which("parallel") is None, reason="GNU parallel not installed"
)
# A whole second: zip stores mtimes in the DOS time field (with a UT
# extra), which carries whole seconds, not nanoseconds.
NS = 1_234_567_890_000_000_000
BOOK_MEMBERS = ["book/", "book/a.txt", "book/b.txt"]

# Records age's argv, then fakes a ciphertext so encryption plumbing is testable.
AGE_STUB = """
printf '%s\\n' "$@" > "$AGE_STUB_LOG"
prev="" out=""
for arg in "$@"; do
  if [ "$prev" = "-o" ]; then out=$arg; fi
  prev=$arg
done
printf 'stub-ciphertext\\n' > "$out"
"""


def run_script(script, *args, path=None, cwd=None, env=None):
    """Spawn one script under test: raw subprocess, because env, cwd and the
    return code (not an exception) are the point here. Every other tool
    call in this file goes through pkit.lib.shell."""
    run_env = dict(os.environ)
    if path is not None:
        run_env["PATH"] = path
    if env:
        run_env.update(env)
    return subprocess.run(
        [BASH, str(SCRIPTS / script), *args],
        check=False,
        capture_output=True,
        text=True,
        env=run_env,
        cwd=None if cwd is None else str(cwd),
    )


def restricted_path(tmp_path: Path, *tools: str) -> str:
    """A PATH directory exposing only `tools`, so missing ones stay missing."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in tools:
        found = shutil.which(tool)
        if found is not None:
            bin_dir.joinpath(tool).symlink_to(found)
    return str(bin_dir)


def stub_tool(tmp_path: Path, name: str, body: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    tool = bin_dir / name
    tool.write_text(f"#!{BASH}\n{body}", encoding="utf-8")
    tool.chmod(0o755)


def tree(tmp_path: Path) -> Path:
    """Tiny dir: fits one chunk, so it must stay a whole zip."""
    d = tmp_path / "book"
    d.mkdir()
    (d / "b.txt").write_text("two\n", encoding="utf-8")
    (d / "a.txt").write_text("one\n", encoding="utf-8")
    return d


def rich_tree(tmp_path: Path) -> Path:
    """Odd mtime, non-default modes and a symlink — what zip can carry."""
    d = tmp_path / "book"
    d.mkdir()
    f = d / "a.txt"
    f.write_text("one\n", encoding="utf-8")
    f.chmod(0o640)
    os.utime(f, ns=(NS, NS))
    (d / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (d / "run.sh").chmod(0o755)
    (d / "link.txt").symlink_to("a.txt")
    sub = d / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("two\n", encoding="utf-8")
    return d


def big_tree(tmp_path: Path) -> Path:
    """Incompressible bulk plus compressible text (level differences)."""
    d = tmp_path / "book"
    d.mkdir()
    (d / "random.bin").write_bytes(os.urandom(20 * 1024))
    rng = random.Random(0)
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]
    lines = [" ".join(rng.choice(words) for _ in range(12)) for _ in range(4000)]
    (d / "words.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return d


def members(archive: Path) -> list[str]:
    """Entry names of a zip, exactly as unzip lists them."""
    return (
        subprocess.run(["unzip", "-Z", "-1", str(archive)], capture_output=True, check=True)
        .stdout.decode()
        .splitlines()
    )


def restore(data: bytes, dest: Path, identity: Path | None = None) -> list[str]:
    """Archive bytes (or chunk-joined bytes) -> (age -d) -> unzip into dest.

    unzip reads a seekable file, never a pipe, so the archive lands beside
    dest first — the manual restore in the script's header does the same.
    """
    if identity is not None:
        data = subprocess.run(
            ["age", "-d", "-i", str(identity)], input=data, capture_output=True, check=True
        ).stdout
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest.parent / f"{dest.name}.restore.zip"
    archive.write_bytes(data)
    subprocess.run(
        ["unzip", "-q", "-o", str(archive), "-d", str(dest)],
        capture_output=True,
        check=True,
    )
    archive.unlink()
    return sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if not p.is_dir())


@pytest.mark.parametrize("script", ALL_SCRIPTS)
def test_script_is_executable_and_syntax_valid(script):
    assert SCRIPTS.joinpath(script).stat().st_mode & 0o111
    shell.run([BASH, "-n", str(SCRIPTS / script)])  # a syntax error raises


class TestArchivePackArguments:
    def test_missing_path_fails_cleanly(self, tmp_path):
        result = run_script("archive-pack", str(tmp_path / "nope"))
        assert result.returncode == 2
        assert "no such file or directory" in result.stderr

    def test_no_path_prints_usage(self):
        result = run_script("archive-pack")
        assert result.returncode == 2
        assert "Usage:" in result.stderr

    def test_unknown_option_fails_cleanly(self, tmp_path):
        result = run_script("archive-pack", "--bogus", str(tmp_path))
        assert result.returncode == 2
        assert "unknown option" in result.stderr

    def test_second_path_fails_cleanly(self, tmp_path):
        result = run_script("archive-pack", str(tmp_path), str(tmp_path))
        assert result.returncode == 2
        assert "unexpected argument" in result.stderr

    @pytest.mark.parametrize("flag", ["-o", "-r", "-s", "-l"])
    def test_option_without_value_fails_cleanly(self, flag):
        result = run_script("archive-pack", flag)
        assert result.returncode == 2
        assert "needs a value" in result.stderr

    @pytest.mark.parametrize("size", ["abc", "0", "-5", "12X", "M"])
    def test_invalid_split_size(self, tmp_path, size):
        result = run_script("archive-pack", "-s", size, str(tree(tmp_path)))
        assert result.returncode == 2, size
        assert "invalid split size" in result.stderr

    @pytest.mark.parametrize("level", ["10", "abc", "-1", "1.5"])
    def test_invalid_level(self, tmp_path, level):
        result = run_script("archive-pack", "-l", level, str(tree(tmp_path)))
        assert result.returncode == 2, level
        assert "invalid level" in result.stderr

    def test_recipient_and_passphrase_are_exclusive(self, tmp_path):
        result = run_script("archive-pack", "-r", "age1x", "-p", str(tree(tmp_path)))
        assert result.returncode == 2
        assert "cannot combine" in result.stderr

    def test_missing_output_directory(self, tmp_path):
        result = run_script(
            "archive-pack", "-o", str(tmp_path / "nope" / "out.zip"), str(tree(tmp_path))
        )
        assert result.returncode == 2
        assert "no such output directory" in result.stderr

    @needs_zip
    def test_passthrough_with_output_is_refused(self, tmp_path):
        note = tmp_path / "note.txt"
        note.write_text("hello\n", encoding="utf-8")
        result = run_script("archive-pack", "-o", "copy.txt", str(note), cwd=tmp_path)
        assert result.returncode == 2
        assert "nothing to create" in result.stderr
        assert not (tmp_path / "copy.txt").exists()
        assert note.read_text(encoding="utf-8") == "hello\n"

    def test_help_documents_defaults_and_restore(self):
        result = run_script("archive-pack", "--help")
        assert result.returncode == 0
        for text in (
            "1G",
            "part-001",
            "default: 9",
            "-y",
            "deflate",
            "--no-split",
            "--no-verify",
            "unzip -t",
            "age -d",
        ):
            assert text in result.stdout, text


class TestArchivePackDependencies:
    def test_missing_zip_fails_cleanly(self, tmp_path):
        result = run_script(
            "archive-pack", str(tree(tmp_path)), path=restricted_path(tmp_path), cwd=tmp_path
        )
        assert result.returncode == 2
        assert "missing required tool: zip" in result.stderr

    @needs_zip
    def test_missing_unzip_fails_cleanly_when_verifying(self, tmp_path):
        result = run_script(
            "archive-pack",
            str(tree(tmp_path)),
            path=restricted_path(tmp_path, "zip"),
            cwd=tmp_path,
        )
        assert result.returncode == 2
        assert "missing required tool: unzip" in result.stderr

    @needs_zip
    @pytest.mark.parametrize("flags", [["-r", "age1x"], ["-p"]])
    def test_missing_age_fails_cleanly(self, tmp_path, flags):
        result = run_script(
            "archive-pack",
            *flags,
            str(tree(tmp_path)),
            path=restricted_path(tmp_path, "zip", "unzip"),
            cwd=tmp_path,
        )
        assert result.returncode == 2
        assert "missing required tool: age" in result.stderr

    @needs_zip
    def test_missing_split_fails_cleanly(self, tmp_path):
        result = run_script(
            "archive-pack",
            "-s",
            "4K",
            str(tree(tmp_path)),
            path=restricted_path(tmp_path, "zip", "unzip"),
            cwd=tmp_path,
        )
        assert result.returncode == 2
        assert "missing required tool: split" in result.stderr

    @needs_zip
    def test_failure_leaves_no_partial_output(self, tmp_path):
        out = tmp_path / "out.zip"
        path = restricted_path(
            tmp_path, "unzip", "split", "stat", "rm", "mv", "dirname", "basename"
        )
        stub_tool(tmp_path, "zip", "exit 3\n")
        result = run_script(
            "archive-pack", "-o", str(out), str(tree(tmp_path)), path=path, cwd=tmp_path
        )
        assert result.returncode == 3
        assert "removed partial output" in result.stderr
        assert list(tmp_path.glob("out.zip*")) == []


@needs_zip
class TestArchivePackPaths:
    @pytest.mark.parametrize("arg", ["book", "./book", "book/", "ABS"])
    def test_stores_top_folder_only_relative(self, tmp_path, arg):
        source = tree(tmp_path)
        out = tmp_path / "out.zip"
        target = str(source) if arg == "ABS" else arg
        result = run_script("archive-pack", "-o", str(out), target, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        names = members(out)
        assert names == BOOK_MEMBERS
        assert all(not n.startswith("/") and ".." not in n for n in names)

    def test_dot_packs_real_folder_name(self, tmp_path):
        source = tree(tmp_path)
        out = tmp_path / "out.zip"
        result = run_script("archive-pack", "-o", str(out), ".", cwd=source)
        assert result.returncode == 0, result.stderr
        assert members(out) == BOOK_MEMBERS

    def test_default_output_name_uses_basename(self, tmp_path):
        source = tree(tmp_path)
        work = tmp_path / "work"
        work.mkdir()
        assert run_script("archive-pack", str(source) + "/", cwd=work).returncode == 0
        assert (work / "book.zip").is_file()

    def test_refuses_output_inside_packed_tree(self, tmp_path):
        source = tree(tmp_path)
        inside = source / "out.zip"
        result = run_script("archive-pack", "-o", str(inside), str(source))
        assert result.returncode == 2
        assert "inside the packed tree" in result.stderr
        assert not inside.exists()

    def test_small_file_passes_through_unchanged(self, tmp_path):
        note = tmp_path / "note.txt"
        note.write_text("hello\n", encoding="utf-8")
        result = run_script("archive-pack", str(note), cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{note}\n"
        assert note.read_text(encoding="utf-8") == "hello\n"
        assert list(tmp_path.glob("note.txt*")) == [note]

    def test_stdout_is_the_artifact_list(self, tmp_path):
        out = tmp_path / "out.zip"
        result = run_script("archive-pack", "-o", str(out), str(tree(tmp_path)))
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [str(out)]


@needs_zip
class TestArchivePackVerify:
    def spy_unzip(self, tmp_path, path_tools):
        """An unzip that records being called into $UNZIP_SPY, then delegates."""
        real = shutil.which("unzip")
        stub_tool(
            tmp_path,
            "unzip",
            f': > "$UNZIP_SPY"\nexec {real} "$@"\n',
        )
        return restricted_path(tmp_path, *path_tools)

    @pytest.mark.parametrize("flags", [[], ["--verify"], ["-v"]])
    def test_verification_is_on_by_default(self, tmp_path, flags):
        out = tmp_path / "out.zip"
        path = self.spy_unzip(tmp_path, ("zip", "split", "stat", "dirname", "basename"))
        result = run_script(
            "archive-pack",
            *flags,
            "-o",
            str(out),
            str(tree(tmp_path)),
            path=path,
            cwd=tmp_path,
            env={"UNZIP_SPY": str(tmp_path / "spy")},
        )
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "spy").is_file()

    def test_no_verify_skips_the_test(self, tmp_path):
        out = tmp_path / "out.zip"
        path = self.spy_unzip(tmp_path, ("zip", "split", "stat", "dirname", "basename"))
        result = run_script(
            "archive-pack",
            "-V",
            "-o",
            str(out),
            str(tree(tmp_path)),
            path=path,
            cwd=tmp_path,
            env={"UNZIP_SPY": str(tmp_path / "spy")},
        )
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "spy").exists()

    def test_verify_failure_removes_output(self, tmp_path):
        out = tmp_path / "out.zip"
        path = restricted_path(tmp_path, "zip", "split", "stat", "rm", "mv", "dirname", "basename")
        stub_tool(tmp_path, "unzip", "exit 9\n")
        result = run_script(
            "archive-pack", "-o", str(out), str(tree(tmp_path)), path=path, cwd=tmp_path
        )
        assert result.returncode == 2
        assert "not a sound zip" in result.stderr
        assert list(tmp_path.glob("out.zip*")) == []

    def test_reassembly_failure_removes_chunks(self, tmp_path):
        source = big_tree(tmp_path)
        out = tmp_path / "out.zip"
        path = restricted_path(
            tmp_path,
            "zip",
            "unzip",
            "split",
            "stat",
            "rm",
            "mv",
            "cat",
            "dirname",
            "basename",
        )
        stub_tool(tmp_path, "cmp", "exit 1\n")
        result = run_script(
            "archive-pack", "-s", "4K", "-o", str(out), str(source), path=path, cwd=tmp_path
        )
        assert result.returncode == 2
        assert "reassembled chunks differ" in result.stderr
        assert list(tmp_path.glob("out.zip*")) == []


@needs_zip
class TestArchivePackPreservation:
    def test_modes_mtimes_and_symlinks_survive(self, tmp_path):
        source = rich_tree(tmp_path)
        out = tmp_path / "out.zip"
        assert run_script("archive-pack", "-o", str(out), str(source)).returncode == 0
        dest = tmp_path / "restored"
        assert restore(out.read_bytes(), dest) == [
            "book/a.txt",
            "book/link.txt",
            "book/run.sh",
            "book/sub/b.txt",
        ]
        restored = dest / "book" / "a.txt"
        assert restored.stat().st_mtime_ns == NS
        assert stat.S_IMODE(restored.stat().st_mode) == 0o640
        assert stat.S_IMODE((dest / "book" / "run.sh").stat().st_mode) == 0o755
        assert os.readlink(dest / "book" / "link.txt") == "a.txt"
        assert restored.read_text(encoding="utf-8") == "one\n"

    def test_member_list_of_a_rich_tree(self, tmp_path):
        source = rich_tree(tmp_path)
        out = tmp_path / "out.zip"
        assert run_script("archive-pack", "-o", str(out), str(source)).returncode == 0
        assert sorted(members(out)) == [
            "book/",
            "book/a.txt",
            "book/link.txt",
            "book/run.sh",
            "book/sub/",
            "book/sub/b.txt",
        ]


@needs_zip
class TestArchivePackOutput:
    @pytest.mark.parametrize("flags", [[], ["-S"]])
    def test_small_result_stays_whole(self, tmp_path, flags):
        out = tmp_path / "out.zip"
        result = run_script("archive-pack", *flags, "-o", str(out), str(tree(tmp_path)))
        assert result.returncode == 0, result.stderr
        assert out.is_file()
        assert list(tmp_path.glob("out.zip.part-*")) == []
        assert str(out) in result.stdout

    def test_chunks_numbered_and_reassemble(self, tmp_path):
        source = tmp_path / "big.bin"
        source.write_bytes(os.urandom(20 * 1024))
        result = run_script("archive-pack", "-s", "4K", str(source), cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        parts = sorted(tmp_path.glob("big.bin.part-*"))
        assert len(parts) > 1
        assert [p.name for p in parts] == [
            f"big.bin.part-{i:03d}" for i in range(1, len(parts) + 1)
        ]
        assert result.stdout.splitlines() == [p.name for p in parts]
        assert source.is_file()  # the input is never modified or deleted
        assert b"".join(p.read_bytes() for p in parts) == source.read_bytes()

    def test_level_flag_is_honoured(self, tmp_path):
        source = big_tree(tmp_path)
        fast, best = tmp_path / "fast.zip", tmp_path / "best.zip"
        assert run_script("archive-pack", "-l", "1", "-o", str(fast), str(source)).returncode == 0
        assert run_script("archive-pack", "-o", str(best), str(source)).returncode == 0
        assert best.stat().st_size < fast.stat().st_size

    def test_refuses_to_overwrite_whole_output(self, tmp_path):
        out = tmp_path / "out.zip"
        out.write_bytes(b"keep me")
        result = run_script("archive-pack", "-o", str(out), str(tree(tmp_path)))
        assert result.returncode == 2
        assert "refusing to overwrite" in result.stderr
        assert out.read_bytes() == b"keep me"

    def test_refuses_to_overwrite_existing_chunk(self, tmp_path):
        chunk = tmp_path / "out.zip.part-001"
        chunk.write_bytes(b"keep me")
        result = run_script("archive-pack", "-o", str(tmp_path / "out.zip"), str(tree(tmp_path)))
        assert result.returncode == 2
        assert "refusing to overwrite" in result.stderr
        assert chunk.read_bytes() == b"keep me"
        assert list(tmp_path.glob("out.zip*")) == [chunk]


@needs_zip
class TestArchivePackEncryption:
    @pytest.mark.parametrize(
        "flags,expected",
        [
            (["-p"], ["-p"]),
            (["-r", "age1aaa", "-r", "age1bbb"], ["-r", "age1aaa", "-r", "age1bbb"]),
        ],
    )
    def test_age_flags_and_temp_cleanup(self, tmp_path, flags, expected):
        out, log = tmp_path / "out.zip.age", tmp_path / "age-args.txt"
        path = restricted_path(
            tmp_path, "zip", "unzip", "split", "stat", "rm", "dirname", "basename"
        )
        stub_tool(tmp_path, "age", AGE_STUB)
        result = run_script(
            "archive-pack",
            *flags,
            "-o",
            str(out),
            str(tree(tmp_path)),
            path=path,
            env={"AGE_STUB_LOG": str(log)},
        )
        assert result.returncode == 0, result.stderr
        logged = log.read_text(encoding="utf-8").splitlines()
        assert logged[: len(expected)] == expected
        assert "-R" not in logged  # age -R is recipients-file
        assert out.is_file()
        assert not (tmp_path / "out.zip").exists()  # plaintext temp removed

    def test_encrypting_a_file_leaves_it_untouched(self, tmp_path):
        secret = tmp_path / "secret.txt"
        secret.write_text("s3cret\n", encoding="utf-8")
        log = tmp_path / "age-args.txt"
        path = restricted_path(tmp_path, "zip", "unzip", "split", "stat", "dirname", "basename")
        stub_tool(tmp_path, "age", AGE_STUB)
        result = run_script(
            "archive-pack",
            "-r",
            "age1aaa",
            str(secret),
            cwd=tmp_path,
            path=path,
            env={"AGE_STUB_LOG": str(log)},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "secret.txt.age"  # cwd-relative, like -o
        assert secret.read_text(encoding="utf-8") == "s3cret\n"
        assert (tmp_path / "secret.txt.age").is_file()

    @needs_age
    def test_encrypted_chunks_round_trip(self, tmp_path):
        identity = tmp_path / "key.txt"
        generated = shell.run(["age-keygen"])
        identity.write_text(generated.stdout, encoding="utf-8")
        recipient = next(
            line.split(":", 1)[1].strip()
            for line in generated.stdout.splitlines()
            if line.startswith("# public key:")
        )
        source = big_tree(tmp_path)
        out = tmp_path / "out.zip.age"
        result = run_script(
            "archive-pack", "-r", recipient, "-s", "4K", "-o", str(out), str(source)
        )
        assert result.returncode == 0, result.stderr
        parts = sorted(tmp_path.glob("out.zip.age.part-*"))
        assert len(parts) > 1
        assert not out.exists()
        assert not (tmp_path / "out.zip").exists()
        dest = tmp_path / "restored"
        assert restore(b"".join(p.read_bytes() for p in parts), dest, identity=identity) == [
            "book/random.bin",
            "book/words.txt",
        ]
        assert (dest / "book" / "random.bin").read_bytes() == (source / "random.bin").read_bytes()


class _Batch:
    """Shared driver for the batch-run tests (no test methods)."""

    def run(self, *args, items=None, cwd=None):
        return subprocess.run(
            [BASH, str(SCRIPTS / "batch-run"), *args],
            input=items,
            capture_output=True,
            text=True,
            check=False,
            cwd=None if cwd is None else str(cwd),
        )

    def joblog_rows(self, log: Path):
        return [
            line.split("\t") for line in log.read_text().splitlines() if line and line[0].isdigit()
        ]


@needs_parallel
class TestBatchRun(_Batch):
    """The engine: joblog, resume-without-repeat, retry, safe filenames."""

    def test_runs_every_item_and_records_the_joblog(self, tmp_path):
        log = tmp_path / "batch.tsv"
        result = self.run("--log", str(log), "--", "echo", "hi-{}", items="a\nb\nc\n")

        assert result.returncode == 0, result.stderr
        assert "3 ok, 0 failed, 0 skipped" in result.stderr
        assert len(self.joblog_rows(log)) == 3

    def test_failed_jobs_exit_one_and_are_listed(self, tmp_path):
        log = tmp_path / "batch.tsv"
        result = self.run(
            "--log", str(log), "--", "case {} in b) exit 3;; esac; echo ok-{}", items="a\nb\n"
        )

        assert result.returncode == 1
        assert "1 ok, 1 failed" in result.stderr
        assert "failed jobs" in result.stderr
        assert "case b in" in result.stderr

    def test_resume_skips_succeeded_and_retries_failed(self, tmp_path):
        log = tmp_path / "batch.tsv"
        fail = "case {} in b) exit 3;; esac; echo ok-{}"
        first = self.run("--log", str(log), "--", fail, items="a\nb\n")
        assert first.returncode == 1

        fixed = "echo ok-{}"
        second = self.run("--log", str(log), "--", fixed, items="a\nb\n")

        assert second.returncode == 0, second.stderr
        assert "1 ok, 0 failed, 1 skipped" in second.stderr
        assert len(self.joblog_rows(log)) == 3  # two + the retried failure

    def test_fresh_discards_the_joblog(self, tmp_path):
        log = tmp_path / "batch.tsv"
        self.run("--log", str(log), "--", "echo one-{}", items="x\n")
        result = self.run("--log", str(log), "--fresh", "--", "echo two-{}", items="x\n")

        assert result.returncode == 0
        assert "1 ok, 0 failed, 0 skipped" in result.stderr
        assert "two-x" in result.stdout

    def test_nul_separated_items_with_spaces_quotes_and_newlines(self, tmp_path):
        log = tmp_path / "batch.tsv"
        items = b"plain\0with space\0with'quote\0with\"dq\0" + b"new\nline\0"
        first = self.run("--log", str(log), "--", "echo got-{}", items=items)

        assert first.returncode == 0, first.stderr
        assert "5 ok, 0 failed" in first.stderr
        # the resume path must recognize them too, not re-run
        second = self.run("--log", str(log), "--", "echo got-{}", items=items)
        assert "0 ok, 0 failed, 5 skipped" in second.stderr

    def test_empty_stdin_is_a_clean_no_op(self, tmp_path):
        result = self.run("--log", str(tmp_path / "batch.tsv"), "--", "echo", "x-{}", items="")

        assert result.returncode == 0
        assert "0 items" in result.stderr

    def test_missing_command_is_a_usage_error(self, tmp_path):
        assert self.run("--log", str(tmp_path / "b.tsv")).returncode == 2

    def test_default_log_derives_from_the_command(self, tmp_path):
        """No --log: logs/batch-<hash>.tsv, same command => same file."""
        self.run("--", "echo", "got-{}", cwd=tmp_path, items="a\nb\n")
        logs = list((tmp_path / "logs").glob("batch-*.tsv"))
        assert len(logs) == 1
        assert logs[0].is_file()
        assert len(self.joblog_rows(logs[0])) == 2

    def test_default_log_resumes_the_same_command(self, tmp_path):
        self.run("--", "echo", "got-{}", cwd=tmp_path, items="a\nb\n")
        second = self.run("--", "echo", "got-{}", cwd=tmp_path, items="a\nb\n")

        assert second.returncode == 0, second.stderr
        assert "0 ok, 0 failed, 2 skipped" in second.stderr

    def test_default_log_separates_different_commands(self, tmp_path):
        self.run("--", "echo", "one-{}", cwd=tmp_path, items="a\n")
        self.run("--", "echo", "two-{}", cwd=tmp_path, items="a\n")

        assert len(list((tmp_path / "logs").glob("batch-*.tsv"))) == 2

    def test_unknown_option_fails_cleanly(self):
        result = self.run("--bogus", "--", "echo", "{}")
        assert result.returncode == 2
        assert "unknown option" in result.stderr

    def test_bad_jobs_or_delay_value_fails_cleanly(self):
        for bad in (["--jobs", "0"], ["--jobs", "x"], ["--delay", "-1"], ["--delay", "soon"]):
            result = self.run("--log", "x.tsv", *bad, "--", "echo", "{}")
            assert result.returncode == 2, bad

    def test_missing_parallel_fails_cleanly(self, tmp_path):
        result = run_script(
            "batch-run",
            "--log",
            str(tmp_path / "b.tsv"),
            "--",
            "echo",
            "{}",
            path=restricted_path(tmp_path),
        )
        assert result.returncode == 2
        assert "missing required tool: GNU parallel" in result.stderr

    def test_interrupted_batch_resumes_without_repeating(self, tmp_path):
        log = tmp_path / "batch.tsv"
        items = "\n".join(str(i) for i in range(1, 13)) + "\n"

        proc = subprocess.Popen(
            [
                BASH,
                str(SCRIPTS / "batch-run"),
                "--log",
                str(log),
                "--jobs",
                "2",
                "--",
                "sleep 0.4; echo done-{}",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,  # own process group, so the whole batch is signaled
        )
        assert proc.stdin is not None
        proc.stdin.write(items)
        proc.stdin.close()
        time.sleep(1.2)  # ~2 of the 12 jobs finish
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=10)
        done_before = len(self.joblog_rows(log))
        assert 0 < done_before < 12

        resumed = subprocess.run(
            [
                BASH,
                str(SCRIPTS / "batch-run"),
                "--log",
                str(log),
                "--jobs",
                "6",
                "--",
                "sleep 0.4; echo done-{}",
            ],
            input=items,
            capture_output=True,
            text=True,
            check=False,
        )

        assert resumed.returncode == 0, resumed.stderr
        ok = sum(1 for row in self.joblog_rows(log) if row[6] == "0")
        assert ok == 12


@needs_parallel
class TestBatchRunShard(_Batch):
    """--shard N[/M]: cksum-stable subsets that partition the stream."""

    ITEMS = tuple(f"item-{i:02d}" for i in range(24))

    @property
    def stream(self):
        return "\n".join(self.ITEMS) + "\n"

    def outputs(self, result):
        return {line for line in result.stdout.splitlines() if line.startswith("got-")}

    def test_shards_partition_the_stream_exactly_once(self, tmp_path):
        seen = set()
        for n in (1, 2, 3):
            result = self.run(
                "--shard",
                f"{n}/3",
                "--log",
                str(tmp_path / f"s{n}.tsv"),
                "--",
                "echo",
                "got-{}",
                items=self.stream,
            )
            assert result.returncode == 0, result.stderr
            shard = self.outputs(result)
            assert not shard & seen, "a shard repeated another shard's item"
            seen |= shard
        assert seen == {f"got-{item}" for item in self.ITEMS}

    def test_shard_is_stable_across_runs_and_orders(self, tmp_path):
        shuffled = list(self.ITEMS)
        random.Random(7).shuffle(shuffled)
        first = self.run(
            "--shard",
            "1/4",
            "--log",
            str(tmp_path / "a.tsv"),
            "--",
            "echo",
            "got-{}",
            items=self.stream,
        )
        second = self.run(
            "--shard",
            "1/4",
            "--log",
            str(tmp_path / "b.tsv"),
            "--",
            "echo",
            "got-{}",
            items="\n".join(shuffled) + "\n",
        )
        assert self.outputs(first) == self.outputs(second)

    def test_bare_shard_number_means_a_day_of_31(self, tmp_path):
        a = self.run(
            "--shard",
            "5",
            "--log",
            str(tmp_path / "a.tsv"),
            "--",
            "echo",
            "got-{}",
            items=self.stream,
        )
        b = self.run(
            "--shard",
            "5/31",
            "--log",
            str(tmp_path / "b.tsv"),
            "--",
            "echo",
            "got-{}",
            items=self.stream,
        )
        assert a.returncode == 0 and b.returncode == 0
        assert self.outputs(a) == self.outputs(b)

    def test_shard_works_with_nul_separated_items(self, tmp_path):
        stream = "\0".join(self.ITEMS) + "\0"
        seen = set()
        for n in (1, 2):
            result = self.run(
                "--shard",
                f"{n}/2",
                "--log",
                str(tmp_path / f"n{n}.tsv"),
                "--",
                "echo",
                "got-{}",
                items=stream,
            )
            assert result.returncode == 0, result.stderr
            seen |= self.outputs(result)
        assert seen == {f"got-{item}" for item in self.ITEMS}

    def test_shard_resumes_its_own_items(self, tmp_path):
        log = tmp_path / "s.tsv"
        first = self.run(
            "--shard", "1/2", "--log", str(log), "--", "echo", "got-{}", items=self.stream
        )
        second = self.run(
            "--shard", "1/2", "--log", str(log), "--", "echo", "got-{}", items=self.stream
        )
        assert first.returncode == 0 and second.returncode == 0, second.stderr
        assert not self.outputs(second)  # every item of the shard already ran
        skipped = int(second.stderr.split(" skipped")[0].rsplit(", ", 1)[-1])
        assert skipped == len(self.joblog_rows(log))

    @pytest.mark.parametrize("shard", ["5/3", "abc", "0/4", "1/0", "/4", "", "3/"])
    def test_invalid_shard_fails_cleanly(self, tmp_path, shard):
        result = self.run(
            "--shard", shard, "--log", str(tmp_path / "v.tsv"), "--", "echo", "{}", items="x\n"
        )
        assert result.returncode == 2, shard
        assert "invalid shard" in result.stderr

    def test_shard_without_value_fails_cleanly(self):
        result = self.run("--shard", "--", "echo", "{}")
        assert result.returncode == 2
        assert "needs a value" in result.stderr

    def test_shard_of_empty_stdin_is_a_clean_no_op(self, tmp_path):
        result = self.run(
            "--shard", "1/2", "--log", str(tmp_path / "v.tsv"), "--", "echo", "{}", items=""
        )
        assert result.returncode == 0
        assert "0 items" in result.stderr
