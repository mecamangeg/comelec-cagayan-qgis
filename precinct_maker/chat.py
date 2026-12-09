"""The conversations of the chat (Ask the AI, PES 4 Dec 2026), kept in the workspace GeoPackage so they travel with it:
the PES office sees what the EOs asked, and the AI picks up a conversation where it stopped.

Table `ai_chat` (no geometry), one row per message: CONV (conversation number), AT, WHO (EO | AI), TEXT, ABOUT (what
the EO had chosen in the panel: "Linao East, 0213A"), STATUS (an EO question: waiting | answered | failed; an AI
answer: ""), EXTRA (JSON: the AI's "show" and "comment" suggestions, seconds; a failed question's reason). Made on the
first message (a workspace of an older add-on gets it then). Counts and questions only: never voter names.

  conversations(ws) -> [{"conv", "title", "started", "last", "messages", "waiting"}], newest first
  messages(ws, conv) -> [{"id", "at", "who", "text", "about", "status", "extra"}], oldest first
  new_conv(ws) -> a number not used yet        ask(ws, conv, text, about="") -> question id (status waiting)
  answer(ws, conv, qid, text, extra=None) -> answer id (the question becomes answered)
  failed(ws, qid, reason)                      clear(ws, conv)          waiting(ws) -> unanswered questions
  history(ws, conv, before=None, max_chars=3000) -> the conversation so far, for the AI's prompt
"""
import datetime
import json

from osgeo import gdal, ogr

TABLE = "ai_chat"
FIELDS = (("CONV", ogr.OFTInteger), ("AT", ogr.OFTString), ("WHO", ogr.OFTString), ("TEXT", ogr.OFTString),
          ("ABOUT", ogr.OFTString), ("STATUS", ogr.OFTString), ("EXTRA", ogr.OFTString))
WHO = ("EO", "AI")
MAX_TEXT = 6000            # characters kept per message
TITLE_CHARS = 60

ogr.UseExceptions()


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def _stamp():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _open(gpkg, write=False):
    """(dataset, layer); layer None when reading a workspace that has no chat yet. Writing makes the table."""
    if write:
        ds = ogr.Open(gpkg, 1)
        lyr = ds.GetLayerByName(TABLE)
        if lyr is None:
            lyr = ds.CreateLayer(TABLE, None, ogr.wkbNone, options=["FID=fid"])
        defn = lyr.GetLayerDefn()
        have = {defn.GetFieldDefn(i).GetName().upper() for i in range(defn.GetFieldCount())}
        for name, typ in FIELDS:
            if name not in have:
                lyr.CreateField(ogr.FieldDefn(name, typ))
        return ds, lyr
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_READONLY)
    return ds, (ds.GetLayerByName(TABLE) if ds else None)


def _get(f, name):
    i = f.GetFieldIndex(name)
    return f.GetField(i) if i >= 0 and f.IsFieldSetAndNotNull(i) else None


def _row(f):
    try:
        extra = json.loads(_get(f, "EXTRA") or "{}")
    except ValueError:
        extra = {}
    return {"id": f.GetFID(), "conv": _get(f, "CONV"), "at": _txt(_get(f, "AT")), "who": _txt(_get(f, "WHO")),
            "text": _txt(_get(f, "TEXT")), "about": _txt(_get(f, "ABOUT")), "status": _txt(_get(f, "STATUS")),
            "extra": extra if isinstance(extra, dict) else {}}


def _all(ws):
    if not getattr(ws, "gpkg", None):
        return []
    ds, lyr = _open(ws.gpkg)
    try:
        return [] if lyr is None else sorted((_row(f) for f in lyr), key=lambda r: r["id"])
    finally:
        del lyr, ds          # GDAL closes the file when the last reference goes


def _add(ws, conv, who, text, about="", status="", extra=None):
    text = _txt(text)[:MAX_TEXT]
    if not text:
        raise ValueError("Write the question" if who == "EO" else "The answer is empty")
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = ogr.Feature(lyr.GetLayerDefn())
        for k, v in (("CONV", int(conv)), ("AT", _stamp()), ("WHO", who), ("TEXT", text), ("ABOUT", _txt(about)[:200]),
                     ("STATUS", status), ("EXTRA", json.dumps(extra or {}, ensure_ascii=False))):
            f.SetField(k, v)
        lyr.CreateFeature(f)
        return f.GetFID()
    finally:
        del lyr, ds          # GDAL closes the file when the last reference goes


