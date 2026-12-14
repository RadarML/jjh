"""The repositories a `jjh` command works on."""

from dataclasses import dataclass, replace
from pathlib import Path

from .github import GhCli, GitHub, PullRequest, RepoInfo
from .jj import JJ, MIN_VERSION, NOT_DIFFBASE, Bookmark, Commit, GraphNode, bookmark_rev, quote
from .run import JJHError, Runner
from .stack import Snapshot, merged_elsewhere, render_graph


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

    def merges_on_trunk(self, prs: list[PullRequest]) -> frozenset[str]:
        """The merge commits of merged PRs that are on trunk.

        A PR in a stack merged in one go can land on trunk while GitHub still
        reports the PR below it as its base. A merge commit that was never
        fetched, because it only lived on a deleted branch, isn't on trunk.
        """
        oids = sorted({pr.merge_oid for pr in prs if pr.state == "MERGED" and pr.merge_oid})
        if not oids:
            return frozenset()
        merges = " | ".join(f"present({o})" for o in oids)
        return frozenset(c.commit_id for c in self.jj.log(f"({merges}) & ::trunk()"))

    def recovered_merges(
        self, prs: list[PullRequest], bookmarks: dict[str, Bookmark],
        merges_on_trunk: frozenset[str],
    ) -> frozenset[str]:
        """The merge commits of accidental merges that their base branch no longer contains.

        An accidental merge puts GitHub's squash commit on the branch of the PR
        below. Both ways to recover remove that commit: undoing the merge abandons
        it, and keeping the merge squashes it into the lower PR's commit. A rebase
        rewrites the squash commit but keeps its change id, so the merge counts as
        recovered only when no commit with that change id is in the base branch,
        locally or on the remote. A squash commit that was never fetched counts
        as not recovered.
        """
        default = self.repo.default_branch
        suspects = [
            pr for pr in prs
            if pr.merge_oid and merged_elsewhere(pr, default, bookmarks, merges_on_trunk)]
        if not suspects:
            return frozenset()
        merges = " | ".join(f"present({pr.merge_oid})" for pr in suspects)
        changes = {c.commit_id: c.change_id for c in self.jj.log(merges)}
        recovered: set[str] = set()
        for pr in suspects:
            change = changes.get(pr.merge_oid)
            if change is None:
                continue
            # `change_id()` misses a commit abandoned locally but still on the remote
            # branch, since jj hides it, so compare change ids here instead.
            base = (
                f"{bookmark_rev(pr.base)} | remote_bookmarks(exact:{quote(pr.base)}, "
                f"remote=exact:{quote(self.jj.remote)})")
            if change not in {c.change_id for c in self.jj.log(f"trunk()..({base})")}:
                recovered.add(pr.merge_oid)
        return frozenset(recovered)

    def snapshot(
        self, prs: list[PullRequest] | None = None, extra: str | None = None,
    ) -> Snapshot:
        """Read the current commits, bookmarks and PRs.

        Args:
            prs: reuse an earlier PR listing instead of querying GitHub.
            extra: revset of more commits to include, with their ancestors.
        """
        if prs is None:
            prs = self.gh.pull_requests()
        bookmarks = self.jj.bookmarks()
        on_trunk = self.merges_on_trunk(prs)
        return Snapshot(
            repo=self.repo, bookmarks=bookmarks,
            commits=self._snapshot_commits(extra), prs=prs, merges_on_trunk=on_trunk,
            recovered_merges=self.recovered_merges(prs, bookmarks, on_trunk))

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
