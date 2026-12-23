"""nmview: show what Bambu Studio flags on an STL.

Usage: nmview [file.stl]
Keys: n / p next / previous issue, f fit all, x X-ray, w wireframe, ctrl+o open, ctrl+q quit.
"""

import html
import os
import sys
import threading
from pathlib import Path

import numpy as np
import vtkmodules.qt

vtkmodules.qt.PyQtImpl = "PySide6"

import vtkmodules.vtkInteractionStyle  # noqa: F401  (registers the interactor styles)
import vtkmodules.vtkRenderingOpenGL2  # noqa: F401  (registers the OpenGL backend)
from PySide6.QtCore import QFileSystemWatcher, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QCheckBox, QDockWidget, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QLabel, QMainWindow, QPlainTextEdit, QPushButton, QSplitter,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
from vtkmodules.qt.QVTKRenderWindowInteractor import QVTKRenderWindowInteractor
from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray
from vtkmodules.vtkCommonCore import vtkLookupTable, vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
from vtkmodules.vtkInteractionStyle import vtkInteractorStyleTrackballCamera
from vtkmodules.vtkInteractionWidgets import vtkOrientationMarkerWidget
from vtkmodules.vtkRenderingAnnotation import vtkAxesActor
from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper, vtkPropPicker, vtkRenderer

from .analysis import Settings, analyze, categories, fmt
from .bsImport import bambuInfo, loadBambu

colours = {
    "nm": (0.92, 0.10, 0.10),
    "open": (1.00, 0.55, 0.00),
    "pinch": (0.60, 0.30, 1.00),
    "near": (1.00, 0.30, 0.80),
    "sliver": (1.00, 0.90, 0.10),
    "piece": (0.10, 0.85, 0.90),
    "flip": (0.20, 0.45, 1.00),
    "backhit": (1.00, 0.20, 0.55),
}
shownByDefault = {"nm", "open", "flip", "backhit", "pinch", "piece"}
maxListed = 5000
meshColour = (0.78, 0.78, 0.80)


def polyData(points, cellSize):
    """Polydata of consecutive groups of cellSize points (1 = verts, 2 = lines, 3 = triangles)."""
    points = np.ascontiguousarray(points, dtype=np.float32).reshape(-1, 3)
    vtkPts = vtkPoints()
    vtkPts.SetData(numpy_to_vtk(points, deep=True))
    n = len(points) // cellSize
    cells = vtkCellArray()
    cells.SetData(numpy_to_vtkIdTypeArray(np.arange(0, n * cellSize + 1, cellSize, dtype=np.int64), deep=True),
                  numpy_to_vtkIdTypeArray(np.arange(n * cellSize, dtype=np.int64), deep=True))
    poly = vtkPolyData()
    poly.SetPoints(vtkPts)
    {1: poly.SetVerts, 2: poly.SetLines, 3: poly.SetPolys}[cellSize](cells)
    return poly


def meshPolyData(vertices, faces):
    vtkPts = vtkPoints()
    vtkPts.SetData(numpy_to_vtk(np.ascontiguousarray(vertices, dtype=np.float32), deep=True))
    cells = vtkCellArray()
    cells.SetData(numpy_to_vtkIdTypeArray(np.arange(0, 3 * len(faces) + 1, 3, dtype=np.int64), deep=True),
                  numpy_to_vtkIdTypeArray(faces.astype(np.int64).ravel(), deep=True))
    poly = vtkPolyData()
    poly.SetPoints(vtkPts)
    poly.SetPolys(cells)
    return poly


def makeActor(poly, colour, kind, size=4.0, opacity=1.0):
    mapper = vtkPolyDataMapper()
    mapper.SetInputData(poly)
    mapper.ScalarVisibilityOff()
    actor = vtkActor()
    actor.SetMapper(mapper)
    prop = actor.GetProperty()
    prop.SetColor(colour)
    prop.SetOpacity(opacity)
    if kind == "lines":
        prop.SetLineWidth(size)
        prop.SetRenderLinesAsTubes(True)
        prop.LightingOff()
        mapper.SetRelativeCoincidentTopologyLineOffsetParameters(-2, -4)
    elif kind == "points":
        prop.SetPointSize(size)
        prop.SetRenderPointsAsSpheres(True)
    else:
        mapper.SetRelativeCoincidentTopologyPolygonOffsetParameters(-1, -2)
    return actor


