"""Classify the defects in the mesh Bambu Studio builds.

Non-manifold and open edges follow Bambu Studio's its_edge_diagnostics() exactly: an undirected edge used by
more than 2 faces is an error, one used by 1 face is an open edge, faces with a repeated vertex are skipped.
The rest are the usual precursors: pinch vertices, vertices a hair apart, zero-area slivers and stray pieces.
"""

from dataclasses import dataclass, field

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree

categories = {
    "nm": "Non-manifold edges",
    "open": "Open edges",
    "pinch": "Pinch vertices",
    "near": "Near-coincident vertices",
    "sliver": "Zero-area slivers",
    "piece": "Suspect pieces",
    "flip": "Same-direction edges (flipped faces)",
    "backhit": "Reversed faces (Bambu Studio's ray test)",
    "support": "Unsupported overhangs",      # projects only, see supports.py
}


@dataclass
class Settings:
    nearTol: float = 1e-3        # mm, vertex pairs closer than this
    sliverArea: float = 1e-6     # mm^2
    clusterRadius: float = 0.5   # mm, issues closer than this are listed together
    flapVolume: float = 1e-3     # mm^3, |volume| below this is a zero-thickness flap
    tinyFaces: int = 10


@dataclass
class Issue:
    category: str
    label: str
    center: np.ndarray
    bboxMin: np.ndarray
    bboxMax: np.ndarray
    detail: str = ""
    segments: np.ndarray = None   # (k, 2, 3) edges to draw
    points: np.ndarray = None     # (k, 3) points to mark
    faceIds: np.ndarray = None    # faces to tint
    minor: bool = False           # listed last and hidden by default in nmcheck


@dataclass
class Report:
    vertices: np.ndarray
    faces: np.ndarray
    nonManifoldEdges: int
    openEdges: int
    issues: list = field(default_factory=list)
    pieces: np.ndarray = None     # piece index per face
    pieceCount: int = 0
    pieceVolumes: np.ndarray = None
    sameDirectionEdges: int = 0
    reversedFaces: bool = None    # Bambu Studio's "Error: reversed faces detected"; None if not checked
    reversedReason: str = ""

    def byCategory(self, category):
        return [i for i in self.issues if i.category == category]


