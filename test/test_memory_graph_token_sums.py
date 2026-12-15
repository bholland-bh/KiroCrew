"""Between builds, the token sums a row with no vector is placed by follow the file's rows
as a build counts them: ``LayoutSidecar.place`` and ``remove`` keep them so."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
from test_memory_graph_layout import DIM, EVERYWHERE, _episode, _fact, _make_store, _topic

from kiro_crew import memory_graph_layout as gl
from kiro_crew.memory_graph_sidecar import LayoutSidecar, PlaceItem

#: The most rows a token may carry and still place one in :func:`tagged`'s 120 rows.
CAP = int(gl.token_cap(120))
#: Each token's count and sums over the rows that carry it now.
FROM_ROWS = "SELECT t.value, COUNT(*), SUM(x), SUM(y) FROM nodes, json_each(tokens) AS t GROUP BY 1"


@pytest.fixture
def tagged(tmp_path: Path):
    """60 experiences about topic A (``alpha*``) and 60 about B (``beta*``), all tagged
    ``project`` (far over ``TOKEN_MAX_SHARE``). ``shared`` is on a0..a5 and b0, b1;
    ``wide`` is on :data:`CAP` rows of A and ``wider`` on one more than that of B."""
    assert gl.token_cap(120) == gl.TOKEN_MIN_CAP
    rng = np.random.default_rng(3)
    store = tmp_path / "memory.db"
    db = _make_store(store)
    for i, v in enumerate(_topic(rng, 0, 60)):
        extra = ["shared"] * (i < 6) + ["wide"] * (i < CAP)
        _episode(db, f"a{i}", v, tags=[f"alpha{i % 12}", "project", *extra])
    for i, v in enumerate(_topic(rng, 1, 60)):
        extra = ["shared"] * (i < 2) + ["wider"] * (i <= CAP)
        _episode(db, f"b{i}", v, tags=[f"beta{i % 12}", "project", *extra])
    db.commit()
    db.close()
    side = LayoutSidecar(gl.sidecar_path(store))
    gl.build_sidecar(store, side.path)
    return side, rng


def _sums(side: LayoutSidecar, sql: str = "SELECT * FROM tokens") -> dict[str, tuple]:
    with closing(sqlite3.connect(side.path)) as db:
        return {t: (n, sx, sy) for t, n, sx, sy in db.execute(sql)}


def _wrong_sums(side: LayoutSidecar) -> list[str]:
    """Tokens of the file whose stored count or sums are not their rows'."""
    want = _sums(side, FROM_ROWS)
    return sorted(
        t
        for t, (n, sx, sy) in _sums(side).items()
        if want.get(t, (0,))[0] != n or not np.allclose(want[t][1:], (sx, sy), rtol=0, atol=1e-6)
    )


def _topic_of(side: LayoutSidecar, prefix: str) -> set[int]:
    at = side.placed(side.ids_in_box(EVERYWHERE))
    return {c for rid, (_x, _y, c) in at.items() if rid[0] == prefix}


def _item(rid: str, vec: np.ndarray | None, tags: list[str]) -> PlaceItem:
    return PlaceItem(rid, "episode", None if vec is None else vec.tobytes(), json.dumps(tags))


def test_a_tag_too_common_to_place_by_stays_so_after_a_new_memory_carries_it(tagged) -> None:
    side, rng = tagged
    assert "project" not in _sums(side), "the build leaves a tag on every row out"
    topic_a = _topic_of(side, "a")
    # One new memory of topic B, with its vector, carries the common tag; then one with
    # no vector yet, tagged like topic A's rows.
    side.place([_item("new-b", _topic(rng, 1, 1)[0], ["beta1", "project"])])
    side.place([_item("no-vector", None, ["alpha3", "project"])])
    # Counted over every row that carries it (122), or not at all: never 1 or 2.
    assert _sums(side).get("project", (122,))[0] == 122
    assert side.placed(["no-vector"])["no-vector"][2] in topic_a
    assert _wrong_sums(side) == []


@pytest.mark.parametrize("over", [False, True], ids=["at-the-cap", "one-over-the-cap"])
def test_a_tag_at_the_cap_or_one_over_it_is_counted_over_its_rows(tagged, over: bool) -> None:
    side, _rng = tagged
    tag = "wider" if over else "wide"
    # The build keeps a tag on CAP rows and leaves out one on a row more.
    assert (tag in _sums(side)) is not over
    side.place([_item("no-vector", None, [tag])])
    assert _sums(side)[tag][0] == CAP + over + 1
    assert _wrong_sums(side) == []


def test_forgotten_rows_leave_their_tags_sums(tagged) -> None:
    side, _rng = tagged
    topic_b = _topic_of(side, "b")
    assert _sums(side)["shared"][0] == 8
    side.remove([f"a{i}" for i in range(6)])
    side.place([_item("no-vector", None, ["shared"])])

    # b0 and b1 are the only rows left with the tag (and now the new one).
    assert _sums(side)["shared"][0] == 3
    assert side.placed(["no-vector"])["no-vector"][2] in topic_b
    assert _wrong_sums(side) == []
    # With no row left to carry it, the tag places nothing.
    side.remove(["b0", "b1", "no-vector"])
    assert "shared" not in _sums(side)
    assert _wrong_sums(side) == []


