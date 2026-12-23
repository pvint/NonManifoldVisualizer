"""nmcheck: report what Bambu Studio will flag on an STL, and where.

Usage: nmcheck file.stl|file.3mf [...] [--json] [--bs-check] [--tol MM] [--all]
Exit code 1 if any file gets one of Bambu Studio's errors (non-manifold edges, reversed faces), 2 on failure.
A 3mf is checked by Bambu Studio itself (`bambu-studio --debug 5 --info`), object by object.
"""

import argparse
import json
import sys

import numpy as np

from .analysis import Settings, analyze, categories
from .bsImport import bambu3mfInfo, bambuInfo, loadBambu


def issueDict(issue):
    return {"category": issue.category, "label": issue.label, "center": issue.center.round(6).tolist(),
            "bboxMin": issue.bboxMin.round(6).tolist(), "bboxMax": issue.bboxMax.round(6).tolist(),
            "detail": issue.detail, "minor": issue.minor}


def bsSummary(nm, open_, reversed_=False):
    parts = []
    if nm:
        parts.append(f"Error: {nm} non-manifold edge{'s' if nm != 1 else ''}")
    if reversed_:
        parts.append("Error: reversed faces detected")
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
               "sameDirectionEdges": report.sameDirectionEdges, "reversedFaces": report.reversedFaces,
               "reversedReason": report.reversedReason,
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
    print(f"  Bambu Studio: {bsSummary(report.nonManifoldEdges, report.openEdges, report.reversedFaces)}")
    if report.reversedFaces:
        print(f"  Reversed faces: {report.reversedReason}")
    elif report.reversedFaces is None:
        print("  Reversed faces: not checked (needs the bsmesh helper)")
    if args.bs_check:
        if bs is None:
            print("  bambu-studio --info: not available")
        else:
            same = (bs["non_manifold_edges"] == report.nonManifoldEdges and bs["open_edges"] == report.openEdges
                    and bs["has_reversed_faces"] == bool(report.reversedFaces))
            print(f"  bambu-studio --info: {bsSummary(bs['non_manifold_edges'], bs['open_edges'], bs['has_reversed_faces'])}"
                  f"  [{'match' if same else 'MISMATCH'}]")

    shown = categories if args.all else {k: categories[k] for k in ("nm", "open", "flip", "backhit", "pinch", "near", "piece")}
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
            if cat in ("nm", "flip", "backhit", "pinch", "piece") or args.all:
                for line in issue.detail.splitlines()[:6]:
                    print(f"        {line}")
        if len(issues) > args.limit:
            print(f"    ... {len(issues) - args.limit} more groups")
    if not args.all and report.byCategory("sliver"):
        n = sum(len(i.faceIds) for i in report.byCategory("sliver"))
        print(f"  Zero-area slivers: {n} (use --all to list)")
    return report


def check3mf(path, args):
    """A 3mf goes to Bambu Studio itself; returns True if it reports an error on any object."""
    info = bambu3mfInfo(path)
    if info is None:
        raise RuntimeError("a 3mf needs bambu-studio, which isn't installed")
    if args.json:
        print(json.dumps({"file": str(path), **info}, indent=1))
    else:
        print(f"== {path}  (Bambu Studio's own check, `bambu-studio --debug 5 --info`)")
        for k, obj in enumerate(info["objects"], 1):
            size = "x".join(f"{float(obj.get(a, 0)):.1f}" for a in ("size_x", "size_y", "size_z"))
            print(f"  object {k}: {obj['number_of_facets']} facets, {size} mm, manifold {obj.get('manifold', '?')}: "
                  f"{bsSummary(obj['non_manifold_edges'], obj['open_edges'], obj['has_reversed_faces'])}")
        if info["unmatched"]:
            print(f"  Error: reversed faces detected on a mesh of {', '.join(map(str, info['unmatched']))} faces "
                  "(a part of a multi-part object): export the parts as STL and run nmcheck on them")
        print("  For where and why: export the object as STL and run nmcheck on it.")
    return bool(info["unmatched"]) or any(o["non_manifold_edges"] or o["has_reversed_faces"] for o in info["objects"])


def main(argv=None):
    ap = argparse.ArgumentParser(prog="nmcheck", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--bs-check", action="store_true", help="also run `bambu-studio --debug 5 --info` and compare (edges and reversed faces)")
    ap.add_argument("--tol", type=float, default=Settings.nearTol, help="near-coincident vertex distance, mm")
    ap.add_argument("--sliver", type=float, default=Settings.sliverArea, help="sliver area threshold, mm^2")
    ap.add_argument("--all", action="store_true", help="list every category in full")
    ap.add_argument("--limit", type=int, default=10, help="groups listed per category")
    args = ap.parse_args(argv)

    status = 0
    for path in args.files:
        try:
            if str(path).lower().endswith(".3mf"):
                failed = check3mf(path, args)
            else:
                report = checkFile(path, args)
                failed = bool(report.nonManifoldEdges or report.reversedFaces)
        except Exception as e:
            print(f"nmcheck: {path}: {e}", file=sys.stderr)
            status = 2
            continue
        if failed and status == 0:
            status = 1
    return status


if __name__ == "__main__":
    np.seterr(all="ignore")
    sys.exit(main())
