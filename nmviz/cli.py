"""nmcheck: report what Bambu Studio will flag on an STL, and where.

Usage: nmcheck file.stl [file2.stl ...] [--json] [--bs-check] [--tol MM] [--all]
Exit code 1 if any file has non-manifold edges (Bambu Studio's "Error"), 2 on failure.
"""

import argparse
import json
import sys

import numpy as np

from .analysis import Settings, analyze, categories
from .bsImport import bambuInfo, loadBambu


def issueDict(issue):
    return {"category": issue.category, "label": issue.label, "center": issue.center.round(6).tolist(),
            "bboxMin": issue.bboxMin.round(6).tolist(), "bboxMax": issue.bboxMax.round(6).tolist(),
            "detail": issue.detail, "minor": issue.minor}


def bsSummary(nm, open_):
    parts = []
    if nm:
        parts.append(f"Error: {nm} non-manifold edge{'s' if nm != 1 else ''}")
    if open_:
        parts.append(f"Info: {open_} open edge{'s' if open_ != 1 else ''}")
    return "; ".join(parts) or "clean"


def checkFile(path, args):
    mesh = loadBambu(path)
    settings = Settings(nearTol=args.tol, sliverArea=args.sliver)
    report = analyze(mesh, settings)
    stats = mesh.stats
    if not mesh.approximate:
        assert report.nonManifoldEdges == stats["non_manifold_edges"] and report.openEdges == stats["open_edges"], \
            "analysis disagrees with Bambu Studio's own count"
    bs = bambuInfo(path) if args.bs_check else None

    if args.json:
        out = {"file": str(path), "approximate": mesh.approximate, "stats": stats,
               "nonManifoldEdges": report.nonManifoldEdges, "openEdges": report.openEdges,
               "pieces": report.pieceCount, "issues": [issueDict(i) for i in report.issues]}
        if args.bs_check:
            out["bambuStudio"] = bs
        print(json.dumps(out, indent=1))
        return report

    print(f"== {path}")
    removed = stats.get("degenerate_facets", 0)
    print(f"  {stats.get('original_facets')} facets in file, {len(mesh.faces)} after import"
          + (f" ({removed} degenerate removed)" if removed else "") + f", {report.pieceCount} piece(s)")
    if mesh.approximate:
        print("  (bsmesh helper not built: using the exact-weld approximation)")
    print(f"  Bambu Studio: {bsSummary(report.nonManifoldEdges, report.openEdges)}")
    if args.bs_check:
        if bs is None:
            print("  bambu-studio --info: not available")
        else:
            same = bs["non_manifold_edges"] == report.nonManifoldEdges and bs["open_edges"] == report.openEdges
            print(f"  bambu-studio --info: {bsSummary(bs['non_manifold_edges'], bs['open_edges'])}"
                  f"  [{'match' if same else 'MISMATCH'}]")

    shown = categories if args.all else {k: categories[k] for k in ("nm", "open", "pinch", "near", "piece")}
    for cat, title in shown.items():
        issues = report.byCategory(cat)
        minor = sum(i.minor for i in issues)
        if not args.all:
            issues = [i for i in issues if not i.minor]
        if minor and not args.all:
            print(f"  {title}: {minor} group(s) that are only tiny real edges (use --all to list)")
        if not issues:
            continue
        print(f"  {title}: {len(issues)} group(s)")
        for issue in issues[:args.limit]:
            print(f"    - {issue.label}")
            if cat in ("nm", "pinch", "piece") or args.all:
                for line in issue.detail.splitlines()[:6]:
                    print(f"        {line}")
        if len(issues) > args.limit:
            print(f"    ... {len(issues) - args.limit} more groups")
    if not args.all and report.byCategory("sliver"):
        n = sum(len(i.faceIds) for i in report.byCategory("sliver"))
        print(f"  Zero-area slivers: {n} (use --all to list)")
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(prog="nmcheck", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--bs-check", action="store_true", help="also run `bambu-studio --info` and compare counts")
    ap.add_argument("--tol", type=float, default=Settings.nearTol, help="near-coincident vertex distance, mm")
    ap.add_argument("--sliver", type=float, default=Settings.sliverArea, help="sliver area threshold, mm^2")
    ap.add_argument("--all", action="store_true", help="list every category in full")
    ap.add_argument("--limit", type=int, default=10, help="groups listed per category")
    args = ap.parse_args(argv)

    status = 0
    for path in args.files:
        try:
            report = checkFile(path, args)
        except Exception as e:
            print(f"nmcheck: {path}: {e}", file=sys.stderr)
            status = 2
            continue
        if report.nonManifoldEdges and status == 0:
            status = 1
    return status


if __name__ == "__main__":
    np.seterr(all="ignore")
    sys.exit(main())
