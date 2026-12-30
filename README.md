# NonManifoldVisualizer

Shows exactly the non-manifold edges Bambu Studio reports on an STL, plus the usual causes.

- `nmcheck file.stl`: terminal report of what Bambu Studio will flag (non-manifold edges, reversed faces), with STL coordinates.
  `nmcheck file.3mf` asks Bambu Studio itself, object by object.
- `nmcheck --supports project.3mf`: where Bambu Studio's "overhang region(s) that could not get support" are, and what is
  under them. `nmview project.3mf` shows them. See [Unsupported overhangs](#unsupported-overhangs-added-2026-12-29).
- `nmview file.stl`: 3D viewer (PySide6 + VTK) that highlights each issue and flies to it. It's also in the KDE
  menu (and favourites) as "Non-manifold Viewer", and in Dolphin's Open With for STLs.

To run them from anywhere, symlink both launchers into `~/.local/bin`: `ln -s "$PWD"/nm{check,view} ~/.local/bin/`.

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

The build compiles the admesh, LocalesUtils, MeshDiagnostics and MeshRaycast sources in place from the BambuStudio tree
(`-DBAMBU_SRC=...`, default `~/Documents/src/BambuStudio`). `bsmesh/main.cpp` holds a copy of the static
`trianglemesh_repair_on_import()` from `src/libslic3r/TriangleMesh.cpp`; re-check it after big BS updates.
It needs system Boost (log, nowide), Eigen3 and TBB. Python needs numpy, scipy, PySide6 and vtk,
and shapely for the outlines of unsupported overhangs (without it only their middle is marked).

Without the helper, both tools fall back to the exact-weld recipe above and say so. The fallback can differ from
BS in the cases BS repairs or misses (see `tests/parity.py` output).

## Use

```sh
nmcheck part.stl                 # BS-style summary + where each issue is
nmcheck --bs-check part.stl      # also run `bambu-studio --debug 5 --info` and compare
nmcheck project.3mf              # Bambu Studio's own verdict per object
nmcheck --all --json part.stl    # everything, machine-readable
nmview part.stl
nmcheck --supports --plate 3 project.3mf   # slice plate 3 (default: every plate) and locate unsupported overhangs
nmview --plate 3 project.3mf               # the same in 3D; without --plate: pick a plate, then "Find unsupported overhangs"
```

`nmcheck` exits 0 when BS would show no error, 1 when it would report non-manifold edges or reversed faces
(with `--supports`: unsupported overhangs), 2 if a file can't be read or sliced.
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
| Same-direction edges (blue) | two neighbouring faces wound opposite ways: BS then reports reversed faces |
| Reversed faces (pink) | a ray of BS's test whose first hit was a back face, with a verdict |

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
| `nmviz/supports.py` | projects: plates and meshes from the 3mf, `bambu-studio --slice`, finding its regions in the mesh |
| `nmviz/cli.py`, `nmviz/viewer.py` | `nmcheck` and `nmview` |
| `nmcheck`, `nmview` | launchers (work through symlinks) |
| `assets/` | icon and desktop entry |
| `tests/` | fixtures and the parity check |

## Tests

```sh
python3 tests/makeFixtures.py /tmp/fixtures   # small STLs with one defect each, binary and ASCII
python3 tests/parity.py /tmp/fixtures          # bsmesh vs `bambu-studio --info` vs exact weld
python3 tests/parity.py ~/Documents/Blender    # every STL under a folder
python3 tests/supports.py                      # unsupported overhangs on a made-up project, without Bambu Studio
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
# with this folder's path, so it also works when ~/.local/bin isn't in the desktop's PATH
sed "s|^Exec=nmview|Exec=$PWD/nmview|" assets/nmview.desktop > ~/.local/share/applications/nmview.desktop && kbuildsycoca6
# add to the application menu's favourites
qdbus6 org.kde.ActivityManager /ActivityManager/Resources/Linking \
  org.kde.ActivityManager.ResourcesLinking.LinkResourceToActivity \
  org.kde.plasma.favorites.applications applications:nmview.desktop :global
```

The viewer sets its app name, `WM_CLASS` and desktop file name to `nmview`, so the taskbar shows it as
"Non-manifold Viewer" with this icon, not as python3.

## Reversed faces (added 2026-12-23)

Bambu Studio 2.9's object list also shows "Error: reversed faces detected, which may affect rendering"
(`GUI_ObjectList.cpp`, from `has_reversed_faces`). nmcheck reports it, from BS's own test:
`bsmesh` calls `its_quick_diagnostics`, which is what `fill_initial_stats()` (`TriangleMesh.cpp`) runs on import, and passes
the test's `reversed-faces:` log lines to stderr (`log_stub.cpp` writes them itself: Boost.Log's default sink printed
nothing). How BS decides (`libslic3r/MeshDiagnostics.cpp`, `its_detect_reversed_faces`):
- Any non-manifold or **same-direction edge** (two neighbouring faces wound opposite ways) sets it, without rays.
  nmcheck says so and lists the same-direction edges (blue in the viewer).
