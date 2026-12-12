# Copied unchanged (below this line) from .claude/skills/precinct-subdivision/scripts/tree_part.py of the qgis-training
# repository on 2026-12-07, for territories.py (temporary territories, 1.3.0-beta8). Keep the BSD-3 notice below.
# One comment was added since: the `nosec` in tree_plans, for plugins.qgis.org's scan.
"""Contiguous first drafts from random spanning trees: a pure-Python port of GerryChain's tree method.

Used by partition.py (`--start tree`, `--recom A B`) and test_partition.py. No QGIS and no networkx: the graph is a
dict {block: neighbours}, the house counts a dict {block: houses}. Block ids must be sortable (strings or tuples).

What it does, in plain terms: join all street blocks into one random tree (every block reachable, no loops), then
cut one branch of the tree off whose blocks hold the house count a precinct needs. Because a branch of a tree is
always one piece, every territory is one piece by construction. Repeat for the next precinct on what is left.

Ported from GerryChain (https://github.com/mggg/GerryChain, main branch, read 2026-12-03):
  - spanning_tree.random_spanning_tree             -> random_spanning_tree (Kruskal + union-find, random weights)
  - bipartition_tree.find_balanced_edge_cuts_memoization (single_district_cut) -> _balanced_cuts
  - bipartition_tree._max_weight_choice             -> max() over the cuts' tree-edge weights
  - bipartition_tree.bipartition_tree               -> bipartition_tree
  - partition.initial_partition_generators.recursive_tree_part -> recursive_tree_part
  - proposals.tree_proposals.recom                  -> recom (the two precincts are named, not drawn at random)
Changes from GerryChain:
  - each part has its OWN target (its mother precinct's POP share), not one target for all. Parts are carved one at
    a time with their own target and the remainder is carried forward. GerryChain's "debt" rule is kept, written
    for unequal targets: after each carve, the houses left over (or missing) must fit within the tolerance of the
    smallest target still to carve, so the last two parts are always reachable.
  - the surcharge is a function of the edge (a, b), so partition.py can add sitio/purok boundaries AND the kind of
    line two blocks share (EO lines and rivers, main roads, streets). As in GerryChain, the surcharge goes on edges
    that CROSS a boundary: Kruskal joins each sitio through its inside edges first, the sitio becomes one branch of
    the tree, and the max-weight cut choice prefers to cut on the boundary, so sitios stay whole where the numbers
    allow.
  - no networkx graph objects, no per-call warnings, a bounded number of attempts (returns None instead of raising).

GerryChain's licence (BSD-3-Clause), reproduced as its condition 1 requires:

3-Clause BSD License

Copyright (c) 2019 Metric Geometry and Gerrymandering Group

Redistribution and use in source and binary forms, with or without modification,
are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice, this
list of conditions and the following disclaimer in the documentation and/or other
materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its contributors may
be used to endorse or promote products derived from this software without specific
prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED.
IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT,
INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT
NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR
PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY,
WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
POSSIBILITY OF SUCH DAMAGE.
"""
import random

EPS_LADDER = (0.05, 0.10, 0.15)     # tolerances tried in turn (share of the target); partition.py ends at its own


class Graph:
    """Block adjacency + house counts. surcharge(a, b) -> float is added to the edge's random weight."""

    def __init__(self, nbrs, pop, surcharge=None):
        self.nodes = sorted(nbrs)
        self.nbrs = {v: sorted(nbrs[v]) for v in self.nodes}
        self.pop = {v: pop.get(v, 0) for v in self.nodes}
        # each edge once, in a fixed order, so a seed always gives the same trees (set order is not stable in -I)
        self.edges = [(a, b, float(surcharge(a, b)) if surcharge else 0.0)
                      for a in self.nodes for b in self.nbrs[a] if a < b]

    def connected(self, nodes):
        nodes = set(nodes)
        if not nodes:
            return False
        start = min(nodes)
        seen, stack = {start}, [start]
        while stack:
            v = stack.pop()
            for w in self.nbrs[v]:
                if w in nodes and w not in seen:
                    seen.add(w)
                    stack.append(w)
        return len(seen) == len(nodes)


