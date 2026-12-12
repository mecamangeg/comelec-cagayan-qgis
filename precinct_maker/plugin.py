"""QGIS plugin class: menu entry, toolbar button and the COMELEC Cagayan QGIS panel."""
import os
import traceback

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon

from .compat import QAction, log_text, log_warning

MENU = "&COMELEC Cagayan QGIS"


class PrecinctMakerPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.dock = None
        self.ask = None           # the Ask the AI panel (chat_panel.AskPanel), made with the add-on's panel
        self.actions = []

    def initGui(self):  # noqa: N802 - QGIS API
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))
        main = QAction(icon, "COMELEC Cagayan QGIS", self.iface.mainWindow())
        main.setCheckable(True)
        main.setToolTip("COMELEC Cagayan QGIS by PES Michael Camangeg: make COMELEC precinct maps of your city/municipality")
        main.toggled.connect(self.show_dock)
        guide = QAction("COMELEC Cagayan QGIS Guide (how to make a precinct map)", self.iface.mainWindow())
        guide.triggered.connect(self.show_guide)
        # the chat (Ask the AI, PES 4 Dec 2026): its own panel, tabbed beside the add-on's
        ask = QAction(QIcon(os.path.join(os.path.dirname(__file__), "icons", "ask_ai.svg")), "Ask the AI",
                      self.iface.mainWindow())
        ask.setCheckable(True)
        ask.setToolTip("Ask the AI about your map: barangays, precincts, voters, voting centers, DepEd schools, roads, "
                       "the manuals. It changes nothing.")
        ask.toggled.connect(self.show_ask)
        self.ask_action = ask
        from . import eo_mode
        ask.setVisible(eo_mode.is_full())          # EO mode (1.4.0): no AI
        self.actions = [main, guide, ask]
        # Its own toolbar, with the name beside the icon: on a narrow screen QGIS's crowded Plugins toolbar hides
        # icons behind its » arrow, and an icon alone is easy to miss.
        self.toolbar = self.iface.addToolBar("COMELEC Cagayan QGIS")
        self.toolbar.setObjectName("ComelecCagayanQgisToolbar")  # QGIS remembers where the user puts it
        self.toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toolbar.addAction(main)
        self.toolbar.addAction(ask)
        for act in self.actions:
            self.iface.addPluginToVectorMenu(MENU, act)
        from qgis.core import QgsProject
        QgsProject.instance().readProject.connect(self._project_opened)
        self._project_opened()  # enabled or reloaded with a workspace already open: number new precincts now

    def _project_opened(self, *_):
        """A saved workspace project numbers new precincts correctly even before the panel is opened."""
        try:
            from . import workspace
            ws = workspace.Workspace.from_project()
            if ws and ws.is_complete():
                workspace.activate(ws)
        except Exception:  # noqa: BLE001 - never block opening a project
            log_warning("The map's project could not be set up in full:\n" + traceback.format_exc())

    def _ensure_dock(self):
        if self.dock is None:
            from .dock import PrecinctMakerDock
            self.dock = PrecinctMakerDock(self.iface, self.iface.mainWindow())
            self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
            self.dock.visibilityChanged.connect(self._sync_action)
            self.dock.mode_changed.connect(self._mode_changed)
            from . import eo_mode
            if eo_mode.is_full():                  # EO mode (1.4.0): no Ask the AI panel
                self._add_ask()
        return self.dock

    def _mode_changed(self, full):
        """The key file was installed or removed: Ask the AI follows (EO mode has no AI)."""
        self.ask_action.setVisible(full)
        if full and self.ask is None:
            self._add_ask()
            self.dock.raise_()
        elif not full and self.ask is not None:
            self.ask.hide()

    def _add_ask(self):
        """The Ask the AI panel, tabbed beside the add-on's panel (the add-on's panel stays in front). Never blocks
        the add-on's panel: a failure is logged and the chat is simply not there."""
        try:
            from .chat_panel import AskPanel
            mw = self.iface.mainWindow()
            self.ask = AskPanel(self.dock, mw)
            # Hidden until it is a tab: iface.addDockWidget shows a dock at once, stacked under the add-on's panel,
            # and for that moment QGIS needed both panels' height (829 px on a 675 px laptop screen). Qt grew the
            # window and never shrank it back, so its bottom (Send, the add-on's lower buttons) was off the screen.
            self.ask.hide()
            area = mw.dockWidgetArea(self.dock)
            if area == Qt.DockWidgetArea.NoDockWidgetArea:
                area = Qt.DockWidgetArea.RightDockWidgetArea
            mw.addDockWidget(area, self.ask)
            if not self.dock.isFloating():
                mw.tabifyDockWidget(self.dock, self.ask)
            self.ask.show()
            self.ask.visibilityChanged.connect(self._sync_ask)
            self.dock.raise_()
        except Exception:  # noqa: BLE001 - the chat must never stop the add-on's panel from opening
            from qgis.core import Qgis, QgsMessageLog
            QgsMessageLog.logMessage(log_text("Ask the AI could not be opened:\n" + traceback.format_exc()),
                                     "COMELEC Cagayan QGIS", Qgis.MessageLevel.Warning)
            self.ask = None

    def _sync_action(self, visible):
        self.actions[0].blockSignals(True)
        self.actions[0].setChecked(visible)
        self.actions[0].blockSignals(False)

    def _sync_ask(self, visible):
        self.ask_action.blockSignals(True)
        self.ask_action.setChecked(visible)
        self.ask_action.blockSignals(False)

    def show_ask(self, visible=True):
        self._ensure_dock()
        from . import eo_mode
        if self.ask is None or visible and not eo_mode.is_full():
            self._sync_ask(False)
            return
        self.ask.setVisible(visible)
        if visible:
            self.ask.raise_()
            self.ask.question.setFocus()

    def show_dock(self, visible=True):
        dock = self._ensure_dock()
        dock.setVisible(visible)
        if visible:
            dock.raise_()

    def show_guide(self):
        self.show_dock(True)
        self.dock.show_guide("top")

    def unload(self):
        from qgis.core import QgsProject
        try:
            QgsProject.instance().readProject.disconnect(self._project_opened)
        except (TypeError, RuntimeError):
            pass
        for act in self.actions:
            self.iface.removePluginVectorMenu(MENU, act)
        # The number guard is this version's code: take it off, or after an update (plugin reload) the old guard
        # would keep numbering new precincts beside the new one.
        from . import blocks                     # street blocks (phase 2): their commit hooks are this version's too
        try:
            blocks.detach()
        except Exception:  # noqa: BLE001 - unloading never fails over a hook already gone
            pass   # nosec B110
        from . import eo_mode                    # EO mode's guards are this version's code too
        try:
            eo_mode.detach()
        except Exception:  # noqa: BLE001 - unloading never fails over a guard already gone
            pass   # nosec B110
        from . import precincts
        for lid, guard in list(precincts._GUARDS.items()):
            lyr = QgsProject.instance().mapLayer(lid)
            try:
                lyr.featureAdded.disconnect(guard)
            except (AttributeError, TypeError, RuntimeError):
                pass
        precincts._GUARDS.clear()
        if getattr(self, "toolbar", None) is not None:
            try:
                self.iface.mainWindow().removeToolBar(self.toolbar)
                self.toolbar.deleteLater()
            except (TypeError, RuntimeError):  # already gone, or not a real toolbar (tests)
                pass
            self.toolbar = None
        if self.ask is not None:          # before the add-on's panel: it uses its AI queue
            self.ask.cleanup()
            self.iface.mainWindow().removeDockWidget(self.ask)
            self.ask.deleteLater()
            self.ask = None
        if self.dock is not None:
            self.dock.cleanup()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
