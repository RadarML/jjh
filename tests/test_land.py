"""Integration tests for `jjh land`."""

from dataclasses import replace

from conftest import (
    STACK,
    merge_into_lower,
    merge_stack_in_one_go,
    parents,
    remote_branches,
    requires_jj,
    squash_merge,
)

from jjh.commands.check import find_problems
from jjh.commands.diffbase import diffbase_add
from jjh.commands.land import land
from jjh.commands.sync import sync

pytestmark = requires_jj


def test_land_bottom_up(example):
    ctx = example.ctx()
    sync(ctx, fetch=False)

    # GitHub retargets #91 itself; land must retarget #90.
    squash_merge(example, 96, retarget={91: "main"})
    result = land(ctx)
    assert result.landed == [96]
    assert parents(example, "dev/parser") == ["main"]
    assert parents(example, "fix/empty-input") == ["main"]
    assert example.gh.prs[90].base == "main"
    assert {90, 91} <= set(result.readied)
    assert not example.gh.prs[90].is_draft and not example.gh.prs[91].is_draft
    assert "#96" not in example.gh.prs[94].body
    assert find_problems(ctx.snapshot()) == []

    # Landing #90 leaves the diffbase with one unlanded parent: remove it.
    squash_merge(example, 90)
    result = land(ctx)
    assert result.landed == [90]
    assert result.diffbases == ["dev/examples"]
    assert parents(example, "dev/examples") == ["docs/parser"]
    # #94 still has #90's change, which it got through the diffbase.
    assert "fix_empty-input" in example.jj("file", "list", "-r", "dev/examples")
    assert example.gh.prs[94].base == "docs/parser"
    assert "jj-diffbase/dev/examples" not in remote_branches(example)
    assert find_problems(ctx.snapshot()) == []


def test_land_twice(example):
    """A landed commit is hidden after the first land; the second must not touch it."""
    ctx = example.ctx()
    sync(ctx, fetch=False)
    # GitHub reports the merged PR's head commit, which jj keeps as a hidden commit.
    example.gh.prs[96] = replace(example.gh.prs[96], head_oid=example.target("ci/test-all-prs"))
    squash_merge(example, 96, retarget={91: "main", 90: "main"})
    assert land(ctx).landed == [96]
    assert land(ctx).landed == []
    assert find_problems(ctx.snapshot()) == []


def test_graph_ends_in_one_main_after_partial_land(repo):
    """Landing one parent of a three-way merge moves the merge onto the new main but
    not its other parents; the graph still ends in a single `◆  main`."""
    ctx = repo.ctx()
    repo.commit("main", message="Add a", bookmark="dev/a")
    repo.commit("main", message="Add b", bookmark="dev/b")
    repo.commit("main", message="Fix c", bookmark="fix/c")
    repo.commit("dev/a", "dev/b", "fix/c", message="Merge all", bookmark="dev/m")
    repo.jj("git", "push", "--all")
    for n, head in enumerate(["dev/a", "dev/b", "fix/c"], 1):
        repo.gh.add(n, head, "main")
    repo.gh.add(4, "dev/m", "dev/a")
    diffbase_add(ctx, "dev/m")
    sync(ctx, fetch=False)

    squash_merge(repo, 3)
    assert land(ctx).diffbases == []  # two parents still unlanded
    for n in (1, 2, 4):
        graph = repo.gh.prs[n].body.split("<pre>\n", 1)[1].split("\nManaged with ", 1)[0]
        assert [line for line in graph.splitlines() if "◆" in line] == ["◆  main"]
        assert graph.endswith("◆  main")


def test_land_warns_only_about_adopted_branches(example, capsys):
    example.git_remote("push", "-q", "origin", "main:refs/heads/dev/theirs")
    example.jj("git", "fetch")
    example.gh.add(200, "dev/their-part", "dev/theirs")
    example.gh.merge(200)
    example.gh.add(201, "dev/oops", "dev/parser")
    example.gh.merge(201)
    land(example.ctx())
    err = capsys.readouterr().err
    assert "#201" in err and "#200" not in err


def test_land_stops_warning_after_undoing_a_merge(repo, capsys):
    squash = merge_into_lower(repo)
    land(repo.ctx())
    assert "#2 dev/b was merged into dev/a" in capsys.readouterr().err
    repo.jj("bookmark", "set", "dev/a", "-r", f"{squash}-", "--allow-backwards")
    repo.jj("abandon", squash)
    repo.jj("git", "push", "--tracked")
    land(repo.ctx())
    assert "#2" not in capsys.readouterr().err