class _UnionFind:
    def __init__(self, nodes):
        self.parent = {v: v for v in nodes}

    def find(self, v):
        p = self.parent
        root = v
        while p[root] != root:
            root = p[root]
        while p[v] != root:          # path compression
            p[v], v = root, p[v]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        self.parent[rb] = ra
        return True


def random_spanning_tree(g, nodes, rng):
    """Kruskal's minimum spanning tree of the blocks in `nodes`, random weights in [0, 1) plus the surcharge.
    Returns {block: {neighbour: weight}}; raises ValueError if the blocks are not one connected piece."""
    inside = set(nodes)
    edges = []
    for a, b, s in g.edges:
        if a in inside and b in inside:
            edges.append((rng.random() + s, a, b))
    edges.sort()
    uf = _UnionFind(sorted(inside))
    tree = {v: {} for v in sorted(inside)}
    need = len(inside) - 1
    for w, a, b in edges:
        if need == 0:
            break
        if uf.union(a, b):
            tree[a][b] = w
            tree[b][a] = w
            need -= 1
    if need:
        raise ValueError("the blocks are not one connected piece")
    return tree


def _balanced_cuts(tree, pop, accept, rng):
    """Every tree edge whose cut leaves an acceptable piece. accept(below, above) -> "below" | "above" | None tells
    which side (the branch below the edge, or everything above it) becomes the carved piece."""
    nodes = list(tree)
    root = rng.choice(nodes)
    parent = {root: None}
    order = [root]
    for v in order:                               # breadth-first; the list grows while we walk it
        for w in tree[v]:
            if w not in parent:
                parent[w] = v
                order.append(w)
    sub = dict.fromkeys(order, 0)
    for v in reversed(order):                     # house count of each branch, bottom-up
        sub[v] += pop[v]
        if parent[v] is not None:
            sub[parent[v]] += sub[v]
    total = sub[root]
    cuts = []
    for v in order[1:]:
        side = accept(sub[v], total - sub[v])
        if side:
            cuts.append((tree[v][parent[v]], v, side))
    return cuts, parent, order


def _branch(v, parent, order):
    children = {}
    for u in order[1:]:
        children.setdefault(parent[u], []).append(u)
    out, stack = set(), [v]
    while stack:
        u = stack.pop()
        out.add(u)
        stack.extend(children.get(u, ()))
    return out


def bipartition_tree(g, nodes, accept, rng, max_attempts=20):
    """One piece of `nodes` that `accept` likes, cut off a random spanning tree; a fresh tree per attempt.
    Of all acceptable cuts the heaviest tree edge is taken (GerryChain's max-weight choice), so with a surcharge the
    cut falls on a sitio boundary, river or main road when one gives the right count. None if nothing found."""
    nodes = set(nodes)
    for _ in range(max_attempts):
        tree = random_spanning_tree(g, nodes, rng)
        cuts, parent, order = _balanced_cuts(tree, g.pop, accept, rng)
        if cuts:
            _, v, side = max(cuts, key=lambda c: c[0])
            below = _branch(v, parent, order)
            return below if side == "below" else nodes - below
    return None


def _within(t, eps):
    lo, hi = t * (1 - eps), t * (1 + eps)
    return lambda s: lo - 1e-9 <= s <= hi + 1e-9


def _two_sided(ta, tb, eps):
    """accept() for splitting in two: the carved piece fits ta and the rest fits tb."""
    oka, okb = _within(ta, eps), _within(tb, eps)

    def accept(below, above):
        if oka(below) and okb(above):
            return "below"
        if oka(above) and okb(below):
            return "above"
        return None
    return accept


