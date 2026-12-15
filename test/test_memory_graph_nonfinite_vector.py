"""A stored vector with a NaN or an infinity has no direction: the build reads it as no vector, as
the store index does (``store_index._unit``), so it cannot leave the store's graph unbuilt."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
from test_memory_graph_layout import _episode, _fact, _make_store, _topic

from kiro_crew import memory_graph_layout as gl
from kiro_crew.memory_graph_sidecar import LayoutSidecar

#: Spoiled rows, by index and value set: one NaN, +inf or -inf, or all NaN (and a fact).
SPOILED: dict[str, tuple[int | slice, float]] = {
    "a7": (3, math.nan),
    "a30": (3, math.inf),
    "b12": (3, -math.inf),
    "b40": (slice(None), math.nan),
    "notes.alpha.k3": (3, math.nan),
}


def _store(path: Path, spoiled: bool) -> Path:
    """60 experiences about topic A (``alpha*``), 60 about B (``beta*``), 8 facts about A
    (``notes.alpha.k<i>``). A :data:`SPOILED` row has its spoiled vector if *spoiled*, else none."""
    rng = np.random.default_rng(11)
    path.mkdir()
    store = path / "memory.db"
    db = _make_store(store)

    def vec(rid: str, v: np.ndarray) -> np.ndarray | None:
        if rid not in SPOILED:
            return v
        bad = v.copy()
        bad[SPOILED[rid][0]] = SPOILED[rid][1]
        return bad if spoiled else None

    for i, v in enumerate(_topic(rng, 0, 60)):
        _episode(db, f"a{i}", vec(f"a{i}", v), tags=[f"alpha{i % 12}"])
    for i, v in enumerate(_topic(rng, 1, 60)):
        _episode(db, f"b{i}", vec(f"b{i}", v), tags=[f"beta{i % 12}"])
    for i, v in enumerate(_topic(rng, 0, 8)):
        _fact(db, f"notes.alpha.k{i}", vec(f"notes.alpha.k{i}", v))
    db.commit()
    db.close()
    return store


def _nodes(side: LayoutSidecar) -> dict[str, tuple]:
    with closing(sqlite3.connect(side.path)) as db:
        rows = db.execute("SELECT id, x, y, cluster, placed_by, fp FROM nodes")
        return {str(r[0]): tuple(r[1:]) for r in rows}


def test_a_non_finite_vector_is_read_as_no_vector(tmp_path: Path) -> None:
    store = _store(tmp_path / "spoiled", spoiled=True)
    side = LayoutSidecar(gl.sidecar_path(store))
    report = gl.build_sidecar(store, side.path)
    twin = LayoutSidecar(gl.sidecar_path(_store(tmp_path / "bare", spoiled=False)))
    gl.build_sidecar(twin.path.parent / "memory.db", twin.path)
    assert report["n"] == 128
    assert report["placed_by"][gl.PLACED_VECTOR] == 128 - len(SPOILED)
    got, bare = _nodes(side), _nodes(twin)
    assert all(math.isfinite(x) and math.isfinite(y) for x, y, *_rest in got.values())
    # Every row is placed by the same means, to the same place, as where those have no vector.
    assert {i: r[:4] for i, r in got.items()} == {i: r[:4] for i, r in bare.items()}
    # The spoiled vector is filed, so the catch-up does not place the row again.
    assert all(got[i][4] and not bare[i][4] for i in SPOILED)
    assert side.catch_up_plan(store)[2] == []


def test_a_zero_or_huge_finite_vector_is_still_read_as_a_vector(tmp_path: Path) -> None:
    rng = np.random.default_rng(11)
    store = tmp_path / "memory.db"
    db = _make_store(store)
    vecs = _topic(rng, 0, 40)
    vecs[3] = 0.0
    vecs[9, 2] = 3e38
    for i, v in enumerate(vecs):
        _episode(db, f"a{i}", v, tags=[f"alpha{i % 8}"])
    db.commit()
    db.close()
    side = LayoutSidecar(gl.sidecar_path(store))
    assert gl.build_sidecar(store, side.path)["placed_by"] == {gl.PLACED_VECTOR: 40}
    assert all(math.isfinite(x) and math.isfinite(y) for x, y, *_rest in _nodes(side).values())
