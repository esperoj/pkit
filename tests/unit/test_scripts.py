"""Smoke tests for the scripts/ helpers.

Cover shell syntax, argument validation, clean fallbacks when optional
binaries (age, zip) are missing, and archive-pack's contract. The general
batch engine lives in the system repo's bin module now.
Interactive flows: see docs/scripts.org.
"""

import os
import random
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from pkit.lib import shell

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BASH = shutil.which("bash") or "/bin/bash"
ALL_SCRIPTS = ("archive-pack", "batch-run")
needs_parallel = pytest.mark.skipif(
    shutil.which("parallel") is None,
    reason="GNU parallel not installed",
)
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


def run_script(script, *args, path=None, cwd=None, env=None, input=None):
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
        input=input,
        text=not isinstance(input, bytes),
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


# --- batch-run ---------------------------------------------------------------

PARALLEL_STUB = """
args_log="$PARALLEL_STUB_ARGS"
printf '%s\n' "$@" > "$args_log"
joblog="" arg_file="" nul=0
while [ $# -gt 0 ]; do
  case $1 in
    --joblog) joblog=$2; shift 2 ;;
    --arg-file) arg_file=$2; shift 2 ;;
    -0) nul=1; shift ;;
    --) shift; break ;;
    *) shift ;;
  esac
done
if [ -n "$PARALLEL_STUB_ITEMS" ]; then
  if [ "$nul" -eq 1 ]; then
    tr '\0' '\n' < "$arg_file" > "$PARALLEL_STUB_ITEMS"
  else
    cp "$arg_file" "$PARALLEL_STUB_ITEMS"
  fi
fi
if [ "${PARALLEL_STUB_EXIT:-0}" -eq 255 ]; then
  exit 255
fi
if [ ! -f "$joblog" ]; then
  printf 'Seq\tHost\tStarttime\tJobRuntime\tSend\tReceive\tExitval\tSignal\tCommand\n' > "$joblog"
fi
fail_item="${PARALLEL_STUB_FAIL_ITEM:-}"
seq=1
emit_row() {
  local item="$1" code=0
  if [ -n "$fail_item" ] && [ "$item" = "$fail_item" ]; then code=1; fi
  printf '%d\t:\t0\t0\t0\t0\t%d\t0\tcmd %s\n' "$seq" "$code" "$item" >> "$joblog"
  seq=$((seq + 1))
}
if [ "$nul" -eq 1 ]; then
  while IFS= read -r -d '' item; do emit_row "$item"; done < "$arg_file"
else
  while IFS= read -r item || [ -n "$item" ]; do
    [ -n "$item" ] || continue
    emit_row "$item"
  done < "$arg_file"
fi
exit "${PARALLEL_STUB_EXIT:-0}"
"""


class TestBatchRunValidation:
    @pytest.mark.parametrize("flag", ["-h", "--help"])
    def test_help_exits_zero(self, flag):
        res = run_script("batch-run", flag)
        assert res.returncode == 0
        assert "Usage:" in res.stdout

    @pytest.mark.parametrize(
        "args",
        [
            ("--log",),
            ("--log", "--", "echo"),
            ("--jobs",),
            ("--jobs", "0", "--", "echo"),
            ("--jobs", "abc", "--", "echo"),
            ("--delay",),
            ("--delay", "-1", "--", "echo"),
            ("--shard",),
            ("--shard", "0", "--", "echo"),
            ("--shard", "4/3", "--", "echo"),
            ("--shard", "1/0", "--", "echo"),
            ("--unknown", "--", "echo"),
            ("positional", "--", "echo"),
            ("--",),
        ],
    )
    def test_bad_arguments_exit_2(self, args):
        res = run_script("batch-run", *args)
        assert res.returncode == 2
        assert "batch-run:" in res.stderr

    def test_missing_parallel_exits_2(self, tmp_path):
        path = restricted_path(tmp_path)
        res = run_script("batch-run", "--", "echo", path=path, input="a\n")
        assert res.returncode == 2
        assert "missing required tool: GNU parallel" in res.stderr