def edgeTable(faces, nVerts):
    """Unique undirected edges, faces per edge, and for each unique edge the faces that use it."""
    good = ~((faces[:, 0] == faces[:, 1]) | (faces[:, 1] == faces[:, 2]) | (faces[:, 0] == faces[:, 2]))
    faceIds = np.nonzero(good)[0]
    f = faces[good].astype(np.int64)
    a = np.concatenate([f[:, 0], f[:, 1], f[:, 2]])
    b = np.concatenate([f[:, 1], f[:, 2], f[:, 0]])
    lo, hi = np.minimum(a, b), np.maximum(a, b)
    keys = lo * nVerts + hi
    order = np.argsort(keys, kind="stable")
    sortedKeys = keys[order]
    starts = np.concatenate([[0], np.nonzero(np.diff(sortedKeys))[0] + 1])
    counts = np.diff(np.concatenate([starts, [len(sortedKeys)]]))
    edges = np.stack([sortedKeys[starts] // nVerts, sortedKeys[starts] % nVerts], axis=1)
    edgeFaces = np.tile(faceIds, 3)[order]   # faces grouped by edge, group i at starts[i]:starts[i]+counts[i]
    return edges, counts, starts, edgeFaces


neighbourOffsets = np.array([(i, j, k) for i in (-1, 0, 1) for j in (-1, 0, 1) for k in (-1, 0, 1)])


def groupPoints(points, radius, links=None):
    """Label points so that points in the same or touching radius-sized grid cells (or joined by links) share
    a label. Linear in the number of points, unlike all pairs within radius, which explodes on dense clusters."""
    n = len(points)
    if n == 0:
        return np.zeros(0, int)
    cells = np.floor((points - points.min(axis=0)) / radius).astype(np.int64) + 1
    dims = cells.max(axis=0) + 2
    keys = (cells[:, 0] * dims[1] + cells[:, 1]) * dims[2] + cells[:, 2]
    cellKeys, firstPoint, cellOf = np.unique(keys, return_index=True, return_inverse=True)
    pairs = [np.stack([np.arange(n), firstPoint[cellOf]], axis=1)]   # every point to its cell's first point
    cellCoords = cells[firstPoint]
    for off in neighbourOffsets:
        nb = cellCoords + off
        nbKeys = (nb[:, 0] * dims[1] + nb[:, 1]) * dims[2] + nb[:, 2]
        at = np.minimum(np.searchsorted(cellKeys, nbKeys), len(cellKeys) - 1)
        hit = cellKeys[at] == nbKeys
        pairs.append(np.stack([firstPoint[hit], firstPoint[at[hit]]], axis=1))
    if links is not None and len(links):
        pairs.append(links)
    pairs = np.concatenate(pairs)
    graph = coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(n, n))
    return connected_components(graph, directed=False)[1]


def segmentLinks(segIdx):
    """Pairs of segments that share a vertex (segIdx is (k, 2) vertex indices)."""
    k = len(segIdx)
    ends = np.concatenate([segIdx[:, 0], segIdx[:, 1]])
    owner = np.tile(np.arange(k), 2)
    order = np.argsort(ends, kind="stable")
    same = ends[order][1:] == ends[order][:-1]
    return np.stack([owner[order][:-1][same], owner[order][1:][same]], axis=1)


def makeIssue(category, label, pts, detail="", **geometry):
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    return Issue(category, label, pts.mean(axis=0), pts.min(axis=0), pts.max(axis=0), detail, **geometry)


def fmt(p):
    return f"({p[0]:.3f}, {p[1]:.3f}, {p[2]:.3f})"


def edgeIssues(category, report, edges, counts, starts, edgeFaces, mask, settings):
    v = report.vertices.astype(np.float64)
    seg = edges[mask]
    if len(seg) == 0:
        return []
    segCounts = counts[mask]
    segStarts = starts[mask]
    mids = (v[seg[:, 0]] + v[seg[:, 1]]) / 2
    labels = groupPoints(mids, settings.clusterRadius, segmentLinks(seg))
    issues = []
    for lab in np.unique(labels):
        idx = np.nonzero(labels == lab)[0]
        segs = np.stack([v[seg[idx, 0]], v[seg[idx, 1]]], axis=1)
        lengths = np.linalg.norm(segs[:, 1] - segs[:, 0], axis=1)
        faceIds = np.unique(np.concatenate([edgeFaces[s:s + c] for s, c in zip(segStarts[idx], segCounts[idx])]))
        uses = np.unique(segCounts[idx])
        noun = "edge" if len(idx) == 1 else "edges"
        faceWord = "face" if list(uses) == [1] else "faces"
        useText = '/'.join(map(str, uses)) if len(uses) <= 4 else f"{uses[0]}-{uses[-1]}"
        label = f"{len(idx)} {noun}, {useText} {faceWord}, at {fmt(segs.reshape(-1, 3).mean(axis=0))}"
        lines = [f"{fmt(a)} - {fmt(b)}  len {l:.4g} mm, {c} face{'s' if c != 1 else ''}"
                 for (a, b), l, c in zip(segs[:20], lengths[:20], segCounts[idx][:20])]
        if len(idx) > 20:
            lines.append(f"... {len(idx) - 20} more")
        issues.append(makeIssue(category, label, segs, "\n".join(lines), segments=segs,
                                points=segs.mean(axis=1), faceIds=faceIds))
    issues.sort(key=lambda i: -len(i.segments))
    return issues


def pointIssues(category, pts, labels, describe):
    issues = []
    for lab in np.unique(labels):
        idx = np.nonzero(labels == lab)[0]
        label, detail, minor = describe(idx)
        issues.append(makeIssue(category, label, pts[idx], detail, points=pts[idx], minor=minor))
    issues.sort(key=lambda i: (i.minor, -len(i.points)))
    return issues


def analyze(mesh, settings=None):
    settings = settings or Settings()
    vertices, faces = mesh.vertices, mesh.faces
    nVerts = len(vertices)
    v = vertices.astype(np.float64)
    edges, counts, starts, edgeFaces = edgeTable(faces, nVerts)
    report = Report(vertices, faces, int((counts > 2).sum()), int((counts == 1).sum()))

    report.issues += edgeIssues("nm", report, edges, counts, starts, edgeFaces, counts > 2, settings)
    report.issues += edgeIssues("open", report, edges, counts, starts, edgeFaces, counts == 1, settings)

    # Same-direction edges, as its_edge_diagnostics counts them: an undirected edge used twice in the same
    # direction, i.e. two neighbouring faces wound opposite ways (one is flipped). Any of them makes Bambu Studio
    # report reversed faces without its ray test.
    good = ~((faces[:, 0] == faces[:, 1]) | (faces[:, 1] == faces[:, 2]) | (faces[:, 0] == faces[:, 2]))
    fg = faces[good].astype(np.int64)
    da = np.concatenate([fg[:, 0], fg[:, 1], fg[:, 2]])
    db = np.concatenate([fg[:, 1], fg[:, 2], fg[:, 0]])
    dKeys, dCounts = np.unique(da * nVerts + db, return_counts=True)
    dup = dKeys[dCounts >= 2]
    flipMask = np.zeros(len(edges), bool)
    if len(dup):
        lo, hi = np.minimum(dup // nVerts, dup % nVerts), np.maximum(dup // nVerts, dup % nVerts)
        edgeKeys = edges[:, 0] * nVerts + edges[:, 1]
        flipMask[np.searchsorted(edgeKeys, lo * nVerts + hi)] = True
    report.sameDirectionEdges = int(flipMask.sum())
    report.issues += edgeIssues("flip", report, edges, counts, starts, edgeFaces, flipMask, settings)

    # Vertex pairs: identical positions are pinch (bowtie) vertices that Bambu Studio split into copies;
    # pairs a hair apart pinch shut under any distance-based weld.
    tree = cKDTree(v)
    pairs = tree.query_pairs(settings.nearTol, output_type="ndarray")
    if len(pairs):
        dist = np.linalg.norm(v[pairs[:, 0]] - v[pairs[:, 1]], axis=1)
        edgeKeys = edges[:, 0] * nVerts + edges[:, 1]   # sorted, from edgeTable()
        pairKeys = pairs.min(axis=1).astype(np.int64) * nVerts + pairs.max(axis=1)
        at = np.minimum(np.searchsorted(edgeKeys, pairKeys), len(edgeKeys) - 1)
        joined = edgeKeys[at] == pairKeys

        zero = dist == 0
        pinch = np.unique(pairs[zero].ravel())
        if len(pinch):
            pts = v[pinch]
            labels = groupPoints(pts, settings.clusterRadius)
            report.issues += pointIssues("pinch", pts, labels, lambda idx: (
                f"{len(np.unique(pts[idx], axis=0))} pinch vertex(es) at {fmt(pts[idx].mean(axis=0))}",
                "Faces meet only at this point; Bambu Studio keeps a separate copy per fan.\n"
                + "\n".join(fmt(p) for p in np.unique(pts[idx], axis=0)[:20]), False))

        near = ~zero
        if near.any():
            np_, nd, nj = pairs[near], dist[near], joined[near]
            mids = (v[np_[:, 0]] + v[np_[:, 1]]) / 2
            labels = groupPoints(mids, settings.clusterRadius)

            def describeNear(idx):
                gaps = int((~nj[idx]).sum())
                kind = f"{gaps} gap(s)" if gaps else "tiny edge(s) only"
                lines = [f"{fmt(v[a])} ~ {fmt(v[b])}  {d * 1000:.3g} um{'  (an edge)' if j else ''}"
                         for (a, b), d, j in zip(np_[idx][:20], nd[idx][:20], nj[idx][:20])]
                return (f"{len(idx)} pair(s), min {nd[idx].min() * 1000:.3g} um, {kind}, at {fmt(mids[idx].mean(axis=0))}",
                        "\n".join(lines), gaps == 0)
            report.issues += pointIssues("near", mids, labels, describeNear)

    # Zero-area slivers (three distinct corners).
    tri = v[faces]
    area = np.linalg.norm(np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]), axis=1) / 2
    distinct = ~((faces[:, 0] == faces[:, 1]) | (faces[:, 1] == faces[:, 2]) | (faces[:, 0] == faces[:, 2]))
    sliverIds = np.nonzero(distinct & (area < settings.sliverArea))[0]
    if len(sliverIds):
        cents = tri[sliverIds].mean(axis=1)
        labels = groupPoints(cents, settings.clusterRadius)
        for lab in np.unique(labels):
            idx = np.nonzero(labels == lab)[0]
            ids = sliverIds[idx]
            detail = "\n".join(f"face {i}: area {area[i]:.3g} mm2 at {fmt(tri[i].mean(axis=0))}" for i in ids[:20])
            report.issues.append(makeIssue("sliver", f"{len(ids)} sliver(s), at {fmt(cents[idx].mean(axis=0))}",
                                           tri[ids].reshape(-1, 3), detail, points=cents[idx], faceIds=ids))

    # Pieces: faces joined through regular 2-face edges.
    two = np.nonzero(counts == 2)[0]
    fa, fb = edgeFaces[starts[two]], edgeFaces[starts[two] + 1]
    nFaces = len(faces)
    graph = coo_matrix((np.ones(len(two)), (fa, fb)), shape=(nFaces, nFaces))
    pieceCount, pieces = connected_components(graph, directed=False)
    report.pieces, report.pieceCount = pieces, pieceCount
    signed = np.einsum("ij,ij->i", tri[:, 0], np.cross(tri[:, 1], tri[:, 2])) / 6
    volume = np.bincount(pieces, weights=signed, minlength=pieceCount)
    report.pieceVolumes = volume
    faceCount = np.bincount(pieces, minlength=pieceCount)
    badFaces = np.zeros(nFaces, bool)
    edgeOfSlot = np.repeat(np.arange(len(counts)), counts)
    badFaces[edgeFaces[counts[edgeOfSlot] != 2]] = True
    openPiece = np.bincount(pieces, weights=badFaces, minlength=pieceCount) > 0
    byPiece = np.split(np.argsort(pieces, kind="stable"), np.cumsum(faceCount)[:-1])
    for p in range(pieceCount):
        reasons = []
        if volume[p] < -settings.flapVolume:
            reasons.append("inside-out (negative volume)")
        elif abs(volume[p]) <= settings.flapVolume:
            reasons.append("zero-thickness flap")
        if faceCount[p] < settings.tinyFaces:
            reasons.append("tiny")
        if not reasons or (pieceCount == 1 and reasons == ["tiny"]):
            continue
        ids = byPiece[p]
        pts = tri[ids].reshape(-1, 3)
        report.issues.append(makeIssue(
            "piece", f"piece {p}: {faceCount[p]} faces, {'open' if openPiece[p] else 'closed'}, "
                     f"vol {volume[p]:.4g} mm3, {', '.join(reasons)}", pts,
            f"{'open, so the volume is only approximate' if openPiece[p] else 'closed'}; bbox {fmt(pts.min(axis=0))} to {fmt(pts.max(axis=0))}",
            points=pts.mean(axis=0, keepdims=True), faceIds=ids))
    reversedFaces(report, mesh.stats, tri)
    return report


