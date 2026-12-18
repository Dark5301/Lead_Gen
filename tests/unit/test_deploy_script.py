"""LG-015 B5: scripts/deploy.sh and its server half, with gcloud and docker stubbed.

Nothing here reaches a real VM or Docker: `gcloud` and `docker` are small stub
scripts on PATH that record their arguments.
"""

import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_DEPLOY = _ROOT / "scripts" / "deploy.sh"
_REMOTE = _ROOT / "scripts" / "deploy_remote.sh"
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("flock") is None,
    reason="needs git and flock",
)


def _write_exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(
    args: list[str], cwd: Path, env: dict[str, str], *, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        args, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, check=False
    )


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, **_GIT_ENV}
    result = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


# --- the local half ---------------------------------------------------------------

_GCLOUD = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_LOG"
case "$1 $2" in
  "config get-value") echo "deployer@example.com" ;;
  "compute scp")
    for arg in "$@"; do
      if [[ -f "$arg" ]]; then cp "$arg" "$STUB_DIR/uploaded.tar.gz"; fi
    done ;;
  "compute ssh")
    cat >"$STUB_DIR/remote_stdin.sh"
    exit "${STUB_SSH_EXIT:-0}" ;;
esac
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", str(origin), str(work))
    (work / "scripts").mkdir()
    shutil.copy2(_DEPLOY, work / "scripts" / "deploy.sh")
    shutil.copy2(_REMOTE, work / "scripts" / "deploy_remote.sh")
    (work / "app.py").write_text("print('v1')\n", encoding="utf-8")
    (work / ".gitignore").write_text(".env\n", encoding="utf-8")
    _git(work, "checkout", "-b", "main")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "v1")
    _git(work, "push", "origin", "main")
    return work


@pytest.fixture
def stub_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exe(bin_dir / "gcloud", _GCLOUD)
    return {
        **os.environ,
        **_GIT_ENV,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_LOG": str(tmp_path / "gcloud.log"),
        "STUB_DIR": str(tmp_path),
    }


def _calls(env: dict[str, str]) -> list[str]:
    log = Path(env["STUB_LOG"])
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _deploy(
    repo: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return _run(["bash", "scripts/deploy.sh", *args], repo, env)


def test_a_clean_main_uploads_git_archive_head_only(
    repo: Path, stub_env: dict[str, str], tmp_path: Path
) -> None:
    (repo / ".env").write_text("LEADGEN_SECRET=x\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("not committed\n", encoding="utf-8")
    head = _git(repo, "rev-parse", "HEAD")

    result = _deploy(repo, stub_env)

    assert result.returncode == 0, result.stderr
    assert head in result.stdout
    calls = _calls(stub_env)
    assert calls[0] == "config get-value account"
    scp, ssh = calls[1], calls[2]
    assert scp.startswith("compute scp --zone asia-south1-a --tunnel-through-iap ")
    assert scp.endswith(f"deployer@leadgen-vm:lead_gen-{head}.tar.gz")
    assert ssh == (
        "compute ssh deployer@leadgen-vm --zone asia-south1-a --tunnel-through-iap "
        f"--command bash -s -- deploy {head} no lead_gen-{head}.tar.gz"
    )
    with tarfile.open(tmp_path / "uploaded.tar.gz") as archive:
        names = {name.rstrip("/") for name in archive.getnames()}
    assert ".env" not in names
    assert "untracked.txt" not in names
    assert {"app.py", "scripts/deploy.sh", "scripts/deploy_remote.sh"} <= names
    assert (tmp_path / "remote_stdin.sh").read_text(
        encoding="utf-8"
    ) == _REMOTE.read_text(encoding="utf-8")
    assert "LEADGEN_SECRET" not in result.stdout + result.stderr


def test_settings_come_from_deploy_variables(
    repo: Path, stub_env: dict[str, str]
) -> None:
    env = {
        **stub_env,
        "DEPLOY_VM": "other-vm",
        "DEPLOY_ZONE": "us-east1-b",
        "DEPLOY_USER": "ops",
    }

    result = _deploy(repo, env, "--yes")

    assert result.returncode == 0, result.stderr
    ssh = _calls(env)[-1]
    assert ssh.startswith(
        "compute ssh ops@other-vm --zone us-east1-b --tunnel-through-iap"
    )
    assert " deploy " in ssh
    assert " yes lead_gen-" in ssh
    assert "config get-value" not in _calls(env)[0]


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("dirty", "uncommitted changes to tracked files"),
        ("staged", "uncommitted changes to tracked files"),
        ("branch", "not main"),
        ("ahead", "is not origin/main"),
    ],
)
def test_the_local_checks_refuse_before_any_upload(
    repo: Path, stub_env: dict[str, str], setup: str, message: str
) -> None:
    if setup == "dirty":
        (repo / "app.py").write_text("print('changed')\n", encoding="utf-8")
    elif setup == "staged":
        (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "new.py")
    elif setup == "branch":
        _git(repo, "checkout", "-b", "feature")
    else:
        (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
        _git(repo, "commit", "-am", "v2")

    result = _deploy(repo, stub_env)

    assert result.returncode == 1
    assert message in result.stderr
    assert not any(call.startswith("compute") for call in _calls(stub_env))


def test_new_migrations_ask_for_yes(repo: Path, stub_env: dict[str, str]) -> None:
    result = _deploy(repo, {**stub_env, "STUB_SSH_EXIT": "3"})

    assert result.returncode == 1
    assert "bash scripts/deploy.sh --yes" in result.stderr


def test_a_failed_server_step_fails_the_deploy(
    repo: Path, stub_env: dict[str, str]
) -> None:
    result = _deploy(repo, {**stub_env, "STUB_SSH_EXIT": "1"})

    assert result.returncode == 1
    assert "deploy failed (exit 1)" in result.stderr


def test_rollback_skips_the_git_checks(repo: Path, stub_env: dict[str, str]) -> None:
    _git(repo, "checkout", "-b", "feature")
    (repo / "app.py").write_text("dirty\n", encoding="utf-8")

    result = _deploy(repo, stub_env, "--rollback")

    assert result.returncode == 0, result.stderr
    assert _calls(stub_env)[-1].endswith("--command bash -s -- rollback")
    assert not any(call.startswith("compute scp") for call in _calls(stub_env))


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"DEPLOY_USER": "x; rm -rf /"}, "DEPLOY_USER is not a valid user name"),
        ({"DEPLOY_VM": "Bad VM"}, "DEPLOY_VM is not a valid instance name"),
        ({"DEPLOY_ZONE": "$(id)"}, "DEPLOY_ZONE is not a valid zone"),
    ],
)
def test_bad_settings_are_refused(
    repo: Path, stub_env: dict[str, str], env: dict[str, str], message: str
) -> None:
    result = _deploy(repo, {**stub_env, **env})

    assert result.returncode == 1
    assert message in result.stderr
    assert not any(call.startswith("compute") for call in _calls(stub_env))


