"""Load an STL the way Bambu Studio does.

The bsmesh helper (../bsmesh) runs Bambu Studio's own import code and hands back the indexed mesh the
slicer ends up with. Without the helper, fall back to the recipe that matched Bambu Studio in practice:
merge only bit-identical float32 vertices and drop only the triangles that collapse.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

repoDir = Path(__file__).resolve().parent.parent
defaultHelper = repoDir / "bsmesh" / "build" / "bsmesh"


@dataclass
class BsMesh:
    path: str
    vertices: np.ndarray          # (n, 3) float32, as Bambu Studio holds them
    faces: np.ndarray             # (m, 3) int32
    stats: dict = field(default_factory=dict)
    approximate: bool = False     # True when the helper wasn't available


def findHelper():
    path = os.environ.get("NMVIZ_BSMESH") or str(defaultHelper)
    return path if os.access(path, os.X_OK) else None


def loadBambu(path, allowFallback=True):
    """Return the mesh Bambu Studio builds from the STL at path."""
    helper = findHelper()
    if helper is None:
        if not allowFallback:
            raise RuntimeError(f"bsmesh helper not built ({defaultHelper}); see README")
        return loadExactWeld(path)

    with tempfile.TemporaryDirectory(prefix="nmviz") as tmp:
        out = os.path.join(tmp, "mesh.bin")
        run = subprocess.run([helper, str(path), out], capture_output=True, text=True)
        if run.returncode != 0:
            raise RuntimeError(f"bsmesh failed on {path}: {run.stderr.strip()}")
        # admesh may print repair diagnostics first; the JSON is the last line
        stats = json.loads(run.stdout.strip().splitlines()[-1])
        stats["reversed"] = parseReversedLog(run.stderr)
        raw = np.fromfile(out, dtype=np.uint8)
    if raw[:8].tobytes() != b"BSNM0001":
        raise RuntimeError("bsmesh wrote an unexpected file format")
    nVerts, nFaces = raw[8:16].view(np.uint32)
    vertEnd = 16 + 12 * int(nVerts)
    vertices = raw[16:vertEnd].view(np.float32).reshape(-1, 3)
    faces = raw[vertEnd:vertEnd + 12 * int(nFaces)].view(np.int32).reshape(-1, 3)
    return BsMesh(str(path), vertices, faces, stats)


def readStlTriangles(path):
    """(m, 3, 3) float32 triangle corners of a binary or ASCII STL."""
    data = Path(path).read_bytes()
    if len(data) >= 84:
        count = int(np.frombuffer(data, np.uint32, 1, 80)[0])
        if len(data) == 84 + 50 * count:
            rec = np.frombuffer(data, np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]), count, 84)
            return rec["v"].copy()
    nums = re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)
    return np.array(nums, dtype=np.float64).astype(np.float32).reshape(-1, 3, 3)


def loadExactWeld(path):
    tris = readStlTriangles(path).reshape(-1, 3)
    tris = tris + np.float32(0)   # -0.0 -> +0.0 so both weld, as admesh does
    keys = np.ascontiguousarray(tris).view(np.dtype((np.void, 12))).ravel()
    _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
    vertices = tris[first]
    faces = inverse.reshape(-1, 3).astype(np.int32)
    collapsed = (faces[:, 0] == faces[:, 1]) | (faces[:, 1] == faces[:, 2]) | (faces[:, 0] == faces[:, 2])
    faces = faces[~collapsed]
    stats = {"original_facets": int(len(tris) // 3), "facets": int(len(faces)), "vertices": int(len(vertices)),
             "degenerate_facets": int(collapsed.sum()), "has_reversed_faces": None}   # needs the helper's ray test
    return BsMesh(str(path), vertices, faces, stats, approximate=True)


def parseReversedLog(text):
    """Bambu Studio's "reversed-faces:" log lines (from bsmesh's stderr or `bambu-studio --debug 5`), for the
    first mesh in the text: whether the edge shortcut decided it, the ray summary and each back-facing first hit."""
    out = {"shortcut": False, "summary": None, "backHits": []}
    vec = r"\[([^\]]*)\]"
    for line in text.splitlines():
        m = re.search(r"reversed-faces: (.*)", line)
        if not m:
            continue
        msg = m.group(1)
        if msg.startswith("mesh-stats"):
            break                         # the import's result is complete; later meshes are hulls etc.
        if msg.startswith("edge shortcut"):
            out["shortcut"] = True
        elif msg.startswith("layer3 summary"):
            out["summary"] = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", msg)}
        elif msg.startswith("layer3 backface#"):
            hit = {"face": int(re.search(r"face=(\d+)", msg).group(1))}
            for key in ("dir", "N", "hit"):
                hit[key] = [float(x) for x in re.search(rf"\b{key}={vec}", msg).group(1).split(",")]
            out["backHits"].append(hit)
    return out


def runBambuDebugInfo(path):
    """`bambu-studio --debug 5 --info path` output, or None if Bambu Studio isn't installed."""
    exe = shutil.which("bambu-studio")
    if exe is None:
        return None
    run = subprocess.run([exe, "--debug", "5", "--info", str(path)], capture_output=True, text=True, timeout=300)
    return run.stdout + run.stderr


