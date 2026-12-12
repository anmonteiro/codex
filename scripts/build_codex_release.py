#!/usr/bin/env python3
"""Build and install the local fork with an upstream-compatible version."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen
import uuid


REPO_ROOT = Path(__file__).resolve().parents[1]
LATEST_RELEASE_URL = "https://api.github.com/repos/openai/codex/releases/latest"
STABLE_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
WORKSPACE_VERSION = re.compile(
    r"(?ms)(^\[workspace\.package\][^\n]*\n(?:(?!^\[).)*?"
    r'^[ \t]*version[ \t]*=[ \t]*")[^"\n]+(")'
)


def upstream_version(value: str) -> str:
    if value == "latest":
        return value
    version = value.removeprefix("rust-v")
    if (
        not STABLE_VERSION.fullmatch(version)
        or version == "0.0.0"
        or any(int(part) > 2**64 - 1 for part in version.split("."))
    ):
        raise argparse.ArgumentTypeError("expected latest, X.Y.Z, or rust-vX.Y.Z")
    return version


def resolve_version(value: str) -> str:
    version = upstream_version(value)
    if version != "latest":
        return version
    request = Request(
        LATEST_RELEASE_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "codex-local-build",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            release = json.load(response)
        tag = release["tag_name"]
        if (
            release.get("draft") is not False
            or release.get("prerelease") is not False
            or not isinstance(tag, str)
            or not tag.startswith("rust-v")
        ):
            raise ValueError("the latest release is not a stable Codex CLI release")
        version = upstream_version(tag)
        if version == "latest":
            raise ValueError("the latest release has no numeric version")
        return version
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        argparse.ArgumentTypeError,
    ) as error:
        raise RuntimeError(
            "Could not resolve OpenAI's latest stable release; "
            "use --upstream-version X.Y.Z to pin a release."
        ) from error


def git(repo: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.PIPE,
        **kwargs,
    )


def git_text(repo: Path, *args: str) -> str:
    return git(repo, *args).stdout.decode().strip()


def has_ref(repo: Path, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def prepare_upstream(repo: Path, args: argparse.Namespace, version: str) -> str:
    tag = f"refs/tags/rust-v{version}"
    main = f"refs/remotes/{args.upstream_remote}/main"
    if (
        args.upstream_version == "latest"
        or args.update_upstream
        or not has_ref(repo, tag)
        or not has_ref(repo, main)
    ):
        git(
            repo,
            "fetch",
            "--no-tags",
            "--",
            args.upstream_remote,
            f"refs/heads/main:{main}",
            f"{tag}:{tag}",
        )
    # Release branches contain version bumps and backports, so the tag itself
    # need not be an ancestor of a fork maintained on upstream main.
    base = git_text(repo, "merge-base", tag, main)
    if args.update_upstream:
        if git_text(repo, "status", "--porcelain", "--untracked-files=no"):
            raise RuntimeError(
                "--update-upstream requires a clean index and tracked files; "
                "commit or stash your changes first."
            )
        if args.dry_run:
            print(f"Would rebase the current branch onto {main}", flush=True)
            return base
        git(repo, "rebase", main)
    contains_base = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", base, "HEAD"],
        check=False,
    )
    if contains_base.returncode != 0:
        raise RuntimeError(
            f"The fork does not contain the upstream base of rust-v{version}. "
            "Update it first, or use --update-upstream to fetch and rebase."
        )
    return base


def stamp_workspace(path: Path, version: str) -> None:
    contents, count = WORKSPACE_VERSION.subn(
        lambda match: match[1] + version + match[2], path.read_text(), count=1
    )
    if count != 1:
        raise RuntimeError(f"No [workspace.package].version found in {path}")
    path.write_text(contents)


@contextmanager
def build_worktree(repo: Path, head: str, patch: bytes, untracked: list[str]):
    # A sibling keeps git cow's APFS clones on the source checkout's volume.
    parent = Path(tempfile.mkdtemp(prefix=f".{repo.name}-release-", dir=repo.parent))
    tree = parent / "source"
    branch = f"codex-local-build/{uuid.uuid4().hex}"
    try:
        # git cow does not support --detach; use a private, disposable branch.
        git(repo, "cow", "add", "-b", branch, str(tree), head)
        git(tree, "restore", "--source", head, "--staged", "--worktree", "--", ".")
        if patch:
            git(tree, "apply", "--binary", "--whitespace=nowarn", "-", input=patch)
        for name in untracked:
            source = repo / name
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                target.unlink()
            shutil.copy2(source, target, follow_symlinks=False)
        yield tree
    finally:
        if (tree / ".git").exists():
            git(repo, "worktree", "remove", "--force", str(tree))
        # git cow may also register a template under parent/.git-cow. Remove
        # only worktrees inside our private directory, not other user worktrees.
        for field in git(repo, "worktree", "list", "--porcelain", "-z").stdout.split(
            b"\0"
        ):
            if field.startswith(b"worktree "):
                path = Path(os.fsdecode(field[len(b"worktree ") :]))
                if path.resolve().is_relative_to(parent.resolve()):
                    git(repo, "worktree", "remove", "--force", str(path))
        if has_ref(repo, f"refs/heads/{branch}"):
            git(repo, "branch", "-D", branch)
        shutil.rmtree(parent)


def build_package(
    repo: Path,
    tree: Path,
    package: Path,
    version: str,
    package_args: list[str],
) -> None:
    builder = str(tree / "scripts/build_codex_package.py")
    if shutil.which("nix"):
        command = ["nix", "develop", str(tree), "-c", "python3", builder]
    elif shutil.which("cargo"):
        command = [sys.executable, builder]
    else:
        raise RuntimeError("cargo is not on PATH and nix is unavailable")
    rg_binary = shutil.which("rg")
    if rg_binary and not any(
        arg.split("=", 1)[0] == "--rg-bin" for arg in package_args
    ):
        package_args = ["--rg-bin", rg_binary, *package_args]
    environment = {
        **os.environ,
        "CODEX_REPO_ROOT": str(tree),
        # Keep compiled artifacts after the temporary source worktree is removed.
        "CARGO_TARGET_DIR": str(
            Path(
                os.environ.get(
                    "CARGO_TARGET_DIR", repo / "codex-rs/target/release-thin"
                )
            ).resolve()
        ),
    }
    subprocess.run(
        [
            *command,
            "--cargo-profile",
            "release",
            *package_args,
            "--package-version",
            version,
            "--package-dir",
            str(package),
        ],
        env=environment,
        check=True,
    )
    sign_package(tree, package)
    expected = f"codex-cli {version}"
    actual = subprocess.check_output(
        [str(package / "bin/codex"), "--version"], text=True
    ).strip()
    metadata = json.loads((package / "codex-package.json").read_text())
    if actual != expected or metadata.get("version") != version:
        raise RuntimeError(
            f"Built package version mismatch: expected {expected!r}, got {actual!r} "
            f"with manifest version {metadata.get('version')!r}; "
            "the package has not been installed."
        )


def sign_package(tree: Path, package: Path) -> None:
    if sys.platform != "darwin":
        return
    print("Code-signing package binaries", flush=True)
    for name in ("codex", "codex-code-mode-host"):
        subprocess.run(
            [
                "codesign",
                "--force",
                "--sign",
                "-",
                "--identifier",
                name,
                "--entitlements",
                str(
                    tree
                    / ".github/scripts/macos-signing"
                    / f"{name}.entitlements.plist"
                ),
                str(package / "bin" / name),
            ],
            check=True,
        )


def install_package(package: Path, install_dir: Path) -> None:
    install_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".codex-install-", dir=install_dir) as temp:
        for name in ("codex", "codex-code-mode-host"):
            link = Path(temp) / name
            link.symlink_to(package / "bin" / name)
            os.replace(link, install_dir / name)


def parse_args(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(
        prog="scripts/build-install.sh",
        description=__doc__,
        allow_abbrev=False,
        epilog=(
            "Other arguments are forwarded to build_codex_package.py. "
            "CODEX_INSTALL_DIR (or CODEX_INSTALL_BIN_DIR) and "
            "CODEX_LOCAL_PACKAGE_ROOT override install paths."
        ),
    )
    parser.add_argument(
        "--upstream-version",
        type=upstream_version,
        default="latest",
        metavar="VERSION",
        help="upstream stable version or latest (default); accepts rust-vX.Y.Z tags",
    )
    parser.add_argument(
        "--upstream-remote", default="openai", help="upstream Git remote"
    )
    parser.add_argument(
        "--update-upstream",
        action="store_true",
        help="fetch and rebase the current branch onto upstream main before building",
    )
    parser.add_argument(
        "--update-daemon",
        action="store_true",
        help="switch the app-server daemon to the installed package after a successful build",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve and check the release without building, rebasing, or installing",
    )
    args, package_args = parser.parse_known_args(argv)
    reserved = {
        "--package-version",
        "--package-dir",
        "--variant",
        "--entrypoint-bin",
        "--code-mode-host-bin",
        "--exec-server-bin",
    }
    for arg in package_args:
        if arg.split("=", 1)[0] in reserved:
            parser.error(
                f"{arg.split('=', 1)[0]} is managed by this source-build wrapper"
            )
    return args, package_args


def main(argv: list[str] | None = None, *, repo: Path = REPO_ROOT) -> int:
    args, package_args = parse_args(argv)
    version = resolve_version(args.upstream_version)
    base = prepare_upstream(repo, args, version)
    head = git_text(repo, "rev-parse", "HEAD")
    patch = git(repo, "diff", "--binary", "HEAD", "--").stdout
    untracked = [
        os.fsdecode(name)
        for name in git(
            repo, "ls-files", "--others", "--exclude-standard", "-z"
        ).stdout.split(b"\0")
        if name
    ]
    build_version = f"{version}+fork.{head[:12]}"
    if patch or untracked:
        build_version += ".dirty"
    print(f"Upstream release: rust-v{version} (main base {base[:12]})", flush=True)
    print(f"Build version: {build_version}", flush=True)
    if args.dry_run:
        return 0

    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    package_root = Path(
        os.environ.get("CODEX_LOCAL_PACKAGE_ROOT", codex_home / "packages/local")
    )
    install_dir = Path(
        os.environ.get("CODEX_INSTALL_DIR")
        or os.environ.get("CODEX_INSTALL_BIN_DIR")
        or Path.home() / "bin"
    ).resolve()
    releases = package_root.resolve() / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    package = Path(tempfile.mkdtemp(prefix="local.", dir=releases))
    retain_package = False
    try:
        with build_worktree(repo, head, patch, untracked) as tree:
            stamp_workspace(tree / "codex-rs/Cargo.toml", build_version)
            build_package(repo, tree, package, build_version, package_args)
        # Retain this package once any installation link may point to it, even
        # if a later link replacement or the daemon update fails.
        retain_package = True
        install_package(package, install_dir)
        print(f"Installed Codex package: {package}", flush=True)
        print(f"CLI: {install_dir / 'codex'}", flush=True)
        daemon_command = [
            str(install_dir / "codex"),
            "app-server",
            "daemon",
            "update",
            "--from-cli",
        ]
        if args.update_daemon:
            subprocess.run(daemon_command, check=True)
        else:
            print(f"To switch the running daemon:\n  {shlex.join(daemon_command)}")
    finally:
        if not retain_package:
            shutil.rmtree(package)
    return 0


if __name__ == "__main__":

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Build interrupted.", file=sys.stderr)
        raise SystemExit(130)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