def recursive_tree_part(g, targets, eps, rng, order=None, max_attempts=20):
    """{block: part} with every part one connected piece within ±eps of its own target, or None.

    targets: {part: house target}; they should add up to the houses in the graph (partition.py's do). Parts are
    carved in `order` (default: as given); the last two are split together so both fit."""
    parts = list(order or targets)
    remaining = set(g.nodes)
    flips = {}
    left_houses = sum(g.pop[v] for v in remaining)
    left_target = sum(targets[p] for p in parts)
    for i, p in enumerate(parts[:-2]):
        tp = targets[p]
        m = min(targets[q] for q in parts[i + 1:])
        excess = left_houses - left_target          # houses the parts still to carve must absorb (may be < 0)
        lo = max(tp * (1 - eps), tp + excess - eps * m)
        hi = min(tp * (1 + eps), tp + excess + eps * m)
        if lo > hi:
            return None

        def accept(below, above, lo=lo, hi=hi):
            if lo - 1e-9 <= below <= hi + 1e-9:
                return "below"
            if lo - 1e-9 <= above <= hi + 1e-9:
                return "above"
            return None
        piece = bipartition_tree(g, remaining, accept, rng, max_attempts)
        if piece is None:
            return None
        for v in piece:
            flips[v] = p
        remaining -= piece
        left_houses -= sum(g.pop[v] for v in piece)
        left_target -= tp
    if len(parts) >= 2:
        p, q = parts[-2:]
        piece = bipartition_tree(g, remaining, _two_sided(targets[p], targets[q], eps), rng, max_attempts)
        if piece is None:
            return None
        for v in remaining:
            flips[v] = p if v in piece else q
    else:
        if not _within(targets[parts[0]], eps)(left_houses):
            return None
        for v in remaining:
            flips[v] = parts[0]
    return flips


def tree_plans(g, targets, n=200, seed=7, eps_ladder=EPS_LADDER, fallback=(), max_attempts=20, restarts=6):
    """Up to n plans from recursive_tree_part (seeded, so the same inputs always give the same plans).

    Plan i first tries the tolerance eps_ladder[i % len] (so the set mixes tight and loose balance), then the looser
    ones of the ladder, then the `fallback` tolerances (beyond the allowed one: the annealing must then fix the
    balance). The carving order of the parts is shuffled per plan. A tolerance that failed 10 times and never
    worked is not tried again (on coarse blocks the tight ones are often impossible). Stops early if the first 20
    plans all fail at every tolerance (the blocks cannot make the targets, e.g. one block bigger than a target).
    Returns (plans, stats)."""
    if not g.connected(g.nodes):
        raise ValueError("the blocks are not one connected piece")
    rng = random.Random(seed)   # nosec B311 - a seeded draft, not a secret
    parts = sorted(targets)
    plans, used, failed, missed = [], {}, 0, {}
    for i in range(n):
        got = None
        for eps in tuple(eps_ladder[i % len(eps_ladder):]) + tuple(fallback):
            if missed.get(eps, 0) >= 10 and eps not in used:
                continue
            for _ in range(restarts):
                order = parts[:]
                rng.shuffle(order)
                got = recursive_tree_part(g, targets, eps, rng, order, max_attempts)
                if got:
                    break
            if got:
                used[eps] = used.get(eps, 0) + 1
                break
            missed[eps] = missed.get(eps, 0) + 1
        if got:
            plans.append(got)
        else:
            failed += 1
            if not plans and failed >= 20:
                break
    return plans, {"made": len(plans), "failed": failed, "by_tolerance": {round(k, 3): v for k, v in used.items()}}


def recom(g, assign, a, b, targets, rng, eps_ladder=EPS_LADDER, max_attempts=200):
    """GerryChain's ReCom step for two named precincts: merge a and b, re-split the merged land with a random
    spanning tree, keep every other precinct exactly as it is. targets: {a: ta, b: tb}; they are scaled to the
    merged house count (GerryChain uses half the merged population each), so the split keeps their ratio.
    Returns a new {block: part} or None (a and b not touching, or no split within the largest tolerance)."""
    nodes = {v for v, p in assign.items() if p in (a, b)}
    if not any(assign.get(w) == b for v in nodes if assign[v] == a for w in g.nbrs[v]):
        return None
    if not g.connected(nodes):
        return None
    total = sum(g.pop[v] for v in nodes)
    scale = total / max(targets[a] + targets[b], 1e-9)
    ta, tb = targets[a] * scale, targets[b] * scale
    for eps in eps_ladder:
        piece = bipartition_tree(g, nodes, _two_sided(ta, tb, eps), rng, max_attempts)
        if piece is not None:
            new = dict(assign)
            for v in nodes:
                new[v] = a if v in piece else b
            return new
    return None
