"""Smoke tests for the scripts/ helpers.

Cover shell syntax, argument validation, clean fallbacks when optional
binaries (age, zip) are missing, archive-pack's contract, batch-run's
batch plumbing (through a minimal GNU parallel stand-in, or the real
binary when installed), and meta-gui's datasette launch.
Interactive flows: see docs/scripts.org.
"""

import os
import random
import shutil
import stat
import subprocess
import sys
from contextlib import closing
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


def run_python_script(script, *args, path=None, cwd=None, env=None):
    """Spawn one python script under test (meta-gui is python, not bash)."""
    run_env = dict(os.environ)
    if path is not None:
        run_env["PATH"] = path
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        check=False,
        capture_output=True,
        text=True,
        env=run_env,
        cwd=None if cwd is None else str(cwd),
    )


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
    """Entry names of a zip, sorted: zip's own order is directory-walk order,
    which the filesystem is free to change."""
    return sorted(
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


def test_meta_gui_is_executable_and_python_syntax_valid():
    """meta-gui is python, not bash: compile it instead of bash -n."""
    gui = SCRIPTS / "meta-gui"
    assert gui.stat().st_mode & 0o111
    compile(gui.read_text(encoding="utf-8"), str(gui), "exec")  # a syntax error raises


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
        assert members(out) == [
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


# --- batch-run: the batch engine's plumbing ------------------------------------
#
# GNU parallel itself is a system dependency, not a pkit one: when it is
# installed the tests run against it, otherwise a stand-in modelled on
# the tool's actual behaviour exercises the script's plumbing end to end —
# joblog TSV rows with a header line when the log is created, --tag output
# naming the item, per-item exit codes, the five documented replacement
# strings, and --resume-failed skipping by input position: the sequence-
# number matching real GNU parallel does, NOT command matching. batch-run
# keys resume on the rendered command itself and never passes
# --resume-failed; the stub still implements it, so a regression back to
# it fails in stub runs the way it failed on the self-hosted GH runner
# (whose parallel is real, unlike the crow CI containers).

PARALLEL_STUB = r"""#!/usr/bin/env bash
# Minimal GNU parallel stand-in, modelled on the real tool's behaviour.
set -u
log="" resume=0 argfile="" jobs="" delay="" nul=0 tag=0
while [ $# -gt 0 ]; do
  case $1 in
    --will-cite) shift ;;
    --tag) tag=1; shift ;;
    --jobs) jobs=$2; shift 2 ;;
    --delay) delay=$2; shift 2 ;;
    --joblog) log=$2; shift 2 ;;
    --resume-failed) resume=1; shift ;;
    --arg-file) argfile=$2; shift 2 ;;
    -0) nul=1; shift ;;
    --) shift; break ;;
    *) shift ;;
  esac
done
printf '%s\n' "$0 $*" >> "${PARALLEL_ARGS_LOG:-/dev/null}"
cmd="$*"
[ -n "$log" ] || exit 255
items=()
if [ "$nul" -eq 1 ]; then
  while IFS= read -r -d '' item; do items+=("$item"); done < "$argfile"
else
  mapfile -t items < "$argfile"
fi
# render ITEM -> RENDERED: the five replacement strings, after parallel's
# own definitions ({} item, {/} basename, {//} dirname, {.} without the
# trailing extension, {/.} both), sentinel-phased so brace text in the
# item survives unre-expanded.
render() {
  local item=$1 base dir noext base_noext out
  base=${item##*/}
  case $item in */*) dir=${item%/*} ;; *) dir=. ;; esac
  [ "$dir" ] || dir=/
  noext=$item
  case $base in *.*) noext=${item%.*} ;; esac
  base_noext=$base
  case $base in *.*) base_noext=${base%.*} ;; esac
  out=${cmd//"{}"/$'\x01'}
  out=${out//"{/}"/$'\x02'}
  out=${out//"{//}"/$'\x03'}
  out=${out//"{.}"/$'\x04'}
  out=${out//"{/.}"/$'\x05'}
  out=${out//$'\x01'/$item}
  out=${out//$'\x02'/$base}
  out=${out//$'\x03'/$dir}
  out=${out//$'\x04'/$noext}
  out=${out//$'\x05'/$base_noext}
  RENDERED=$out
}
# The joblog: a header line when the file is created, rows appended with
# sequence numbers continuing after the highest one already there.
seq_num=1
declare -A exit_by_seq=()
if [ -s "$log" ]; then
  while IFS=$'\t' read -r seq _ _ _ _ _ exitv _ _; do
    case $seq in '' | *[!0-9]*) continue ;; esac
    exit_by_seq[$seq]=$exitv
    [ "$seq" -lt "$seq_num" ] || seq_num=$((seq + 1))
  done < "$log"
else
  printf 'Seq\tHost\tStarttime\tJobRuntime\tSend\tReceive\tExitval\t_Signal\tCommand\n' > "$log"
fi
fail=0
position=0
for item in "${items[@]}"; do
  position=$((position + 1))
  [ -z "$item" ] && continue
  render "$item"
  # --resume-failed: jobs are identified by sequence number — the input
  # position — so a succeeded position is skipped and a failed one rerun.
  # Real parallel matches exactly this way, which is why sharing one log
  # across shards mis-skips under --resume-failed.
  if [ "$resume" -eq 1 ] && [ "${exit_by_seq[$position]-unset}" = 0 ]; then
    continue
  fi
  out=$(bash -c "$RENDERED" 2>&1)
  rc=$?
  [ $rc -ne 0 ] && fail=$((fail + 1))
  if [ -n "$out" ]; then
    if [ "$tag" -eq 1 ]; then
      while IFS= read -r line; do printf '%s\t%s\n' "$item" "$line"; done <<< "$out"
    else
      printf '%s\n' "$out"
    fi
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$seq_num" ":" "0" "0" "0" "0" "$rc" "0" "$RENDERED" >> "$log"
  seq_num=$((seq_num + 1))
done
[ $fail -gt 0 ] && exit 1
exit 0
"""

needs_parallel = pytest.mark.skipif(
    shutil.which("parallel") is None, reason="GNU parallel not installed (stub covers the plumbing)"
)


@pytest.fixture
def parallel_env(tmp_path: Path):
    """A PATH exposing either the real GNU parallel or the stub, plus a dir."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if shutil.which("parallel") is None:
        stub = bin_dir / "parallel"
        stub.write_text(PARALLEL_STUB, encoding="utf-8")
        stub.chmod(0o755)
    return bin_dir


def run_batch(args, *, input: str = "", prepend_path=None, cwd=None, env=None):
    """Run batch-run, optionally with a stub directory first on PATH."""
    run_env = dict(os.environ)
    if prepend_path is not None:
        run_env["PATH"] = f"{prepend_path}{os.pathsep}{run_env['PATH']}"
    if env:
        run_env.update(env)
    return subprocess.run(
        [BASH, str(SCRIPTS / "batch-run"), *args],
        input=input,
        capture_output=True,
        text=True,
        env=run_env,
        cwd=None if cwd is None else str(cwd),
        timeout=120,
        check=False,
    )


def log_rows(path: Path) -> list[list[str]]:
    """Data rows of a joblog — the header line GNU parallel writes is not data."""
    return [
        line.split("\t")
        for line in path.read_text().splitlines()
        if line.strip() and not line.startswith("Seq\t")
    ]


class TestBatchRunArguments:
    def test_help_documents_the_contract(self):
        result = run_batch(["--help"])
        assert result.returncode == 0
        for text in ("--log FILE", "--shard N[/M]", "--fresh", "replacement", "{}"):
            assert text in result.stdout, text

    @pytest.mark.parametrize(
        "args",
        [
            ["--jobs", "0", "--", "true"],
            ["--jobs", "abc", "--", "true"],
            ["--delay", "-1", "--", "true"],
            ["--delay", "fast", "--", "true"],
        ],
    )
    def test_invalid_jobs_and_delay(self, parallel_env, args):
        result = run_batch(args, prepend_path=parallel_env)
        assert result.returncode == 2
        assert result.stderr.startswith("batch-run:")

    def test_no_command_is_usage(self):
        result = run_batch(["--"], input="item\n")
        assert result.returncode == 2
        assert "no command given" in result.stderr

    def test_unknown_option(self):
        result = run_batch(["--bogus", "--", "true"], input="item\n")
        assert result.returncode == 2
        assert "unknown option" in result.stderr

    def test_positional_before_separator(self):
        result = run_batch(["loose", "--", "true"], input="item\n")
        assert result.returncode == 2
        assert "options first" in result.stderr

    @pytest.mark.parametrize("option", ["--log", "--jobs", "--delay", "--shard"])
    def test_option_without_value(self, parallel_env, option):
        result = run_batch([option], input="item\n")
        assert result.returncode == 2
        assert "needs a value" in result.stderr

    @pytest.mark.parametrize("shard", ["0/2", "3/2", "a/2", "0"])
    def test_invalid_shards(self, shard, parallel_env):
        result = run_batch(
            ["--shard", shard, "--", "true"], input="item\n", prepend_path=parallel_env
        )
        assert result.returncode == 2
        assert "invalid shard" in result.stderr

    def test_missing_parallel_fails_cleanly(self, tmp_path):
        """An empty PATH has no parallel (and no coreutils either — the die
        fires before anything else is needed)."""
        result = run_batch(
            ["--log", str(tmp_path / "l.tsv"), "--", "true"],
            input="i\n",
            prepend_path=tmp_path,
            env={"PATH": str(tmp_path)},
        )

        assert result.returncode == 2
        assert "missing required tool: GNU parallel" in result.stderr


class TestBatchRunBatches:
    def test_first_run_runs_every_item_and_writes_the_log(self, tmp_path, parallel_env):
        log = tmp_path / "run.tsv"

        result = run_batch(
            ["--log", str(log), "--", "echo", "ok-{}"],
            input="a\nb\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )

        assert result.returncode == 0, result.stderr
        assert "2 items: 2 ok, 0 failed, 0 skipped" in result.stderr
        rows = log_rows(log)
        assert [row[6] for row in rows] == ["0", "0"]  # Exitval column
        assert sorted(row[8] for row in rows) == ["echo ok-a", "echo ok-b"]

    def test_rerun_skips_finished_jobs_and_resumes_failed(self, tmp_path, parallel_env):
        """Rerunning the same command retries the failed items only — the
        succeeded ones never run twice."""
        log = tmp_path / "run.tsv"
        (tmp_path / "hit").write_text("ok", encoding="utf-8")  # present from the start

        first = run_batch(
            ["--log", str(log), "--", "test", "-f", "{}"],
            input="hit\nmiss\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )
        assert first.returncode == 1
        assert "2 items: 1 ok, 1 failed" in first.stderr
        assert "failed jobs (rerun the same command to retry)" in first.stderr
        assert "test -f miss" in first.stderr  # the failed item is named

        (tmp_path / "miss").write_text("fixed", encoding="utf-8")  # the retry's fix

        second = run_batch(
            ["--log", str(log), "--", "test", "-f", "{}"],
            input="hit\nmiss\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )

        assert second.returncode == 0
        assert "2 items: 1 ok, 0 failed, 1 skipped (already done)" in second.stderr
        # resume-failed: the succeeded job never runs twice; the failed one did
        assert sum(1 for row in log_rows(log) if row[8] == "test -f hit") == 1
        assert sum(1 for row in log_rows(log) if row[8] == "test -f miss") == 2

    def test_default_log_is_derived_from_the_command(self, tmp_path, parallel_env):
        result = run_batch(
            ["--", "echo", "x-{}"],
            input="a\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )

        assert result.returncode == 0, result.stderr
        assert "no --log given; using logs/" in result.stderr
        logs = list((tmp_path / "logs").glob("batch-*.tsv"))
        assert len(logs) == 1  # same command, same log
        again = run_batch(
            ["--", "echo", "x-{}"], input="a\n", prepend_path=parallel_env, cwd=tmp_path
        )
        assert again.returncode == 0
        assert list((tmp_path / "logs").glob("batch-*.tsv")) == logs

    def test_fresh_discards_the_existing_log(self, tmp_path, parallel_env):
        log = tmp_path / "run.tsv"
        run_batch(
            ["--log", str(log), "--", "true"], input="a\n", prepend_path=parallel_env, cwd=tmp_path
        )
        assert len(log_rows(log)) == 1

        result = run_batch(
            ["--log", str(log), "--fresh", "--", "true"],
            input="a\nb\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )

        assert result.returncode == 0, result.stderr
        assert "2 items: 2 ok, 0 failed, 0 skipped" in result.stderr
        assert len(log_rows(log)) == 2  # started over

    def test_shards_cover_the_stream_exactly_once(self, tmp_path, parallel_env):
        items = "\n".join(f"item-{n}" for n in range(8)) + "\n"
        results = []
        for shard in ("1/2", "2/2"):
            results.append(
                run_batch(
                    ["--shard", shard, "--log", str(tmp_path / "shared.tsv"), "--", "echo", "{}"],
                    input=items,
                    prepend_path=parallel_env,
                    cwd=tmp_path,
                )
            )
        assert all(result.returncode == 0 for result in results), [r.stderr for r in results]
        # the two shards share one log and cover the stream exactly once:
        # every item rendered once, none twice, none dropped
        commands = [row[8] for row in log_rows(tmp_path / "shared.tsv")]
        assert sorted(commands) == sorted(f"echo item-{n}" for n in range(8))

    def test_parallel_itself_failing_is_reported(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        broken = bin_dir / "parallel"
        broken.write_text("#!/usr/bin/env bash\nexit 255\n", encoding="utf-8")
        broken.chmod(0o755)

        result = run_batch(
            ["--log", str(tmp_path / "l.tsv"), "--", "true"],
            input="a\n",
            prepend_path=bin_dir,
            cwd=tmp_path,
        )

        assert result.returncode == 2
        assert "GNU parallel itself failed" in result.stderr

    def test_joblog_carries_parallels_header_line(self, tmp_path, parallel_env):
        """Real parallel starts every joblog with a header row; the stub
        writes the same line, so both CIs see the same file shape."""
        log = tmp_path / "run.tsv"
        run_batch(
            ["--log", str(log), "--", "true"], input="a\n", prepend_path=parallel_env, cwd=tmp_path
        )
        lines = log.read_text(encoding="utf-8").splitlines()
        header = lines[0].split("\t")
        assert header[:7] == [
            "Seq",
            "Host",
            "Starttime",
            "JobRuntime",
            "Send",
            "Receive",
            "Exitval",
        ]
        assert header[8] == "Command"
        assert len(header) == 9
        assert len(lines) == 2  # the header plus the one data row

    def test_rerun_after_the_stream_changed_is_not_mis_skipped(self, tmp_path, parallel_env):
        """The skip is keyed on rendered commands, not input positions: items
        added in front of the stream still run while the succeeded ones stay
        skipped. (parallel's --resume-failed, matching by position, would
        drop exactly the new items — the bug the GH runner exposed.)"""
        log = tmp_path / "run.tsv"
        for name in ("old1", "old2"):
            (tmp_path / name).mkdir()
        first = run_batch(
            ["--log", str(log), "--", "test", "-d", "{}"],
            input="old1\nold2\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )
        assert first.returncode == 0, first.stderr

        (tmp_path / "new0").mkdir()
        second = run_batch(
            ["--log", str(log), "--", "test", "-d", "{}"],
            input="new0\nold1\nold2\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )

        assert second.returncode == 0, second.stderr
        assert "3 items: 1 ok, 0 failed, 2 skipped" in second.stderr
        commands = [row[8] for row in log_rows(log)]
        assert "test -d new0" in commands  # the new item ran...
        assert commands.count("test -d old1") == 1  # ...and the old ones not again

    def test_shard_rerun_resumes_within_its_own_shard(self, tmp_path, parallel_env):
        """Two shards share one log; a shard's rerun resumes only its own
        items — succeeded ones skipped, the failed one retried."""
        log = tmp_path / "shared.tsv"
        items = "\n".join(f"item-{n}" for n in range(8)) + "\n"
        for n in (2, 3, 4):  # shard 1/2 covers items 2-5; item-5 fails first
            (tmp_path / f"item-{n}").write_text("x", encoding="utf-8")

        first = run_batch(
            ["--shard", "1/2", "--log", str(log), "--", "test", "-f", "{}"],
            input=items,
            prepend_path=parallel_env,
            cwd=tmp_path,
        )
        assert first.returncode == 1
        assert "4 items: 3 ok, 1 failed" in first.stderr

        (tmp_path / "item-5").write_text("fixed", encoding="utf-8")
        second = run_batch(
            ["--shard", "1/2", "--log", str(log), "--", "test", "-f", "{}"],
            input=items,
            prepend_path=parallel_env,
            cwd=tmp_path,
        )

        assert second.returncode == 0, second.stderr
        assert "4 items: 1 ok, 0 failed, 3 skipped" in second.stderr
        commands = [row[8] for row in log_rows(log)]
        assert commands.count("test -f item-2") == 1  # never re-run
        assert commands.count("test -f item-5") == 2  # retried after the fix
        # the other shard's items never touched this log
        assert not any(f"test -f item-{n}" in commands for n in (0, 1, 6, 7))

    def test_resume_matches_the_rendered_command(self, tmp_path, parallel_env):
        """The skip set is keyed on the command as rendered with the other
        documented replacement strings, so {/}-templates resume too."""
        log = tmp_path / "run.tsv"
        first = run_batch(
            ["--log", str(log), "--", "echo", "{/}"],
            input="dir/a.txt\ndir/b.txt\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )
        assert first.returncode == 0, first.stderr
        commands = [row[8] for row in log_rows(log)]
        assert sorted(commands) == ["echo a.txt", "echo b.txt"]

        second = run_batch(
            ["--log", str(log), "--", "echo", "{/}"],
            input="dir/a.txt\ndir/b.txt\n",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )

        assert second.returncode == 0, second.stderr
        assert "2 items: 0 ok, 0 failed, 2 skipped" in second.stderr
        assert [row[8] for row in log_rows(log)] == commands  # nothing new ran

    def test_nul_separated_stream_resumes_too(self, tmp_path, parallel_env):
        log = tmp_path / "run.tsv"
        first = run_batch(
            ["--log", str(log), "--", "echo", "n-{}"],
            input="a\0b\0",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )
        assert first.returncode == 0, first.stderr
        assert "2 items: 2 ok, 0 failed, 0 skipped" in first.stderr

        second = run_batch(
            ["--log", str(log), "--", "echo", "n-{}"],
            input="a\0b\0c\0",
            prepend_path=parallel_env,
            cwd=tmp_path,
        )

        assert second.returncode == 0, second.stderr
        assert "3 items: 1 ok, 0 failed, 2 skipped" in second.stderr
        assert sorted(row[8] for row in log_rows(log)) == ["echo n-a", "echo n-b", "echo n-c"]


@needs_parallel
class TestBatchRunRealParallel:
    """The stub models these contracts after the real tool; wherever real
    GNU parallel is installed (the self-hosted GH runner) they are pinned
    against the thing itself — exactly the behaviours that made GH go red
    while crow's stub-only containers stayed green."""

    def test_joblog_header_is_written_once_even_across_appends(self, tmp_path):
        log = tmp_path / "run.tsv"
        for command in ("echo x-{}", "echo y-{}"):
            result = run_batch(["--log", str(log), "--", command], input="a\n", cwd=tmp_path)
            assert result.returncode == 0, result.stderr
        lines = log.read_text(encoding="utf-8").splitlines()
        header = lines[0].split("\t")
        assert header[:7] == [
            "Seq",
            "Host",
            "Starttime",
            "JobRuntime",
            "Send",
            "Receive",
            "Exitval",
        ]
        assert header[8] == "Command"
        assert sum(1 for line in lines if line.startswith("Seq\t")) == 1  # append keeps it
        assert sorted(line.split("\t")[8] for line in lines[1:]) == ["echo x-a", "echo y-a"]

    def test_tagged_output_names_the_item(self, tmp_path):
        result = run_batch(["--", "echo", "hi"], input="a\n", cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "a\thi" in result.stdout  # --tag prefixes the item and a tab


# --- meta-gui: the datasette PATH launcher -------------------------------------


class TestMetaGui:
    def test_missing_datasette_is_a_usage_error(self, tmp_path):
        db = tmp_path / "records.db"
        result = run_python_script("meta-gui", str(db), path=str(tmp_path), cwd=tmp_path)

        assert result.returncode == 2
        assert "datasette is not installed or not on PATH" in result.stderr

    def test_migrations_run_before_serving(self, tmp_path):
        """The stub datasette records its argv; the db must already be migrated."""
        db = tmp_path / "records.db"
        log = tmp_path / "datasette-args.txt"
        stub_tool(tmp_path, "datasette", f'printf "%s\\n" "$@" > "{log}"\nexit 0\n')

        result = run_python_script(
            "meta-gui",
            str(db),
            "--host",
            "127.0.0.2",
            "--port",
            "9001",
            path=str(tmp_path / "bin"),
            cwd=tmp_path,
        )

        assert result.returncode == 0, result.stderr
        argv = log.read_text().splitlines()
        assert argv[:2] == ["serve", str(db)]
        for action in ("insert-row", "update-row", "delete-row", "execute-write-sql"):
            assert f"permissions.{action}.unauthenticated" in argv
            assert "true" in argv
        assert "--host" in argv and "127.0.0.2" in argv
        assert "--port" in argv and "9001" in argv
        # the database exists and carries the current schema. closing():
        # sqlite3's context manager commits or rolls back but never closes,
        # and the connection GC'd later is what CI's ResourceWarning was.
        import sqlite3

        with closing(sqlite3.connect(db)) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert {"persons", "texts"} <= tables

    def test_plugins_dir_is_forwarded(self, tmp_path):
        db = tmp_path / "records.db"
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        log = tmp_path / "datasette-args.txt"
        stub_tool(tmp_path, "datasette", f'printf "%s\\n" "$@" > "{log}"\nexit 0\n')

        result = run_python_script(
            "meta-gui",
            str(db),
            "--plugins-dir",
            str(plugins),
            path=str(tmp_path / "bin"),
            cwd=tmp_path,
        )

        assert result.returncode == 0, result.stderr
        argv = log.read_text().splitlines()
        assert argv[argv.index("--plugins-dir") + 1] == str(plugins)

    def test_unreachable_db_is_a_usage_error(self, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        stub_tool(tmp_path, "datasette", "exit 0\n")

        result = run_python_script(
            "meta-gui", str(blocker / "records.db"), path=str(tmp_path), cwd=tmp_path
        )

        assert result.returncode == 2
        assert "meta-gui:" in result.stderr

    def test_help_documents_the_flags(self):
        result = run_python_script("meta-gui", "--help")
        assert result.returncode == 0
        for text in ("db_path", "--host", "--port", "--plugins-dir"):
            assert text in result.stdout, text
