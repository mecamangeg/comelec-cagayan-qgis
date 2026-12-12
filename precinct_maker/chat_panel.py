"""The "Ask the AI" panel (PES, 4 Dec 2026): the EO asks the AI companion about the map in plain words and reads the
answers inside QGIS, in the add-on's own look (no Hermes window, no Hermes name). It is tabbed beside the COMELEC
Cagayan QGIS panel; drag its tab out to see both.

  Chat       one conversation at a time (the list, New, Clear), saved in the workspace (chat.py): the EO's questions
             and the AI's answers as speech bubbles, the answers in Markdown (lists, tables, bold). Precinct numbers,
             barangays and voting centers in an answer are links: a click zooms to it and outlines it on the map.
             "Show on map" outlines everything the answer is about; "Make this a comment" opens the comment window
             with the change the AI suggests (a pin, then the usual Propose -> Approve). While the AI works: its steps
             in words ("Reading Linao East…"), the seconds, Stop. On a computer without the AI (an EO's laptop) the
             question is saved, and the AI at the PES office answers it when the workspace reaches it.
  Comments   every map pin's comment and its replies, as a conversation: Zoom to, Review, Send to the AI.

The chat never changes the map: while a question runs, ai_job.ChatJob turns the companion's changing calls off.
The pattern (a text browser with links, a question box where Enter sends) follows OpenGeoAgent's QGIS chat panel (MIT).
"""
import html
import os
import re

from qgis.core import (Qgis, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry, QgsMessageLog,
                       QgsPointXY, QgsProject, QgsWkbTypes)
from qgis.gui import QgsDockWidget, QgsRubberBand
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QRectF, QSize, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import (QBrush, QColor, QIcon, QPainter, QPalette, QPixmap, QTextBlockFormat, QTextCharFormat,
                             QTextCursor, QTextDocument, QTextDocumentFragment, QTextFormat, QTextFrameFormat,
                             QTextOption)
from qgis.PyQt.QtWidgets import (QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                                 QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSplitter, QTabWidget,
                                 QSizePolicy, QTextBrowser, QToolButton, QVBoxLayout, QWidget)

from . import ai_job, chat, comments, knowledge
from .compat import as_written, exec_dialog
from .dock import Busy, WrapButton, _guarded, _when, comment_html
from .preview import _Label

LOG_TAG = "COMELEC Cagayan QGIS"
TITLE = "Ask the AI"
AI_NAME = "AI companion"
HIGHLIGHT = QColor(0, 229, 255)
RENDER_MS = 120                 # the answer as it is written: the conversation is drawn again at most this often
QUIET_S = 60                    # no word from the AI service this long: say the internet may be slow
NO_WS = "Open a workspace first (1 Setup in the COMELEC Cagayan QGIS panel): the AI answers about its map."
NOT_HERE = ("On this computer your questions are saved in the workspace; the AI at the PES office answers them "
            "when the workspace reaches them.")
PIN_FILTERS = (("Every comment", None), ("Open: waiting for the AI", ("open", "working")),
               ("Proposals waiting for you", ("proposed",)), ("Approved", ("approved",)), ("Done", ("done",)),
               ("Closed", comments.CLOSED))
_SKIP = re.compile(r"(`[^`\n]*`|\[[^\]\n]*\]\([^)\n]*\)|<[^>\n]+>|https?://\S+)")
_FENCE = re.compile(r"^ {0,3}(```|~~~)")
_INDENTED = re.compile(r"^( {4}|\t)")              # an indented code line, unless it continues a list item
_LIST_ITEM = re.compile(r"^ {0,3}([-*+]|\d{1,3}[.)])\s")


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def link_names(text, names, targets=None):
    """Markdown `text` with each name of the map (precinct numbers, barangays, voting centers) made a link pm:go/<i>,
    i its place in `targets` (appended to). Code, links and web addresses stay as they are; the longest name wins
    ("Linao East" before "Linao"). Returns (text, targets)."""
    targets = [] if targets is None else targets
    names = sorted({n for n in names if n and len(n) >= 3}, key=len, reverse=True)
    if not names or not text:
        return text, targets
    pat = re.compile(r"(?<![\w/\[])(" + "|".join(re.escape(n) for n in names) + r")(?![\w\]])")
    index = {}

    def sub(m):
        n, s, i, j = m.group(1), m.string, m.start(1), m.end(1)
        # half of a hyphenated word ("Linao-Carig Road" is a road, not the barangay Carig); a precinct number in a
        # range ("0213A-0215A") is still linked
        if n[0].isalpha() and ((i >= 2 and s[i - 1] == "-" and s[i - 2].isalpha())
                               or (j + 1 < len(s) and s[j] == "-" and s[j + 1].isalpha())):
            return n
        if n not in index:
            index[n] = len(targets)
            targets.append(n)
        return f"[{n}](pm:go/{index[n]})"

    out, fenced, code, in_list, blank = [], False, False, False, True
    for line in text.split("\n"):
        # code blocks stay as written: a link there would show as [name](pm:go/1)
        if _FENCE.match(line):
            fenced = not fenced
            out.append(line)
            continue
        indented = bool(_INDENTED.match(line)) and bool(line.strip())
        if indented and (code or (blank and not in_list)):
            code = True
        elif line.strip():
            code = False
            if not indented:
                in_list = bool(_LIST_ITEM.match(line))
        blank = not line.strip()
        if fenced or code:
            out.append(line)
            continue
        parts = _SKIP.split(line)
        out.append("".join(p if i % 2 else pat.sub(sub, p) for i, p in enumerate(parts)))
    return "\n".join(out), targets


# The AI's answer is Markdown with its HTML left as words (review 7): read as Markdown on Qt 5 and Qt 6 alike, and a
# tag the AI writes is shown, never read
MD_FEATURES = QTextDocument.MarkdownFeature.MarkdownDialectGitHub | QTextDocument.MarkdownFeature.MarkdownNoHTML
if isinstance(MD_FEATURES, int):   # PyQt5 (QGIS 3.34) gives the two or'ed as a plain number, which setMarkdown
    MD_FEATURES = QTextDocument.MarkdownFeatures(MD_FEATURES)   # refuses: it takes them as one set
_P = QTextFormat.Property
_LINK_LOOK = tuple(getattr(_P, n) for n in ("AnchorHref", "AnchorName", "ForegroundBrush", "TextToolTip",
                                            "FontUnderline", "TextUnderlineStyle") if hasattr(_P, n))
# What Qt's Markdown reader keeps of the AI's words in a format, never shown as words: a link's or a picture's title
# (a tooltip, which Qt reads as HTML when the mouse rests on it; Qt 5 puts a link's title in its anchor names too) and
# a code block's language. Taken off every run and block of an answer, the map links that stay included (review 9)
_HIDDEN = tuple(getattr(_P, n) for n in ("TextToolTip", "AnchorName", "ImageTitle") if hasattr(_P, n))
_CODE_LANGUAGE = getattr(_P, "BlockCodeLanguage", None)


