"""Publish the committed server release to a local, independent Git branch."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[1]
BRANCH = "refs/heads/deploy-server"
TRACKING = "refs/remotes/origin/deploy-server"


def git(*args, cwd=ROOT, env=None):
    return subprocess.check_output(
        ["git", "-c", "core.autocrlf=false", *args], cwd=cwd, env=env,
    ).decode("utf-8").strip()


def release_tree(source, temp):
    # Run the same allowlisted builder as the zip release, from committed files
    # only. Never copy a developer's live server directory or untracked config.
    snapshot = temp / "source.zip"
    git("archive", "--format=zip", "-o", snapshot, source, "auth_service", "core")
    with zipfile.ZipFile(snapshot) as archive:
        archive.extractall(temp / "source")
    auth = temp / "source/auth_service"
    package = temp / "release.zip"
    subprocess.run(
        [sys.executable, "-I", "-B", auth / "tools/build_release.py", package],
        cwd=auth, check=True,
    )
    with zipfile.ZipFile(package) as archive:
        archive.extractall(temp)
    release = temp / "respect-studio-auth"
    for name in (".gitattributes", ".gitignore"):
        shutil.copyfile(auth / name, release / name)
    (release / "SOURCE_REVISION").write_bytes((source + "\n").encode("ascii"))

    # Use a private index so that the developer's branch and staged work stay intact.
    env = dict(os.environ, GIT_DIR=git("rev-parse", "--absolute-git-dir"),
               GIT_WORK_TREE=str(release), GIT_INDEX_FILE=str(temp / "index"))

    def stage(*args):
        return git(*args, cwd=release, env=env)

    stage("read-tree", "--empty")
    stage("add", "--all", "--", ".")
    stage("update-index", "--chmod=+x", "--", "deploy/install.sh")
    expected = {p.relative_to(release).as_posix() for p in release.rglob("*") if p.is_file()}
    if set(stage("ls-files", "-z").rstrip("\0").split("\0")) != expected:
        raise SystemExit("Git 文件清单与部署包不一致，请检查忽略规则。")
    return stage("write-tree")


def main():
    if "branch " + BRANCH in git("worktree", "list", "--porcelain").splitlines():
        raise SystemExit("deploy-server 正在工作区中使用，请先切回源码分支。")
    source = git("rev-parse", "HEAD")
    refs = dict(line.split() for line in git(
        "for-each-ref", "--format=%(refname) %(objectname)", BRANCH, TRACKING,
    ).splitlines())
    local, remote = refs.get(BRANCH), refs.get(TRACKING)
    parent = local or remote
    if local and remote and local != remote:
        base = git("merge-base", local, remote)
        if base == local:
            parent = remote
        elif base != remote:
            raise SystemExit("部署分支已分叉，请先核对本地与远端的发布记录。")

    with tempfile.TemporaryDirectory() as temp:
        tree = release_tree(source, Path(temp).resolve())
    target = parent
    if not parent or tree != git("rev-parse", parent + "^{tree}"):
        parents = ["-p", parent] if parent else []
        target = git("commit-tree", tree, *parents, "-m", "Deploy server from " + source)
    if local != target:
        git("update-ref", "-m", "Prepare server from " + source,
            BRANCH, target, local or "0" * len(source))
    print(f"deploy-server {target}  source {source}")


if __name__ == "__main__":
    main()