def test_land_skips_merged_prs_under_untracked_branches(repo):
    """A teammate's squash-merged PR whose commit is still below their other
    branches is immutable (under untracked remote bookmarks): leave it alone."""
    scratch = repo.root / "github"
    repo.git_remote("checkout", "-q", "-b", "their/base", "origin/main")
    (scratch / "theirs").write_text("theirs\n")
    repo.git_remote("add", "theirs")
    repo.git_remote("commit", "-q", "-m", "Their change")
    head = repo.git_remote("rev-parse", "HEAD").strip()
    repo.git_remote("checkout", "-q", "-b", "their/top")
    (scratch / "more").write_text("more\n")
    repo.git_remote("add", "more")
    repo.git_remote("commit", "-q", "-m", "More of theirs")
    repo.git_remote("push", "-q", "origin", "their/base", "their/top")
    repo.jj("git", "fetch")
    repo.gh.prs[300] = replace(
        repo.gh.add(300, "their/base", "main", author="them"), head_oid=head)
    squash_merge(repo, 300)

    assert land(repo.ctx()).landed == []


def _edit_x(repo):
    """Push dev/x, which edits README, as #1, with GitHub's record of its head."""
    repo.commit("main", message="Edit x", bookmark="dev/x")
    (repo.path / "README").write_text("hi from x\n")
    repo.jj("git", "push", "--all")
    repo.gh.prs[1] = replace(repo.gh.add(1, "dev/x", "main"), head_oid=repo.target("dev/x"))


def _merge_x_onto_newer_main(repo):
    """Main edits README's line too; GitHub squash-merges #1 with a resolution that
    a jj rebase of #1 can't reproduce."""
    github = repo.root / "github"
    repo.git_remote("checkout", "-q", "-B", "main", "origin/main")
    (github / "README").write_text("hi from other\n")
    repo.git_remote("commit", "-qam", "Other edit (#9)")
    (github / "README").write_text("hi from x and other\n")
    (github / "dev_x").write_text("Edit x\n")
    repo.git_remote("add", "dev_x")
    repo.git_remote("commit", "-qam", "Edit x (#1)")
    repo.git_remote("push", "-q", "origin", "main", ":dev/x")
    repo.gh.merge(1)


def _conflicts(repo) -> str:
    return repo.jj("log", "--no-graph", "-r", "conflicts()", "-T", "commit_id")


def test_land_drops_merged_head_that_conflicts_with_main(repo, capsys):
    """The local commit is the PR's merged head, so it landed in full, even though
    rebasing it onto main conflicts. Its children move onto main without conflicts."""
    _edit_x(repo)
    repo.commit("dev/x", message="Add y", bookmark="dev/y")
    repo.jj("git", "push", "--all")
    repo.gh.add(2, "dev/y", "dev/x")
    _merge_x_onto_newer_main(repo)
    repo.gh.edit(2, base="main")

    assert land(repo.ctx()).landed == [1]
    assert parents(repo, "dev/y") == ["main"]
    assert _conflicts(repo) == ""
    assert repo.jj("file", "show", "-r", "dev/y", "README") == "hi from x and other\n"
    assert "still has changes" not in capsys.readouterr().err
    assert find_problems(repo.ctx().snapshot()) == []


def test_land_drops_merged_head_below_a_diffbase(repo, capsys):
    """Dropping a merged head keeps a diffbase's other parent."""
    ctx = repo.ctx()
    _edit_x(repo)
    repo.commit("main", message="Add z", bookmark="dev/z")
    repo.commit("dev/x", "dev/z", message="Add y", bookmark="dev/y")
    repo.jj("git", "push", "--all")
    repo.gh.add(2, "dev/z", "main")
    repo.gh.add(3, "dev/y", "dev/x")
    diffbase_add(ctx, "dev/y")
    sync(ctx, fetch=False)
    _merge_x_onto_newer_main(repo)

    result = land(ctx)
    assert result.landed == [1]
    assert result.diffbases == ["dev/y"]
    assert parents(repo, "dev/y") == ["dev/z"]
    assert _conflicts(repo) == ""
    assert repo.jj("file", "show", "-r", "dev/y", "README") == "hi from x and other\n"
    assert "still has changes" not in capsys.readouterr().err
    assert find_problems(ctx.snapshot()) == []


