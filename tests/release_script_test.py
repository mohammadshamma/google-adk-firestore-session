import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

PACKAGE_DIR = Path(__file__).resolve().parent.parent
RELEASE_SCRIPT = PACKAGE_DIR / "release.sh"


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _install_mock_gh_and_uv(bin_dir: Path, gh_log: Path, uv_log: Path | None = None) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    gh_shim = bin_dir / "gh"
    gh_shim.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf "%s\\n" "$*" >> "{gh_log}"\n'
        'if [ "$1" = "pr" ] && [ "$2" = "create" ]; then\n'
        '  echo "https://github.com/example/repo/pull/1"\n'
        "  exit 0\n"
        "fi\n"
        'echo "unexpected gh command: $*" >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    gh_shim.chmod(gh_shim.stat().st_mode | stat.S_IEXEC)

    if uv_log is not None:
        uv_shim = bin_dir / "uv"
        uv_shim.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f'printf "%s\\n" "$*" >> "{uv_log}"\n'
            'if [ "$1" = "lock" ]; then\n'
            '  ver=$(sed -nE \'s/^version = "([^"]+)"$/\\1/p\' pyproject.toml | head -n1)\n'
            '  printf "version = \\"%s\\"\\n" "$ver" > uv.lock\n'
            "  exit 0\n"
            "fi\n"
            'echo "unexpected uv command: $*" >&2\n'
            "exit 1\n",
            encoding="utf-8",
        )
        uv_shim.chmod(uv_shim.stat().st_mode | stat.S_IEXEC)