class SafeDocument(QTextDocument):
    """A text document that is given no picture or file: one it was not given (QTextDocument.addResource) is not
    fetched through it. A second line only: Qt's picture handler can still open a file, a file:// address or a
    network path by itself when the document gives nothing (on Windows opening \\\\host\\share sends the user's
    sign-in to that computer). What keeps every picture of an answer out is answer_fragment, which puts words in
    each picture's place before the answer is shown."""

    def __init__(self, parent=None):
        super().__init__(parent)
        if hasattr(self, "setResourceProvider"):      # Qt 6: this document's own (nothing), never a default provider
            self.setResourceProvider(lambda _url: None)

    def loadResource(self, _kind, _url):  # noqa: N802 - Qt override
        return None


class SafeBrowser(QTextBrowser):
    """A text browser on a SafeDocument that follows no link itself (anchorClicked says which was pressed)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDocument(SafeDocument(self))
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)


def _shows_address(href, words):
    """A link the AI named ("[the resolution](https://...)"): its address goes after the words as plain text, so it
    can be read and copied. Not for a bare address (its words are the address), nor for an add-on's pm: address."""
    if not href or href.lower().startswith("pm:"):
        return False
    bare = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*:(//)?", "", href)
    return words.strip() not in {href, bare, href.rstrip("/"), bare.rstrip("/")}


def answer_fragment(md, links):
    """The AI's answer (Markdown) as a piece of the conversation, the same on Qt 5 and Qt 6. HTML in it is shown as
    written; a picture is shown as words ("[picture not shown: map]"), never loaded; a link stays a link only when it
    is one of `links` (address -> its words: the map names link_names made), any other is plain words, its address
    after them when the AI gave it a name ("the resolution (https://...)"). No title the AI gives a link or picture
    stays, so the mouse resting on a word shows no tooltip of the AI's (Qt reads a tooltip as HTML)."""
    doc = SafeDocument()
    doc.setMarkdown(md, MD_FEATURES)
    cur = QTextCursor(doc)
    runs, b = [], doc.begin()
    while b.isValid():
        for r in b.textFormats():           # each run of one format (Qt's fragments), the same on Qt 5 and Qt 6
            runs.append((b.position() + r.start, r.length, r.format))
        b = b.next()
    edits, k = [], 0                        # (position, length, format, what to do), done from the end
    while k < len(runs):
        pos, n, f = runs[k]
        href = f.anchorHref() if (f.isAnchor() or f.anchorHref()) else ""
        if not href:
            if f.isImageFormat():
                edits.append((pos, n, f, "picture"))
            k += 1
            continue
        group = [runs[k]]                   # one link: the runs side by side with the same address
        while k + 1 < len(runs) and runs[k + 1][2].anchorHref() == href and runs[k + 1][0] == pos + sum(
                g[1] for g in group):
            k += 1
            group.append(runs[k])
        k += 1
        end = group[-1][0] + group[-1][1]
        cur.setPosition(pos)
        cur.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        words = cur.selectedText()
        if links.get(href) == words:        # the add-on's own map link: it stays
            continue
        edits += [(gp, gn, gf, "picture" if gf.isImageFormat() else "unlink") for gp, gn, gf in group]
        if _shows_address(href, words):
            edits.append((end, 0, group[-1][2], href))
    # from the end: words put in change the positions after them; at one place the run first, then what goes before it
    for pos, n, f, what in sorted(edits, key=lambda e: (-e[0], e[1] == 0)):
        cur.setPosition(pos)
        cur.setPosition(pos + n, QTextCursor.MoveMode.KeepAnchor)
        if what == "picture":
            alt = _txt(f.property(_P.ImageAltText)) if hasattr(_P, "ImageAltText") else ""
            italic = QTextCharFormat()
            italic.setFontItalic(True)
            cur.insertText(f"[picture not shown: {alt}]" if alt else "[picture not shown]", italic)
            continue
        plain = QTextCharFormat(f)          # the look of a link goes with it; the words stay where they are
        plain.setAnchor(False)
        for prop in _LINK_LOOK:
            plain.clearProperty(prop)
        if what == "unlink":
            cur.setCharFormat(plain)
        else:                               # the address of a link the AI named, as plain words after its name
            cur.insertText(f" ({what})", plain)
    b = doc.begin()                         # last: no title or code language of the AI's stays in a format
    while b.isValid():
        bf = b.blockFormat()
        if _CODE_LANGUAGE is not None and bf.hasProperty(_CODE_LANGUAGE):
            bf.clearProperty(_CODE_LANGUAGE)
            cur.setPosition(b.position())
            cur.setBlockFormat(bf)
        for r in b.textFormats():
            if any(r.format.hasProperty(p) for p in _HIDDEN):
                f = QTextCharFormat(r.format)
                for p in _HIDDEN:
                    f.clearProperty(p)
                cur.setPosition(b.position() + r.start)
                cur.setPosition(b.position() + r.start + r.length, QTextCursor.MoveMode.KeepAnchor)
                cur.setCharFormat(f)
        b = b.next()
    return QTextDocumentFragment(doc)


def _RowButton(text):  # noqa: N802 - builds a widget, named like one
    b = QToolButton()
    b.setText(text)
    b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return b


def suggestions(brgy="", prc=""):
    """Questions to start with, for what the EO has chosen in 2 Draw (a barangay, a precinct)."""
    if not brgy:
        return ["How many barangays, precincts and registered voters does this town have?",
                "Which barangay has the most registered voters?",
                "Which DepEd schools are in this town?",
                "What does the COMELEC manual say about splitting a precinct?"]
    out = [f"How many precincts and registered voters does {brgy} have?", f"Which barangays border {brgy}?"]
    out.append(f"Which DepEd schools are nearest to precinct {prc}?" if prc else
               f"Which DepEd schools are in or near {brgy}?")
    out.append("What does the COMELEC manual say about splitting a precinct?")
    return out


class _Colors:
    """The bubbles' colours, from the theme (light or dark)."""

    def __init__(self, widget):
        pal = widget.palette()
        dark = pal.color(QPalette.ColorRole.Base).lightness() < 128
        hl = pal.color(QPalette.ColorRole.Highlight)
        self.eo = QColor(hl.red(), hl.green(), hl.blue(), 70 if dark else 38)
        self.ai = QColor(255, 255, 255, 20) if dark else QColor(0, 0, 0, 12)
        self.muted = "#a0a0a0" if dark else "#666666"
        self.error = "#ef9a9a" if dark else "#c62828"


# DepEd's short school names, spelt out as an answer may write them
_SCHOOL_WORDS = ((" ES", " Elementary School"), (" CS", " Central School"), (" IS", " Integrated School"),
                 (" PS", " Primary School"), (" NHS", " National High School"))


def _aliases(name, kind):
    """Other ways an answer writes a place's name (see AskPanel._read_names)."""
    forms = {name}
    if kind == "voting center" and "," in name:
        forms.add(name.split(",", 1)[0].strip())
    if kind == "school":
        for short, full in _SCHOOL_WORDS:
            if name.endswith(short):
                forms.add(name[:-len(short)] + full)
    out = set()
    for f in forms:
        if len(f) >= 6 or kind == "precinct":
            out |= {f, f.upper(), f.title()}
    return out - {name}


class QuestionBox(QPlainTextEdit):
    """The question: Enter sends, Shift+Enter starts a new line. Two lines high, growing with the text to five (the
    conversation above keeps the room on a laptop screen)."""
    send = pyqtSignal()
    LINES = (2, 5)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.textChanged.connect(self._fit)
        self._fit()

    def _fit(self):
        lines = int(self.document().size().height()) if self.toPlainText() else 1   # wrapped lines, as shown
        lines = max(self.LINES[0], min(self.LINES[1], lines))
        h = self.fontMetrics().lineSpacing() * lines + 16
        if self.height() != h:
            self.setFixedHeight(h)

    def resizeEvent(self, e):  # noqa: N802 - Qt override: a narrower box wraps onto more lines
        super().resizeEvent(e)
        self._fit()

    def keyPressEvent(self, e):  # noqa: N802 - Qt override
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and \
                not e.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.send.emit()
            return
        super().keyPressEvent(e)


class ElidedLabel(QLabel):
    """One line of plain text, cut with … where it does not fit (the whole of it: text() and the tooltip)."""
    MAX_W = 230

    def __init__(self, *args):
        super().__init__(*args)
        # it paints its text as written, and Qt reads it as written too: on automatic, a barangay's name from the
        # file that looks like HTML would be read as HTML under the mouse (a picture loaded from a share)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def sizeHint(self):  # noqa: N802 - Qt override
        fm = self.fontMetrics()
        return QSize(min(fm.horizontalAdvance(self.text()) + 8, self.MAX_W), fm.height() + 4)

    def minimumSizeHint(self):  # noqa: N802 - Qt override
        return QSize(24, self.fontMetrics().height() + 4)

    def paintEvent(self, _e):  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setPen(self.palette().color(QPalette.ColorRole.WindowText))
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, max(self.width() - 4, 0))
        p.drawText(QRectF(self.rect().adjusted(0, 0, -4, 0)), text, QTextOption(self.alignment()))