- Otherwise, on a closed mesh, 46 rays are cast from outside the bounding box towards its centre. Hits that are coincident,
  on an edge or vertex, grazing or on slivers are skipped, and a back-facing first hit sets it.
  nmcheck lists each back-facing hit (pink) with a verdict: on an **inside-out piece** it is real (flip that piece);
  on a piece that is the right way out it is most likely the test's own miss, and nmcheck says when the ray ran along the
  plane of faces it therefore couldn't see (the crevice TPU tip v3: a level face at z 4, the box's centre height).
- Import repair runs first, so a single flipped face or a wholly inside-out shell is re-oriented by admesh and not flagged:
  what survives is mostly inside-out shells nested in or touching others, and the edge cases above.

The flag counts as an error: nmcheck exits 1. `--bs-check` runs `bambu-studio --debug 5 --info` and compares the flag
from the import's own mesh (the first `mesh-stats` line; the later ones are hulls). `nmcheck X.3mf` asks Bambu Studio
about each object of a project (matched to the debug lines by face count); for where and why, export the object as STL.

Checked 2026-12-23 against BS at commit 2aa4312d4 (the installed 02.09.02H build): the 25 fixtures and the flag on 33 of
the project STLs (8 ray-test flags, 5 edge-shortcut flags, 20 clean) all match. Of 1559 STLs under `~/Documents/Blender`, 90 are
flagged: 82 by the edge shortcut, 8 by rays (StashContainer, SuetFeeder, 2X6BirdFeeder: inside-out shells; `crevice_v3_tpu`: the miss).

## Unsupported overhangs (added 2026-12-29)

After slicing, BS can warn: "Model X has N overhang region(s) that could not get support", without saying where.
`PrintObject::warn_uncovered_overhangs()` (`PrintObject.cpp`) logs each region's height, middle and area, but the app's
log is encrypted. The command-line slicer logs the same lines in plain text, so the tool runs
`bambu-studio --debug 3 --slice N` on the project and reads them there.

- It slices the **saved** 3mf: save in BS first if you changed anything. It takes as long as slicing in BS, plus loading.
  The G-code and BS's temporary files are deleted; the 3mf is only read.
- Height, middle and area are BS's. The outline is the tool's own: what sticks out of a layer past the one below by more than
  the threshold angle allows (BS's rule), at the island that fits BS's middle. BS's area differs a little: it leaves out a strip along
  the wall (the support's xy distance) and adds painted areas. If nothing in the mesh fits, only the middle is marked.
- "below it" is what is straight under the overhang. If that is the model and "On build plate only" is on, support has nowhere to
  stand, which is the likely cause.
- BS only checks objects with tree supports, so plates without any are skipped. It shows no warning if an object's regions total less
  than 20 mm²; the tool lists those too and says so (grey in the viewer).
- Coordinates are plate coordinates (from the plate's front left corner). Each region is also given in the coordinates of the STL as
  it was imported.

Checked 2026-12-29 with the installed 02.09.02.62: plate 3 of `ChipmunkTableH2D_v2.3mf` gives the app's 2 regions, and none with "On build
plate only" off. A shelf of known size over a slab, put into a project, was found at its true place in the default and slim tree
styles.

## Licence

GNU AGPL v3, see [LICENSE](LICENSE). `bsmesh/main.cpp` and `bsmesh/log_stub.cpp` contain code from
[Bambu Studio](https://github.com/bambulab/BambuStudio), which is under the same licence. This project isn't affiliated with Bambu Lab.
