"""Check nmviz.supports without Bambu Studio: a made-up project and slicer log with known geometry.

Usage: python3 tests/supports.py

Plate 2 holds two copies of a part (one turned 90 degrees): a 40x40x2 slab, and 5 mm above it a 20x10x2 shelf on a
post. The shelf's underside is the overhang; the slab is what's below it.
"""

import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nmviz.supports import (loadPlateMesh, loadProject, parseRegions, plateChecked, plateReport)  # noqa: E402

boxFaces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
            (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]


def box(lo, hi):
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    return [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]


def writeProject(path):
    # mesh coordinates are centred on the part, as Bambu Studio stores them; the STL's origin was its corner
    boxes = [box((0, 0, 0), (40, 40, 2)), box((30, 10, 2), (40, 20, 9)), box((10, 10, 7), (30, 20, 9))]
    v = np.array([p for b in boxes for p in b], float) - (20, 20, 4.5)
    f = [tuple(i + 8 * k for i in t) for k in range(3) for t in boxFaces]
    vertices = "".join(f'<vertex x="{x:.9g}" y="{y:.9g}" z="{z:.9g}"/>\n' for x, y, z in v)
    # painted triangles carry an extra attribute with digits in it
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"{" paint_supports=" + chr(34) + "4E8" + chr(34) if k % 5 == 0 else ""}/>\n'
                        for k, (a, b, c) in enumerate(f))
    # plate 2's corner is at x 120 (bed 100 x 1.2)
    model = f'''<model><resources><object id="2" type="model"><components>
<component p:path="/3D/Objects/part.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object></resources><build>
<item objectid="2" transform="1 0 0 0 1 0 0 0 1 145 25 4.5" printable="1"/>
<item objectid="2" transform="0 1 0 -1 0 0 0 0 1 195 25 4.5" printable="1"/>
</build></model>'''
    part = f'<model><resources><object id="1" type="model"><mesh><vertices>\n{vertices}</vertices><triangles>\n{triangles}</triangles></mesh></object></resources></model>'
    settings = '''<config><object id="2"><metadata key="name" value="shelf.stl"/><metadata key="support_type" value="tree(auto)"/>
<part id="1" subtype="normal_part"><metadata key="source_file" value="shelf.stl"/><metadata key="source_offset_x" value="20"/>
<metadata key="source_offset_y" value="20"/><metadata key="source_offset_z" value="4.5"/></part></object>
<plate><metadata key="plater_id" value="1"/></plate>
<plate><metadata key="plater_id" value="2"/>
<model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/></model_instance>
<model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="1"/></model_instance></plate></config>'''
    config = '''{"enable_support": "1", "support_type": "normal(auto)", "support_style": "default", "support_threshold_angle": "30",
"support_on_build_plate_only": "1", "layer_height": "0.2", "printable_area": ["0x0", "100x0", "100x100", "0x100"]}'''
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model)
        z.writestr("3D/Objects/part.model", part)
        z.writestr("Metadata/model_settings.config", settings)
        z.writestr("Metadata/project_settings.config", config)


# Two threads interleaved; no warning names the second object, as when its total is under Bambu Studio's 20 mm2 limit
log = """[2026-01-01 00:00:00.1] [0x01] [info]    [BambuStudio.cpp:8073 run] start Print::process for partplate 2
[2026-01-01 00:00:00.2] [0x0a] [info]    [PrintObject.cpp:1 f] Uncovered overhang region: z=7.2-7.2 x=145 y=20 area=200
[2026-01-01 00:00:00.2] [0x0b] [info]    [PrintObject.cpp:1 f] Uncovered overhang region: z=7.2-7.2 x=200 y=25 area=1.96e+02
[2026-01-01 00:00:00.3] [0x0b] [info]    [PrintObject.cpp:1 f] Uncovered overhang check on object other.stl: 1 region(s) from 1 of 9 layer island(s) uncovered, 196 mm2, lowest_z=7.2
[2026-01-01 00:00:00.3] [0x0a] [info]    [PrintObject.cpp:1 f] Uncovered overhang check on object shelf.stl: 1 region(s) from 1 of 9 layer island(s) uncovered, 200 mm2, lowest_z=7.2
[2026-01-01 00:00:00.4] [0x01] [warning] [BambuStudio.cpp:8177 run] plate 2: found NON_CRITICAL slicing warnings: Unsupported overhangs were detected.
Model "shelf.stl" has 1 overhang region(s) that could not get support. Try adjusting the support settings or re-orienting the object.
"""


def main():
    with tempfile.TemporaryDirectory(prefix="nmviz") as tmp:
        path = Path(tmp) / "test.3mf"
        writeProject(path)
        project = loadProject(path)
        assert not plateChecked(project, 1) and plateChecked(project, 2)
        mesh, parts = loadPlateMesh(project, 2)
    assert len(parts) == 2 and len(mesh.faces) == 72
    assert np.allclose(mesh.vertices.min(axis=0), (5, 5, 0)) and np.allclose(mesh.vertices.max(axis=0), (95, 45, 9))

    regions, checked = parseRegions(project, log)
    assert checked == [2]
    assert [(r.objectName, r.warned, r.area) for r in regions] == [("shelf.stl", True, 200), ("other.stl", False, 196)]

    first, second = plateReport(mesh, parts, regions, project, 0.2).issues
    # the shelf's underside: x 15-35, y 15-25 on the plate, z 7, with the slab's top (z 2) under it. The outline
    # starts a layer's threshold reach (0.2 / tan 31 = 0.33 mm) away from the post.
    assert np.allclose(first.bboxMin, (15, 15, 7), atol=0.01), first.bboxMin
    assert np.allclose(first.bboxMax, (34.667, 25, 7), atol=0.01), first.bboxMax
    assert "the model itself, 5.0 mm down" in first.detail and "likely the cause" in first.detail
    # back in STL coordinates the marker is on the shelf's underside again
    assert np.allclose(first.center + (-5, -5, 0), [float(x) for x in first.detail.split("STL's own coordinates: (")[1].split(")")[0].split(",")], atol=0.01)
    assert second.minor and "shows no warning" in second.detail
    assert np.allclose(second.bboxMax - second.bboxMin, (10, 19.667, 0), atol=0.01)      # the turned copy
    print("supports: ok")


if __name__ == "__main__":
    main()