def infoBlocks(text):
    """The `--info` blocks, one per object: [{"name": ..., key: value, ...}] (log lines start with a date)."""
    blocks = []
    for line in text.splitlines():
        m = re.match(r"^\[(?!\d{4}-\d\d-\d\d )(.*)\]$", line)
        if m:
            blocks.append({"name": m.group(1)})
            continue
        m = re.match(r"^(\w+) = +(\S+)", line)
        if m and blocks:
            blocks[-1][m.group(1)] = m.group(2)
    return blocks


def meshStatsFlags(text):
    """(faces, has_reversed_faces) for every mesh Bambu Studio built stats for, in order."""
    return [(int(f), r == "1") for f, r in
            re.findall(r"reversed-faces: mesh-stats faces=(\d+) .*?has_reversed_faces=([01])", text)]


def bambuInfo(path):
    """Counts from `bambu-studio --info`, or None if Bambu Studio isn't installed."""
    text = runBambuDebugInfo(path)
    if text is None:
        return None
    info = {}
    for key in ("number_of_facets", "manifold", "non_manifold_edges", "non_manifold_vertices", "open_edges",
                "number_of_parts", "volume"):
        m = re.search(rf"^{key} = +(\S+)", text, re.M)
        if m:
            info[key] = m.group(1)
    if "manifold" not in info:
        return None
    # --info only prints the counts that are non-zero
    info["non_manifold_edges"] = int(info.get("non_manifold_edges", 0))
    info["open_edges"] = int(info.get("open_edges", 0))
    # The import's mesh is the first one; the later ones are hulls and the like
    flags = meshStatsFlags(text)
    info["has_reversed_faces"] = flags[0][1] if flags else None
    info["reversed"] = parseReversedLog(text)
    return info


def bambu3mfInfo(path):
    """Per-object results of `bambu-studio --debug 5 --info` on a 3mf, or None if Bambu Studio isn't installed.
    The reversed-faces flag is logged per mesh without a name: it is matched to an object by face count, and a
    flagged mesh that matches none (a part of a multi-part object) is returned in "unmatched"."""
    text = runBambuDebugInfo(path)
    if text is None:
        return None
    objects = [b for b in infoBlocks(text) if "number_of_facets" in b]
    flags = meshStatsFlags(text)
    flaggedFaces = [f for f, r in flags if r]
    used = set()
    for obj in objects:
        faces = int(obj["number_of_facets"])
        obj["has_reversed_faces"] = faces in flaggedFaces
        if obj["has_reversed_faces"]:
            used.add(faces)
        for key in ("non_manifold_edges", "open_edges"):
            obj[key] = int(obj.get(key, 0))
    return {"objects": objects, "unmatched": sorted(set(flaggedFaces) - used)}
