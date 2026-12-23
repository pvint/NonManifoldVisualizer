# NonManifoldVisualizer

Shows exactly the non-manifold edges Bambu Studio reports on an STL, plus the usual causes.

- `nmcheck file.stl`: terminal report of what Bambu Studio will flag, with STL coordinates.
- `nmview file.stl`: 3D viewer (PySide6 + VTK) that highlights each issue and flies to it. It's also in the KDE
  menu (and favourites) as "Non-manifold Viewer", and in Dolphin's Open With for STLs.

Both launchers are symlinked into `~/.local/bin`.

## Why

Bambu Studio (BS) often says "Error: N non-manifold edges" on STLs that OpenSCAD ("manifold, NoError"),
admesh, trimesh `is_watertight` and Blender call clean. Past hunts (DeadblowHammer, DustPan, PECmap, BagLock)
found the method that matches BS:

1. Read the STL as written (float32).
2. Merge only bit-identical vertices. Any distance-based weld hides µm-scale edges or pinches new ones.
3. Drop only triangles whose corners collapsed. Keep zero-area slivers with three distinct corners.
4. Count faces per edge: more than 2 (nearly always 4) is BS's "non-manifold edge". Exactly 1 is its
   "Info: open edge".

What BS really does, from `~/Documents/src/BambuStudio`:
- `load_stl` calls `TriangleMesh::ReadSTLFile(repair = true)`.
- admesh then drops exactly-degenerate facets and pairs edges by exact float32 coordinates in file order.
- If unpaired edges remain, admesh snaps nearby vertices (tolerance = shortest edge) and removes unconnected facets.
- `stl_generate_shared_vertices` builds shared vertices by walking fans across paired edges. This is not a global weld.
- `its_edge_diagnostics` (`src/libslic3r/MeshDiagnostics.cpp`) counts the result.

So BS can quietly repair a 2 µm crack, delete a stray fin triangle, or miss a 4-face edge depending on
triangle order in the file. To match it exactly, this tool compiles BS's own import code into `bsmesh`.

## Build

```sh
cmake -S bsmesh -B bsmesh/build && cmake --build bsmesh/build
```

The build compiles the admesh, LocalesUtils and MeshDiagnostics sources in place from the BambuStudio tree
(`-DBAMBU_SRC=...`, default `~/Documents/src/BambuStudio`). `bsmesh/main.cpp` holds a copy of the static
`trianglemesh_repair_on_import()` from `src/libslic3r/TriangleMesh.cpp`; re-check it after big BS updates.
It needs system Boost (log, nowide) and Eigen3. Python needs numpy, scipy, PySide6 and vtk.

Without the helper, both tools fall back to the exact-weld recipe above and say so. The fallback can differ from
BS in the cases BS repairs or misses (see `tests/parity.py` output).

## Use

```sh
nmcheck part.stl                 # BS-style summary + where each issue is
nmcheck --bs-check part.stl      # also run `bambu-studio --info` and compare counts
nmcheck --all --json part.stl    # everything, machine-readable
nmview part.stl
```

`nmcheck` exits 0 when BS would show no error, 1 when it would report non-manifold edges, 2 if a file can't be read.
By default it hides near-coincident pairs that are only tiny real edges and lists slivers as a count; `--all`
shows everything. `--tol` and `--sliver` set the near-coincident distance (mm) and sliver area (mm²).

| Layer | Meaning |
|---|---|
| Non-manifold edges (red) | edge with >2 faces in the mesh BS builds: BS's "Error" |
| Open edges (orange) | edge with 1 face: BS's "Info" |
| Pinch vertices (violet) | faces meet at one point only; BS splits the vertex and doesn't report it |
| Near-coincident vertices (pink) | vertices closer than the tolerance. "Gaps" aren't joined by an edge; grey entries are only tiny real edges |
| Zero-area slivers (yellow) | triangles below the area threshold |
| Suspect pieces (cyan) | inside-out (negative volume), zero-thickness flaps, tiny pieces |

Viewer keys: `n`/`p` next/previous issue (visible layers only), `f` fit, `x` X-ray, `w` wireframe, `ctrl+o` open.
Clicking the model shows the picked point and nearest vertex. You can drop an STL onto the window. The file is
watched and reloads when OpenSCAD re-exports it, keeping the camera. Coordinates are STL coordinates.
BS moves parts onto the plate, so its own coordinates differ.

