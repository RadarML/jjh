"""Fixtures: a real jj repository with a bare git remote, and a fake GitHub."""

import os
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from jjh.context import Context
from jjh.github import PullRequest, RepoInfo
from jjh.jj import JJ
from jjh.run import Runner

requires_jj = pytest.mark.skipif(shutil.which("jj") is None, reason="jj is not installed")

URL = "https://github.com/example/repo"


def link(n: int, head: str) -> str:
    return f'<a href="{URL}/pull/{n}">#{n} {head}</a>'


EXAMPLE_GRAPH = f"""\
@  {link(94, "dev/examples")}: Add example configs
├─╮
│ ○  {link(90, "fix/empty-input")}: Handle empty input files
○ │  {link(93, "docs/parser")}: Document the parser
○ │  {link(92, "dev/parser-cli")}: Add a command line for the parser
○ │  {link(91, "dev/parser")}: Add a config parser
├─╯
○  {link(96, "ci/test-all-prs")}: Run CI on every pull request
◆  main"""


@dataclass
class FakeGitHub:
    """In-memory stand-in for [`GhCli`][jjh.github.GhCli]."""

    info: RepoInfo = field(default_factory=lambda: RepoInfo(URL, "main", "me"))
    prs: dict[int, PullRequest] = field(default_factory=dict)
    calls: list[tuple] = field(default_factory=list)
    next_number: int = 1

    def repo(self) -> RepoInfo:
        return self.info

    def pull_requests(self) -> list[PullRequest]:
        return sorted(self.prs.values(), key=lambda p: p.number)

    def add(self, number: int, head: str, base: str, title: str = "", body: str = "",
            author: str = "me", draft: bool | None = None) -> PullRequest:
        pr = PullRequest(
            number, head, base, title, body, author,
            is_draft=base != "main" if draft is None else draft)
        self.prs[number] = pr
        self.next_number = max(self.next_number, number + 1)
        return pr

    def create(self, head, base, title, body, draft, reviewers=()) -> int:
        n = self.next_number
        self.add(n, head, base, title, body, draft=draft)
        self.calls.append(("create", n, base, draft))
        return n

    def edit(self, number, *, title=None, body=None, base=None) -> None:
        changes = {k: v for k, v in [("title", title), ("body", body), ("base", base)]
                   if v is not None}
        self.prs[number] = replace(self.prs[number], **changes)
        self.calls.append(("edit", number, tuple(sorted(changes))))

    def ready(self, number) -> None:
        self.prs[number] = replace(self.prs[number], is_draft=False)
        self.calls.append(("ready", number))

    def draft(self, number) -> None:
        self.prs[number] = replace(self.prs[number], is_draft=True)
        self.calls.append(("draft", number))

    def merge(self, number: int, merge_oid: str = "") -> None:
        self.prs[number] = replace(self.prs[number], state="MERGED", merge_oid=merge_oid)

    def edits(self) -> list[tuple]:
        return [c for c in self.calls if c[0] == "edit"]


@dataclass
class Repo:
    """A colocated jj repository cloned from a bare git remote."""

    root: Path
    path: Path
    env: dict[str, str]
    gh: FakeGitHub

    def jj(self, *args: str) -> str:
        return subprocess.run(
            ["jj", "--no-pager", "--color=never", *args], cwd=self.path, env=self.env,
            check=True, capture_output=True, text=True).stdout

    def git_remote(self, *args: str) -> str:
        """Run git in a scratch clone of the remote (to act as GitHub)."""
        scratch = self.root / "github"
        if not scratch.exists():
            subprocess.run(
                ["git", "clone", "-q", str(self.root / "remote.git"), str(scratch)],
                check=True, capture_output=True)
        return subprocess.run(
            ["git", "-c", "user.name=GitHub", "-c", "user.email=gh@example.com", *args],
            cwd=scratch, check=True, capture_output=True, text=True).stdout

    def ctx(self) -> Context:
        runner = Runner(cwd=self.path, echo=False, env=self.env)
        return Context(jj=JJ(run=runner), gh=self.gh)

    def commit(self, *parents: str, message: str, bookmark: str | None = None,
               file: str | None = None) -> None:
        """Create a commit on `parents` that adds one file."""
        self.jj("new", *parents, "-m", message)
        name = file or (bookmark or message).replace("/", "_").replace(" ", "_")
        (self.path / name).write_text(message + "\n")
        if bookmark:
            self.jj("bookmark", "create", bookmark, "-r", "@")

    def clone(self, name: str) -> "Repo":
        """Another clone of the same remote, sharing the fake GitHub."""
        path = self.root / name
        subprocess.run(
            ["jj", "git", "clone", "--colocate", str(self.root / "remote.git"), str(path)],
            env=self.env, check=True, capture_output=True)
        return Repo(self.root, path, self.env, self.gh)

    def target(self, bookmark: str) -> str:
        return self.jj("log", "--no-graph", "-r", f'bookmarks(exact:"{bookmark}")',
                       "-T", "commit_id").strip()


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    config = tmp_path / "jjconfig.toml"
    config.write_text(
        'user.name = "Me"\nuser.email = "me@example.com"\n'
        '[ui]\ncolor = "never"\npaginate = "never"\n')
    env = {
        "JJ_CONFIG": str(config), "HOME": str(tmp_path), "PATH": _path(),
        "GIT_CONFIG_GLOBAL": "/dev/null"}
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "remote.git")],
                   check=True)
    subprocess.run(["jj", "git", "clone", "--colocate", str(tmp_path / "remote.git"),
                    str(tmp_path / "work")], env=env, check=True, capture_output=True)
    r = Repo(tmp_path, tmp_path / "work", env, FakeGitHub())
    (r.path / "README").write_text("hi\n")
    r.jj("describe", "-m", "init")
    r.jj("bookmark", "create", "main", "-r", "@")
    r.jj("git", "push", "-b", "main")
    r.jj("new")
    return r