def _setup_repo(tmp_path: Path, subdir: str | None = None) -> tuple[Path, Path, Path, Path, Path]:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    bin_dir = tmp_path / "bin"
    gh_log = tmp_path / "gh.log"
    uv_log = tmp_path / "uv.log"

    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "checkout", "-qb", "main")

    pkg_dir = work / subdir if subdir else work
    pkg_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(RELEASE_SCRIPT, pkg_dir / "release.sh")
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "example-pkg"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    (pkg_dir / "uv.lock").write_text('version = "0.2.0"\n', encoding="utf-8")

    _git(work, "add", ".")
    _git(work, "commit", "-qm", "init")
    _git(work, "push", "-q", "-u", "origin", "main")
    # Ensure bare origin HEAD points to main
    subprocess.run(["git", "-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)

    _install_mock_gh_and_uv(bin_dir, gh_log, uv_log)
    return origin, work, pkg_dir, gh_log, uv_log


def _run_release(pkg_dir: Path, bin_dir: Path, *args: str, stdin_text: str = "y\n") -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    return subprocess.run(
        ["bash", str(pkg_dir / "release.sh"), *args],
        cwd=pkg_dir,
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


def test_release_script_bash_syntax() -> None:
    res = subprocess.run(["bash", "-n", str(RELEASE_SCRIPT)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_release_script_standalone_root_pr_and_tag(tmp_path: Path) -> None:
    origin, work, pkg_dir, gh_log, uv_log = _setup_repo(tmp_path, subdir=None)
    bin_dir = tmp_path / "bin"

    # 1. Prepare release PR (does not self-merge)
    res_pr = _run_release(pkg_dir, bin_dir, "0.2.1")
    assert res_pr.returncode == 0, res_pr.stderr + res_pr.stdout
    assert "./release.sh --tag 0.2.1" in res_pr.stdout

    # Working tree returned to clean main at 0.2.0
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    assert 'version = "0.2.0"' in (pkg_dir / "pyproject.toml").read_text(encoding="utf-8")

    # Release branch pushed with updated pyproject.toml and uv.lock
    branch_pyproject = _git(work, "show", "origin/release/v0.2.1:pyproject.toml").stdout
    branch_uv_lock = _git(work, "show", "origin/release/v0.2.1:uv.lock").stdout
    assert 'version = "0.2.1"' in branch_pyproject
    assert 'version = "0.2.1"' in branch_uv_lock

    # gh pr create invoked, never gh pr merge
    gh_calls = gh_log.read_text(encoding="utf-8").splitlines()
    assert len(gh_calls) == 1
    assert gh_calls[0].startswith("pr create ")
    assert "--head release/v0.2.1" in gh_calls[0]
    assert not any("pr merge" in call for call in gh_calls)

    uv_calls = uv_log.read_text(encoding="utf-8").splitlines()
    assert any(call.startswith("lock") for call in uv_calls)

    # 2. --tag must fail while main is still at 0.2.0
    res_unmerged = _run_release(pkg_dir, bin_dir, "--tag", "0.2.1")
    assert res_unmerged.returncode != 0
    assert "Merge the release PR before tagging" in res_unmerged.stderr

    # 3. Simulate PR merge into origin/main, pull, and run --tag 0.2.1
    _git(work, "merge", "--ff-only", "origin/release/v0.2.1")
    _git(work, "push", "-q", "origin", "main")

    res_tag = _run_release(pkg_dir, bin_dir, "--tag", "0.2.1")
    assert res_tag.returncode == 0, res_tag.stderr + res_tag.stdout
    remote_tags = _git(work, "ls-remote", "--tags", "origin", "refs/tags/v0.2.1").stdout.strip()
    assert "refs/tags/v0.2.1" in remote_tags

    # 4. Re-tagging existing version fails cleanly
    res_dup = _run_release(pkg_dir, bin_dir, "--tag", "0.2.1")
    assert res_dup.returncode != 0
    assert "already exists" in res_dup.stderr


def test_release_script_subdirectory_prefixes_branch_and_tag(tmp_path: Path) -> None:
    origin, work, pkg_dir, gh_log, _ = _setup_repo(tmp_path, subdir="my-pkg")
    bin_dir = tmp_path / "bin"

    res_pr = _run_release(pkg_dir, bin_dir, "0.3.0")
    assert res_pr.returncode == 0, res_pr.stderr + res_pr.stdout

    gh_calls = gh_log.read_text(encoding="utf-8").splitlines()
    assert len(gh_calls) == 1
    assert "--head release/my-pkg/v0.3.0" in gh_calls[0]
    assert not any("pr merge" in call for call in gh_calls)

    # Simulate squash/merge PR on origin/main and tag
    _git(work, "merge", "--ff-only", "origin/release/my-pkg/v0.3.0")
    _git(work, "push", "-q", "origin", "main")

    res_tag = _run_release(pkg_dir, bin_dir, "--tag", "0.3.0")
    assert res_tag.returncode == 0, res_tag.stderr + res_tag.stdout

    remote_tags = _git(work, "ls-remote", "--tags", "origin").stdout
    assert "refs/tags/my-pkg/v0.3.0" in remote_tags
    assert "refs/tags/v0.3.0" not in remote_tags


def test_release_script_validation_guards(tmp_path: Path) -> None:
    _, work, pkg_dir, gh_log, _ = _setup_repo(tmp_path, subdir=None)
    bin_dir = tmp_path / "bin"

    # Invalid semver
    bad_ver = _run_release(pkg_dir, bin_dir, "0.2")
    assert bad_ver.returncode != 0
    assert "semver" in bad_ver.stderr

    # Non-single-increment bump
    bad_bump = _run_release(pkg_dir, bin_dir, "0.2.2")
    assert bad_bump.returncode != 0
    assert "not a valid increment" in bad_bump.stderr

    # Non-main branch
    _git(work, "checkout", "-qb", "feature/test")
    bad_branch = _run_release(pkg_dir, bin_dir, "0.2.1")
    assert bad_branch.returncode != 0
    assert "main branch" in bad_branch.stderr
    _git(work, "checkout", "-q", "main")

    # Dirty tree
    (pkg_dir / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    bad_dirty = _run_release(pkg_dir, bin_dir, "0.2.1")
    assert bad_dirty.returncode != 0
    assert "not clean" in bad_dirty.stderr
    (pkg_dir / "dirty.txt").unlink()

    # Missing uv when uv.lock exists
    no_uv_bin = tmp_path / "no_uv_bin"
    _install_mock_gh_and_uv(no_uv_bin, gh_log, uv_log=None)
    for cmd_name in ("git", "bash", "dirname", "sed", "grep", "head", "cat", "python3"):
        found = shutil.which(cmd_name)
        if found:
            (no_uv_bin / cmd_name).symlink_to(found)
    res_no_uv = subprocess.run(
        ["bash", str(pkg_dir / "release.sh"), "0.2.1"],
        cwd=pkg_dir,
        env={"PATH": str(no_uv_bin), "HOME": os.environ.get("HOME", str(tmp_path))},
        input="y\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_no_uv.returncode != 0
    assert "uv.lock exists" in res_no_uv.stderr

    # Missing gh CLI
    no_gh_bin = tmp_path / "no_gh_bin"
    no_gh_bin.mkdir(parents=True, exist_ok=True)
    for cmd_name in ("git", "bash", "dirname", "sed", "grep", "head", "cat", "python3"):
        found = shutil.which(cmd_name)
        if found:
            (no_gh_bin / cmd_name).symlink_to(found)
    res_no_gh = subprocess.run(
        ["bash", str(pkg_dir / "release.sh"), "0.2.1"],
        cwd=pkg_dir,
        env={"PATH": str(no_gh_bin), "HOME": os.environ.get("HOME", str(tmp_path))},
        input="y\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_no_gh.returncode != 0
    assert "gh CLI is required" in res_no_gh.stderr

    assert not gh_log.exists()
