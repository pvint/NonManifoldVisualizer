"""nmview: show what Bambu Studio flags on an STL, or the unsupported overhangs on a project's plate.

Usage: nmview [file.stl]
       nmview [--plate N] project.3mf   (with --plate, slices that plate right away)
Keys: n / p next / previous issue, f fit all, x X-ray, w wireframe, ctrl+o open, ctrl+q quit.
"""

import argparse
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
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDockWidget, QDoubleSpinBox, QFileDialog, QFormLayout,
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
from .supports import loadPlateMesh, loadProject, plateChecked, plateReport, slicePlate, supportSettings

colours = {
    "nm": (0.92, 0.10, 0.10),
    "open": (1.00, 0.55, 0.00),
    "pinch": (0.60, 0.30, 1.00),
    "near": (1.00, 0.30, 0.80),
    "sliver": (1.00, 0.90, 0.10),
    "piece": (0.10, 0.85, 0.90),
    "flip": (0.20, 0.45, 1.00),
    "backhit": (1.00, 0.20, 0.55),
    "support": (1.00, 0.25, 0.10),
}
shownByDefault = {"nm", "open", "flip", "backhit", "pinch", "piece", "support"}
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
    supports = Signal(object)


class Viewer(QMainWindow):
    def __init__(self, path=None, plate=0):
        super().__init__()
        self.resize(1500, 950)
        self.setAcceptDrops(True)
        self.path = None
        self.mesh = None
        self.report = None
        self.project = None       # set for a 3mf, with the plate shown and its parts
        self.plate = 0
        self.parts = []
        self.supportState = None  # None: not checked yet, "running", "done", or an error message
        self.generation = 0
        self.layerActors = {}
        self.selectActors = []
        self.issueOrder = []
        self.current = -1
        self.bridge = Bridge()
        self.bridge.loaded.connect(self.onLoaded)
        self.bridge.failed.connect(self.onFailed)
        self.bridge.verified.connect(self.onVerified)
        self.bridge.supports.connect(self.onSupports)
        self.watcher = QFileSystemWatcher(self)
        self.watcher.fileChanged.connect(self.onFileChanged)
        self.reloadTimer = QTimer(self, singleShot=True, interval=800)
        self.reloadTimer.timeout.connect(lambda: self.load(self.path, keepCamera=True))

        self.buildScene()
        self.buildPanel()
        self.buildActions()
        self.statusBar().showMessage("Open an STL or a Bambu Studio project (ctrl+o), or drop one here.")
        if path:
            self.load(path, plate=plate, check=bool(plate))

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

        # only for a project
        self.projectPanel = QWidget()
        row = QHBoxLayout(self.projectPanel)
        row.setContentsMargins(0, 0, 0, 0)
        self.plateBox = QComboBox()
        self.plateBox.activated.connect(lambda k: self.load(self.path, plate=self.plateBox.itemData(k)))
        self.supportButton = QPushButton("Find unsupported overhangs")
        self.supportButton.setToolTip("Slices the plate with Bambu Studio, as saved in the 3mf")
        self.supportButton.clicked.connect(self.checkSupports)
        row.addWidget(self.plateBox)
        row.addWidget(self.supportButton, 1)
        self.projectPanel.hide()
        layout.addWidget(self.projectPanel)

        # only for an STL
        self.stlPanel = QWidget()
        stlLayout = QVBoxLayout(self.stlPanel)
        stlLayout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stlPanel)
        form = QFormLayout()
        self.nearTol = QDoubleSpinBox(decimals=5, minimum=1e-5, maximum=1.0, singleStep=0.0005, value=Settings.nearTol)
        self.nearTol.setSuffix(" mm")
        self.sliverArea = QDoubleSpinBox(decimals=8, minimum=1e-10, maximum=1.0, singleStep=1e-6, value=Settings.sliverArea)
        self.sliverArea.setSuffix(" mm²")
        form.addRow("Near-coincident within", self.nearTol)
        form.addRow("Sliver area below", self.sliverArea)
        stlLayout.addLayout(form)
        row = QHBoxLayout()
        reanalyze = QPushButton("Re-analyse")
        reanalyze.clicked.connect(lambda: self.load(self.path, keepCamera=True))
        self.verifyButton = QPushButton("Verify with Bambu Studio")
        self.verifyButton.clicked.connect(self.verify)
        row.addWidget(reanalyze)
        row.addWidget(self.verifyButton)
        stlLayout.addLayout(row)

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
        path, _ = QFileDialog.getOpenFileName(self, "Open STL or project", os.path.dirname(self.path or os.getcwd()),
                                              "STL and projects (*.stl *.STL *.3mf *.3MF);;All files (*)")
        if path:
            self.load(path)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if urls:
            self.load(urls[0])

    def load(self, path, keepCamera=False, plate=0, check=False):
        """Show an STL, or a plate of a project (0: the plate shown, else the first with objects on it).
        check also slices the plate once it is loaded."""
        if not path:
            return
        path = os.path.abspath(path)
        if path == self.path:
            plate = plate or self.plate
        keepCamera = keepCamera and path == self.path and plate == self.plate
        self.generation += 1
        gen = self.generation
        if path.lower().endswith(".3mf"):
            return self.loadPlate(path, gen, keepCamera, plate, check)
        settings = Settings(nearTol=self.nearTol.value(), sliverArea=self.sliverArea.value())
        self.statusBar().showMessage(f"Loading {path} ...")
        self.summary.setText(f"<b>{os.path.basename(path)}</b><br>analysing ...")

        def work():
            try:
                mesh = loadBambu(path)
                with np.errstate(all="ignore"):
                    report = analyze(mesh, settings)
                self.bridge.loaded.emit((gen, path, mesh, report, keepCamera, None))
            except Exception as e:
                self.bridge.failed.emit(f"{path}: {e}")
        threading.Thread(target=work, daemon=True).start()

    def loadPlate(self, path, gen, keepCamera, plate, check):
        self.statusBar().showMessage(f"Loading {path} ...")
        self.summary.setText(f"<b>{html.escape(os.path.basename(path))}</b><br>loading ...")

        def work():
            try:
                project = loadProject(path)
                index = plate or next((p.index for p in project.plates if p.instances), 1)
                mesh, parts = loadPlateMesh(project, index)
                report = plateReport(mesh, parts)
                self.bridge.loaded.emit((gen, path, mesh, report, keepCamera, (project, index, parts, check)))
            except Exception as e:
                self.bridge.failed.emit(f"{path}: {e}")
        threading.Thread(target=work, daemon=True).start()

    def checkSupports(self):
        """Slice the plate shown and mark the overhangs Bambu Studio found no support for."""
        if self.project is None or self.supportState == "running":
            return
        gen, project, plate, mesh, parts = self.generation, self.project, self.plate, self.mesh, self.parts
        self.supportState = "running"
        self.supportButton.setEnabled(False)
        self.showSummary()
        self.statusBar().showMessage(f"Slicing plate {plate} with Bambu Studio (as long as in Bambu Studio itself) ...")

        def work():
            try:
                regions, layerHeight = slicePlate(project, plate)
                self.bridge.supports.emit((gen, plateReport(mesh, parts, regions, project, layerHeight)))
            except Exception as e:
                self.bridge.supports.emit((gen, str(e)))
        threading.Thread(target=work, daemon=True).start()

    def onSupports(self, result):
        gen, report = result
        if gen != self.generation:
            return
        self.supportButton.setEnabled(True)
        if isinstance(report, str):
            self.supportState = report
            self.showSummary()
            self.statusBar().showMessage(report)
            return
        self.supportState = "done"
        self.report = report
        self.buildLayers()
        self.fillTree()
        self.showSummary()
        self.statusBar().showMessage("Coordinates are plate coordinates.")
        self.step(1)
        self.render()

    def onFailed(self, message):
        self.summary.setText(f"<span style='color:#e55'>Failed: {message}</span>")
        self.statusBar().showMessage(message)

    def onLoaded(self, result):
        gen, path, mesh, report, keepCamera, plateInfo = result
        if gen != self.generation:
            return
        camera = self.saveCamera() if keepCamera else None
        self.path, self.mesh, self.report = path, mesh, report
        self.project, self.plate, self.parts, check = plateInfo or (None, 0, [], False)
        self.supportState = None
        self.supportButton.setEnabled(self.project is not None and plateChecked(self.project, self.plate))
        self.projectPanel.setVisible(self.project is not None)
        self.stlPanel.setVisible(self.project is None)
        self.plateBox.clear()
        if self.project:
            for p in self.project.plates:
                self.plateBox.addItem(f"Plate {p.index}" + (f": {p.name}" if p.name else ""), p.index)
            self.plateBox.setCurrentIndex(self.plateBox.findData(self.plate))
        self.setWindowTitle(os.path.basename(path) + (f" - plate {self.plate}" if self.project else ""))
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
        if self.project:
            self.statusBar().showMessage(f"Loaded plate {self.plate} of {path}. Coordinates are plate coordinates.")
            if check and self.supportButton.isEnabled():
                self.checkSupports()
        else:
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
            layer = self.top if cat in ("nm", "open", "pinch", "support") else self.overlay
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
        size = float(np.linalg.norm(issue.bboxMax - issue.bboxMin))
        if issue.category == "support":
            self.flyTo(issue.center, size, fromBelow=True)   # an overhang only shows from underneath
        else:
            self.flyTo(issue.center, size)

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

    def flyTo(self, center, size, steps=12, fromBelow=False):
        cam = self.renderer.GetActiveCamera()
        startFocal, startPos = np.array(cam.GetFocalPoint()), np.array(cam.GetPosition())
        direction = startPos - startFocal
        direction /= np.linalg.norm(direction) or 1.0
        if fromBelow and direction[2] > -0.3:
            flat = direction[:2] / (np.linalg.norm(direction[:2]) or 1.0)
            direction = np.array([*(flat * 0.87), -0.5])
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

    def showProjectSummary(self):
        n, quiet = 0, 0
        for issue in self.report.issues:
            n, quiet = n + (not issue.minor), quiet + issue.minor
        state = self.supportState
        if not plateChecked(self.project, self.plate):
            head = "Nothing to check on this plate: Bambu Studio only checks tree supports"
        elif state is None:
            head = "<span style='color:#fa3'>Overhangs not checked yet: the check slices the plate</span>"
        elif state == "running":
            head = f"<span style='color:#fa3'>Slicing plate {self.plate} with Bambu Studio ...</span>"
        elif state != "done":
            head = f"<span style='color:#f44'>{html.escape(state)}</span>"
        elif n:
            head = (f"<span style='color:#f44;font-size:15pt'><b>{n} overhang region{'s' if n != 1 else ''} "
                    "could not get support</b></span>")
        else:
            head = "<span style='color:#4c4;font-size:15pt'><b>No unsupported-overhang warning</b></span>"
        if quiet:
            head += f"<br>{quiet} more too small for Bambu Studio's warning"
        lines = [f"<b>{html.escape(os.path.basename(self.path))}</b>, plate {self.plate}", head]
        for objectId in dict.fromkeys(p.objectId for p in self.parts):
            name = html.escape(self.project.objects[objectId]["name"])
            lines.append(f"<small>{name}: {html.escape(supportSettings(self.project, objectId))}</small>")
        lines.append("<small>From the saved 3mf: save in Bambu Studio first if you changed anything</small>")
        self.summary.setText("<br>".join(lines))

    def showSummary(self):
        if self.project:
            return self.showProjectSummary()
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
            if (cat == "support") != (self.project is not None):
                continue
            issues = self.report.byCategory(cat)
            unchecked = cat == "support" and self.supportState != "done"
            top = QTreeWidgetItem([f"{title} ({'not checked' if unchecked else len(issues)})"])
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
            top.setExpanded(cat in ("nm", "pinch", "piece", "support") or (cat == "open" and len(issues) < 50))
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
        if not self.path or self.project:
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
    ap = argparse.ArgumentParser(prog="nmview", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", nargs="?")
    ap.add_argument("--plate", type=int, default=0, metavar="N", help="plate of a 3mf project to slice and show")
    args = ap.parse_args()
    # VTK's render window embeds through X11, so run under XWayland on a Wayland desktop
    if os.environ.get("WAYLAND_DISPLAY") and os.environ.get("DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    # name, WM_CLASS and desktop file let the KDE panel show "Non-manifold Viewer" with its icon, not python3
    QApplication.setApplicationName("nmview")
    QApplication.setApplicationDisplayName("Non-manifold Viewer")
    QApplication.setDesktopFileName("nmview")
    app = QApplication.instance() or QApplication(sys.argv)
    app.setWindowIcon(QIcon.fromTheme("nmview", QIcon(str(Path(__file__).resolve().parent.parent / "assets" / "nmview.svg"))))
    viewer = Viewer(args.file, args.plate)
    viewer.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
