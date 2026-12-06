"""Integration tests for reading the repository into a snapshot."""

from conftest import EXAMPLE_GRAPH, requires_jj

pytestmark = requires_jj


def test_snapshot(example):
    snap = example.ctx().snapshot()
    assert set(snap.open_prs) == {
        "ci/test-all-prs", "dev/parser", "dev/parser-cli", "docs/parser",
        "fix/empty-input", "dev/examples"}
    head = snap.local_commit("dev/examples")
    assert head is not None
    assert snap.expected_base(head).name == "jj-diffbase/dev/examples"
    assert not any(b.unpushed or b.conflicted for b in snap.bookmarks.values())


def test_graph_text_matches_guide(example):
    ctx = example.ctx()
    snap = ctx.snapshot()
    assert ctx.graph_text(snap, example.target("dev/examples")) == EXAMPLE_GRAPH


def test_unpushed_bookmarks_are_not_drawn(example):
    example.commit("dev/examples", message="Draft", bookmark="dev/draft")
    ctx = example.ctx()
    snap = ctx.snapshot()
    assert ctx.graph_text(snap, example.target("dev/examples")) == EXAMPLE_GRAPH


def test_unbookmarked_merge_does_not_join_graphs(repo):
    repo.commit("main", message="A", bookmark="dev/a")
    repo.commit("main", message="B", bookmark="dev/b")
    repo.jj("git", "push", "--all")
    repo.jj("new", "dev/a", "dev/b", "-m", "scratch merge")
    ctx = repo.ctx()
    snap = ctx.snapshot()
    assert ctx.graph_text(snap, repo.target("dev/a")) == "@  dev/a: A\n◆  main"