def _path() -> str:
    return os.environ.get("PATH", "")


def remote_branches(repo) -> set[str]:
    out = repo.git_remote("ls-remote", "--heads", "origin")
    return {line.split("refs/heads/", 1)[1] for line in out.splitlines()}


def parents(repo, rev: str) -> list[str]:
    out = repo.jj("log", "--no-graph", "-r", f"parents({rev})", "-T",
                  'local_bookmarks.map(|b| b.name()).join(",") ++ "\\n"')
    return sorted(out.split())


def squash_merge(repo, number: int, retarget: dict[int, str] | None = None) -> None:
    """Squash-merge a PR on the fake GitHub and delete its branch."""
    head = repo.gh.prs[number].head
    repo.git_remote("fetch", "-q", "--prune", "origin")
    repo.git_remote("checkout", "-q", "-B", "main", "origin/main")
    repo.git_remote("merge", "-q", "--squash", f"origin/{head}")
    repo.git_remote("commit", "-q", "-m", f"{repo.gh.prs[number].title} (#{number})")
    repo.git_remote("push", "-q", "origin", "main")
    repo.git_remote("push", "-q", "origin", "--delete", head)
    repo.gh.merge(number, repo.git_remote("rev-parse", "HEAD").strip())
    for n, base in (retarget or {}).items():
        repo.gh.edit(n, base=base)


EXAMPLE_PRS = {
    96: ("ci/test-all-prs", "Run CI on every pull request"),
    91: ("dev/parser", "Add a config parser"),
    92: ("dev/parser-cli", "Add a command line for the parser"),
    93: ("docs/parser", "Document the parser"),
    90: ("fix/empty-input", "Handle empty input files"),
    94: ("dev/examples", "Add example configs"),
}


@pytest.fixture
def example(repo: Repo) -> Repo:
    """The PR graph from the docs: #94 merges #93's stack and #90 through a diffbase."""
    t = EXAMPLE_PRS
    repo.commit("main", message=t[96][1], bookmark=t[96][0])
    repo.commit(t[96][0], message=t[91][1], bookmark=t[91][0])
    repo.commit(t[91][0], message=t[92][1], bookmark=t[92][0])
    repo.commit(t[92][0], message=t[93][1], bookmark=t[93][0])
    repo.commit(t[96][0], message=t[90][1] + "\n\nEmpty files used to crash.", bookmark=t[90][0])
    repo.jj("new", t[93][0], t[90][0], "-m", "JJ_MERGE_DIFFBASE: dev/examples")
    repo.jj("bookmark", "create", "jj-diffbase/dev/examples", "-r", "@")
    repo.commit("jj-diffbase/dev/examples", message=t[94][1], bookmark=t[94][0])
    repo.jj("new")
    repo.jj("git", "push", "--all")
    bases = {96: "main", 91: t[96][0], 92: t[91][0], 93: t[92][0], 90: t[96][0],
             94: "jj-diffbase/dev/examples"}
    for n, (head, title) in t.items():
        repo.gh.add(n, head, bases[n], title=title, body="old body")
    repo.gh.next_number = 97
    return repo


STACK = ["dev/a", "dev/b", "dev/c"]


def merge_stack_in_one_go(repo) -> None:
    """Push a three-PR stack, each PR based on the one below it, and squash-merge it
    onto main top-down in one go, as GitHub does for a stack merged at once: every
    PR keeps the one below it as its base. The local bookmarks stay, untracked, as
    after a fetch that saw GitHub delete the branches."""
    below = "main"
    for n, head in enumerate(STACK, 1):
        repo.commit(below, message=f"Add {head}", bookmark=head)
        below = head
    repo.jj("new")
    repo.jj("git", "push", "--all")
    below = "main"
    for n, head in enumerate(STACK, 1):
        repo.gh.prs[n] = replace(
            repo.gh.add(n, head, below, title=f"Add {head}"), head_oid=repo.target(head))
        below = head
    repo.jj("bookmark", "untrack", *(f"{b}@origin" for b in STACK))
    for n in range(1, len(STACK) + 1):
        squash_merge(repo, n)


def merge_into_lower(repo) -> str:
    """Open #1 dev/a on main and #2 dev/b on dev/a, then merge #2 into dev/a by accident.

    Returns:
        The commit id of GitHub's squash commit, which the local repo has fetched.
    """
    repo.commit("main", message="Add a", bookmark="dev/a")
    repo.commit("dev/a", message="Add b", bookmark="dev/b")
    repo.jj("git", "push", "--all")
    repo.gh.add(1, "dev/a", "main")
    repo.gh.add(2, "dev/b", "dev/a")
    repo.git_remote("fetch", "-q", "origin")
    repo.git_remote("checkout", "-q", "-B", "dev/a", "origin/dev/a")
    repo.git_remote("merge", "-q", "--squash", "origin/dev/b")
    repo.git_remote("commit", "-q", "-m", "Add b (#2)")
    repo.git_remote("push", "-q", "origin", "dev/a", ":dev/b")
    squash = repo.git_remote("rev-parse", "HEAD").strip()
    repo.gh.merge(2, squash)
    repo.jj("git", "fetch")
    return squash