class TestBatchRunStubbed:
    def _env(self, tmp_path: Path, **extra: str) -> dict[str, str]:
        return {
            "PARALLEL_STUB_ARGS": str(tmp_path / "args.txt"),
            "PARALLEL_STUB_ITEMS": str(tmp_path / "items.txt"),
            **extra,
        }

    def test_default_log_and_options_passed_to_parallel(self, tmp_path):
        path = restricted_path(
            tmp_path,
            "sha256sum",
            "cut",
            "mktemp",
            "cat",
            "cmp",
            "tr",
            "grep",
            "wc",
            "mkdir",
            "rm",
            "tail",
            "awk",
        )
        stub_tool(tmp_path, "parallel", PARALLEL_STUB)
        res = run_script(
            "batch-run",
            "--jobs",
            "2",
            "--delay",
            "1.5",
            "--",
            "echo",
            "{}",
            cwd=tmp_path,
            path=path,
            env=self._env(tmp_path),
            input="one\n\ntwo\n",
        )
        assert res.returncode == 0, res.stderr
        assert "2 items: 2 ok, 0 failed, 0 skipped" in res.stderr
        args = (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()
        assert "--jobs" in args and args[args.index("--jobs") + 1] == "2"
        assert "--delay" in args and args[args.index("--delay") + 1] == "1.5"
        assert "-0" not in args
        assert (tmp_path / "items.txt").read_text(encoding="utf-8").splitlines() == ["one", "two"]
        assert list((tmp_path / "logs").glob("batch-*.tsv"))

    def test_nul_separated_input_passes_dash_zero(self, tmp_path):
        path = restricted_path(
            tmp_path,
            "mktemp",
            "cat",
            "cmp",
            "tr",
            "od",
            "wc",
            "mkdir",
            "rm",
            "tail",
            "awk",
        )
        stub_tool(tmp_path, "parallel", PARALLEL_STUB)
        log = tmp_path / "custom.tsv"
        res = run_script(
            "batch-run",
            "--log",
            str(log),
            "--",
            "echo",
            "{}",
            cwd=tmp_path,
            path=path,
            env=self._env(tmp_path),
            input=b"dir/a b\0dir/c",
        )
        assert res.returncode == 0, res.stderr
        assert "2 items: 2 ok, 0 failed, 0 skipped" in res.stderr
        args = (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()
        assert "-0" in args
        assert (tmp_path / "items.txt").read_text(encoding="utf-8").splitlines() == [
            "dir/a b",
            "dir/c",
        ]

    def test_fresh_and_resume_failed_flags(self, tmp_path):
        path = restricted_path(
            tmp_path,
            "mktemp",
            "cat",
            "cmp",
            "tr",
            "grep",
            "wc",
            "mkdir",
            "rm",
            "tail",
            "awk",
        )
        stub_tool(tmp_path, "parallel", PARALLEL_STUB)
        log = tmp_path / "run.tsv"
        log.write_text("stale\n", encoding="utf-8")

        res = run_script(
            "batch-run",
            "--log",
            str(log),
            "--",
            "echo",
            cwd=tmp_path,
            path=path,
            env=self._env(tmp_path),
            input="a\n",
        )
        assert res.returncode == 0
        assert "--resume-failed" in (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()

        res2 = run_script(
            "batch-run",
            "--log",
            str(log),
            "--fresh",
            "--",
            "echo",
            cwd=tmp_path,
            path=path,
            env=self._env(tmp_path),
            input="a\n",
        )
        assert res2.returncode == 0
        assert "--resume-failed" not in (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()

    def test_shard_partitions_items_disjointly_and_exhaustively(self, tmp_path):
        path = restricted_path(
            tmp_path,
            "cksum",
            "mktemp",
            "cat",
            "cmp",
            "tr",
            "grep",
            "wc",
            "mkdir",
            "rm",
            "tail",
            "awk",
        )
        stub_tool(tmp_path, "parallel", PARALLEL_STUB)
        universe = [f"item-{i}" for i in range(20)]
        seen: list[str] = []
        for shard in ("1/3", "2/3", "3/3"):
            res = run_script(
                "batch-run",
                "--log",
                str(tmp_path / f"s{shard[0]}.tsv"),
                "--shard",
                shard,
                "--",
                "echo",
                cwd=tmp_path,
                path=path,
                env=self._env(tmp_path),
                input="\n".join(universe) + "\n",
            )
            assert res.returncode == 0, res.stderr
            seen.extend((tmp_path / "items.txt").read_text(encoding="utf-8").splitlines())
        assert sorted(seen) == sorted(universe)
        assert len(seen) == len(universe)

    def test_failed_job_exits_1_and_parallel_255_exits_2(self, tmp_path):
        path = restricted_path(
            tmp_path,
            "mktemp",
            "cat",
            "cmp",
            "tr",
            "grep",
            "wc",
            "mkdir",
            "rm",
            "tail",
            "awk",
        )
        stub_tool(tmp_path, "parallel", PARALLEL_STUB)
        log = tmp_path / "fail.tsv"
        res = run_script(
            "batch-run",
            "--log",
            str(log),
            "--",
            "echo",
            cwd=tmp_path,
            path=path,
            env=self._env(tmp_path, PARALLEL_STUB_FAIL_ITEM="bad", PARALLEL_STUB_EXIT="1"),
            input="good\nbad\n",
        )
        assert res.returncode == 1
        assert "1 ok, 1 failed" in res.stderr
        assert "cmd bad" in res.stderr

        res255 = run_script(
            "batch-run",
            "--log",
            str(tmp_path / "p255.tsv"),
            "--",
            "echo",
            cwd=tmp_path,
            path=path,
            env=self._env(tmp_path, PARALLEL_STUB_EXIT="255"),
            input="good\n",
        )
        assert res255.returncode == 2
        assert "exit 255" in res255.stderr


@needs_parallel
class TestBatchRunReal:
    def test_resume_skips_succeeded_and_retries_failed(self, tmp_path):
        log = tmp_path / "real.tsv"
        marker = tmp_path / "count.txt"
        cmd = f'echo "{{}}" >> "{marker}"; [ "{{}}" != "b" ]'
        res = run_script(
            "batch-run",
            "--log",
            str(log),
            "--jobs",
            "1",
            "--",
            cmd,
            cwd=tmp_path,
            input="a\nb\n",
        )
        assert res.returncode == 1
        assert marker.read_text(encoding="utf-8").splitlines() == ["a", "b"]

        marker.write_text("", encoding="utf-8")
        res2 = run_script(
            "batch-run",
            "--log",
            str(log),
            "--jobs",
            "1",
            "--",
            "true",
            cwd=tmp_path,
            input="a\nb\n",
        )
        assert res2.returncode == 0


# --- meta-gui ----------------------------------------------------------------


class TestMetaGui:
    def test_meta_gui_is_executable(self):
        assert SCRIPTS.joinpath("meta-gui").stat().st_mode & 0o111

    def test_missing_datasette_exits_2(self, tmp_path):
        import importlib.util

        spec = importlib.util.spec_from_file_location("meta_gui", SCRIPTS / "meta-gui")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        old_which = shutil.which
        try:
            mod.shutil.which = lambda name: None  # type: ignore[assignment]
            assert mod.main(["--db-path", str(tmp_path / "m.db")]) == 2
        finally:
            mod.shutil.which = old_which

    def test_execs_datasette_with_write_permissions(self, tmp_path, monkeypatch):
        import importlib.util

        spec = importlib.util.spec_from_file_location("meta_gui", SCRIPTS / "meta-gui")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        called: dict[str, object] = {}
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/datasette")
        monkeypatch.setattr(
            mod.os,
            "execvp",
            lambda file, argv: called.update({"file": file, "argv": argv}),
        )
        db_file = tmp_path / "meta.db"
        rc = mod.main(["--db-path", str(db_file), "--host", "127.0.0.2", "--port", "9001"])

        assert rc == 0
        assert db_file.is_file()
        assert called["file"] == "datasette"
        argv = called["argv"]
        assert isinstance(argv, list)
        assert argv[:2] == ["datasette", "serve"]
        assert "--host" in argv and argv[argv.index("--host") + 1] == "127.0.0.2"
        assert "--port" in argv and argv[argv.index("--port") + 1] == "9001"
        assert str(db_file) in argv
        for action in ("insert-row", "update-row", "delete-row", "execute-write-sql"):
            assert f"permissions.{action}.unauthenticated" in argv