def test_unknown_arguments_and_help(repo: Path, stub_env: dict[str, str]) -> None:
    bad = _deploy(repo, stub_env, "--force")
    usage = _deploy(repo, stub_env, "--help")

    assert bad.returncode == 1
    assert "unknown argument: --force" in bad.stderr
    assert usage.returncode == 0
    assert "--rollback" in usage.stdout


@pytest.mark.parametrize("path", [_DEPLOY, _REMOTE], ids=lambda p: p.name)
def test_the_scripts_follow_the_server_rules(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    code = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )

    assert "LEADGEN_" not in code
    assert "down -v" not in code
    assert "--volumes" not in code
    assert "--profile" not in code
    assert "prune -a" not in code
    assert "prune --all" not in code
    assert 'cat "$APP/.env' not in code


# --- the server half ------------------------------------------------------------------

_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_LOG"
args="$*"
case "$args" in
  "compose -p lead_gen ps -a -q migrate") echo cid-migrate ;;
  "compose -p lead_gen ps -q "*) echo "cid-${args##* }" ;;
  "inspect -f {{.State.Status}} {{.State.ExitCode}} cid-migrate") echo "exited 0" ;;
  "inspect -f "*) echo "running healthy" ;;
  "compose -p lead_gen run --rm --no-deps -T migrate alembic current")
    echo "${STUB_REVISION:-0001} (head)" ;;
  "compose -p lead_gen build") [[ -z "${STUB_BUILD_FAIL:-}" ]] || exit 1 ;;
