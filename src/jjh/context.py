"""The repositories a `jjh` command works on."""

from dataclasses import dataclass, replace
from pathlib import Path

from .github import GhCli, GitHub, PullRequest, RepoInfo
from .jj import JJ, MIN_VERSION, NOT_DIFFBASE, Commit, GraphNode, bookmark_rev, quote
from .run import JJHError, Runner
from .stack import Snapshot, render_graph


@dataclass
class Context:
    """The jj and GitHub repositories a command works on.

    Attributes:
        jj: jj command wrapper.
        gh: GitHub access.
        dry_run: print mutating commands instead of running them.
    """

    jj: JJ
    gh: GitHub
    dry_run: bool = False

    @classmethod
    def create(
        cls, *, dry_run: bool = False, remote: str = "origin", cwd: Path | None = None,
    ) -> "Context":
        """Set up a context for the repository containing `cwd`."""
        runner = Runner(cwd=cwd, dry_run=dry_run)
        jj = JJ(run=runner, remote=remote)
        version = jj.version()
        if version < MIN_VERSION:
            raise JJHError(
                f"jj {'.'.join(map(str, version))} is too old; jjh needs "
                f"{'.'.join(map(str, MIN_VERSION))} or newer")
        root = Path(jj.root())
        if not (root / ".git").exists():
            raise JJHError(
                f"{root} is not a colocated jj repository; run `jj git init --colocate`")
        return cls(jj=jj, gh=GhCli(run=Runner(cwd=root, dry_run=dry_run)), dry_run=dry_run)

    @property
    def repo(self) -> RepoInfo:
        """The GitHub repository."""
        return self.gh.repo()

    @property
    def _bookmarks(self) -> str:
        """Revset of every local bookmark and every bookmark on the remote."""
        return f"bookmarks() | remote_bookmarks(remote=exact:{quote(self.jj.remote)})"

    def _snapshot_commits(self, extra: str | None = None) -> dict[str, Commit]:
        """Every commit between trunk and a bookmark, local or remote, or `extra`."""
        heads = self._bookmarks
        if extra:
            heads += f" | ({extra})"
        return {c.commit_id: c for c in self.jj.log(f"trunk()..({heads})")}

    def snapshot(
        self, prs: list[PullRequest] | None = None, extra: str | None = None,
    ) -> Snapshot:
        """Read the current commits, bookmarks and PRs.

        Args:
            prs: reuse an earlier PR listing instead of querying GitHub.
            extra: revset of more commits to include, with their ancestors.
        """
        return Snapshot(
            repo=self.repo, bookmarks=self.jj.bookmarks(),
            commits=self._snapshot_commits(extra),
            prs=self.gh.pull_requests() if prs is None else prs)

    def graph_text(self, snap: Snapshot, head: str) -> str:
        """Render the graph for the PR whose head commit is `head`.

        Shows the PR graph's published bookmarks, without diffbases, and main
        once at the bottom. After a landing, part of a graph can sit on a newer
        main than the rest. Only the oldest main commit is drawn, and jj
        connects the other edges to it.

        Only commits below a bookmark count: an unbookmarked descendant, such
        as a scratch merge in another workspace, doesn't join graphs together.
        A bookmark is published if it exists on the remote, and is drawn where
        it is locally. Unpublished bookmarks aren't drawn, since reviewers
        can't open them, but their commits still connect the graph.
        """
        remote = quote(self.jj.remote)
        graph = f"trunk()..((roots(trunk()..{head})::) & ::({self._bookmarks}))"
        published = {name for name, b in snap.bookmarks.items() if b.remote}
        local = " | ".join(
            bookmark_rev(name) for name, b in snap.bookmarks.items() if b.local and b.remote)
        shown = (
            f"(({graph}) & ({local or 'none()'} | "
            f"untracked_remote_bookmarks(remote=exact:{remote})) {NOT_DIFFBASE})"
            f" | roots(parents({graph}) & ::trunk())")
        lines = [
            replace(line, bookmarks=tuple(n for n in line.bookmarks if n in published))
            if isinstance(line, GraphNode) else line
            for line in self.jj.graph(shown, current=head)]
        return render_graph(lines, snap.open_prs, snap.repo)