class QuietStyle(vtkInteractorStyleTrackballCamera):
    """Trackball camera without VTK's single-letter keys (e/q would quit, etc.); Qt shortcuts handle keys."""

    def __init__(self):
        super().__init__()
        self.AddObserver("CharEvent", lambda *_: None)
        self.AddObserver("KeyPressEvent", lambda *_: None)


class Bridge(QObject):
    loaded = Signal(object)
    failed = Signal(str)
    verified = Signal(object)


class Viewer(QMainWindow):
    def __init__(self, path=None):
        super().__init__()
        self.resize(1500, 950)
        self.setAcceptDrops(True)
        self.path = None
        self.mesh = None
        self.report = None
        self.generation = 0
        self.layerActors = {}
        self.selectActors = []
        self.issueOrder = []
        self.current = -1
        self.bridge = Bridge()
        self.bridge.loaded.connect(self.onLoaded)
        self.bridge.failed.connect(self.onFailed)
        self.bridge.verified.connect(self.onVerified)
        self.watcher = QFileSystemWatcher(self)
        self.watcher.fileChanged.connect(self.onFileChanged)
        self.reloadTimer = QTimer(self, singleShot=True, interval=800)
        self.reloadTimer.timeout.connect(lambda: self.load(self.path, keepCamera=True))

        self.buildScene()
        self.buildPanel()
        self.buildActions()
        self.statusBar().showMessage("Open an STL (ctrl+o) or drop one here. Coordinates are STL coordinates.")
        if path:
            self.load(path)

    # ---- layout ----

    def buildScene(self):
        self.vtkWidget = QVTKRenderWindowInteractor(self)
        self.setCentralWidget(self.vtkWidget)
        win = self.vtkWidget.GetRenderWindow()
        win.SetNumberOfLayers(3)
        self.renderer = vtkRenderer()
        self.renderer.SetBackground(0.16, 0.17, 0.19)
        self.renderer.SetBackground2(0.30, 0.32, 0.36)
        self.renderer.GradientBackgroundOn()
        self.overlay = vtkRenderer()   # markers drawn on top so they stay visible inside or behind the part
        self.overlay.SetLayer(1)
        self.overlay.InteractiveOff()
        self.overlay.SetActiveCamera(self.renderer.GetActiveCamera())
        self.top = vtkRenderer()       # the issues Bambu Studio reports (and the selection) above everything else
        self.top.SetLayer(2)
        self.top.InteractiveOff()
        self.top.SetActiveCamera(self.renderer.GetActiveCamera())
        win.AddRenderer(self.renderer)
        win.AddRenderer(self.overlay)
        win.AddRenderer(self.top)
        vtkPolyDataMapper.SetResolveCoincidentTopologyToPolygonOffset()

        self.interactor = win.GetInteractor()
        self.style = QuietStyle()
        self.interactor.SetInteractorStyle(self.style)
        self.picker = vtkPropPicker()
        self.pressPos = None
        self.style.AddObserver("LeftButtonPressEvent", self.onPress, 1.0)
        self.style.AddObserver("LeftButtonReleaseEvent", self.onRelease, 1.0)

        axes = vtkAxesActor()
        self.axesWidget = vtkOrientationMarkerWidget()
        self.axesWidget.SetOrientationMarker(axes)
        self.axesWidget.SetInteractor(self.interactor)
        self.axesWidget.SetViewport(0.0, 0.0, 0.12, 0.18)
        self.axesWidget.EnabledOn()
        self.axesWidget.InteractiveOff()

        self.meshActor = None
        self.vtkWidget.Initialize()

    def buildPanel(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        self.summary = QLabel("No file")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.RichText)
        layout.addWidget(self.summary)

        row = QHBoxLayout()
        self.xray = QCheckBox("X-ray (x)")
        self.xray.toggled.connect(self.applyMeshLook)
        self.wire = QCheckBox("Wireframe (w)")
        self.wire.toggled.connect(self.applyMeshLook)
        self.byPiece = QCheckBox("Colour by piece")
        self.byPiece.toggled.connect(self.applyMeshLook)
        for w in (self.xray, self.wire, self.byPiece):
            row.addWidget(w)
        layout.addLayout(row)

        form = QFormLayout()
        self.nearTol = QDoubleSpinBox(decimals=5, minimum=1e-5, maximum=1.0, singleStep=0.0005, value=Settings.nearTol)
        self.nearTol.setSuffix(" mm")
        self.sliverArea = QDoubleSpinBox(decimals=8, minimum=1e-10, maximum=1.0, singleStep=1e-6, value=Settings.sliverArea)
        self.sliverArea.setSuffix(" mm²")
        form.addRow("Near-coincident within", self.nearTol)
        form.addRow("Sliver area below", self.sliverArea)
        layout.addLayout(form)
        row = QHBoxLayout()
        reanalyze = QPushButton("Re-analyse")
        reanalyze.clicked.connect(lambda: self.load(self.path, keepCamera=True))
        self.verifyButton = QPushButton("Verify with Bambu Studio")
        self.verifyButton.clicked.connect(self.verify)
        row.addWidget(reanalyze)
        row.addWidget(self.verifyButton)
        layout.addLayout(row)

        splitter = QSplitter(Qt.Vertical)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemChanged.connect(self.onItemChanged)
        self.tree.currentItemChanged.connect(self.onCurrentItem)
        self.detail = QPlainTextEdit(readOnly=True)
        self.detail.setPlaceholderText("Select an issue to see its coordinates")
        splitter.addWidget(self.tree)
        splitter.addWidget(self.detail)
        splitter.setSizes([600, 200])
        layout.addWidget(splitter, 1)

        dock = QDockWidget("Issues", self)
        dock.setWidget(panel)
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        self.addDockWidget(Qt.RightDockWidgetArea, dock)
        dock.setMinimumWidth(460)

    def buildActions(self):
        menu = self.menuBar().addMenu("&File")
        openAct = QAction("&Open...", self, shortcut=QKeySequence.Open, triggered=self.openDialog)
        quitAct = QAction("&Quit", self, shortcut=QKeySequence.Quit, triggered=self.close)
        menu.addAction(openAct)
        menu.addAction(quitAct)
        for key, fn in (("n", lambda: self.step(1)), ("p", lambda: self.step(-1)), ("f", self.fitAll),
                        ("x", self.xray.toggle), ("w", self.wire.toggle)):
            QShortcut(QKeySequence(key), self, activated=fn, context=Qt.ApplicationShortcut)

    # ---- loading ----

    def openDialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open STL", os.path.dirname(self.path or os.getcwd()),
                                              "STL files (*.stl *.STL);;All files (*)")
        if path:
            self.load(path)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if urls:
            self.load(urls[0])

    def load(self, path, keepCamera=False):
        if not path:
            return
        path = os.path.abspath(path)
        keepCamera = keepCamera and path == self.path
        self.generation += 1
        gen = self.generation
        settings = Settings(nearTol=self.nearTol.value(), sliverArea=self.sliverArea.value())
        self.statusBar().showMessage(f"Loading {path} ...")
        self.summary.setText(f"<b>{os.path.basename(path)}</b><br>analysing ...")

        def work():
            try:
                mesh = loadBambu(path)
                with np.errstate(all="ignore"):
                    report = analyze(mesh, settings)
                self.bridge.loaded.emit((gen, path, mesh, report, keepCamera))
            except Exception as e:
                self.bridge.failed.emit(f"{path}: {e}")
        threading.Thread(target=work, daemon=True).start()

    def onFailed(self, message):
        self.summary.setText(f"<span style='color:#e55'>Failed: {message}</span>")
        self.statusBar().showMessage(message)

    def onLoaded(self, result):
        gen, path, mesh, report, keepCamera = result
        if gen != self.generation:
            return
        camera = self.saveCamera() if keepCamera else None
        self.path, self.mesh, self.report = path, mesh, report
        self.setWindowTitle(os.path.basename(path))
        if path not in self.watcher.files():
            self.watcher.addPath(path)
        self.buildMeshActor()
        self.buildLayers()
        self.fillTree()
        self.showSummary()
        if camera:
            self.restoreCamera(camera)
        else:
            self.fitAll(iso=True)
        self.statusBar().showMessage(f"Loaded {path}. Coordinates are STL coordinates (Bambu Studio moves parts onto the plate).")

    def onFileChanged(self, path):
        # editors and OpenSCAD replace the file, which drops it from the watch list
        if os.path.exists(path) and path not in self.watcher.files():
            self.watcher.addPath(path)
        if path == self.path:
            self.statusBar().showMessage("File changed on disk, reloading ...")
            self.reloadTimer.start()

    # ---- scene ----

    def buildMeshActor(self):
        if self.meshActor:
            self.renderer.RemoveActor(self.meshActor)
        poly = meshPolyData(self.mesh.vertices, self.mesh.faces)
        pieces = numpy_to_vtk(self.report.pieces.astype(np.int32), deep=True)
        pieces.SetName("piece")
        poly.GetCellData().SetScalars(pieces)
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(poly)
        lut = vtkLookupTable()
        n = max(self.report.pieceCount, 1)
        lut.SetNumberOfTableValues(n)
        rng = np.random.default_rng(1)
        for i in range(n):
            r, g, b = 0.35 + 0.6 * rng.random(3)
            lut.SetTableValue(i, r, g, b, 1.0)
        lut.Build()
        mapper.SetLookupTable(lut)
        mapper.SetScalarRange(0, n - 1)
        mapper.SetScalarModeToUseCellData()
        self.meshActor = vtkActor()
        self.meshActor.SetMapper(mapper)
        self.meshActor.GetProperty().SetColor(meshColour)
        self.renderer.AddActor(self.meshActor)
        self.applyMeshLook()

    def applyMeshLook(self):
        if not self.meshActor:
            return
        prop = self.meshActor.GetProperty()
        prop.SetOpacity(0.25 if self.xray.isChecked() else 1.0)
        prop.SetEdgeVisibility(self.wire.isChecked())
        prop.SetEdgeColor(0.25, 0.25, 0.28)
        self.meshActor.GetMapper().SetScalarVisibility(self.byPiece.isChecked())
        self.render()

    def buildLayers(self):
        for actors in self.layerActors.values():
            for renderer, actor in actors:
                renderer.RemoveActor(actor)
        self.layerActors = {}
        v, f = self.mesh.vertices, self.mesh.faces
        # lowest priority first: at equal depth the marker drawn last wins, so non-manifold edges stay on top
        for cat in reversed(list(categories)):
            issues = self.report.byCategory(cat)
            actors = []
            colour = colours[cat]
            layer = self.top if cat in ("nm", "open", "pinch") else self.overlay
            segs = [i.segments for i in issues if i.segments is not None]
            lines = None
            if segs:
                lines = (layer, makeActor(polyData(np.concatenate(segs), 2), colour, "lines", 5))
            faceIds = [i.faceIds for i in issues if i.faceIds is not None]
            if faceIds and cat != "piece":
                ids = np.unique(np.concatenate(faceIds))
                actors.append((self.renderer, makeActor(polyData(v[f[ids]], 3), colour, "faces", opacity=0.55)))
            elif faceIds:
                # tint the small pieces only; a big one is usually the whole part
                small = [ids for ids in faceIds if len(ids) < 0.1 * len(f)]
                if small:
                    ids = np.concatenate(small)
                    actors.append((self.renderer, makeActor(polyData(v[f[ids]], 3), colour, "faces", opacity=0.35)))
            pts = [i.center[None] for i in issues]
            if pts:
                size = 9 if cat in ("near", "sliver", "piece") else 13
                actors.append((layer, makeActor(polyData(np.concatenate(pts), 1), colour, "points", size)))
            if segs:
                actors.append(lines)   # after the markers, so the edges themselves stay visible
            for renderer, actor in actors:
                renderer.AddActor(actor)
                actor.SetVisibility(cat in shownByDefault)
            self.layerActors[cat] = actors
        self.clearSelection()

    def setLayerVisible(self, cat, visible):
        for _, actor in self.layerActors.get(cat, []):
            actor.SetVisibility(visible)
        self.render()

    def clearSelection(self):
        for renderer, actor in self.selectActors:
            renderer.RemoveActor(actor)
        self.selectActors = []

    def select(self, issue):
        self.clearSelection()
        if issue.segments is not None:
            self.selectActors.append((self.top, makeActor(polyData(issue.segments, 2), (1, 1, 1), "lines", 7)))
        self.selectActors.append((self.top, makeActor(polyData(issue.center[None], 1), (1, 1, 1), "points", 20)))
        for renderer, actor in self.selectActors:
            renderer.AddActor(actor)
        self.detail.setPlainText(f"{categories[issue.category]}: {issue.label}\ncentre {fmt(issue.center)}\n"
                                 f"bbox {fmt(issue.bboxMin)} to {fmt(issue.bboxMax)}\n\n{issue.detail}")
        self.flyTo(issue.center, float(np.linalg.norm(issue.bboxMax - issue.bboxMin)))

    # ---- camera ----

    def render(self):
        self.vtkWidget.GetRenderWindow().Render()

    def fitAll(self, iso=False):
        if iso:
            # slicer-like start: Z up, looking from the front-right
            cam = self.renderer.GetActiveCamera()
            cam.SetFocalPoint(0, 0, 0)
            cam.SetPosition(1, -1.6, 1.1)
            cam.SetViewUp(0, 0, 1)
        self.renderer.ResetCamera()
        self.render()

    def saveCamera(self):
        cam = self.renderer.GetActiveCamera()
        return cam.GetPosition(), cam.GetFocalPoint(), cam.GetViewUp(), cam.GetParallelScale()

    def restoreCamera(self, saved):
        cam = self.renderer.GetActiveCamera()
        cam.SetPosition(saved[0])
        cam.SetFocalPoint(saved[1])
        cam.SetViewUp(saved[2])
        cam.SetParallelScale(saved[3])
        self.renderer.ResetCameraClippingRange()
        self.render()

    def flyTo(self, center, size, steps=12):
        cam = self.renderer.GetActiveCamera()
        startFocal, startPos = np.array(cam.GetFocalPoint()), np.array(cam.GetPosition())
        direction = startPos - startFocal
        direction /= np.linalg.norm(direction) or 1.0
        modelSize = float(np.linalg.norm(self.mesh.vertices.max(axis=0) - self.mesh.vertices.min(axis=0)))
        distance = max(size * 4, modelSize * 0.04, 1.0)
        endFocal, endPos = np.asarray(center), np.asarray(center) + direction * distance
        frame = [0]

        def tick():
            frame[0] += 1
            t = frame[0] / steps
            t = t * t * (3 - 2 * t)
            cam.SetFocalPoint(*(startFocal + (endFocal - startFocal) * t))
            cam.SetPosition(*(startPos + (endPos - startPos) * t))
            self.renderer.ResetCameraClippingRange()
            self.render()
            if frame[0] < steps:
                QTimer.singleShot(16, tick)
        tick()

    # ---- picking ----

    def onPress(self, obj, event):
        self.pressPos = self.interactor.GetEventPosition()
        self.style.OnLeftButtonDown()

    def onRelease(self, obj, event):
        self.style.OnLeftButtonUp()
        pos = self.interactor.GetEventPosition()
        if self.pressPos is None or self.mesh is None or max(abs(pos[0] - self.pressPos[0]), abs(pos[1] - self.pressPos[1])) > 3:
            return
        if self.picker.Pick(pos[0], pos[1], 0, self.renderer):
            p = np.array(self.picker.GetPickPosition())
            nearest = self.mesh.vertices[np.argmin(np.linalg.norm(self.mesh.vertices - p, axis=1))]
            self.statusBar().showMessage(f"Picked {fmt(p)}   nearest vertex {fmt(nearest)}")

    # ---- panel ----

    def showSummary(self):
        r, s = self.report, self.mesh.stats
        if r.nonManifoldEdges:
            head = f"<span style='color:#f44;font-size:15pt'><b>Error: {r.nonManifoldEdges} non-manifold edge{'s' if r.nonManifoldEdges != 1 else ''}</b></span>"
        else:
            head = "<span style='color:#4c4;font-size:15pt'><b>No non-manifold edges</b></span>"
        if r.reversedFaces:
            head += (f"<br><span style='color:#f44'><b>Error: reversed faces detected</b></span>"
                     f"<br><small>{html.escape(r.reversedReason)}</small>")
        if r.openEdges:
            head += f"<br><span style='color:#fa3'>Info: {r.openEdges} open edge{'s' if r.openEdges != 1 else ''}</span>"
        removed = s.get("degenerate_facets", 0)
        lines = [f"<b>{os.path.basename(self.path)}</b>", head,
                 f"{s.get('original_facets')} facets in file, {len(self.mesh.faces)} after import"
                 + (f" ({removed} degenerate removed)" if removed else "") + f", {r.pieceCount} piece(s)"]
        if self.mesh.approximate:
            lines.append("<span style='color:#fa3'>bsmesh helper not built: exact-weld approximation</span>")
        else:
            lines.append(f"<small>Bambu Studio import code @ {s.get('bambu_commit', '?')}</small>")
        self.summary.setText("<br>".join(lines))

    def fillTree(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        self.issueOrder = []
        for cat, title in categories.items():
            issues = self.report.byCategory(cat)
            top = QTreeWidgetItem([f"{title} ({len(issues)})"])
            top.setFlags(top.flags() | Qt.ItemIsUserCheckable)
            top.setCheckState(0, Qt.Checked if cat in shownByDefault else Qt.Unchecked)
            top.setData(0, Qt.UserRole, cat)
            top.setForeground(0, QBrush(QColor.fromRgbF(*colours[cat])))
            self.tree.addTopLevelItem(top)
            for issue in issues[:maxListed]:
                item = QTreeWidgetItem([issue.label])
                item.setData(0, Qt.UserRole, len(self.issueOrder))
                if issue.minor:
                    item.setForeground(0, QBrush(QColor("gray")))
                top.addChild(item)
                self.issueOrder.append((issue, item))
            if len(issues) > maxListed:
                top.addChild(QTreeWidgetItem([f"... {len(issues) - maxListed} more (see nmcheck --all)"]))
            top.setExpanded(cat in ("nm", "pinch", "piece") or (cat == "open" and len(issues) < 50))
        self.tree.blockSignals(False)
        self.current = -1

    def onItemChanged(self, item, column):
        if item.parent() is None:
            self.setLayerVisible(item.data(0, Qt.UserRole), item.checkState(0) == Qt.Checked)

    def onCurrentItem(self, item, previous):
        if item is None or item.parent() is None or item.data(0, Qt.UserRole) is None:
            return
        self.current = item.data(0, Qt.UserRole)
        issue = self.issueOrder[self.current][0]
        top = item.parent()
        if top.checkState(0) != Qt.Checked:
            top.setCheckState(0, Qt.Checked)
        self.select(issue)

    def step(self, delta):
        """Next / previous issue among the visible layers, important ones first."""
        visible = [i for i, (issue, item) in enumerate(self.issueOrder) if item.parent().checkState(0) == Qt.Checked]
        if not visible:
            return
        if self.current in visible:
            k = (visible.index(self.current) + delta) % len(visible)
        else:
            k = 0 if delta > 0 else len(visible) - 1
        self.tree.setCurrentItem(self.issueOrder[visible[k]][1])

    def verify(self):
        if not self.path:
            return
        self.verifyButton.setEnabled(False)
        self.verifyButton.setText("Running bambu-studio --info ...")
        path, gen = self.path, self.generation

        def work():
            try:
                self.bridge.verified.emit((gen, bambuInfo(path)))
            except Exception as e:
                self.bridge.verified.emit((gen, str(e)))
        threading.Thread(target=work, daemon=True).start()

    def onVerified(self, result):
        gen, info = result
        self.verifyButton.setEnabled(True)
        self.verifyButton.setText("Verify with Bambu Studio")
        if gen != self.generation or self.report is None:
            return
        if not isinstance(info, dict):
            self.statusBar().showMessage(f"bambu-studio --info failed: {info or 'not installed'}")
            return
        same = ((info["non_manifold_edges"], info["open_edges"], bool(info["has_reversed_faces"]))
                == (self.report.nonManifoldEdges, self.report.openEdges, bool(self.report.reversedFaces)))
        text = (f"bambu-studio --info: {info['non_manifold_edges']} non-manifold, {info['open_edges']} open edges"
                f"{', reversed faces' if info['has_reversed_faces'] else ''} - "
                + ("matches" if same else "MISMATCH"))
        self.summary.setText(self.summary.text() + f"<br><span style='color:{'#4c4' if same else '#f44'}'>{text}</span>")
        self.statusBar().showMessage(text)


def main():
    # VTK's render window embeds through X11, so run under XWayland on a Wayland desktop
    if os.environ.get("WAYLAND_DISPLAY") and os.environ.get("DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    # name, WM_CLASS and desktop file let the KDE panel show "Non-manifold Viewer" with its icon, not python3
    QApplication.setApplicationName("nmview")
    QApplication.setApplicationDisplayName("Non-manifold Viewer")
    QApplication.setDesktopFileName("nmview")
    app = QApplication.instance() or QApplication(sys.argv)
    app.setWindowIcon(QIcon.fromTheme("nmview", QIcon(str(Path(__file__).resolve().parent.parent / "assets" / "nmview.svg"))))
    viewer = Viewer(sys.argv[1] if len(sys.argv) > 1 else None)
    viewer.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