class Highlight:
    """What a chat link shows on the map: outlined in cyan (points: a cyan ring), each with its name; the map zooms to
    them. Stays until the next one, Clear, or a workspace change."""

    def __init__(self, canvas):
        self.canvas, self.items, self.names = canvas, [], []

    def clear(self):
        for it in self.items:
            try:
                self.canvas.scene().removeItem(it)
            except RuntimeError:
                pass
        self.items, self.names = [], []

    def show(self, places):
        """places: [(name, geometry, crs)]. Returns the names shown."""
        self.clear()
        dst = self.canvas.mapSettings().destinationCrs()
        box, todo = None, []
        for name, geom, crs in places:
            g = QgsGeometry(geom)
            if crs is not None and crs.isValid() and dst.isValid() and crs != dst:
                g.transform(QgsCoordinateTransform(crs, dst, QgsProject.instance()))
            if g.isEmpty():
                continue
            pt = g.type() == QgsWkbTypes.GeometryType.PointGeometry
            rb = QgsRubberBand(self.canvas, g.type())
            if pt:
                rb.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
                rb.setIconSize(18)
                rb.setColor(HIGHLIGHT)
                rb.setWidth(3)
            else:
                rb.setFillColor(QColor(0, 229, 255, 45))
                rb.setStrokeColor(HIGHLIGHT)
                rb.setWidth(4)
            rb.setToGeometry(g, None)
            self.items.append(rb)
            r = g.boundingBox()
            if box is None:
                box = r
            else:
                box.combineExtentWith(r)
            todo.append((name, g, pt))
            self.names.append(name)
        if box is None:
            return []
        pad = 0.004 if dst.isGeographic() else 400.0
        if box.width() < pad:
            box.grow(pad)
        box.scale(1.25)
        self.canvas.setExtent(box)
        self.canvas.refresh()
        upp = self.canvas.mapUnitsPerPixel()
        for name, g, pt in todo:
            if not name:
                continue
            p = g.asPoint() if pt and not g.isMultipart() else g.pointOnSurface().asPoint()
            label = _Label(self.canvas, QgsPointXY(p.x(), p.y() + (18 * upp if pt else 0)), name)
            self.items.append(label)
        return list(self.names)


