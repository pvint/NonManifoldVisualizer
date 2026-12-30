"""Unsupported overhangs: where Bambu Studio's "overhang region(s) that could not get support" are.

Bambu Studio's slicer decides this (PrintObject::warn_uncovered_overhangs, tree supports only) and logs one line
per region, but the app encrypts its log. So a project's plate is sliced with the command-line `bambu-studio
--slice`, which logs in plain text, and the regions are found again in the project's meshes: the position, height
and area are Bambu Studio's own; the outline is ours (a layer minus the layer below it, see outlineRegion).

Coordinates are plate coordinates: x/y from the plate's front left corner, z from the bed.
"""

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .analysis import Report, fmt, makeIssue
from .bsImport import BsMesh

mainModel = "3D/3dmodel.model"
plateGap = 1.2          # plates are laid out this many bed sizes apart (LOGICAL_PART_PLATE_GAP)
maxOutlineLayers = 60   # a taller region's outline is sampled


@dataclass
class Plate:
    index: int
    name: str = ""
    instances: list = field(default_factory=list)   # (object id, instance id)


@dataclass
class Project:
    path: str
    plates: list
    objects: dict           # object id -> {"name", "config", "parts": {part id: {...}}}
    config: dict            # project settings
    bed: tuple = (0.0, 0.0)

    def plate(self, index):
        for p in self.plates:
            if p.index == index:
                return p
        raise ValueError(f"no plate {index} (the project has {', '.join(str(p.index) for p in self.plates)})")

    def origin(self, index):
        """A plate's corner in Bambu Studio's all-plates coordinates (PartPlateList::compute_origin)."""
        root = math.sqrt(len(self.plates))
        cols = max(math.ceil(root), 1)
        return np.array([(index - 1) % cols * self.bed[0] * plateGap,
                         -((index - 1) // cols) * self.bed[1] * plateGap, 0.0])

    def setting(self, key, objectConfig=None):
        value = (objectConfig or {}).get(key, self.config.get(key))
        return value[0] if isinstance(value, list) and value else value


@dataclass
class Part:
    objectId: str
    objectName: str
    faceStart: int
    faceEnd: int
    toPlate: np.ndarray           # 4x4, mesh coordinates in the 3mf -> plate
    stlOffset: np.ndarray = None  # added to mesh coordinates gives the source STL's; None if unknown


@dataclass
class Region:
    plate: int
    objectName: str
    zMin: float              # print_z of the lowest and highest layer with an unsupported island
    zMax: float
    center: np.ndarray       # plate x, y of the middle of the region's bounding box
    area: float              # mm2, summed over the layers
    warned: bool = True      # False: too small in total for Bambu Studio to show its warning


# ---- project ----

def readConfig(zf, name):
    try:
        return zf.read(name)
    except KeyError:
        return None


def loadProject(path):
    if not zipfile.is_zipfile(path):
        raise RuntimeError("not a 3mf: the support check needs a saved Bambu Studio project")
    with zipfile.ZipFile(path) as zf:
        settings = readConfig(zf, "Metadata/project_settings.config")
        model = readConfig(zf, "Metadata/model_settings.config")
    if settings is None or model is None:
        raise RuntimeError("not a Bambu Studio project (no plate and print settings in the 3mf)")
    config = json.loads(settings)
    root = ET.fromstring(model)

    def metadata(node):
        return {m.get("key"): m.get("value") for m in node.findall("metadata") if m.get("key")}

    objects = {}
    for obj in root.findall("object"):
        parts = {p.get("id"): {"subtype": p.get("subtype", "normal_part"), **metadata(p)} for p in obj.findall("part")}
        meta = metadata(obj)
        objects[obj.get("id")] = {"name": meta.get("name", f"object {obj.get('id')}"), "config": meta, "parts": parts}
    plates = []
    for node in root.findall("plate"):
        meta = metadata(node)
        plate = Plate(int(meta.get("plater_id", len(plates) + 1)), meta.get("plater_name") or "")
        for inst in node.findall("model_instance"):
            m = metadata(inst)
            plate.instances.append((m["object_id"], int(m.get("instance_id", 0))))
        plates.append(plate)
    if not plates:
        raise RuntimeError("the project has no plates")
    corners = np.array([[float(v) for v in p.split("x")] for p in config.get("printable_area", ["0x0"])])
    bed = tuple(corners.max(axis=0) - corners.min(axis=0))
    return Project(str(path), plates, objects, config, bed)


def matrix(text):
    """A 3mf transform (12 numbers, row vectors) as a 4x4 for column vectors."""
    m = np.eye(4)
    if text:
        m[:3, :] = np.array([float(x) for x in text.split()]).reshape(4, 3).T
    return m


numberChars = bytes(c if chr(c) in "0123456789.-+eE" else 32 for c in range(256))


def parseNumbers(chunk, tag, names, dtype):
    """The attributes `names` of every <tag .../> in chunk as an (n, 3) array. The files run to hundreds of MB, so
    this blanks out everything but the numbers instead of parsing XML; other attributes (paint) are removed first."""
    count = chunk.count(b"<" + tag + b" ")
    chunk = re.sub(rb' (?:paint_|p1|p2|p3|pid|face_)\w*="[^"]*"', b"", chunk)
    for name in (tag, *names):
        chunk = chunk.replace(name + b"=" if name in names else name, b"")
    values = np.fromstring(chunk.translate(numberChars), sep=" ", dtype=dtype)
    if len(values) != 3 * count:
        raise RuntimeError(f"unexpected attributes on the 3mf's <{tag.decode()}> elements")
    return values.reshape(-1, 3)


def between(data, start, end, begin, stop):
    i = data.find(begin, start, end)
    j = data.find(stop, i, end)
    return data[i + len(begin):j] if i >= 0 and j >= 0 else b""


class ModelFiles:
    """Meshes and component lists of a 3mf, by model file and object id."""

    def __init__(self, zf):
        self.zf = zf
        self.data = {}
        self.meshes = {}

    def objectSpan(self, file, objectId):
        if file not in self.data:
            self.data[file] = self.zf.read(file)
        data = self.data[file]
        start = data.find(b"<object ")
        while start >= 0:
            head = data[start:data.find(b">", start)]
            m = re.search(rb'\sid="([^"]*)"', head)
            end = data.find(b"</object>", start)
            if m and m.group(1).decode() == objectId:
                return data, start, end
            start = data.find(b"<object ", end)
        raise RuntimeError(f"object {objectId} is missing from the 3mf")

    def walk(self, file, objectId, transform=None):
        """(file, object id, transform) of every mesh under an object."""
        transform = np.eye(4) if transform is None else transform
        data, start, end = self.objectSpan(file, objectId)
        if data.find(b"<mesh>", start, end) >= 0:
            yield file, objectId, transform
            return
        for m in re.finditer(rb"<component\s([^>]*)>", data[start:end]):
            attrs = {k.decode(): v.decode() for k, v in re.findall(rb'([\w:]+)="([^"]*)"', m.group(1))}
            sub = attrs.get("p:path", "/" + file).lstrip("/")
            yield from self.walk(sub, attrs["objectid"], transform @ matrix(attrs.get("transform")))

    def mesh(self, file, objectId):
        key = file, objectId
        if key not in self.meshes:
            data, start, end = self.objectSpan(file, objectId)
            v = parseNumbers(between(data, start, end, b"<vertices>", b"</vertices>"), b"vertex",
                             (b"x", b"y", b"z"), np.float64)
            f = parseNumbers(between(data, start, end, b"<triangles>", b"</triangles>"), b"triangle",
                             (b"v1", b"v2", b"v3"), np.int64)
            self.meshes[key] = v, f
        return self.meshes[key]


def loadPlateMesh(project, plateIndex):
    """Everything printed on a plate as one mesh in plate coordinates, plus its parts."""
    plate = project.plate(plateIndex)
    origin = project.origin(plateIndex)
    vertices, faces, parts = [], [], []
    nVerts = nFaces = 0
    with zipfile.ZipFile(project.path) as zf:
        files = ModelFiles(zf)
        items = {}      # object id -> its build items, in instance order
        for m in re.finditer(rb"<item\s([^>]*)>", zf.read(mainModel)):
            attrs = {k.decode(): v.decode() for k, v in re.findall(rb'([\w:]+)="([^"]*)"', m.group(1))}
            items.setdefault(attrs["objectid"], []).append(attrs)
        for objectId, instance in plate.instances:
            if instance >= len(items.get(objectId, [])):
                continue
            item = items[objectId][instance]
            if item.get("printable", "1") == "0":
                continue
            place = matrix(item.get("transform"))
            place[:3, 3] -= origin
            info = project.objects.get(objectId, {"name": f"object {objectId}", "parts": {}})
            for file, meshId, transform in files.walk(mainModel, objectId):
                part = info["parts"].get(meshId, {})
                if part.get("subtype", "normal_part") != "normal_part":
                    continue    # modifiers, blockers and negative parts aren't printed
                v, f = files.mesh(file, meshId)
                toPlate = place @ transform
                vertices.append(v @ toPlate[:3, :3].T + toPlate[:3, 3])
                faces.append(f + nVerts)
                offset = [part.get(f"source_offset_{a}") for a in "xyz"]
                parts.append(Part(objectId, info["name"], nFaces, nFaces + len(f), toPlate,
                                  np.array(offset, dtype=float) if part.get("source_file") and None not in offset else None))
                nVerts += len(v)
                nFaces += len(f)
    if not faces:
        raise RuntimeError(f"plate {plateIndex} has nothing to print")
    mesh = BsMesh(project.path, np.concatenate(vertices).astype(np.float32), np.concatenate(faces).astype(np.int32),
                  {"original_facets": nFaces})
    return mesh, parts


# ---- slicing ----

def slicePlate(project, plateIndex):
    """Slice a plate with Bambu Studio's command line. Returns (regions, layer height). Only the saved file is read;
    the G-code and Bambu Studio's temporary files are thrown away."""
    exe = shutil.which("bambu-studio")
    if exe is None:
        raise RuntimeError("bambu-studio isn't installed")
    with tempfile.TemporaryDirectory(prefix="nmviz") as tmp:
        run = subprocess.run([exe, "--debug", "3", "--slice", str(plateIndex), "--outputdir", tmp,
                              str(Path(project.path).resolve())],
                             cwd=tmp, env={**os.environ, "TMPDIR": tmp}, capture_output=True, text=True, errors="replace")
        resultFile = Path(tmp) / "result.json"
        result = json.loads(resultFile.read_text()) if resultFile.exists() else {}
    if run.returncode != 0 or result.get("return_code", 0) != 0:
        why = result.get("error_string") or (run.stderr or run.stdout).strip()[-300:]
        raise RuntimeError(f"Bambu Studio couldn't slice plate {plateIndex}: {why}")
    regions, checked = parseRegions(project, run.stdout + "\n" + run.stderr)
    if plateIndex not in checked:
        raise RuntimeError("Bambu Studio's log shows no sliced plate; its log format may have changed")
    return regions, float(result.get("layer_height") or project.setting("layer_height"))


num = r"[-+]?\d[\d.]*(?:e[-+]?\d+)?"
regionLine = re.compile(rf"Uncovered overhang region: z=({num})-({num}) x=({num}) y=({num}) area=({num})")
summaryLine = re.compile(r"Uncovered overhang check on object (.*): (\d+) region\(s\) from ")
warningLine = re.compile(r'Model "(.*)" has (\d+) overhang region')


def parseRegions(project, log):
    """Regions from the slicer's log. Objects are sliced in parallel, so an object's region lines are matched to the
    summary line that ends them by thread id."""
    regions, checked, pending = [], [], {}
    plate = None
    for line in log.splitlines():
        m = re.search(r"start Print::process for partplate (\d+)", line)
        if m:
            plate = int(m.group(1))
            checked.append(plate)
            continue
        thread = re.match(r"\[[^\]]*\] \[([^\]]*)\]", line)
        thread = thread.group(1) if thread else ""
        m = regionLine.search(line)
        if m and plate is not None:
            z0, z1, x, y, area = map(float, m.groups())
            pending.setdefault(thread, []).append(
                Region(plate, "", z0, z1, np.array([x, y]) - project.origin(plate)[:2], area, warned=False))
            continue
        m = summaryLine.search(line)
        if m:
            for region in pending.pop(thread, []):
                region.objectName = m.group(1)
                regions.append(region)
            continue
        m = warningLine.search(line)
        if m:
            for region in regions:
                if region.plate == plate and region.objectName == m.group(1):
                    region.warned = True
    regions.sort(key=lambda r: (r.plate, not r.warned, -r.area))
    return regions, checked


# ---- finding a region in the mesh ----

class Slicer:
    """Cross-sections of a mesh at a height, as shapely polygons."""

    def __init__(self, vertices, faces):
        self.v, self.f = vertices.astype(np.float64), faces
        z = vertices[:, 2][faces]
        self.lo, self.hi = z.min(axis=1), z.max(axis=1)

    def section(self, h):
        import shapely
        tri = self.v[self.f[np.nonzero((self.lo < h) & (self.hi >= h))[0]]]
        above = tri[:, :, 2] >= h
        points, crosses = [], []
        for a, b in ((0, 1), (1, 2), (2, 0)):
            cross = above[:, a] != above[:, b]
            za, zb = tri[:, a, 2], tri[:, b, 2]
            t = ((h - za) / np.where(cross, zb - za, 1))[:, None]
            points.append(tri[:, a, :2] + t * (tri[:, b, :2] - tri[:, a, :2]))
            crosses.append(cross)
        segs = np.stack(points, axis=1)[np.stack(crosses, axis=1)].reshape(-1, 2, 2).round(4)
        segs = segs[np.any(segs[:, 0] != segs[:, 1], axis=1)]
        if not len(segs):
            return shapely.Polygon()
        return shapely.build_area(shapely.union_all(shapely.linestrings(segs)))


def outlineRegion(slicer, region, layerHeight, threshold):
    """[(z, polygon)] of the overhang at a region, one per layer: the part of the layer that sticks out past the
    one below by more than the support threshold angle allows (TreeSupport::detect_overhangs). Bambu Studio logs only
    the middle of the region's bounding box, so this takes the island that fits it best and the islands of the
    neighbouring layers that touch it. The areas differ a little: Bambu Studio leaves out a strip along the wall below
    (the support's xy distance) and adds what is painted."""
    import shapely
    middle = shapely.Point(region.center)

    def offCentre(g):
        """Distance from Bambu Studio's middle: to the island, or for a ring or a bent one to its bounding box's middle."""
        x0, y0, x1, y1 = g.bounds
        return min(g.distance(middle), math.hypot((x0 + x1) / 2 - region.center[0], (y0 + y1) / 2 - region.center[1]))

    count = max(int(round((region.zMax - region.zMin) / layerHeight)) + 1, 1)
    printZ = np.linspace(region.zMin, region.zMax, count)
    if count > maxOutlineLayers:
        printZ = printZ[np.unique(np.linspace(0, count - 1, maxOutlineLayers).round().astype(int))]
    # Bambu Studio cuts each layer at its middle
    sections = [(z - layerHeight, slicer.section(z - layerHeight / 2), slicer.section(z - 1.5 * layerHeight)) for z in printZ]
    angle = min(threshold + 1, 89.0) if threshold > 0 else 30.0
    reach = layerHeight / math.tan(math.radians(angle))
    # the smaller steps find painted overhangs that are steeper than the threshold
    for step in (reach, reach / 2, 0.0):
        layers = [(z, [g for g in shapely.get_parts(layer.difference(below.buffer(step))) if g.area > 0.1])
                  for z, layer, below in sections]
        # far larger than Bambu Studio's own area: some other overhang around the same middle
        candidates = [(offCentre(g), k, g) for k, (_, islands) in enumerate(layers) for g in islands
                      if g.area <= 1.5 * region.area]
        if not candidates:
            continue
        distance, seed, island = min(candidates, key=lambda c: c[0])
        if distance <= max(2.0, math.sqrt(region.area / count)):
            break
    else:
        return []
    found = [(layers[seed][0], island)]
    for order in (range(seed + 1, len(layers)), range(seed - 1, -1, -1)):
        last = [island]
        for k in order:
            near = shapely.union_all(last).buffer(0.5)
            touching = [g for g in layers[k][1] if g.intersects(near)]
            found += [(layers[k][0], g) for g in touching]
            last = touching or last
    return sorted(found, key=lambda x: x[0])


def surfaceBelow(slicer, points, z):
    """Height of the first upward surface under each (x, y) below z, or None where it is clear to the bed."""
    lo, hi = points.min(axis=0), points.max(axis=0)
    xy = slicer.v[:, :2]
    inBox = np.nonzero(slicer.lo < z)[0]
    tri = xy[slicer.f[inBox]]
    inBox = inBox[np.all((tri.max(axis=1) >= lo) & (tri.min(axis=1) <= hi), axis=1)]
    tri = slicer.v[slicer.f[inBox]]
    a, ab, ac = tri[:, 0], tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]
    det = ab[:, 0] * ac[:, 1] - ab[:, 1] * ac[:, 0]      # > 0: faces up
    up = det > 1e-12
    a, ab, ac, det = a[up], ab[up], ac[up], det[up]
    out = []
    for p in points:
        d = p - a[:, :2]
        s = (d[:, 0] * ac[:, 1] - d[:, 1] * ac[:, 0]) / det
        t = (ab[:, 0] * d[:, 1] - ab[:, 1] * d[:, 0]) / det
        hit = (s >= 0) & (t >= 0) & (s + t <= 1)
        heights = a[hit, 2] + s[hit] * ab[hit, 2] + t[hit] * ac[hit, 2]
        heights = heights[heights < z]
        out.append(float(heights.max()) if len(heights) else None)
    return out


def ringSegments(polygon, z):
    """The rings of a polygon as (k, 2, 3) segments at height z."""
    segs = []
    for ring in (polygon.exterior, *polygon.interiors):
        pts = np.asarray(ring.coords)[:, :2]
        pts = np.column_stack([pts, np.full(len(pts), z)])
        segs.append(np.stack([pts[:-1], pts[1:]], axis=1))
    return np.concatenate(segs)


def partAt(parts, mesh, region):
    """The part a region belongs to: right object, bounding box around the region."""
    named = [p for p in parts if p.objectName == region.objectName] or parts
    if len(named) == 1:
        return named[0]
    for p in named:
        v = mesh.vertices[np.unique(mesh.faces[p.faceStart:p.faceEnd])]
        if np.all(v[:, :2].min(axis=0) - 1 <= region.center) and np.all(v[:, :2].max(axis=0) + 1 >= region.center):
            return p
    return None


def regionIssue(project, mesh, parts, slicer, region, layerHeight):
    part = partAt(parts, mesh, region)
    config = project.objects.get(part.objectId, {}).get("config", {}) if part else {}
    threshold = float(project.setting("support_threshold_angle", config) or 0)
    z = region.zMin - layerHeight          # underside of the lowest layer
    try:
        outline = outlineRegion(slicer, region, layerHeight, threshold)
        note = "" if outline else "no matching overhang found in the mesh, so only the middle is marked"
    except ImportError:
        outline, note = [], "python shapely isn't installed, so only the middle is marked"

    center = np.array([*region.center, z])
    if outline:
        segs = np.concatenate([ringSegments(g, h) for h, g in outline])
        samples = np.array([g.representative_point().coords[0][:2] for _, g in outline])
        # the marker goes on the outline: the middle of a bent region can lie outside it
        nearest = np.argmin(np.linalg.norm(samples - region.center, axis=1))
        marker = np.array([*samples[nearest], outline[nearest][0]])
        points = segs.reshape(-1, 3)
    else:
        segs, samples, marker, points = None, region.center[None], center, center[None]

    under = surfaceBelow(slicer, samples, z - layerHeight)
    blocked = [h for h in under if h is not None]
    onPlateOnly = str(project.setting("support_on_build_plate_only", config)) == "1"
    lines = [f"Bambu Studio: layers z {region.zMin:.2f} to {region.zMax:.2f}, {region.area:.1f} mm2 over all layers, "
             f"middle at plate ({region.center[0]:.2f}, {region.center[1]:.2f})"]
    if outline:
        size = points.max(axis=0) - points.min(axis=0)
        lines.append(f"overhang outline: {size[0]:.1f} x {size[1]:.1f} mm, x {points[:, 0].min():.1f} to "
                     f"{points[:, 0].max():.1f}, y {points[:, 1].min():.1f} to {points[:, 1].max():.1f}")
    if note:
        lines.append(note)
    if blocked:
        gap = z - np.array(blocked)
        reach = f"{gap.min():.1f}" + (f" to {gap.max():.1f}" if gap.max() - gap.min() > 0.05 else "")
        share = "" if len(blocked) == len(under) else f" under {len(blocked)} of {len(under)} sampled points"
        lines.append(f"below {'it' if outline else 'the middle'}: the model itself, {reach} mm down{share}")
        if onPlateOnly:
            lines.append('"On build plate only" is on, so support can\'t stand on the model here: likely the cause')
    else:
        lines.append(f"below {'it' if outline else 'the middle'}: clear down to the plate")
    if part is not None and part.stlOffset is not None:
        stl = (np.linalg.inv(part.toPlate) @ [*marker, 1.0])[:3] + part.stlOffset
        lines.append(f"in the imported STL's own coordinates: {fmt(stl)}")
    if not region.warned:
        lines.append("Bambu Studio found this one but shows no warning (too little area in total)")

    label = (f"z {region.zMin:.2f}" + (f"-{region.zMax:.2f}" if region.zMax > region.zMin else "")
             + f", {region.area:.1f} mm2, at {fmt(marker)}: {region.objectName}")
    issue = makeIssue("support", label, points, "\n".join(lines), segments=segs, minor=not region.warned)
    issue.center = marker
    return issue


def plateReport(mesh, parts, regions=(), project=None, layerHeight=0.2):
    """A viewer report for a plate: each object is a piece, each region an issue."""
    pieces = np.zeros(len(mesh.faces), int)
    for k, p in enumerate(parts):
        pieces[p.faceStart:p.faceEnd] = k
    report = Report(mesh.vertices, mesh.faces, 0, 0, pieces=pieces, pieceCount=len(parts))
    if regions:
        slicer = Slicer(mesh.vertices, mesh.faces)
        report.issues = [regionIssue(project, mesh, parts, slicer, r, layerHeight) for r in regions]
    return report


def supportSettings(project, objectId=None):
    """One line with the settings that decide this."""
    config = project.objects.get(objectId, {}).get("config", {}) if objectId else {}
    if str(project.setting("enable_support", config)) != "1":
        return "supports are off"
    onPlate = "on" if str(project.setting("support_on_build_plate_only", config)) == "1" else "off"
    return (f"{project.setting('support_type', config)}, style {project.setting('support_style', config)}, "
            f"threshold {project.setting('support_threshold_angle', config)}°, on build plate only: {onPlate}")


def isChecked(project, objectId):
    """Whether Bambu Studio runs its check on an object: only with tree supports."""
    config = project.objects.get(objectId, {}).get("config", {})
    return (str(project.setting("enable_support", config)) == "1"
            and "tree" in str(project.setting("support_type", config)))


def plateChecked(project, plateIndex):
    return any(isChecked(project, objectId) for objectId, _ in project.plate(plateIndex).instances)