def reversedFaces(report, stats, tri):
    """Explain Bambu Studio's "reversed faces detected" from the helper's log of its own test: either the edge
    shortcut (any non-manifold or same-direction edge), or rays cast from outside whose first hit was a back face.
    Each back-facing hit is judged: on an inside-out piece it is real; on a piece that is the right way out it is
    most likely the ray test's own miss, e.g. a ray running along the plane of a face it then can't see."""
    flag = stats.get("has_reversed_faces")
    report.reversedFaces = flag
    if not flag:
        return
    log = stats.get("reversed") or {}
    if log.get("shortcut") or report.nonManifoldEdges or report.sameDirectionEdges:
        why = []
        if report.nonManifoldEdges:
            why.append(f"{report.nonManifoldEdges} non-manifold edge(s)")
        if report.sameDirectionEdges:
            why.append(f"{report.sameDirectionEdges} same-direction edge(s)")
        report.reversedReason = (f"set by the {' and '.join(why)} (Bambu Studio flags any, without casting rays); "
                                 "fix those, then check again")
        return
    hits = log.get("backHits", [])
    summary = log.get("summary") or {}
    report.reversedReason = (f"{summary.get('back', len(hits))} of {summary.get('rays', 46)} rays from outside "
                             "hit a back face first")
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-300)
    for k, h in enumerate(hits):
        face, hit, d = h["face"], np.array(h["hit"]), np.array(h["dir"])
        lines = [f"ray direction {fmt(d)}, face {face} normal {fmt(np.array(h['N']))}"]
        ids = [face]
        if face < len(report.pieces):
            p = report.pieces[face]
            vol = report.pieceVolumes[p]
            if vol < 0:
                verdict = f"real: piece {p} is inside-out (vol {vol:.4g} mm3); flip its normals"
            else:
                verdict = f"probably the ray test's own miss: piece {p} is the right way out (vol {vol:.4g} mm3)"
                # Faces whose plane holds the whole ray: the ray runs along them and can't hit them
                along = np.nonzero((np.abs(n @ d) < 1e-6) & (np.abs(np.einsum("ij,ij->i", n, hit - tri[:, 0])) < 1e-4))[0]
                if len(along):
                    c = tri[along].reshape(-1, 3)
                    lines.append(f"the ray runs in the plane of {len(along)} face(s) ({fmt(c.min(axis=0))} to "
                                 f"{fmt(c.max(axis=0))}), so it can't see them and the far wall's inside is hit first")
                    ids += list(along[:200])
        else:
            verdict = "face index outside the mesh"
        report.issues.append(makeIssue("backhit", f"hit {k + 1} at {fmt(hit)}: {verdict}", hit[None],
                                       "\n".join(lines), points=hit[None], faceIds=np.array(ids)))
