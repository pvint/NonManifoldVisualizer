#!/usr/bin/env python3
"""Compare bsmesh (and the exact-weld fallback) against `bambu-studio --debug 5 --info` on STL files:
non-manifold and open edge counts, and the reversed-faces flag (R in the table).

Usage: parity.py file.stl|dir [...]
Exit code 1 on any mismatch with Bambu Studio.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nmviz.analysis import analyze
from nmviz.bsImport import bambuInfo, loadBambu, loadExactWeld


def main():
    paths = []
    for arg in sys.argv[1:]:
        p = Path(arg)
        paths += sorted(p.rglob("*.stl")) if p.is_dir() else [p]

    bad = 0
    print(f"{'file':44s} {'BS nm/open':>11s} {'bsmesh':>11s} {'weld':>11s}  (R: reversed faces)")
    for path in paths:
        bs = bambuInfo(path)
        if bs is None:
            print(f"{str(path)[-44:]:44s} bambu-studio --info failed")
            bad += 1
            continue
        helper = loadBambu(path, allowFallback=False).stats
        weld = analyze(loadExactWeld(path))
        bsPair = (bs["non_manifold_edges"], bs["open_edges"])
        helperPair = (helper["non_manifold_edges"], helper["open_edges"])
        bsR, helperR = bool(bs["has_reversed_faces"]), bool(helper["has_reversed_faces"])
        weldPair = (weld.nonManifoldEdges, weld.openEdges)
        ok = helperPair == bsPair and helperR == bsR
        bad += not ok
        print(f"{str(path)[-44:]:44s} {'%d/%d' % bsPair + ' R' * bsR:>11s} {'%d/%d' % helperPair + ' R' * helperR:>11s} {'%d/%d' % weldPair:>11s}"
              f"  {'ok' if ok else 'MISMATCH'}{'' if weldPair == bsPair else '  (weld differs)'}")
    print(f"{len(paths) - bad}/{len(paths)} match Bambu Studio")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
