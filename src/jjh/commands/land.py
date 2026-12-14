"""`jjh land`: clean up after PRs have been merged on GitHub."""

from dataclasses import dataclass, field

from jjh.context import Context
from jjh.jj import bookmark_rev
from jjh.run import info, warn
from jjh.stack import landed_on_trunk, merged_elsewhere

from .diffbase import diffbase_owner, diffbase_rm
from .sync import sync


@dataclass
class LandResult:
    """What `land` did.

    Attributes:
        landed: PR numbers whose commits were rebased away.
        diffbases: PRs whose diffbase was removed, by bookmark.
        retargeted: PR numbers whose base was changed.
        readied: PR numbers marked ready for review.
    """

    landed: list[int] = field(default_factory=list)
    diffbases: list[str] = field(default_factory=list)
    retargeted: list[int] = field(default_factory=list)
    readied: list[int] = field(default_factory=list)


def _mine(ctx: Context, candidates: dict[int, list[str]]) -> tuple[str | None, set[str]]:
    """The revset of the candidates that are ours to rebase, and their commit ids."""
    extra = " | ".join(f"present({i})" for ids in candidates.values() for i in ids)
    if not extra:
        return None, set()
    # A merged PR's head may already be hidden (landed by an earlier run). Naming a
    # hidden commit by id makes jj treat it as visible in `mutable()` and `all()`,
    # so restrict to ancestors of the visible heads explicitly.
    # Only mutable commits are ours to rebase: a teammate's merged PR can still be
    # in the snapshot below their other branches, which are immutable for us.
    visible = f"({extra}) & ::visible_heads() & mutable()"
    return visible, {c.commit_id for c in ctx.jj.log(visible)}