def test_land_warns_when_local_commit_changed_after_push(repo, capsys):
    """A commit changed after its last push isn't the merged head: keep what's left."""
    _edit_x(repo)
    repo.commit("dev/x", message="Add y", bookmark="dev/y")
    (repo.path / "late").write_text("late\n")
    repo.jj("squash", "--into", "dev/x", "late")
    _merge_x_onto_newer_main(repo)

    assert land(repo.ctx()).landed == [1]
    assert "after your last push" in capsys.readouterr().err
    left = repo.jj("log", "--no-graph", "-r", "parents(dev/y)", "-T", "description")
    assert left.startswith("Edit x")
    assert parents(repo, "parents(dev/y)") == ["main"]
    assert _conflicts(repo) == ""
    assert repo.jj("diff", "-r", "parents(dev/y)", "--name-only").split() == ["late"]


def test_land_keeps_only_unpushed_changes(repo, capsys):
    """Changes made after the last push that edit the PR's own lines are rebased
    onto main by themselves, without conflicts."""
    _edit_x(repo)
    (repo.path / "README").write_text("hi from x, later\n")
    squash_merge(repo, 1)

    assert land(repo.ctx()).landed == [1]
    assert "after your last push" in capsys.readouterr().err
    # The fetch conflicted dev/x: it moved locally, and was deleted on GitHub.
    x = 'mutable() & description(substring:"Edit x")'
    assert parents(repo, x) == ["main"]
    assert _conflicts(repo) == ""
    assert repo.jj("file", "show", "-r", x, "README") == "hi from x, later\n"
    assert repo.jj("diff", "-r", x, "--name-only").split() == ["README"]
    assert _log(repo, 'description(substring:"What landed")') == ""


def test_land_drops_commit_only_redescribed_after_push(repo, capsys):
    _edit_x(repo)
    repo.jj("describe", "-r", "dev/x", "-m", "Edit x, better")
    squash_merge(repo, 1)

    assert land(repo.ctx()).landed == [1]
    err = capsys.readouterr().err
    assert "after your last push" not in err and "still has changes" not in err
    assert _log(repo, 'mutable() & description(substring:"Edit x")') == ""


def _log(repo, revset: str, template: str = "description") -> str:
    return repo.jj("log", "--no-graph", "-r", revset, "-T", template)


def _land_last(repo, wip: str | None) -> None:
    """Land dev/a, the only PR, with an unbookmarked commit on top of it."""
    repo.commit("main", message="Add a", bookmark="dev/a")
    repo.jj("new", "-m", wip or "")
    if wip:
        (repo.path / "wip").write_text("wip\n")
    repo.jj("git", "push", "--all")
    repo.gh.add(1, "dev/a", "main", title="Add a")
    sync(repo.ctx(), fetch=False)
    squash_merge(repo, 1)
    assert land(repo.ctx()).landed == [1]
    assert _log(repo, "@-") == "Add a (#1)\n"
    assert _log(repo, 'mutable() & description(substring:"Add a")') == ""


def test_land_last_pr_moves_working_copy_to_new_main(repo):
    _land_last(repo, None)


def test_land_last_pr_keeps_work_on_top(repo):
    _land_last(repo, "Work in progress")
    assert _log(repo, "@") == "Work in progress\n"
    assert "wip" in repo.jj("file", "list", "-r", "@")


def test_fetch_abandons_deleted_branches_without_work_on_top(repo):
    theirs = 'description(substring:"Theirs")'
    repo.git_remote("checkout", "-q", "-b", "dev/theirs", "origin/main")
    repo.git_remote("commit", "-q", "--allow-empty", "-m", "Theirs")
    repo.git_remote("push", "-q", "origin", "dev/theirs")
    repo.jj("git", "fetch")
    assert _log(repo, theirs) == "Theirs\n"
    repo.git_remote("push", "-q", "origin", "--delete", "dev/theirs")
    repo.ctx().jj.fetch()
    assert _log(repo, theirs) == ""


def test_land_stack_merged_in_one_go(repo, capsys):
    """Each PR's reported base is the PR below it, but its squash commit is on main:
    land it, and remove the leftover bookmarks, without warning."""
    merge_stack_in_one_go(repo)
    assert land(repo.ctx()).landed == [1, 2, 3]
    assert "accidental merge" not in capsys.readouterr().err
    assert not set(STACK) & set(repo.ctx().jj.bookmarks())
    assert parents(repo, "@") == ["main"]