def _set(ws, mid, **vals):
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = lyr.GetFeature(int(mid))
        if f is None:
            return False
        for k, v in vals.items():
            f.SetField(k, json.dumps(v, ensure_ascii=False) if k == "EXTRA" else v)
        lyr.SetFeature(f)
        return True
    finally:
        del lyr, ds          # GDAL closes the file when the last reference goes


# ------------------------------------------------------------------------------------------ the calls
def conversations(ws):
    """Every conversation, newest first: its title (the first question), when it started and last moved, how many
    messages, how many questions still wait for the AI."""
    out = {}
    for r in _all(ws):
        c = out.setdefault(r["conv"], {"conv": r["conv"], "title": "", "started": r["at"], "last": r["at"],
                                        "messages": 0, "waiting": 0})
        c["messages"] += 1
        c["last"] = r["at"]
        if r["who"] == "EO":
            if not c["title"]:
                t = " ".join(r["text"].split())
                c["title"] = t if len(t) <= TITLE_CHARS else t[:TITLE_CHARS - 1].rstrip() + "…"
            if r["status"] == "waiting":
                c["waiting"] += 1
    return sorted(out.values(), key=lambda c: (c["last"], c["conv"]), reverse=True)


def messages(ws, conv):
    return [r for r in _all(ws) if r["conv"] == int(conv)]


def new_conv(ws):
    return max((r["conv"] or 0 for r in _all(ws)), default=0) + 1


def ask(ws, conv, text, about=""):
    """The EO's question, waiting for the AI. Returns its id."""
    return _add(ws, conv, "EO", text, about, "waiting")


def answer(ws, conv, qid, text, extra=None):
    """The AI's answer to question `qid` (which becomes answered). Returns the answer's id."""
    aid = _add(ws, conv, "AI", text, extra=extra)
    if qid is not None:
        _set(ws, qid, STATUS="answered")
    return aid


def failed(ws, qid, reason):
    """No answer to question `qid` (time limit, stopped, no credits ...): it says why; Ask again sends it once more."""
    ds, lyr = _open(ws.gpkg)
    try:
        f = lyr.GetFeature(int(qid)) if lyr is not None else None
        extra = _row(f)["extra"] if f is not None else {}
    finally:
        del lyr, ds          # GDAL closes the file when the last reference goes
    extra["failed"] = _txt(reason)
    return _set(ws, qid, STATUS="failed", EXTRA=extra)


def requeue(ws, qid):
    """Ask again: the question waits for the AI once more."""
    return _set(ws, qid, STATUS="waiting")


def clear(ws, conv):
    """Remove one conversation (the Clear button)."""
    ds, lyr = _open(ws.gpkg)
    try:
        if lyr is None:
            return 0
        lyr.SetAttributeFilter(f"CONV = {int(conv)}")
        ids = [f.GetFID() for f in lyr]
    finally:
        del lyr, ds          # GDAL closes the file when the last reference goes
    if ids:
        ds, lyr = _open(ws.gpkg, write=True)
        try:
            for mid in ids:
                lyr.DeleteFeature(mid)
        finally:
            del lyr, ds          # GDAL closes the file when the last reference goes
    return len(ids)


def waiting(ws):
    """The questions no AI has answered yet, oldest first (asked on a computer without the AI)."""
    return [r for r in _all(ws) if r["who"] == "EO" and r["status"] == "waiting"]


def history(ws, conv, before=None, max_chars=3000):
    """The conversation so far (before message `before`), newest kept when it is long: "EO: ...\\nAI: ..."."""
    lines = []
    for r in messages(ws, conv):
        if before is not None and r["id"] >= int(before):
            break
        if r["who"] == "EO" and r["status"] == "failed":
            continue
        who = "EO" if r["who"] == "EO" else "AI"
        lines.append(f"{who} ({r['at'][11:16]}): {r['text']}")
    out, total = [], 0
    for ln in reversed(lines):
        if total + len(ln) > max_chars and out:
            out.append("(earlier messages left out)")
            break
        out.append(ln)
        total += len(ln) + 1
    return "\n".join(reversed(out)) or "(none: this is the first question)"