def land(ctx: Context) -> LandResult:
    """Rebase what's left onto trunk after PRs were merged on GitHub.

    Args:
        ctx: repository context.
    """
    result = LandResult()
    before = ctx.jj.bookmarks()
    ctx.jj.fetch()
    prs = ctx.gh.pull_requests()
    default = ctx.repo.default_branch

    # Find the local commits of merged PRs.
    on_trunk = ctx.merges_on_trunk(prs)
    recovered = ctx.recovered_merges(prs, before, on_trunk)
    candidates: dict[int, list[str]] = {}
    for pr in prs:
        if not landed_on_trunk(pr, default, on_trunk):
            if merged_elsewhere(pr, default, before, on_trunk, recovered):
                warn(
                    f"#{pr.number} {pr.head} was merged into {pr.base}, not {default}; "
                    "see 'Recovering from an accidental merge' in the docs")
            continue
        ids = [i for i in (pr.head_oid, before.get(pr.head) and before[pr.head].target) if i]
        if ids:
            candidates[pr.number] = ids
    visible, mine = _mine(ctx, candidates)

    # A commit that is its PR's merged head landed in full, whatever a jj rebase of
    # it gives: jj can fail to merge edits that GitHub merged cleanly.
    full = {pr.head_oid for pr in prs if pr.state == "MERGED"}
    # A commit changed after its last push has the merged head as an earlier version.
    # Only the changes since then are left to rebase: rebasing the whole commit
    # conflicts wherever they touch lines the PR changed. So split off what landed
    # into a commit below it, which is dropped like a merged head.
    unpushed: dict[str, str] = {}
    if not ctx.dry_run:
        heads = {pr.number: pr.head_oid for pr in prs}
        for n, ids in candidates.items():
            head = heads[n]
            local = next((i for i in ids if i in mine), None)
            if local is None or local == head or not head or head not in ctx.jj.evolog(local):
                continue
            if ctx.jj.same_tree(head, local):
                full.add(local)  # only its description changed
                continue
            change = ctx.jj.commit(local).change_id
            ctx.jj.new_insert_before(local, f"What landed in #{n}")
            below = ctx.jj.commit(f"parents({change})").commit_id
            ctx.jj.restore_keeping_descendants(head, below)
            below = ctx.jj.commit(f"parents({change})").commit_id
            candidates[n] = [below]
            full.add(below)
            unpushed[below] = change
        if unpushed:
            visible, mine = _mine(ctx, candidates)
    snap = ctx.snapshot(prs=prs, extra=visible)
    landed = {
        next(i for i in ids if i in mine): n
        for n, ids in candidates.items() if any(i in mine for i in ids)}
    merged = [c for c in landed if c in full]

    # Rebase each landed commit (and everything above it) onto trunk.
    roots = [
        c for c in landed
        if not any(o != c and o in snap.ancestors(c) for o in landed)]
    for c in roots:
        ctx.jj.rebase(snap.commits[c].change_id, "trunk()", skip_emptied=True)
    # Drop merged heads the rebase left behind. Abandoning one rebases its children
    # onto trunk with only their own changes, so its conflicts don't carry over.
    if merged:
        changes = " | ".join(f"present({snap.commits[c].change_id})" for c in merged)
        left = ctx.jj.log(f"({changes}) & mutable()")
        if left:
            ctx.jj.abandon(" | ".join(c.commit_id for c in left))
    result.landed = sorted(landed.values())
    # Fetching deletes a landed PR's bookmark only if it tracks the deleted branch.
    # An untracked one is left behind, and the rebase moved it onto trunk.
    heads = {pr.head for pr in prs if pr.number in result.landed}
    after = ctx.jj.bookmarks()
    stale = [h for h in sorted(heads) if h in after and after[h].local and not after[h].remote]
    if stale:
        revs = " | ".join(bookmark_rev(h) for h in stale)
        on_trunk = {b for c in ctx.jj.log(f"({revs}) & ::trunk()") for b in c.bookmarks}
        if gone := [h for h in stale if h in on_trunk]:
            ctx.jj.bookmark_forget(*gone)
    if not ctx.dry_run:
        for c, n in landed.items():
            if c in unpushed:
                if left := ctx.jj.log(f"present({unpushed[c]}) & mutable()"):
                    cid = left[0].change_id[:8]
                    warn(
                        f"#{n} landed without what you changed in {cid} after your last "
                        f"push; that's kept in {cid} on top of {default}. Check it with "
                        f"`jj show {cid}`: open a new PR for it, or `jj abandon` it")
                continue
            if c in merged:
                continue
            left = ctx.jj.log(f"present({snap.commits[c].change_id}) & mutable()")
            if left:
                cid = left[0].change_id[:8]
                warn(
                    f"#{n}'s commit {cid} still has changes after rebasing onto {default}, so "
                    f"what landed differs from your local version. Check it with `jj show {cid}`: "
                    "keep work that didn't land as a new change, or `jj abandon` it if "
                    f"{default} already has what you want")

    # Remove diffbases that are down to one unlanded parent.
    snap = ctx.snapshot(prs=prs)
    for d in snap.commits.values():
        if d.is_diffbase and sum(p in snap.commits for p in d.parents) <= 1:
            bookmark = diffbase_owner(d)
            if ctx.jj.log(f"present({bookmark_rev(bookmark)})"):
                diffbase_rm(ctx, bookmark, push=False)
                result.diffbases.append(bookmark)

    ctx.jj.push(tracked=True)
    if result.diffbases:
        ctx.jj.push(deleted=True)

    # Retarget PRs GitHub didn't, and mark PRs on trunk as ready.
    snap = ctx.snapshot()
    for pr in sorted(snap.open_prs.values(), key=lambda p: p.number):
        commit = snap.local_commit(pr.head)
        if commit is None:
            continue
        base = snap.expected_base(commit).name
        if base is not None and base != pr.base:
            ctx.gh.edit(pr.number, base=base)
            result.retargeted.append(pr.number)
        if (base or pr.base) == default and pr.is_draft:
            ctx.gh.ready(pr.number)
            result.readied.append(pr.number)

    sync(ctx, fetch=False)
    if result.landed:
        info(f"Landed: {', '.join(f'#{n}' for n in result.landed)}")
    else:
        info("No merged PRs to clean up.")
    return result