On a Wayland desktop the viewer runs under XWayland (`QT_QPA_PLATFORM=xcb`), because VTK's render window
embeds through X11.

A big mesh with many unconnected edges can take minutes to load. That time goes into admesh's "nearby" repair
pass, and BS spends the same time on the same file.

BS shows the warning on the object row in its object list. With several parts the flagged part is listed
under the object, so check which part file it really is.

## Layout

| Path | Contents |
|---|---|
| `bsmesh/` | C++ helper: BS's import code, writes the mesh BS builds + a JSON stats line |
| `nmviz/bsImport.py` | runs the helper (or the exact-weld fallback), `bambu-studio --info` wrapper |
| `nmviz/analysis.py` | edge classification (same rule as `its_edge_diagnostics`), extras, grid-cell clustering |
| `nmviz/cli.py`, `nmviz/viewer.py` | `nmcheck` and `nmview` |
| `nmcheck`, `nmview` | launchers (work through symlinks) |
| `assets/` | icon and desktop entry |
| `tests/` | fixtures and the parity check |

## Tests

```sh
python3 tests/makeFixtures.py /tmp/fixtures   # small STLs with one defect each, binary and ASCII
python3 tests/parity.py /tmp/fixtures          # bsmesh vs `bambu-studio --info` vs exact weld
python3 tests/parity.py ~/Documents/Blender    # every STL under a folder
```

Results on 2026-10-30, against BS at commit beb1b1363:
- **Fixtures:** 22/22 match. The exact-weld fallback differs on 7 of them: two cubes sharing an edge
  (file-order dependent), a 2 µm crack, a T-junction and a fin triangle, each in binary and ASCII.
- **Your STLs:** 826/828 under `~/Documents/Blender` match, 111 of them flagged by BS. The other two:
  - `2x6BirdFeeder-hex.stl`: `bambu-studio --info` timed out after 5 min (bsmesh took 5m21s, clean).
  - `ACBezel.stl`: matched after a fix to the helper's output.

## Desktop integration (KDE)

`assets/nmview.desktop` and `assets/nmview.svg` give the menu entry "Non-manifold Viewer" (also in Dolphin's
Open With for STLs; Bambu Studio stays the default). Install:

```sh
I=~/.local/share/icons/hicolor
mkdir -p $I/scalable/apps && cp assets/nmview.svg $I/scalable/apps/
for s in 32 48 64 128 256; do mkdir -p $I/${s}x${s}/apps; rsvg-convert -w $s -h $s assets/nmview.svg -o $I/${s}x${s}/apps/nmview.png; done
cp assets/nmview.desktop ~/.local/share/applications/ && kbuildsycoca6
# add to the application menu's favourites
qdbus6 org.kde.ActivityManager /ActivityManager/Resources/Linking \
  org.kde.ActivityManager.ResourcesLinking.LinkResourceToActivity \
  org.kde.plasma.favorites.applications applications:nmview.desktop :global
```

The viewer sets its app name, `WM_CLASS` and desktop file name to `nmview`, so the taskbar shows it as
"Non-manifold Viewer" with this icon, not as python3.

## To do: reversed faces (2026-12-09)

Bambu Studio 2.9's GUI also shows "Error: reversed faces detected, which may affect rendering"
(`GUI_ObjectList.cpp`, from `has_reversed_faces`), and nmcheck doesn't check it yet. `crevice_tpu.stl`
(VacuumAttachments) passed `nmcheck --bs-check` and then got that error in the GUI.
- The check is `its_detect_reversed_faces` (`libslic3r/MeshDiagnostics.cpp`). Any non-manifold or
  same-direction edge sets it. Otherwise, on a closed mesh, 46 rays are cast from outside the bounding box
  towards its centre, and a back-facing first hit sets it.
- `bambu-studio --info` prints nothing about it, but `--debug 5 --info file` logs it:
  grep `reversed-faces: FLAG`, and see `layer3 backface#` for the face, ray and hit point.
  Add that to `--bs-check`, and run it on a 3mf as well as on the STL.
- It can be a false positive. The crevice TPU tip is a clean closed ring, 0 .. 8 mm tall, with a level
  face at z 4: the bounding box's centre height. A horizontal ray in that face's plane loses the hit,
  and the first one left is on the inside of the far wall (hit (4, 9.1, 4), N (-1, 0, 0)). So report
  the hit point, and say when it lies in the plane of a face, rather than calling the mesh broken.
