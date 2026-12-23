#!/usr/bin/env python3
"""Write small STLs with one known defect each, for tests/parity.py.

Usage: makeFixtures.py outDir
"""

import sys
from pathlib import Path

import numpy as np

cubeTris = np.array([
    [0, 2, 1], [0, 3, 2],  # z = 0
    [4, 5, 6], [4, 6, 7],  # z = 1
    [0, 1, 5], [0, 5, 4],  # y = 0
    [1, 2, 6], [1, 6, 5],  # x = 1
    [2, 3, 7], [2, 7, 6],  # y = 1
    [3, 0, 4], [3, 4, 7],  # x = 0
])
cubeCorners = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0], [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]], float)


def cube(origin=(0, 0, 0), size=1.0, inverted=False):
    tris = (cubeCorners * size + origin)[cubeTris]
    return tris[:, ::-1] if inverted else tris


def writeBinary(path, tris):
    tris = np.asarray(tris, np.float32)
    rec = np.zeros(len(tris), np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]))
    rec["v"] = tris
    with open(path, "wb") as f:
        f.write(b"nmviz fixture".ljust(80, b" "))
        f.write(np.uint32(len(tris)).tobytes())
        f.write(rec.tobytes())


def writeAscii(path, tris):
    with open(path, "w") as f:
        f.write("solid fixture\n")
        for t in tris:
            f.write(" facet normal 0 0 0\n  outer loop\n")
            for p in t:
                f.write(f"   vertex {p[0]:.9g} {p[1]:.9g} {p[2]:.9g}\n")
            f.write("  endloop\n endfacet\n")
        f.write("endsolid fixture\n")


def fixtures():
    a, b = cube(), cube((1, 1, 0))
    out = {
        "clean_cube": a,
        # two cubes touching along the edge x=1, y=1: the classic 4-face edge
        "edge_touch": np.concatenate([a, b]),
        "edge_touch_interleaved": np.stack([a, b], axis=1).reshape(-1, 3, 3),
        # two cubes touching at one corner only: a pinch (bowtie) vertex
        "vertex_touch": np.concatenate([a, cube((1, 1, 1))]),
        # missing the top face: 4 open edges
        "open_top": np.delete(a, [2, 3], axis=0),
        # extra fin triangle on an edge: an edge with 3 faces
        "fin": np.concatenate([a, [[[1, 0, 0], [1, 1, 0], [2, 0.5, 0]]]]),
        # inside-out cube floating inside a bigger one (BagLock-style cavity)
        "inner_shell": np.concatenate([cube(size=4), cube((1.5, 1.5, 1.5), inverted=True)]),
        # inside-out cube whose corner touches the outer cube's corner from inside
        "inner_shell_touch": np.concatenate([cube(size=4), cube((0, 0, 0), size=1, inverted=True)]),
    }
    # crack: one top corner of one triangle moved 2 um, so two edges don't meet exactly
    crack = a.copy()
    crack[2, 1, 0] = np.float32(1.0) + np.float32(2e-6)
    out["crack_2um"] = crack
    # zero-area sliver closing a T-junction on the top face
    m = [0.5, 0, 1]
    top = [[[0, 0, 1], m, [1, 1, 1]], [m, [1, 0, 1], [1, 1, 1]], [[0, 0, 1], [1, 1, 1], [0, 1, 1]]]
    side = [[[0, 0, 0], [1, 0, 0], [1, 0, 1]], [[0, 0, 0], [1, 0, 1], [0, 0, 1]]]
    out["sliver"] = np.concatenate([np.delete(a, [2, 3, 4, 5], axis=0), top, side])
    out["sliver_closed"] = np.concatenate([out["sliver"], [[[0, 0, 1], [1, 0, 1], m]]])
    return out


def main():
    outDir = Path(sys.argv[1] if len(sys.argv) > 1 else "fixtures")
    outDir.mkdir(parents=True, exist_ok=True)
    for name, tris in fixtures().items():
        writeBinary(outDir / f"{name}.stl", tris)
        writeAscii(outDir / f"{name}_ascii.stl", tris)
    print(f"wrote {2 * len(fixtures())} STLs to {outDir}")


if __name__ == "__main__":
    main()