class AskPanel(QgsDockWidget):
    """The Ask the AI panel. `dock`: the COMELEC Cagayan QGIS panel (its workspace, its AI queue, its comment window).
    Tests drive it like a user: ask(text), the question box and buttons (accessible names), link(url)."""
    CONFIRM = None        # tests: fn(text) -> True/False instead of the question box

    def __init__(self, dock, parent=None):
        super().__init__(TITLE, parent)
        self.setObjectName("PrecinctMakerAskDock")
        self.dock, self.iface, self.ai = dock, dock.iface, dock.ai
        self.conv = None              # the conversation shown (None: a new one, saved with its first question)
        self.rows = []                # its messages (chat.messages)
        self.names = {}               # names as an answer writes them -> "precinct" | "barangay" | "voting center"
        self.canon = {}               # | "school"; canon: -> the name on the map (see _read_names)
        self.targets = []             # the conversation's links pm:go/<i> -> name
        self.live = {}                # question id -> {"text": the answer so far, "step": what the AI does now}
        self.pins, self._threads = [], {}
        self._gpkg = None
        self.highlight = Highlight(self.iface.mapCanvas())

        body = QWidget()
        outer = QVBoxLayout(body)
        outer.setContentsMargins(4, 4, 4, 4)
        # No heading: the title bar says Ask the AI and the welcome says the AI changes nothing; on a laptop (675 px
        # high) every line taken above is a line less of the conversation. About sits beside the tabs.
        self.about = ElidedLabel()
        self.about.setAccessibleName("About")
        self.about.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        f = self.about.font()
        f.setPointSizeF(max(f.pointSizeF() - 1, 7))
        self.about.setFont(f)
        self.views = QTabWidget()
        self.views.addTab(self._chat_view(), "Chat")
        self.views.addTab(self._comments_view(), "Comments")
        self.views.setCornerWidget(self.about, Qt.Corner.TopRightCorner)
        self.views.currentChanged.connect(lambda _i: _guarded(self._view_changed, self))
        outer.addWidget(self.views, 1)
        self.setWidget(body)

        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(RENDER_MS)
        self._render_timer.timeout.connect(lambda: _guarded(self.render, self))
        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(lambda: _guarded(self._update_work, self))
        self._ws_timer = QTimer(self)
        self._ws_timer.setSingleShot(True)
        self._ws_timer.setInterval(0)        # after the COMELEC panel has seen the change
        self._ws_timer.timeout.connect(lambda: _guarded(self.reload, self))

        self._links = [
            (self.ai.chat_started, lambda job: self._on(self._job_moved, job)),
            (self.ai.chat_step, lambda job, words: self._on(self._job_step, job, words)),
            (self.ai.chat_partial, lambda job, text: self._on(self._job_partial, job, text)),
            (self.ai.chat_answered, lambda job: self._on(self._job_done, job)),
            (self.ai.chat_failed, lambda job: self._on(self._job_done, job)),
            (self.ai.changed, lambda: self._on(self._update_work)),
            (self.ai.answered, lambda job: self._on(self._pins_later)),
            (self.ai.failed, lambda job: self._on(self._pins_later)),
        ]
        prj = QgsProject.instance()
        for sig in (prj.readProject, prj.cleared, prj.layersAdded, prj.layersRemoved):
            self._links.append((sig, self._ws_timer.start))
        for w in (getattr(dock, "brgy", None), getattr(dock, "prc_pick", None)):
            if w is not None:
                self._links.append((w.currentIndexChanged, lambda *_: self._on(self._about_changed)))
        for sig, slot in self._links:
            sig.connect(slot)
        self.reload()

    # ------------------------------------------------------------------ building the panel
    def _chat_view(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 4, 0, 0)
        top = QHBoxLayout()
        self.conv_list = QComboBox()
        self.conv_list.setAccessibleName("Conversation")
        self.conv_list.setToolTip("Your conversations with the AI in this workspace, newest first")
        self.conv_list.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.conv_list.setMinimumContentsLength(4)   # the panel stays narrow-able (240 px, test s54g)
        self.conv_list.currentIndexChanged.connect(lambda _i: _guarded(self._conv_chosen, self))
        self.new_btn = QToolButton()
        self.new_btn.setText("New")
        self.new_btn.setAccessibleName("New conversation")
        self.new_btn.setToolTip("Start a new conversation (the AI forgets the earlier questions)")
        self.new_btn.clicked.connect(lambda _c=False: _guarded(self.new_conversation, self))
        self.clear_btn = QToolButton()
        self.clear_btn.setText("Clear")
        self.clear_btn.setAccessibleName("Clear this conversation")
        self.clear_btn.setToolTip("Remove this conversation from the workspace")
        self.clear_btn.clicked.connect(lambda _c=False: _guarded(self.clear_conversation, self))
        self.help_btn = QToolButton()
        self.help_btn.setText("?")
        self.help_btn.setAccessibleName("How Ask the AI works")
        self.help_btn.setToolTip("How does it work? The AI reads the map (as drawn now), the published POP, DepEd's "
                                 "school list, the roads and the manuals, and never changes the map.")
        self.help_btn.clicked.connect(lambda _c=False: _guarded(lambda: self.dock.show_guide("ask-the-ai"), self))
        top.addWidget(self.conv_list, 1)
        top.addWidget(self.new_btn)
        top.addWidget(self.clear_btn)
        top.addWidget(self.help_btn)
        v.addLayout(top)

        self.browser = SafeBrowser()
        self.browser.setAccessibleName("Conversation with the AI")
        self.browser.anchorClicked.connect(lambda url: _guarded(lambda: self.link(url.toString()), self))
        v.addWidget(self.browser, 1)

        self.work = QWidget()
        wl = QHBoxLayout(self.work)
        wl.setContentsMargins(0, 0, 0, 0)
        self.work_label = QLabel()
        self.work_label.setWordWrap(True)
        self.work_label.setAccessibleName("What the AI is doing")
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setAccessibleName("Stop the AI")
        self.stop_btn.setToolTip("Stop the AI: your question stays, with Ask again")
        self.stop_btn.clicked.connect(lambda _c=False: _guarded(self.stop, self))
        wl.addWidget(self.work_label, 1)
        wl.addWidget(self.stop_btn)
        self.work.setVisible(False)
        v.addWidget(self.work)

        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.setAccessibleName("Message")
        self.banner.setTextFormat(Qt.TextFormat.RichText)
        self.banner.linkActivated.connect(lambda url: _guarded(lambda: self.link(url), self))
        self.banner.setVisible(False)
        v.addWidget(self.banner)

        self.chips_box = QWidget()
        self.chips = QVBoxLayout(self.chips_box)
        self.chips.setContentsMargins(0, 0, 0, 0)
        self.chips.setSpacing(3)
        # in a scroll area: a suggestion wraps onto many lines on a narrow panel, and four of them stacked as they
        # are made the QGIS window taller than a laptop's screen (1068 px on a 675 px one: Send was off the screen)
        self.chips_area = QScrollArea()
        self.chips_area.setWidgetResizable(True)
        self.chips_area.setFrameShape(QFrame.Shape.NoFrame)
        self.chips_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.chips_area.setWidget(self.chips_box)
        v.addWidget(self.chips_area)

        row = QHBoxLayout()
        self.question = QuestionBox()
        self.question.setAccessibleName("Your question")
        self.question.setPlaceholderText("Ask about the map… (Enter sends; Shift+Enter: a new line)")
        self.question.setTabChangesFocus(True)
        self.question.send.connect(lambda: _guarded(self.send, self))
        self.question.textChanged.connect(self._can_send)
        self.send_btn = QPushButton("Send")
        self.send_btn.setAccessibleName("Send the question")
        self.send_btn.clicked.connect(lambda _c=False: _guarded(self.send, self))
        row.addWidget(self.question, 1)
        row.addWidget(self.send_btn, 0, Qt.AlignmentFlag.AlignBottom)
        v.addLayout(row)
        return w

    def _comments_view(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 4, 0, 0)
        top = QHBoxLayout()
        self.pin_filter = QComboBox()
        self.pin_filter.setAccessibleName("Which comments")
        self.pin_filter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.pin_filter.setMinimumContentsLength(6)
        for label, statuses in PIN_FILTERS:
            self.pin_filter.addItem(label, statuses)
        self.pin_filter.currentIndexChanged.connect(lambda _i: _guarded(self.reload_pins, self))
        refresh = QToolButton()
        refresh.setText("Refresh")
        refresh.setAccessibleName("Refresh the comments")
        refresh.clicked.connect(lambda _c=False: _guarded(self.reload_pins, self))
        top.addWidget(self.pin_filter, 1)
        top.addWidget(refresh)
        v.addLayout(top)
        split = QSplitter(Qt.Orientation.Vertical)
        self.pin_list = QListWidget()
        self.pin_list.setAccessibleName("Comments on the map")
        self.pin_list.setWordWrap(True)
        self.pin_list.currentRowChanged.connect(lambda _r: _guarded(self._pin_chosen, self))
        self.pin_list.itemDoubleClicked.connect(lambda _i: _guarded(self.zoom_pin, self))
        self.pin_thread = SafeBrowser()
        self.pin_thread.setAccessibleName("Comment and replies")
        split.addWidget(self.pin_list)
        split.addWidget(self.pin_thread)
        split.setSizes([200, 220])
        v.addWidget(split, 1)
        self.pin_note = QLabel()
        self.pin_note.setWordWrap(True)
        v.addWidget(self.pin_note)
        row = QHBoxLayout()
        # tool buttons: as wide as their words (a push button is at least 80 px), so the panel can be 240 px wide
        self.zoom_btn = _RowButton("Zoom to")
        self.zoom_btn.setAccessibleName("Zoom to the comment")
        self.zoom_btn.clicked.connect(lambda _c=False: _guarded(self.zoom_pin, self))
        self.review_btn = _RowButton("Review")
        self.review_btn.setAccessibleName("Review the AI proposal")
        self.review_btn.clicked.connect(lambda _c=False: _guarded(self.review_pin, self))
        self.pin_send_btn = _RowButton("Send to the AI")
        self.pin_send_btn.setAccessibleName("Send the comment to the AI")
        self.pin_send_btn.clicked.connect(lambda _c=False: _guarded(self.send_pin, self))
        for b in (self.zoom_btn, self.review_btn, self.pin_send_btn):
            row.addWidget(b)
        v.addLayout(row)
        return w

    # ------------------------------------------------------------------ the workspace and the conversation
    def ws(self):
        return getattr(self.dock, "ws", None)

    def _on(self, fn, *args):
        if sip.isdeleted(self):
            return None
        return _guarded(lambda: fn(*args), self)

    def _here(self, job):
        return self._gpkg is not None and os.path.normcase(job.gpkg) == os.path.normcase(self._gpkg)

    def reload(self):
        """The workspace may have changed: names, conversations, the conversation shown, the comments."""
        ws = self.ws()
        gpkg = os.path.abspath(ws.gpkg) if ws else None
        if gpkg != self._gpkg:
            self._gpkg = gpkg
            self.highlight.clear()
            self.live.clear()
            self._say("")
            convs = chat.conversations(ws) if ws else []
            self.conv = convs[0]["conv"] if convs else None
        self._read_names()
        self._fill_convs()
        self._load_rows()
        for w in (self.conv_list, self.new_btn, self.question, self.browser):
            w.setEnabled(ws is not None)
        self._can_send()
        self._about_changed()
        self._offer_waiting()
        self._update_work()
        self.render(bottom=True)
        if self.views.currentIndex() == 1:
            self.reload_pins()

    def _read_names(self):
        """The names the conversation links (self.names: as written -> kind; self.canon: -> the name on the map):
        precinct numbers, barangays, voting centers and the town's DepEd schools, each also as an answer writes it:
        a voting center by its name before the first comma ("Linao Elementary School" for "LINAO ELEMENTARY SCHOOL,
        LINAO EAST, TUGUEGARAO CITY"), a DepEd school spelt out ("Linao Elementary School" for "Linao ES"), in
        capitals or Title Case."""
        ws, out, canon = self.ws(), {}, {}
        if ws is not None:
            places = []
            try:
                for lyr, field, kind in ((ws.barangays, "BRGY", "barangay"), (ws.voting_centers, "VC_NAME",
                                                                                "voting center"),
                                         (ws.precincts, "PRC_NO", "precinct")):
                    places += [(_txt(f[field]), kind) for f in lyr.getFeatures() if _txt(f[field])]
            except (AttributeError, KeyError, RuntimeError):
                pass
            try:
                code = ws.meta.get("CM_CODE", "")
                places += [(_txt(n), "school") for (n,) in
                           knowledge._sql('SELECT "NAME" FROM schools WHERE "TOWN_PSGC" = ?', (code,)) if _txt(n)]
            except Exception:  # noqa: BLE001 - no knowledge file: the schools are simply not links
                pass   # nosec B110
            for name, kind in places:          # the names themselves first: a later one never takes an earlier's
                out.setdefault(name, kind)
                canon.setdefault(name, name)
            short = {}
            for name, kind in places:
                for alias in _aliases(name, kind):
                    short.setdefault(alias, set()).add((name, kind))
            rank = ("precinct", "barangay", "voting center", "school")     # the map's own places first
            for alias, owners in short.items():
                if alias in out:
                    continue
                best = min(rank.index(k) for _n, k in owners)
                top = [(n, k) for n, k in owners if rank.index(k) == best]
                if len(top) == 1:            # two places of one kind sharing an alias: it links neither
                    out[alias], canon[alias] = top[0][1], top[0][0]
        self.names, self.canon = out, canon

    def _fill_convs(self):
        ws = self.ws()
        convs = chat.conversations(ws) if ws else []
        self.conv_list.blockSignals(True)
        self.conv_list.clear()
        if self.conv is None or self.conv not in [c["conv"] for c in convs]:
            self.conv = None
            self.conv_list.addItem("New conversation", None)
        for c in convs:
            wait = f"  ·  {c['waiting']} waiting" if c["waiting"] else ""
            self.conv_list.addItem(f"{c['title'] or 'Conversation'}  ·  {_when(c['last'])}{wait}", c["conv"])
        self.conv_list.setCurrentIndex(max(0, self.conv_list.findData(self.conv)) if self.conv is not None else 0)
        self.conv_list.blockSignals(False)
        self.conv_list.setToolTip(as_written(self.conv_list.currentText()))   # the EO's own question, as written
        self.clear_btn.setEnabled(self.conv is not None)

    def _load_rows(self):
        ws = self.ws()
        self.rows = chat.messages(ws, self.conv) if ws and self.conv is not None else []
        self._fill_chips()

    def _conv_chosen(self):
        self.conv = self.conv_list.currentData()
        self.clear_btn.setEnabled(self.conv is not None)
        self.conv_list.setToolTip(as_written(self.conv_list.currentText()))
        self._load_rows()
        self._update_work()
        self.render(bottom=True)

    def new_conversation(self):
        self.conv = None
        self._fill_convs()
        self._load_rows()
        self._update_work()
        self.render(bottom=True)
        self.question.setFocus()

    def _confirm(self, text):
        if AskPanel.CONFIRM is not None:
            return AskPanel.CONFIRM(text)
        box = QMessageBox(self)
        box.setWindowTitle(TITLE)
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(text)
        yes = box.addButton("Clear", QMessageBox.ButtonRole.DestructiveRole)
        no = box.addButton("Keep it", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(no)
        box.setEscapeButton(no)
        exec_dialog(box)
        return box.clickedButton() is yes

    def clear_conversation(self):
        ws = self.ws()
        if ws is None or self.conv is None:
            return
        n = len(self.rows)
        if not self._confirm(f"Clear this conversation ({n} message{'s' if n != 1 else ''})? It is removed from the "
                             "workspace. The map does not change."):
            return
        for job in self._jobs(conv=self.conv):
            self.ai.cancel(job)
        chat.clear(ws, self.conv)
        convs = chat.conversations(ws)
        self.conv = convs[0]["conv"] if convs else None
        self.highlight.clear()
        self._fill_convs()
        self._load_rows()
        self._update_work()
        self.render(bottom=True)

    # ------------------------------------------------------------------ what the EO has chosen; suggestions
    def _about_value(self):
        brgy, prc = self._chosen()
        return ", ".join(x for x in (brgy, prc) if x)

    def _chosen(self):
        d = self.dock
        brgy = prc = ""
        try:
            if self.ws() and d.brgy.currentData() is not None:
                brgy = _txt(d.brgy.currentText())
                prc = _txt(d.prc_pick.currentData())
        except (AttributeError, RuntimeError):
            pass
        return brgy, prc

    def _about_changed(self):
        brgy, prc = self._chosen()
        if not self.ws():
            text, tip = "", ""
        elif brgy:
            text = f"About: {brgy}" + (f", {prc}" if prc else "")
            tip = (f"About: {brgy}" + (f", precinct {prc}" if prc else "") + ", chosen in 2 Draw. The AI reads it "
                   "with your question; choose another barangay or precinct there.")
        else:
            text = "About: the whole town"
            tip = "About: the whole town. Choose a barangay in 2 Draw to ask about it."
        self.about.setText(text)
        self.about.setToolTip(as_written(tip))   # a barangay's name from the file
        self.about.updateGeometry()
        self._fill_chips()

    def _fill_chips(self):
        while self.chips.count():
            w = self.chips.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        show = self.ws() is not None and not self.rows
        self.chips_area.setVisible(show)
        if not show:
            return
        for q in suggestions(*self._chosen()):
            b = WrapButton(q)
            b.setAccessibleName(f"Ask: {q}")
            b.setToolTip("Ask this")
            b.setStyleSheet("text-align: left; padding: 3px 6px;")
            b.clicked.connect(lambda _c=False, q=q: _guarded(lambda: self.ask(q), self))
            self.chips.addWidget(b)

    # ------------------------------------------------------------------ asking
    def _can_send(self):
        self.send_btn.setEnabled(self.ws() is not None and bool(self.question.toPlainText().strip()))

    def ask(self, text):
        """Ask `text` as if typed and sent (a suggestion, the tests)."""
        self.question.setPlainText(text)
        return self.send()

    def send(self):
        """The question goes into the conversation (saved in the workspace), then to the AI when it is on this
        computer. Returns the question's id, or None."""
        ws, text = self.ws(), self.question.toPlainText().strip()
        if ws is None or not text:
            return None
        conv = self.conv if self.conv is not None else chat.new_conv(ws)
        about = self._about_value()
        qid = chat.ask(ws, conv, text, about)
        self.conv = conv
        self.question.clear()
        self._say("")
        self._fill_convs()
        self._load_rows()
        self._dispatch(conv, qid, text, about)
        self._update_work()
        self.render(bottom=True)
        return qid

    def _dispatch(self, conv, qid, text, about, quiet=False):
        """To the AI on this computer (after its checks), else saved for the PES office. True when queued."""
        mode = self.dock._ai_mode()
        if mode != "on":
            self._say(ai_job.MSG_CHAT_ABSENT)
            if mode == "ask" and not quiet:
                self.dock._ask_not_here(ai_job.MSG_CHAT_ABSENT)
            return False
        with Busy():
            r = ai_job.find_companion()
        if not r.ok:
            self._say(html.escape(r.message) + " Your question is saved: press <b>Ask now</b> under it when that is "
                      "fixed.", "warn", escaped=True)
            return False
        self.ai.ask(self.ws(), conv, qid, text, about)
        return True

    def _offer_waiting(self):
        """The PES office: questions asked on a computer without the AI wait in this workspace; one link answers
        them all."""
        ws = self.ws()
        if ws is None or self.dock._ai_mode() != "on":
            return
        queued = {j.qid for j in self._jobs()}
        n = sum(1 for r in chat.waiting(ws) if r["id"] not in queued)
        if n:
            self._say(f"{n} question{'s' if n != 1 else ''} in this workspace wait{'s' if n == 1 else ''} for the AI "
                      "(asked on a computer without it). <a href='pm:answer-all'>Answer them now</a>", escaped=True)

    def answer_waiting(self):
        ws = self.ws()
        if ws is None:
            return 0
        queued = {j.qid for j in self._jobs()}
        rows = [r for r in chat.waiting(ws) if r["id"] not in queued]
        n = 0
        for r in rows:
            if not self._dispatch(r["conv"], r["id"], r["text"], r["about"], quiet=True):
                break
            n += 1
        if n:
            self._say(f"The AI answers the {n} waiting question{'s' if n != 1 else ''} one after another.")
        self._update_work()
        return n

    def stop(self):
        jobs = self._jobs(conv=self.conv) or self._jobs()
        if jobs:
            self.ai.cancel(jobs[0])

    # ------------------------------------------------------------------ the AI's progress
    def _jobs(self, conv=None):
        """This workspace's chat questions with the AI (running first), of one conversation when given."""
        return [j for j in self.ai.jobs() if isinstance(j, ai_job.ChatJob) and self._here(j)
                and (conv is None or j.conv == conv)]

    def _job_moved(self, job):
        if self._here(job):
            self.live.setdefault(job.qid, {"text": "", "step": ""})
            self._update_work()
            if job.conv == self.conv:
                self.render(bottom=True)

    def _job_step(self, job, words):
        if self._here(job):
            self.live.setdefault(job.qid, {"text": "", "step": ""})["step"] = words
            self._update_work()
            if job.conv == self.conv:
                self._render_timer.start()

    def _job_partial(self, job, text):
        if self._here(job):
            self.live.setdefault(job.qid, {"text": "", "step": ""})["text"] = text
            if job.conv == self.conv and not self._render_timer.isActive():
                self._render_timer.start()

    def _job_done(self, job):
        self.live.pop(job.qid, None)
        if not self._here(job):
            return
        if job.state == "failed" and job.outcome not in ("dropped", "absent"):
            level = "info" if job.outcome == "cancelled" else "warn"
            self._say(html.escape(job.message) + f" <a href='pm:retry/{job.qid}'>Ask again</a>", level, escaped=True)
        elif job.state == "answered":
            self._say("")
        self._read_names()
        self._fill_convs()
        if job.conv == self.conv:
            self._load_rows()
            self.render(bottom=True)
        self._update_work()

    def _update_work(self):
        mine = self._jobs()
        if not mine:
            self.work.setVisible(False)
            self._tick.stop()
            return
        job = next((j for j in mine if j.conv == self.conv), mine[0])
        if job.state == "running":
            step = self.live.get(job.qid, {}).get("step") or "Reading your question…"
            where = "" if job.conv == self.conv else " (another conversation)"
            text = f"<b>The AI is answering</b>{where}: {html.escape(step)} · {int(job.elapsed())} s"
            if job.quiet() >= QUIET_S:
                text += (f"<br>No word from the AI service for {int(job.quiet())} s: the internet may be slow. It keeps "
                         "trying; press Stop and ask again later if it takes too long.")
        else:
            cur = self.ai.current
            what = "a comment on the map" if cur is not None and not isinstance(cur, ai_job.ChatJob) else \
                "another question"
            text = f"<b>In line</b>: the AI finishes {what} first."
        n = len(mine) - 1
        if n > 0:
            text += f" ({n} more question{'s' if n != 1 else ''} in line)"
        self.work_label.setText(text)
        self.work.setVisible(True)
        if not self._tick.isActive():
            self._tick.start()

    # ------------------------------------------------------------------ the conversation, drawn
    def render(self, bottom=False):
        b = self.browser
        sb = b.verticalScrollBar()
        stick = bottom or sb.value() >= sb.maximum() - 8
        old = sb.value()
        doc = b.document()
        doc.clear()
        self.targets = []
        col = _Colors(b)
        cur = QTextCursor(doc)
        if self.ws() is None:
            cur.insertHtml(f"<p>{html.escape(NO_WS)}</p>")
            return
        if not self.rows:
            cur.insertHtml(self._welcome_html())
        jobs = {j.qid: j for j in self._jobs(conv=self.conv)}
        for r in self.rows:
            if r["who"] == "EO":
                self._question(cur, r, col, jobs.get(r["id"]))
                job = jobs.get(r["id"])
                if job is not None and job.state == "running":
                    self._live(cur, job, col)
            else:
                self._answer(cur, r, col)
        cur.movePosition(QTextCursor.MoveOperation.End)
        if stick:
            sb.setValue(sb.maximum())
            QTimer.singleShot(0, lambda: None if sip.isdeleted(sb) else sb.setValue(sb.maximum()))
        else:
            sb.setValue(old)

    def _welcome_html(self):
        ws = self.ws()
        town = html.escape(getattr(ws, "citymun", "") or "your town")
        out = [f"<p style='font-size:12pt'><b>Ask about the map of {town}</b></p>",
               "<p>Its barangays, precincts and registered voters, voting centers, DepEd schools and roads, or how to "
               "do something with the add-on. The AI reads the map, the published POP and the COMELEC manuals, says "
               "where each figure comes from, and <b>never changes anything</b>.</p>",
               "<p>A change you want? The AI suggests it, and <b>Make this a comment</b> puts it on the map for the "
               "usual Propose → Approve.</p>"]
        if self.dock._ai_mode() != "on":
            out.append(f"<p><i>{html.escape(NOT_HERE)}</i></p>")
        out.append("<p>Start with one of these, or type your own question below:</p>")
        return "".join(out)

    def _frame(self, cur, who, at, bg, right):
        cur.movePosition(QTextCursor.MoveOperation.End)
        f = QTextFrameFormat()
        f.setBackground(QBrush(bg))
        f.setPadding(8)
        f.setBorder(0)
        f.setTopMargin(6)
        f.setBottomMargin(2)
        if right:
            f.setLeftMargin(28)
        else:
            f.setRightMargin(14)
        cur.insertFrame(f)
        col = _Colors(self.browser)
        cur.insertHtml(f"<span style='font-size:9pt'><b>{html.escape(who)}</b>&nbsp;&nbsp;"
                       f"<span style='color:{col.muted}'>{html.escape(_when(at)) if at else 'now'}</span></span>")
        cur.insertBlock(QTextBlockFormat(), QTextCharFormat())

    def _foot(self, cur, parts, col):
        if parts:
            cur.insertBlock(QTextBlockFormat(), QTextCharFormat())
            cur.insertHtml(f"<span style='font-size:9pt; color:{col.muted}'>{' · '.join(parts)}</span>")

    def _question(self, cur, r, col, job):
        self._frame(cur, "You", r["at"], col.eo, right=True)
        cur.insertText(r["text"])           # the EO's own words: never read as Markdown or HTML
        foot = [f"about {html.escape(r['about'])}"] if r["about"] else []
        st = r["status"]
        if st == "failed":
            why = html.escape(r["extra"].get("failed") or "no answer")
            foot.append(f"<span style='color:{col.error}'>Not answered: {why}</span> "
                        f"<a href='pm:retry/{r['id']}'>Ask again</a>")
        elif st == "waiting" and job is None:
            foot.append(f"waiting for the AI <a href='pm:ask/{r['id']}'>Ask now</a>"
                        if self.dock._ai_mode() == "on" else "saved: the AI at the PES office answers it")
        elif job is not None and job.state == "waiting":
            foot.append("in line for the AI")
        self._foot(cur, foot, col)

    def _md(self, cur, text):
        """The AI's words, as Markdown: only the map names link_names makes are links (answer_fragment). One way on
        Qt 5 (QGIS 3.34) and Qt 6: insertMarkdown came in Qt 6.4 and could not be told to leave links and pictures
        out."""
        first = len(self.targets)
        md, _t = link_names(text, self.names, self.targets)
        made = {f"pm:go/{i}": self.targets[i] for i in range(first, len(self.targets))}
        cur.insertFragment(answer_fragment(md, made))

    def _answer(self, cur, r, col):
        self._frame(cur, AI_NAME, r["at"], col.ai, right=False)
        self._md(cur, r["text"])
        e = r["extra"]
        foot = []
        if e.get("seconds"):
            foot.append(f"answered in {int(e['seconds'])} s")
        if e.get("show"):
            foot.append(f"<a href='pm:show/{r['id']}'>Show on map</a>")
        c = e.get("comment")
        if isinstance(c, dict) and c.get("text"):
            foot.append(f"suggested change: <i>{html.escape(str(c['text']))}</i> "
                        f"<a href='pm:comment/{r['id']}'>Make this a comment</a>")
        foot.append(f"<a href='pm:copy/{r['id']}'>Copy</a>")
        self._foot(cur, foot, col)

    def _live(self, cur, job, col):
        self._frame(cur, AI_NAME, "", col.ai, right=False)
        live = self.live.get(job.qid, {})
        if live.get("text"):
            self._md(cur, live["text"])
        else:
            cur.insertHtml(f"<i style='color:{col.muted}'>{html.escape(live.get('step') or 'Reading your question…')}"
                           "</i>")

    # ------------------------------------------------------------------ links
    def _row(self, mid):
        return next((r for r in self.rows if r["id"] == int(mid)), None)

    def link(self, url):
        """A link in the conversation or the message: pm:go/<i> (a name on the map), pm:show|comment|copy/<answer>,
        pm:retry|ask/<question>, pm:answer-all, pm:clear. Anything else opens nothing: a web or network address the
        AI writes is never a link (answer_fragment)."""
        url = str(url)
        if url == "#guide":
            self.dock.show_guide("ask-the-ai")
            return
        if not url.startswith("pm:"):
            return
        what, _s, arg = url[3:].partition("/")
        ws = self.ws()
        if ws is None:
            return
        if what == "go":
            i = int(arg)
            if 0 <= i < len(self.targets):
                self.show_names([self.targets[i]])
        elif what == "clear":
            self.highlight.clear()
            self._say("")
        elif what == "answer-all":
            self.answer_waiting()
        elif what in ("show", "comment", "copy"):
            r = self._row(arg)
            if r is None:
                return
            if what == "show":
                self.show_answer(r["extra"].get("show") or {})
            elif what == "comment":
                c = r["extra"].get("comment") or {}
                if c.get("text"):
                    self.dock.comment_with(str(c["text"]), str(c.get("about") or ""))
            else:
                QApplication.clipboard().setText(r["text"])
                self._say("The answer is copied: paste it where you like (Ctrl+V).")
        elif what in ("retry", "ask"):
            r = self._row(arg) or next((x for x in chat.messages(ws, self.conv or 0) if x["id"] == int(arg)), None)
            if r is None:
                return
            if r["status"] == "failed":
                chat.requeue(ws, r["id"])
            self._say("")
            self._dispatch(r["conv"], r["id"], r["text"], r["about"])
            self._load_rows()
            self._fill_convs()
            self._update_work()
            self.render(bottom=True)

    # ------------------------------------------------------------------ the map
    def _find(self, kind, name):
        """(name, geometry, crs) of a precinct, barangay or voting center of the workspace, or of a DepEd school of the
        map knowledge file, by its name."""
        ws = self.ws()
        if kind == "school":
            lyr = knowledge._ref("schools")
            if lyr is None:
                return None
            code = ws.meta.get("CM_CODE", "")
            for f in lyr.getFeatures():
                if f.hasGeometry() and _txt(f["NAME"]) == name and _txt(f["TOWN_PSGC"]) == code:
                    return name, f.geometry(), lyr.crs()
            return None
        lyr, field = {"precinct": (ws.precincts, "PRC_NO"), "barangay": (ws.barangays, "BRGY"),
                      "voting center": (ws.voting_centers, "VC_NAME")}[kind]
        want = knowledge._norm(name)
        for f in lyr.getFeatures():
            if f.hasGeometry() and knowledge._norm(f[field]) == want:
                return _txt(f[field]), f.geometry(), lyr.crs()
        return None

    def show_names(self, names):
        places, missing = [], []
        for n in names:
            kind = self.names.get(n)
            p = self._find(kind, self.canon.get(n, n)) if kind else None
            (places.append((n, p[1], p[2])) if p else missing.append(n))   # labelled as the answer writes it
        return self._show(places, missing)

    def show_answer(self, show):
        """Show on map: everything an answer is about (its SHOW line)."""
        places, missing = [], []
        lists = {k: v if isinstance(v, list) else [v] for k, v in (show or {}).items() if v}
        for kind, key in (("precinct", "precincts"), ("barangay", "barangays"), ("voting center", "voting_centers")):
            for n in lists.get(key, []):
                p = self._find(kind, str(n))
                (places.append(p) if p else missing.append(str(n)))
        for sid in lists.get("schools", []):
            try:
                p = knowledge._place(self.ws(), str(sid))
            except Exception:  # noqa: BLE001 - no knowledge file, or not on DepEd's list: said below
                p = None
            (places.append((p.name, p.geom, p.crs)) if p is not None and p.kind == "school" else
             missing.append(f"school {sid}"))
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        for pt in lists.get("points", []):
            try:
                lon, lat = float(pt[0]), float(pt[1])
                label = str(pt[2]) if len(pt) > 2 else ""
                places.append((label, QgsGeometry.fromPointXY(QgsPointXY(lon, lat)), wgs))
            except (TypeError, ValueError, IndexError):
                missing.append(str(pt))
        return self._show(places, missing)

    def _show(self, places, missing):
        shown = self.highlight.show(places) if places else []
        if not places:
            self.highlight.clear()
        parts = []
        if shown:
            names = ", ".join(n for n in shown if n) or "the place"
            parts.append(f"On the map, outlined in cyan: {html.escape(names)}. <a href='pm:clear'>Clear</a>")
        if missing:
            parts.append(f"Not found on this map: {html.escape(', '.join(missing))}.")
        self._say(" ".join(parts), "info" if shown else "warn", escaped=True)
        return shown

    # ------------------------------------------------------------------ the message line
    def _say(self, text, level="info", escaped=False):
        if not text:
            self.banner.setVisible(False)
            self.banner.setText("")
            return
        bg, edge = ("#fff8e1", "#ffcc80") if level == "warn" else ("#e3f2fd", "#90caf9")
        self.banner.setStyleSheet(f"QLabel {{ background: {bg}; color: #263238; border: 1px solid {edge}; "
                                  "border-radius: 4px; padding: 5px; }")
        self.banner.setText(text if escaped else html.escape(text))
        self.banner.setVisible(True)

    def message(self):
        return self.banner.text() if self.banner.isVisible() else ""

    # ------------------------------------------------------------------ the Comments view
    def _view_changed(self):
        if self.views.currentIndex() == 1:
            self.reload_pins()

    def _pins_later(self):
        if self.views.currentIndex() == 1 and self.isVisible():
            self.reload_pins()

    def reload_pins(self):
        ws = self.ws()
        keep = self._pin_id()
        rows = comments.all_comments(ws) if ws and ai_job.has_comments(ws.gpkg) else []
        statuses = self.pin_filter.currentData()
        shown = [r for r in rows if statuses is None or r["status"] in statuses]
        shown.sort(key=lambda r: (_txt(r["created"]), r["id"]), reverse=True)
        self.pins = shown
        self._threads = comments.threads(ws, [r["id"] for r in shown]) if shown else {}
        colours = {s[0]: s[1] for s in comments.STATUS_STYLE}
        self.pin_list.blockSignals(True)
        self.pin_list.clear()
        for r in shown:
            word = comments.STATUS_WORDS.get(r["status"], r["status"].upper())
            where = r["label"] or (f"precinct {_txt(r['prc'])}" if _txt(r["prc"]) else _txt(r["brgy"])) or \
                f"comment {r['id']}"
            text = " ".join(_txt(r["text"]).split())
            item = QListWidgetItem(f"{word} · {where}\n{text[:90] + ('…' if len(text) > 90 else '')}")
            item.setToolTip(as_written(_txt(r["text"])))   # the comment may hold the AI's words: as written
            item.setIcon(_dot(colours.get(r["status"], "#9e9e9e")))
            self.pin_list.addItem(item)
        self.pin_list.blockSignals(False)
        if not ws:
            self.pin_note.setText(NO_WS)
        elif not rows:
            self.pin_note.setText("No comments on this map yet: use Comment for the AI in 2 Draw, or Make this a "
                                  "comment under an answer in the chat.")
        else:
            self.pin_note.setText(f"{len(shown)} of {len(rows)} comment{'s' if len(rows) != 1 else ''}. "
                                  "Double-click one to zoom to it.")
        i = next((n for n, r in enumerate(shown) if r["id"] == keep), 0 if shown else -1)
        self.pin_list.setCurrentRow(i)
        self._pin_chosen()

    def _pin(self):
        i = self.pin_list.currentRow()
        return self.pins[i] if 0 <= i < len(self.pins) else None

    def _pin_id(self):
        r = self._pin()
        return r["id"] if r else None

    def _pin_chosen(self):
        r = self._pin()
        self.pin_thread.setHtml(comment_html(r, self._threads.get(r["id"], [])) if r else "")
        self.zoom_btn.setEnabled(r is not None and r["lon"] is not None)
        self.review_btn.setEnabled(r is not None and r["status"] == "proposed")
        with_ai = r is not None and self.ai.find(self.ws().gpkg, r["id"]) is not None
        self.pin_send_btn.setEnabled(r is not None and r["status"] in ("open", "approved") and not with_ai)

    def zoom_pin(self):
        r = self._pin()
        if r is not None and r["lon"] is not None:
            self.dock._zoom_pin(r)
            self.iface.mapCanvas().flashGeometries([QgsGeometry.fromPointXY(QgsPointXY(r["lon"], r["lat"]))],
                                                   self.ws().crs)

    def review_pin(self):
        r = self._pin()
        if r is not None:
            self.dock.review_proposals(select=r["id"])
            self.reload_pins()

    def send_pin(self):
        r = self._pin()
        if r is None:
            return
        if self.dock._ai_mode() != "on":
            self.pin_note.setText("The AI companion is at the PES office: this comment waits there (red pin).")
            return
        label = r["label"] or (f"precinct {_txt(r['prc'])}" if _txt(r["prc"]) else f"comment {r['id']}")
        self.dock._to_ai([(r["id"], label)])
        self.reload_pins()

    # ------------------------------------------------------------------ Qt
    def showEvent(self, event):  # noqa: N802 - Qt override
        super().showEvent(event)
        self._ws_timer.start()

    def cleanup(self):
        """Plugin unload: off the map and off every signal (the COMELEC panel stops the AI)."""
        for sig, slot in getattr(self, "_links", []):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._links = []
        for t in (self._render_timer, self._tick, self._ws_timer):
            t.stop()
        try:
            self.highlight.clear()
        except Exception:  # noqa: BLE001 - the map may be gone already
            QgsMessageLog.logMessage("Ask the AI: the map highlight could not be removed", LOG_TAG,
                                     Qgis.MessageLevel.Warning)


def _dot(colour):
    pm = QPixmap(12, 12)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setBrush(QColor(colour))
    p.setPen(QColor(0, 0, 0, 60))
    p.drawEllipse(1, 1, 10, 10)
    p.end()
    return QIcon(pm)