esac
exit 0
"""


def _migration(revision: str) -> str:
    return f'revision: str = "{revision}"\n'


def _tree(path: Path, migrations: list[str]) -> None:
    (path / "migrations" / "versions").mkdir(parents=True)
    for revision in migrations:
        (path / "migrations" / "versions" / f"{revision}_m.py").write_text(
            _migration(revision), encoding="utf-8"
        )
    (path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")


@pytest.fixture
def server(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    app = home / "Lead_Gen"
    app.mkdir(parents=True)
    _tree(app, ["0001"])
    (app / "old_file_removed_from_repo.txt").write_text("stale\n", encoding="utf-8")
    for name in (".env", "compose.env", "ui.env"):
        (app / name).write_text(f"SECRET_{name}=value\n", encoding="utf-8")
        (app / name).chmod(0o600)
    bin_dir = tmp_path / "server-bin"
    bin_dir.mkdir()
    _write_exe(bin_dir / "docker", _DOCKER)
    return {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_LOG": str(tmp_path / "docker.log"),
    }


_SHA = "a" * 40
_TARBALL = f"lead_gen-{_SHA}.tar.gz"


def _upload(env: dict[str, str], migrations: list[str], tmp_path: Path) -> None:
    source = tmp_path / "release"
    _tree(source, migrations)
    (source / "app.py").write_text("print('v2')\n", encoding="utf-8")
    with tarfile.open(Path(env["HOME"]) / _TARBALL, "w:gz") as archive:
        for path in sorted(source.rglob("*")):
            archive.add(path, arcname=str(path.relative_to(source)), recursive=False)


def _remote(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    script = _REMOTE.read_text(encoding="utf-8")
    return _run(["bash", "-s", "--", *args], Path(env["HOME"]), env, stdin=script)


def _docker_calls(env: dict[str, str]) -> list[str]:
    log = Path(env["STUB_LOG"])
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_new_migrations_stop_the_server_before_anything_changes(
    server: dict[str, str], tmp_path: Path
) -> None:
    _upload(server, ["0001", "0002"], tmp_path)
    home = Path(server["HOME"])

    result = _remote(server, "deploy", _SHA, "no", _TARBALL)

    assert result.returncode == 3
    assert "0002_m.py" in result.stdout
    assert "re-run with --yes" in result.stdout
    assert not (home / "Lead_Gen.next").exists()
    assert not (home / _TARBALL).exists()
    assert (home / "Lead_Gen" / "old_file_removed_from_repo.txt").exists()
    assert _docker_calls(server) == []


def test_a_commit_missing_a_server_migration_is_refused(
    server: dict[str, str], tmp_path: Path
) -> None:
    _upload(server, [], tmp_path)

    result = _remote(server, "deploy", _SHA, "yes", _TARBALL)

    assert result.returncode == 1
    assert "lacks migrations the server has: 0001_m.py" in result.stderr


def test_a_confirmed_deploy_swaps_directories_and_keeps_env_files(
    server: dict[str, str], tmp_path: Path
) -> None:
    _upload(server, ["0001", "0002"], tmp_path)
    home = Path(server["HOME"])

    result = _remote(server, "deploy", _SHA, "yes", _TARBALL)

    assert result.returncode == 0, result.stderr
    app, prev = home / "Lead_Gen", home / "Lead_Gen.prev"
    assert (app / "app.py").exists()
    # Files deleted from the repo do not linger; the old tree is the rollback.
    assert not (app / "old_file_removed_from_repo.txt").exists()
    assert (prev / "old_file_removed_from_repo.txt").exists()
    assert (app / "DEPLOYED_COMMIT").read_text(encoding="utf-8") == f"{_SHA}\n"
    for name in (".env", "compose.env", "ui.env"):
        copied = app / name
        assert copied.read_text(encoding="utf-8") == f"SECRET_{name}=value\n"
        assert stat.S_IMODE(copied.stat().st_mode) == 0o600
        assert "SECRET_" not in result.stdout + result.stderr
    calls = _docker_calls(server)
    up_redis = calls.index("compose -p lead_gen up -d redis")
    assert calls[up_redis + 1] == "compose -p lead_gen up -d"
    assert calls.index("compose -p lead_gen build") < up_redis
    assert "compose -p lead_gen run --rm --no-deps -T api leadgen preflight" in calls
    assert "compose -p lead_gen ps" in calls
    assert calls[-1] == "image prune -f"
    assert all(" -v" not in call and "--profile" not in call for call in calls)
    assert not (home / _TARBALL).exists()


def test_a_failed_build_leaves_the_running_version(
    server: dict[str, str], tmp_path: Path
) -> None:
    _upload(server, ["0001"], tmp_path)
    home = Path(server["HOME"])

    result = _remote({**server, "STUB_BUILD_FAIL": "1"}, "deploy", _SHA, "no", _TARBALL)

    assert result.returncode == 1
    assert "build failed; the running version is untouched" in result.stderr
    assert (home / "Lead_Gen" / "old_file_removed_from_repo.txt").exists()
    assert not (home / "Lead_Gen.next").exists()
    assert not any(" up " in f" {call} " for call in _docker_calls(server))


def test_bad_arguments_are_refused(server: dict[str, str]) -> None:
    result = _remote(server, "deploy", "not-a-sha", "no", _TARBALL)

    assert result.returncode == 1
    assert "bad commit id" in result.stderr


@pytest.mark.parametrize(("revision", "ok"), [("0001", True), ("0002", False)])
def test_rollback_needs_a_migration_the_previous_version_knows(
    server: dict[str, str], tmp_path: Path, revision: str, ok: bool
) -> None:
    _upload(server, ["0001", "0002"], tmp_path)
    assert _remote(server, "deploy", _SHA, "yes", _TARBALL).returncode == 0
    home = Path(server["HOME"])

    result = _remote({**server, "STUB_REVISION": revision}, "rollback")

    if ok:
        assert result.returncode == 0, result.stderr
        assert (home / "Lead_Gen" / "old_file_removed_from_repo.txt").exists()
        assert (home / "Lead_Gen.prev" / "DEPLOYED_COMMIT").exists()
    else:
        assert result.returncode == 1
        assert "which the previous version does not know" in result.stderr
        assert (home / "Lead_Gen" / "DEPLOYED_COMMIT").exists()