def test_each_forgotten_token_is_found_in_the_batch_sums_by_index(tagged, monkeypatch) -> None:
    # A scan of tg per tokens row took seconds, under the lock, to forget 16,000 rows (8,000 tags).
    side, _rng = tagged
    sql, connect = [], LayoutSidecar._connect
    monkeypatch.setattr(
        LayoutSidecar, "_connect", lambda s: (c := connect(s)).set_trace_callback(sql.append) or c
    )
    side.remove(["a0"])
    with closing(sqlite3.connect(side.path)) as db:
        db.executescript(";".join(s for s in sql if s.startswith("CREATE") and " tg" in s))
        update = next(s for s in sql if s.startswith("UPDATE tokens"))
        plan = [row[-1] for row in db.execute(f"EXPLAIN QUERY PLAN {update}")]
    searches = [p for p in plan if re.search(r"SEARCH (TABLE )?(temp\.)?tg USING .*(INDEX|KEY)", p)]
    assert len(searches) == 3, plan


def test_a_row_placed_again_takes_its_old_place_out_of_its_tags_sums(tagged) -> None:
    side, rng = tagged
    # a0..a5 are rewritten about topic B: each gets a new vector and moves there.
    tags = [[f"alpha{i % 12}", "project", "shared", "wide"] for i in range(6)]
    side.place([_item(f"a{i}", v, tags[i]) for i, v in enumerate(_topic(rng, 1, 6))])
    assert _sums(side)["shared"][0] == 8
    assert _wrong_sums(side) == []
    # Forgotten after the move, they leave nothing behind at either place.
    side.remove([f"a{i}" for i in range(6)])
    assert _sums(side)["shared"][0] == 2
    assert _wrong_sums(side) == []


def test_a_tag_its_one_row_drops_places_nothing_later_in_the_batch(tagged) -> None:
    side, rng = tagged
    side.place([_item("solo", _topic(rng, 0, 1)[0], ["only-mine"])])
    # Its one row is embedded again without it; a row with no vector carrying it comes next.
    again = _item("solo", _topic(rng, 1, 1)[0], ["beta1"])
    side.place([again, _item("tagless-yet", None, ["only-mine"])])
    assert _sums(side)["only-mine"][0] == 1
    assert _wrong_sums(side) == []


def test_a_row_placed_again_still_counts_for_its_tags(tagged) -> None:
    side, _rng = tagged
    # b0, one of the CAP + 1 rows with `wider`, is embedded again by a model of another width:
    # placed by its tags until the next build, it still counts for `wider`, as a build counts it.
    other_width = np.ones(2 * DIM, np.float32) / np.sqrt(2 * DIM)
    side.place([_item("b0", other_width, ["wider"])])
    with closing(sqlite3.connect(side.path)) as db:
        how = db.execute("SELECT placed_by FROM nodes WHERE id = 'b0'").fetchone()[0]
    assert how == gl.PLACED_BAND
    assert _sums(side)["wider"][0] == CAP + 1
    assert _wrong_sums(side) == []


def test_a_file_from_before_the_sums_followed_the_rows_is_built_again(tagged, tmp_path) -> None:
    # Version 16's sums: `shared` counts a0 and a1 only, never b0 (forgotten below).
    side, _rng = tagged
    a = np.array([xyc[:2] for xyc in side.placed(["a0", "a1"]).values()]).sum(axis=0)
    with closing(sqlite3.connect(side.path)) as db, db:
        db.execute("UPDATE tokens SET n = 2, sx = ?, sy = ? WHERE token = 'shared'", tuple(a))
        db.execute("UPDATE meta SET value = '16' WHERE key = 'version'")
    with closing(sqlite3.connect(tmp_path / "memory.db")) as db, db:
        db.execute("UPDATE episodic_memories SET is_deleted = 1 WHERE id = 'b0'")
    side.remove(["b0"])
    assert _sums(side)["shared"][0] == 2, "such a file is left alone until it is built again"
    assert side.needs_rebuild(), "the next open builds such a file again instead of reading it"
    gl.build_sidecar(tmp_path / "memory.db", side.path)
    side.place([_item("no-vector", None, ["shared"])])
    assert _sums(side)["shared"][0] == 8
    assert side.placed(["no-vector"])["no-vector"][2] in _topic_of(side, "a")
    assert _wrong_sums(side) == []


def test_a_fact_waiting_for_its_new_vector_keeps_its_place_then_moves_once(tmp_path: Path) -> None:
    # A changed fact has no vector until it is embedded again (``semantic_insert``): it keeps
    # its place, then its new vector moves it, out of its namespaces' sums.
    rng = np.random.default_rng(5)
    store = tmp_path / "memory.db"
    db = _make_store(store)
    db.isolation_level = None
    for name, axis in (("alpha", 0), ("beta", 1)):
        for i, v in enumerate(_topic(rng, axis, 40)):
            _fact(db, f"notes.{name}.k{i}", v)
    side = LayoutSidecar(gl.sidecar_path(store))
    gl.build_sidecar(store, side.path)
    set_vector = "UPDATE semantic_memory SET embedding = ? WHERE key = 'notes.alpha.k1'"
    db.execute(set_vector, (None,))
    assert side.catch_up_plan(store)[2] == []
    db.execute(set_vector, (_topic(rng, 1, 1)[0].tobytes(),))
    db.close()
    todo = side.catch_up_plan(store)[2]
    assert todo == [("notes.alpha.k1", "fact")]
    side.place(side.items_for(store, todo))
    assert _sums(side)["alpha"][0] == 40
    assert _wrong_sums(side) == []
