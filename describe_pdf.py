#!/usr/bin/env python3
"""Make a slide-style PDF searchable/accessible: OCR text layer + image descriptions.

Setup:   pip install --user --break-system-packages pymupdf pikepdf requests rapidocr onnxruntime
Usage:   python3 describe_pdf.py deck.pdf --pages 8 --vision-model gemma4:12b
         python3 describe_pdf.py deck.pdf --pages 8 --vision-model qwen3-vl:8b
         python3 describe_pdf.py deck.pdf --pages 8 --no-llm     # OCR + text layer only, no model

Outputs go to <pdf-stem>_out_<model>/ (one dir per model so runs can be compared):
    <stem>_scanned.pdf      PDF with invisible OCR text (selectable/searchable) + /Alt on figures
                            (the original PDF is never modified)
    <stem>.description.md   per-slide report: annotations, image descriptions, new image text
    <stem>.json             everything, with bounding boxes (PDF points, origin top-left)
    pages/ images/ raw/     renders, image crops, raw model outputs;  cache.json = model-call cache

Pipeline:
    0. Native text + annotations (Firefox edits) with bboxes; image crops.        (no model)
    1. RapidOCR on every image crop. Lines that overlap text already in the PDF   (fast, CPU)
       (same words at the same place) are marked duplicates and left out.
    2. Vision model, thinking off. Per slide, by number of real images N (tuning constants are at the top):
         N = 1-2   one longer description per image; with 2 images, fragmented text or --full-scan also a whole-slide scan
         N >= 3    one whole-slide scan only; a lone image under half the slide in width and height also gets this
         N = 0     nothing, unless the text is fragmented, the slide has 4+ drawn lines/curves/boxes (a diagram),
                   or the reader added notes (Firefox/PDF text boxes) - then a whole-slide scan; --full-scan also scans every slide with an image
       A whole-slide scan sees the slide picture (images boxed + labelled) and EVERY piece of text as an id'd item
       (T = PDF text, A = added text box, O = OCR line) with position, size, colour and, for flow charts, the step
       marker it probably sits beside. It answers in plain text: a DESCRIPTION (of what the text does not say) and an
       ORDER of the ids; the code turns the ids back into text, so the model never retypes it (short output = fast)
       and no text can be lost (unplaced ids are listed at the end under "Not placed by the model").
       Slides with very little text also get the neighbouring slides' text as "context only".
       With --skip-decorative, images in a tagged PDF that are not /Figure-tagged are ignored.
       Logos repeated on many slides (same image, same spot, in a corner; found from the whole document, not just the
       requested pages) are always ignored: no description, no OCR, and the whole-slide scan is told to skip corner
       logos. Footer text repeated in the bottom band is left out of the report the same way.
       --keep-repeated turns both off.
    1b. OCR also runs on rotated copies of each image (--ocr-angles) to find angled/vertical text; those lines are
       placed along their angle in the text layer.
    3. Insert invisible text for the new OCR lines, write /Alt text, write report.

Screenshots mode (--screenshots): for PDFs whose pages are only screenshots of slides (see images_to_pdf.py), so
all text comes from OCR. Every slide gets exactly one whole-slide scan with a screenshot-specific prompt (the text is
OCR and may be wrong; the picture wins). The OCR lines are put in reading order IN CODE (lines -> blocks -> XY-cut),
the model only writes the DESCRIPTION and names the TITLE id; it is not asked to order the text.

Only one Ollama model is ever loaded: lock file + unload-all at start and end, sequential calls.
"""

import argparse
import base64
import difflib
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import pymupdf as fitz
import pikepdf
import requests

OLLAMA = "http://localhost:11434"
NUM_CTX = 16384

# ---- tuning
LONG_BYTES = 2000       # description cap per image on slides with 1-2 images
FULL_DESC_BYTES = 2500  # description cap in a whole-slide scan
MAX_IMAGES = 2          # slides with MORE images than this get one whole-slide scan instead of per-image calls
THIN_TEXT_CHARS = 100   # slides with less text than this also get the neighbouring slides' text as context
BAD_TEXT_SHORT = 10     # text counts as fragmented if more than BAD_TEXT_MAX_SHORT of its lines ...
BAD_TEXT_MAX_SHORT = 5  # ... have this many characters or fewer (chart labels, diagram boxes)
SMALL_IMAGE = 0.5       # a lone image covering less than this fraction of the slide width AND height is
                        # not "the" content: the whole slide is scanned instead
SCAN_IMAGE_PX = 1280    # longest side of the slide picture sent for a whole-slide scan (fewer image tokens = faster)
MIN_CONNECTORS = 4      # a slide with at least this many drawn lines/curves/boxes is a diagram and gets a whole-slide scan
BOX_MAX_PAGE = 0.8      # a drawn box covering more than this share of the page is a background, not a shape
CONNECTOR_PT = 15       # ... a line or curve counts if it is at least this long (PDF points)
MARKER_NEAR = 0.12      # a label is "probably" next to the step marker nearest to it if within this fraction
                        # of the slide's longer side
BLOCK_HEIGHT_RATIO = 1.6  # screenshots: OCR lines whose box heights differ by more than this factor are never one block
BLOCK_LINE_GAP = 1.3    # ... stacked lines are one block if the gap between them is at most this x the line height
BLOCK_ROW_GAP = 1.0     # ... two fragments on one row are one line if the gap between them is at most this x the height
OCR_PX = 2000           # ... longest side of the slide image given to OCR (all the text comes from here)
SCREENSHOTS = False     # set by --screenshots
LOGO_AREA = 0.10        # a repeated image bigger than this share of the page is content, not a logo
LOGO_CORNER = 0.25      # a logo's centre lies within this share of the page width AND height from a corner
FOOTER_BAND = 0.88      # text lines starting below this share of the page height are footer candidates
LOGO_REPEATS = 3        # same image, same spot, on at least this many pages of the document = repeated logo
LOGO_HASH_BITS = 14     # max differing bits (of 64) for a picture to count as "the same logo" at another size
NEAR_PT = 30            # an added text box this close (PDF points) to an image/text block is attached to it



def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# --------------------------------------------------------------------------- Ollama
class LLM:
    def __init__(self, model, cache_path: Path, rawdir: Path, force: bool):
        self.model, self.cache_path, self.rawdir, self.force = model, cache_path, rawdir, force
        try:
            self.cache = json.loads(cache_path.read_text())
        except Exception:
            self.cache = {}

    def generate(self, prompt, images=(), schema=None, name=None, max_bytes=600):
        b64 = [base64.b64encode(i).decode() for i in images]
        key = hashlib.sha1(
            (self.model + "\0" + prompt + "\0" + json.dumps(schema) + "".join(b64)).encode()
        ).hexdigest()
        if not self.force and self.cache.get(key):
            log(f"  [cache] {name}")
            return self.cache[key]
        body = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "think": False,
            "keep_alive": "30m",
            "options": {"temperature": 0, "num_ctx": NUM_CTX, "num_predict": max_bytes // 2 + 80},
        }
        if b64:
            body["images"] = b64
        if schema:
            body["format"] = schema
        t = time.time()
        log(f"  [call] {name} ...")
        for attempt in (1, 2):  # one retry; a second failure fails the slide (the run goes on without it)
            try:
                r = requests.post(f"{OLLAMA}/api/generate", json=body, timeout=3600)
                if r.status_code != 200:
                    raise RuntimeError(f"Ollama {r.status_code}: {r.text[:300]}")
                j = r.json()
                break
            except Exception as e:
                if attempt == 2:
                    raise
                log(f"  !! {name}: {e}; retrying in 10s")
                time.sleep(10)
        # qwen3-vl (and other "thinking" models) can return the answer in `thinking`, leaving `response` empty
        out = j.get("response") or j.get("thinking") or ""
        out = re.sub(r"<think>.*?</think>", "", out, flags=re.S).replace("<think>", "").strip()
        log(f"  [done] {time.time() - t:.0f}s, {len(out)} chars"
            f" (prompt {j.get('prompt_eval_count', '?')} tok in {j.get('prompt_eval_duration', 0) / 1e9:.0f}s, "
            f"output {j.get('eval_count', '?')} tok in {j.get('eval_duration', 0) / 1e9:.0f}s, "
            f"load {j.get('load_duration', 0) / 1e9:.0f}s)" + ("" if j.get("response") else " [from 'thinking' field]"))
        if name:
            (self.rawdir / f"{name}.txt").write_text(out)
        if out:
            self.cache[key] = out
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache))
            os.replace(tmp, self.cache_path)
        return out


def unload_all():
    for m in requests.get(f"{OLLAMA}/api/ps", timeout=10).json().get("models", []):
        log(f"unloading {m['name']}")
        requests.post(f"{OLLAMA}/api/generate", json={"model": m["name"], "keep_alive": 0}, timeout=120)


def check_model(name):
    have = {m["name"] for m in requests.get(f"{OLLAMA}/api/tags", timeout=10).json()["models"]}
    if name not in have and f"{name}:latest" not in have:
        sys.exit(f"Model '{name}' not found in ollama (have: {sorted(have)})")


# --------------------------------------------------------------------------- helpers
def norm(s):
    return re.sub(r"\W+", " ", s.lower()).strip()


def text_match(a, b):
    """True if two strings are the same text, ignoring case/punctuation and small OCR misreads."""
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    return a in b or b in a or difflib.SequenceMatcher(None, a, b).ratio() >= 0.75


def overlap_frac(a, b):
    """Fraction of box a's area covered by box b."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    area = max(a[2] - a[0], 1e-6) * max(a[3] - a[1], 1e-6)
    return max(w, 0) * max(h, 0) / area


def where(b, pw, ph):
    cx = (b[0] + b[2]) / 2 / pw
    cy = (b[1] + b[3]) / 2 / ph
    h = "left" if cx < 0.33 else "right" if cx > 0.67 else "center"
    v = "top" if cy < 0.33 else "bottom" if cy > 0.67 else "middle"
    pos = "center" if (h, v) == ("center", "middle") else f"{v}-{h}"
    return f"{pos}; {round(100 * (b[2] - b[0]) / pw)}% of slide width x {round(100 * (b[3] - b[1]) / ph)}% of height"


def gap(a, b):
    """Distance between two boxes (0 if they overlap) and the direction of b relative to a."""
    dx = max(b[0] - a[2], a[0] - b[2], 0)
    dy = max(b[1] - a[3], a[1] - b[3], 0)
    if dx == 0 and dy == 0:
        return 0.0, "overlapping"
    if dx >= dy:
        return (dx**2 + dy**2) ** 0.5, "to the right" if b[0] >= a[2] else "to the left"
    return (dx**2 + dy**2) ** 0.5, "below" if b[1] >= a[3] else "above"


def color_name(c):
    """Name of a text colour (int RGB) or None for black/white/dark/light grey (the unremarkable ones)."""
    import colorsys

    r, g, b = (c >> 16) & 255, (c >> 8) & 255, c & 255
    h, l, sat = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    if sat < 0.25 or l < 0.15 or l > 0.92:
        return None
    for lim, name in ((15, "red"), (45, "orange"), (70, "yellow"), (160, "green"), (200, "cyan"), (260, "blue"),
                      (320, "purple"), (345, "pink")):
        if h * 360 < lim:
            return name
    return "red"


def rb(b):
    return [round(float(x), 1) for x in b]


def parse_pages(spec, n):
    if not spec:
        return list(range(n))
    out = set()
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            out.update(range(int(a) - 1, int(b)))
        else:
            out.add(int(part) - 1)
    return sorted(p for p in out if 0 <= p < n)


def render(page, clip=None, annots=True, max_px=1600, dpi=200):
    r = clip or page.rect
    dpi = max(20, int(min(dpi, max_px / max(r.width, r.height) * 72)))
    return page.get_pixmap(clip=clip, dpi=dpi, annots=annots)


# --------------------------------------------------------------------------- step 0: native
def footer_key(text):
    """Footer text compared across slides: digits dropped, so 'EEL5718/4598 ... 7' and '... 8' match."""
    return " ".join(re.sub(r"\d+", "", text).lower().split())


def find_repeated_footers(doc):
    """Keys of text lines in the bottom band that occur on LOGO_REPEATS+ pages of the document (course name, term,
    slide number...). Their position only has to be in the band, since the same footer often shifts a point or two."""
    pages_of = {}
    for pi, page in enumerate(doc):
        for blk in page.get_text("dict")["blocks"]:
            for ln in blk.get("lines", []) if blk["type"] == 0 else []:
                t = "".join(s["text"] for s in ln["spans"]).strip()
                if t and ln["bbox"][1] >= FOOTER_BAND * page.rect.height:
                    pages_of.setdefault(footer_key(t), set()).add(pi)
    return {k for k, v in pages_of.items() if len(v) >= LOGO_REPEATS}


def extract(doc, pages, outdir, min_pt, footers=frozenset()):
    (outdir / "pages").mkdir(exist_ok=True)
    (outdir / "images").mkdir(exist_ok=True)
    result = []
    for pi in pages:
        page = doc[pi]
        pw, ph = page.rect.width, page.rect.height
        d = {"page": pi + 1, "width": pw, "height": ph, "text": [], "annotations": [], "images": []}

        for blk in page.get_text("dict")["blocks"]:
            if blk["type"] != 0:
                continue
            lines = []
            for ln in blk["lines"]:
                t = "".join(s["text"] for s in ln["spans"]).strip()
                if t and ln["bbox"][1] >= FOOTER_BAND * ph and footer_key(t) in footers:
                    continue  # repeated footer (course, term, slide number): left out of the description
                if t:
                    ang = round(math.degrees(math.atan2(ln["dir"][1], ln["dir"][0])), 1)
                    lines.append({"bbox": rb(ln["bbox"]), "text": t, "color": color_name(ln["spans"][0]["color"]),
                                  "size": round(ln["spans"][0]["size"]), "angle": ang})
            if lines:
                bb = [min(l["bbox"][0] for l in lines), min(l["bbox"][1] for l in lines),
                      max(l["bbox"][2] for l in lines), max(l["bbox"][3] for l in lines)]
                d["text"].append({"bbox": rb(bb), "text": "\n".join(x["text"] for x in lines), "lines": lines})
        d["text"].sort(key=lambda b: (round(b["bbox"][1] / 8), b["bbox"][0]))
        for i, b in enumerate(d["text"], 1):
            b["id"] = f"T{i}"
            b["location"] = where(b["bbox"], pw, ph)

        n = 0
        for a in page.annots() or []:
            kind = a.type[1]
            if kind in ("Link", "Popup"):
                continue
            text = (a.info.get("content") or "").strip()
            if kind == "FreeText" and not text:
                text = page.get_textbox(a.rect).strip()
            ann = {"id": f"A{len(d['annotations']) + 1}", "type": kind, "bbox": rb(a.rect), "text": text,
                   "location": where(a.rect, pw, ph), "duplicate_of": None}
            # the editor sometimes leaves the same text as a native block at the same spot
            for b in d["text"]:
                if text and overlap_frac(ann["bbox"], b["bbox"]) > 0.3 and text_match(text, b["text"]):
                    ann["duplicate_of"] = b["id"]
                    break
            d["annotations"].append(ann)
            if kind not in ("FreeText", "Text", "Highlight", "Underline", "StrikeOut", "Squiggly") and \
                    a.rect.width >= min_pt and a.rect.height >= min_pt:
                n += 1
                d["images"].append(_image_entry(page, pi, n, a.rect, 0, True, outdir, pw, ph))

        for info in page.get_image_info(xrefs=True):
            r = fitz.Rect(info["bbox"]) & page.rect
            if r.width < min_pt or r.height < min_pt:
                continue
            n += 1
            d["images"].append(_image_entry(page, pi, n, r, info.get("xref", 0), False, outdir, pw, ph))

        # drawn shapes: lines/curves (arrows, connectors) and boxes (not a page-sized background)
        d["connectors"] = sum(
            1 for dr in page.get_drawings()
            if any((it[0] in ("l", "c") and math.dist(it[1], it[-1]) >= CONNECTOR_PT) or
                   (it[0] == "re" and it[1].width * it[1].height < BOX_MAX_PAGE * pw * ph) for it in dr["items"]))
        pix = render(page, dpi=110)
        p = outdir / "pages" / f"p{pi + 1:02d}.png"
        pix.save(p)
        d["page_png"] = str(p)
        result.append(d)
        log(f"page {pi + 1}: {len(d['text'])} text blocks, {len(d['annotations'])} annotations, {len(d['images'])} images, {d['connectors']} lines/boxes")
    return result


def _image_entry(page, pi, n, rect, xref, is_annot, outdir, pw, ph):
    pix = render(page, clip=rect, annots=is_annot, max_px=OCR_PX if SCREENSHOTS else 1600)
    p = outdir / "images" / f"p{pi + 1:02d}_i{n}.png"
    pix.save(p)
    return {
        "id": f"I{n}",
        "xref": xref,
        "bbox": rb(rect),
        "px": [pix.width, pix.height],
        "location": where(rect, pw, ph),
        "source": "drawn/stamped annotation" if is_annot else "embedded image",
        "png": str(p),
        "ocr": [],
        "vision": {},
    }


# --------------------------------------------------------------------------- step 1: OCR
_ocr_engine = None
OCR_ANGLES = [45, -45, 90, -90]  # extra OCR passes on rotated copies, to catch angled/vertical text
ROT_MIN_SCORE = 0.85             # stricter than --ocr-min-score: rotating can make noise out of horizontal text


def _rot_bound(img, ang):
    """Rotate counter-clockwise by `ang` degrees on an enlarged canvas; also return the 2x3 matrix used."""
    import cv2

    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2, h / 2), ang, 1.0)
    cos, sin = abs(M[0, 0]), abs(M[0, 1])
    nw, nh = int(h * sin + w * cos), int(h * cos + w * sin)
    M[0, 2] += nw / 2 - w / 2
    M[1, 2] += nh / 2 - h / 2
    return cv2.warpAffine(img, M, (nw, nh), borderMode=cv2.BORDER_REPLICATE), M


def _rotated_detections(engine, path):
    """OCR rotated copies of an image. Yields (polygon in the ORIGINAL image's pixels, text, score)."""
    import cv2
    import numpy as np

    img = cv2.imread(str(path))
    for ang in OCR_ANGLES:
        rot, M = _rot_bound(img, ang)
        res = engine(rot)
        if res.boxes is None:
            continue
        Minv = cv2.invertAffineTransform(M)
        for poly, txt, sc in zip(res.boxes, res.txts or [], res.scores or []):
            pts = np.hstack([np.array(poly, dtype=float), np.ones((len(poly), 1))]) @ Minv.T
            yield pts.tolist(), txt, float(sc)


def order_lines(lines):
    """Reading order from the boxes alone (the model is not trusted to reorder text). 1) Lines that sit together
    (stacked with a small gap and overlapping/aligned in x, or fragments of one row) are merged into blocks.
    2) The blocks are ordered by recursive XY-cut: split at the widest empty gutter, horizontal (bands, top to
    bottom) or vertical (columns, left to right), then recurse. Sets line["block"] (0, 1, 2 ... in reading order)
    and returns the lines in reading order; lines inside a block go top to bottom, then left to right."""
    n = len(lines)
    if n == 0:
        return lines
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            a, b = lines[i], lines[j]
            if "angle" in a or "angle" in b:
                continue  # angled text stands alone
            (ax0, ay0, ax1, ay1), (bx0, by0, bx1, by1) = a["bbox"], b["bbox"]
            ha, hb = ay1 - ay0, by1 - by0
            hmin = max(1e-6, min(ha, hb))
            if max(ha, hb) > BLOCK_HEIGHT_RATIO * hmin:
                continue  # a different text size is a different block (title vs body)
            v_overlap = min(ay1, by1) - max(ay0, by0)
            h_overlap = min(ax1, bx1) - max(ax0, bx0)
            if v_overlap > 0.5 * hmin:  # same row: fragments of one line if close together
                if -h_overlap <= BLOCK_ROW_GAP * hmin:
                    parent[find(i)] = find(j)
            elif -v_overlap <= BLOCK_LINE_GAP * hmin and (h_overlap >= 0.3 * min(ax1 - ax0, bx1 - bx0)
                                                         or abs(ax0 - bx0) <= hmin):
                parent[find(i)] = find(j)  # stacked and aligned: next line of the same block
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(lines[i])
    blocks = []
    for g in groups.values():
        h = max(1e-6, sum(l["bbox"][3] - l["bbox"][1] for l in g) / len(g))
        g.sort(key=lambda l: (round(l["bbox"][1] / (0.6 * h)), l["bbox"][0]))
        box = [min(l["bbox"][0] for l in g), min(l["bbox"][1] for l in g),
               max(l["bbox"][2] for l in g), max(l["bbox"][3] for l in g)]
        blocks.append((box, g))
    out = []
    for k, (_, g) in enumerate(xy_cut(blocks)):
        for l in g:
            l["block"] = k
        out += g
    return out


def xy_cut(items):
    """items = [(bbox, payload)]; returns them in reading order (widest empty gutter first, recursively)."""
    if len(items) <= 1:
        return items
    best = None
    for axis in (1, 0):  # axis 1: horizontal cut between bands (y); axis 0: vertical cut between columns (x)
        srt = sorted(items, key=lambda it: it[0][axis])
        reach = srt[0][0][axis + 2]
        for k in range(1, len(srt)):
            gap = srt[k][0][axis] - reach
            if gap > 0 and (best is None or gap > best[0]):
                best = (gap, srt, k)
            reach = max(reach, srt[k][0][axis + 2])
    if best is None:  # overlapping boxes: top to bottom, then left to right
        return sorted(items, key=lambda it: (it[0][1], it[0][0]))
    _, srt, k = best
    return xy_cut(srt[:k]) + xy_cut(srt[k:])


def run_ocr(pages, min_score):
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr import RapidOCR

        _ocr_engine = RapidOCR()
    engine = _ocr_engine
    for d in pages:
        for im in d["images"]:
            if im.get("decorative"):
                continue  # logos/backgrounds: no OCR, so their text never reaches the report or the text layer
            t = time.time()
            res = engine(im["png"])
            x0, y0, x1, y1 = im["bbox"]
            sx, sy = (x1 - x0) / im["px"][0], (y1 - y0) / im["px"][1]
            boxes = res.boxes if res.boxes is not None else []
            txts = res.txts or []
            scores = res.scores or []
            native = [(b["id"], l["bbox"], l["text"]) for b in d["text"] for l in b["lines"]]
            native += [(a["id"], a["bbox"], a["text"]) for a in d["annotations"] if a["text"]]
            lines = []
            for poly, txt, sc in zip(boxes, txts, scores):
                xs, ys = [float(p[0]) for p in poly], [float(p[1]) for p in poly]
                bb = rb([x0 + min(xs) * sx, y0 + min(ys) * sy, x0 + max(xs) * sx, y0 + max(ys) * sy])
                line = {"text": txt.strip(), "bbox": bb, "score": round(float(sc), 2), "status": "new"}
                if not line["text"]:
                    continue
                pp = [[x0 + float(q[0]) * sx, y0 + float(q[1]) * sy] for q in poly]
                if len(pp) == 4 and len(line["text"]) >= 3:
                    e1, e2 = math.dist(pp[0], pp[1]), math.dist(pp[0], pp[3])
                    if e2 > 1.5 * e1:  # tall box: vertical text; assume it reads bottom-to-top
                        pp = [pp[3], pp[0], pp[1], pp[2]]
                    ang = math.degrees(math.atan2(pp[1][1] - pp[0][1], pp[1][0] - pp[0][0]))
                    if abs(ang) >= 8:
                        line["angle"], line["poly"] = round(ang, 1), [rb(q) for q in pp]
                if line["score"] < min_score:
                    line["status"] = "low_confidence"
                else:
                    for nid, nbox, ntext in native:  # already selectable text at this spot?
                        if overlap_frac(bb, nbox) > 0.3 and text_match(line["text"], ntext):
                            line["status"] = f"duplicate_of_{nid}"
                            break
                line["in_layer"] = line["status"] == "new" and all(ord(ch) < 256 for ch in line["text"])
                lines.append(line)
            n_rot = 0
            if OCR_ANGLES:
                kept = [l for l in lines if l["status"] != "low_confidence"]
                for poly, txt, sc in _rotated_detections(engine, im["png"]):
                    txt = txt.strip()
                    if sc < max(ROT_MIN_SCORE, min_score) or len(txt) < 3:
                        continue
                    pp = [[x0 + px * sx, y0 + py * sy] for px, py in poly]
                    xs, ys = [q[0] for q in pp], [q[1] for q in pp]
                    bb = rb([min(xs), min(ys), max(xs), max(ys)])
                    ang = math.degrees(math.atan2(pp[1][1] - pp[0][1], pp[1][0] - pp[0][0]))
                    if abs(ang) < 8:  # basically horizontal: the normal pass already handled it
                        continue
                    worse = [l for l in kept if overlap_frac(bb, l["bbox"]) > 0.5 or overlap_frac(l["bbox"], bb) > 0.5]
                    if worse:
                        # keep the existing line unless the rotated reading is clearly more confident
                        if any(l["score"] + 0.1 >= sc or l.get("poly") for l in worse):
                            continue
                        for l in worse:
                            lines.remove(l)
                            kept.remove(l)
                    if any(overlap_frac(bb, nb) > 0.3 and text_match(txt, nt) for _, nb, nt in native):
                        continue
                    line = {"text": txt, "bbox": bb, "score": round(sc, 2), "status": "new", "angle": round(ang, 1),
                            "poly": [rb(q) for q in pp]}
                    line["in_layer"] = all(ord(ch) < 256 for ch in txt)
                    lines.append(line)
                    kept.append(line)
                    n_rot += 1
            lines.sort(key=lambda l: (round(l["bbox"][1] / 6), l["bbox"][0]))
            im["ocr"] = order_lines(lines) if SCREENSHOTS else lines
            c = lambda s: sum(1 for l in lines if l["status"].startswith(s))
            log(f"  OCR {d['page']}/{im['id']}: {len(lines)} lines in {time.time() - t:.1f}s "
                f"({c('new')} new, {c('duplicate')} already in PDF, {c('low')} low-confidence"
                + (f", {n_rot} angled" if n_rot else "") + ")")


# --------------------------------------------------------------------------- step 2: describe
def real_images(d):
    return [im for im in d["images"] if not im.get("decorative")]


def native_context(d, limit=3000):
    """All text on the slide, top to bottom (the first line is normally the title)."""
    t = "\n".join(b["text"] for b in d["text"])
    ann = "\n".join(a["text"] for a in d["annotations"] if a["text"] and not a["duplicate_of"])
    return (t + ("\n[added text box] " + ann if ann else ""))[:limit]


def ocr_text(im, limit=600):
    return "\n".join(l["text"] for l in im["ocr"] if l["status"] != "low_confidence")[:limit]


def slide_ocr(d, limit=600):
    return "\n".join(ocr_text(im, limit) for im in real_images(d) if ocr_text(im, limit))[:limit]


def fragmented(text):
    """Text that is probably chart labels / diagram boxes: more than BAD_TEXT_MAX_SHORT very short lines."""
    return sum(1 for l in text.splitlines() if 0 < len(l.strip()) <= BAD_TEXT_SHORT) > BAD_TEXT_MAX_SHORT


def shorten(text, limit):
    """Cap at `limit` UTF-8 bytes, cutting at the last full sentence if possible."""
    text = " ".join(text.split())
    if len(text.encode()) <= limit:
        return text
    cut = text.encode()[:limit].decode(errors="ignore")
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 3 else cut.rstrip() + "..."


BASE_RULES = (
    "Do not describe colours or image quality unless colour carries meaning. Do not repeat the slide's bullet "
    "points. Do not guess what you cannot see. "
)


def text_block(d, im):
    """Prompt section with the slide text and the image's OCR text, for context."""
    return (f"All text on the whole slide, top to bottom (first line is usually the title), for context. Do not "
            f"transcribe it:\n{native_context(d) or '(none)'}\n\n"
            f"Text found inside the image by OCR (may contain errors):\n{ocr_text(im) or '(none)'}\n\n")


def neighbour_block(d, prev, nxt):
    """Context from the neighbouring slides, only for slides with very little text of their own."""
    if len(native_context(d).strip()) >= THIN_TEXT_CHARS:
        return ""
    parts = []
    for label, o in (("PREVIOUS slide", prev), ("NEXT slide", nxt)):
        if o:
            t = (native_context(o, 600) + "\n" + slide_ocr(o, 400)).strip()
            if t:
                parts.append(f"{label}:\n{t}")
    if not parts:
        return ""
    return ("Text from the neighbouring slides, for CONTEXT ONLY. It may or may not be relevant; do not describe "
            "or summarise it:\n" + "\n\n".join(parts) + "\n\n")


def describe_image(llm, d, im, prev, nxt):
    prompt = (
        "This is one image from a presentation slide. Describe it for someone who cannot see it, in plain text "
        "(no JSON, no markdown), in up to about 8 sentences. Be specific: for a chart give the axes and how the data "
        "compares (what is highest, lowest, where lines cross); for a diagram name its parts, how they connect and "
        "which way arrows point; for a photo say what it shows. " + BASE_RULES +
        "\n\n" + text_block(d, im) + neighbour_block(d, prev, nxt) + "Description:"
    )
    out = llm.generate(prompt, [Path(im["png"]).read_bytes()], None, f"{d['page']:02d}_{im['id']}_image", LONG_BYTES)
    im["vision"] = {"description": shorten(out, LONG_BYTES)}


def labeled_render(src, d, outdir):
    """Render the slide with a thin red box + id (I1, I2, ...) over each real image, on a throwaway copy."""
    tmp = fitz.open(src)
    page = tmp[d["page"] - 1]
    for im in real_images(d):
        r = fitz.Rect(im["bbox"])
        page.draw_rect(r, color=(1, 0, 0), width=1.2)
        tag = fitz.Rect(r.x0, r.y0, r.x0 + 4 + 6.5 * len(im["id"]), r.y0 + 13)
        page.draw_rect(tag, color=(1, 0, 0), fill=(1, 0, 0))
        page.insert_text((r.x0 + 2, r.y0 + 10), im["id"], fontsize=10, color=(1, 1, 1))
    p = outdir / "pages" / f"p{d['page']:02d}_labeled.png"
    render(page, max_px=SCAN_IMAGE_PX, dpi=150).save(p)
    tmp.close()
    return p


MARKER_RE = re.compile(r"^(S|[A-Z]?\d{1,3}[A-Za-z]?)$")  # step markers: S, 1, 12, 7F, 10A ...
ID_RE = re.compile(r"([TAO])\s*(\d+)(?:\s*-\s*[TAO]?\s*(\d+))?", re.I)


def slide_items(d):
    """Every piece of text on the slide as an item with an id:
    T = text in the PDF (a block), A = a text box added by the author that is not already a T block,
    O = a line of text read from inside an image by OCR (new lines only).
    Returns [{id, text, bbox, size, colors, angled, where}] in that order."""
    items = []
    mine = {a["duplicate_of"] for a in d["annotations"] if a["text"] and a["duplicate_of"]}  # reader's notes the editor also left as PDF text
    for b in d["text"]:
        items.append({"id": b["id"], "text": b["text"].replace("\n", " / "), "bbox": b["bbox"], "note": b["id"] in mine,
                      "size": max((l.get("size", 0) for l in b["lines"]), default=0),
                      "colors": sorted({l["color"] for l in b["lines"] if l.get("color")}),
                      "angled": any(abs(l.get("angle", 0)) >= 8 for l in b["lines"]), "where": ""})
    for a in d["annotations"]:
        if a["text"] and not a["duplicate_of"]:
            items.append({"id": a["id"], "text": a["text"].replace("\n", " / "), "bbox": a["bbox"],
                          "size": 0, "colors": [], "angled": False, "where": ""})
    n = 0
    for im in real_images(d):
        for l in im["ocr"]:
            if l["status"] == "new":
                n += 1
                items.append({"id": f"O{n}", "text": l["text"], "bbox": l["bbox"], "colors": [],
                              "size": round(l["bbox"][3] - l["bbox"][1]) if SCREENSHOTS else 0,
                              "angled": "angle" in l, "where": "" if SCREENSHOTS else f"in image {im['id']}",
                              "block": l.get("block", n)})
    return items


def add_steps(d, items):
    """Flow charts / numbered diagrams: step markers (S, 1, 2 ... 7F ...) are separate text items from their labels,
    and labels often alternate above and below the line. So join each marker with the labels beside it into one
    'step' item (a small model then only has to order numbered steps), and for any other item (notes...) say which
    step it is probably beside. Works for any layout (labels above/below a horizontal flow, beside a vertical one),
    on text in the PDF and on OCR'd text alike. Does nothing unless the slide has 3-40 marker-like items."""
    ctr = lambda it: ((it["bbox"][0] + it["bbox"][2]) / 2, (it["bbox"][1] + it["bbox"][3]) / 2)
    markers = [it for it in items if MARKER_RE.match(it["text"].strip())]
    if not 3 <= len(markers) <= 40:  # a stray page number is not a flow chart
        return items
    reach = MARKER_NEAR * max(d["width"], d["height"])
    others = [it for it in items if it not in markers]
    near = {}
    for it in others:
        dist, k = min((math.dist(ctr(it), ctr(m)), k) for k, m in enumerate(markers))
        if dist <= reach:
            near[id(it)] = k
    # labels = the items beside markers that share the most common style (colour, similar size); notes, headings
    # and titles differ in colour or size and stay separate
    styles = [tuple(it["colors"]) for it in others if id(it) in near]
    if not styles:
        return items
    colour = max(set(styles), key=styles.count)
    sizes = sorted(it["size"] for it in others if id(it) in near and tuple(it["colors"]) == colour)
    med = sizes[len(sizes) // 2]
    labels = {k: [] for k in range(len(markers))}
    for it in others:
        if id(it) in near and tuple(it["colors"]) == colour and abs(it["size"] - med) <= max(3, 0.3 * med):
            labels[near[id(it)]].append(it)
    merged, gone = [], set()
    for k, m in enumerate(markers):
        ls = sorted(labels[k], key=lambda it: (round(it["bbox"][1] / 4), it["bbox"][0]))
        gone.update(id(l) for l in ls)
        boxes = [m["bbox"]] + [l["bbox"] for l in ls]
        step = dict(m, step=True, text=" ".join([m["text"].strip()] + [l["text"] for l in ls]),
                    bbox=[min(b[0] for b in boxes), min(b[1] for b in boxes),
                          max(b[2] for b in boxes), max(b[3] for b in boxes)], parts=boxes)
        merged.append(step)
    rest = [it for it in others if id(it) not in gone]
    for it in rest:  # e.g. a note: which step is it beside?
        dist, st = min((min(gap(it["bbox"], b)[0] for b in s_["parts"]), k, s_) for k, s_ in enumerate(merged))[::2]
        if dist <= reach / 2:
            it["near"] = st["text"][:40]
    keep = {id(it) for it in rest} | {id(m) for m in markers}
    out = []
    for it in items:  # original order, markers replaced by their merged step
        if id(it) in keep:
            out.append(merged[markers.index(it)] if it in markers else it)
    return out


def item_line(d, it):
    x0, y0, x1, y1 = it["bbox"]
    meta = [f"x={round(100 * x0 / d['width'])}% y={round(100 * y0 / d['height'])}%"]
    if it["where"]:
        meta.append(it["where"])
    if it["size"]:
        meta.append(f"{it['size']}pt")
    meta += it["colors"]
    if it.get("note"):
        meta.append("READER'S NOTE")
    if it["angled"]:
        meta.append("angled")
    if it.get("step"):
        meta.append("step")
    elif it.get("near"):
        meta.append(f"probably beside step '{it['near']}'")
    return f"{it['id']} [{'; '.join(meta)}]: {it['text']}"


def parse_scan(out, items):  # returns (description, layout, title text or None)
    """Split the model's plain-text answer into (description, layout). The answer is
        DESCRIPTION <prose, may mention items by id>   ORDER <ids in reading order, one output line per line,
        blank line between groups, ranges like O5-O12>.
    Ids in the description are replaced by their text; ids in ORDER become lines of text; ids the model left out of
    ORDER are appended at the end under "Not placed by the model" so no text is lost (and so it can be checked).
    A items (the reader's own notes) are marked in bold. A TITLE section names the id of the slide's title; that text
    goes into the slide heading instead of the layout. layout is None if there is no usable ORDER section."""
    by_id = {it["id"]: it["text"] for it in items}
    m = re.search(r"(?im)^\W*order\W*$", out)
    desc, order = (out[:m.start()], out[m.end():]) if m else (out, "")
    title = None
    t = re.search(r"(?im)^\W*title\W*$", desc)
    if t:
        tid = re.search(r"\b([TO]\d+)\b", desc[t.end():])
        if tid and tid.group(1) in by_id:
            title = by_id[tid.group(1)].replace(" / ", " ").strip()
        desc = desc[:t.start()]
    desc = re.sub(r"(?im)^\W*description\W*", "", desc.strip(), count=1)
    desc = re.sub(r"\[?\b([TAO])(\d+)\b\]?", lambda x: f'"{by_id[x.group(1) + x.group(2)]}"'
                  if x.group(1) + x.group(2) in by_id else x.group(0), desc)
    noted = {it["id"] for it in items if it.get("note") or it["id"].startswith("A")}
    mark = lambda i: f"**Added text: {by_id[i]}**" if i in noted else by_id[i]
    used, groups, cur = set(), [], []
    for line in order.splitlines() + [""]:
        ids = []
        for kind, a, b in ID_RE.findall(line):
            lo, hi = int(a), int(b or a)
            ids += [f"{kind.upper()}{k}" for k in range(lo, max(lo, hi) + 1)]
        ids = [i for i in dict.fromkeys(ids) if i in by_id and i not in used]  # each id is placed once
        if ids:
            used.update(ids)
            cur.append(" ".join(mark(i) for i in ids))
        elif not line.strip() and cur:
            groups.append(cur)
            cur = []
    if not groups:
        return " ".join(desc.split()), None, None
    rest = [mark(it["id"]) for it in items if it["id"] not in used and not (title and it["text"].replace(" / ", " ").strip() == title)]
    if rest:
        groups.append(["**Not placed by the model:**"] + rest)
    if title:  # the title moves to the heading; take it out of the layout
        groups = [[l for l in g if l != title and l.replace(" / ", " ").strip() != title] for g in groups]
        groups = [g for g in groups if g]
    return " ".join(desc.split()), groups, title


TITLE_WORDS = 12        # a title guessed without the model is at most this many words,
TITLE_TOP = 0.3         # starts in the top share of the page,
TITLE_SIZE = 1.15       # and is set at least this much larger than the body text

TEXT_ONLY_RULE = (
    "This slide has no images and no diagram, only text. Write at most two short sentences: what kind of slide it is "
    "and, if there are notes (A items, or text in a different colour), which part of the slide each one is about. "
    "Do NOT summarize, list or restate the text; it is shown in full next to your answer.")


def full_scan(llm, d, src, outdir, prev, nxt):
    """Whole-slide pass. The model sees the slide picture and every piece of text as an id'd item, and answers in
    plain text: a description, then the ids in reading order (it never retypes the text, so its output stays short)."""
    items = add_steps(d, slide_items(d))
    real = real_images(d)
    described = [im for im in real if im["vision"].get("description")]
    textonly = not real and d["connectors"] < MIN_CONNECTORS  # only text (and maybe notes): nothing to describe but the notes
    prompt = (
        "This is a presentation slide. " +
        (f"Red boxes labelled {', '.join(im['id'] for im in real)} were drawn on the picture by a tool to mark the "
         "embedded images (the report labels them the same way); you may refer to an image by its label and say where "
         "images sit relative to each other and to the text, but ignore the boxes themselves. " if real else "") +
        "Ignore any logo in a top corner of the slide (not content): do not describe it. "
        "Below is every piece of text on it, each with an ID (T = text in the PDF, A = a note the READER wrote on top "
        "of the PDF, which is not part of the slide itself (a T item tagged READER'S NOTE is one too), O = a line read from inside an image by OCR, which may be "
        "misread) and its position, size and, if unusual, colour.\n\n" +
        ("Already written for the images:\n" + "\n".join(
            f"{im['id']} (x={round(100 * im['bbox'][0] / d['width'])}% y={round(100 * im['bbox'][1] / d['height'])}%, "
            f"{round(100 * (im['bbox'][2] - im['bbox'][0]) / d['width'])}% wide): {shorten(im['vision']['description'], 600)}"
            for im in described) + "\nDo not repeat these. In the DESCRIPTION cover only what they do not: how the images "
            "relate to each other and to the text, where they sit, and the slide's overall point (one short sentence if "
            "they already cover everything).\n\n" if described else "") +
        "Answer in plain text (no JSON, no markdown) in exactly this format:\n"
        "DESCRIPTION\n" +
        (TEXT_ONLY_RULE if textonly else
         "What the slide shows that the text does NOT already say, up to about "
         f"{FULL_DESC_BYTES // 250} sentences. Be specific: for a chart give the axes and how each series compares "
         "(what is highest, lowest, where lines cross); for a diagram name its parts, how they connect and which way "
         "arrows point; say how the images relate to the text. If there are notes (A items, or text in a different "
         "colour), say which part of the slide each one is about. You may point at a text item by its ID (for example "
         "'the curve labelled T14') instead of retyping it. " + BASE_RULES) + "\n"
        "TITLE\n"
        "The ID of the text that is the slide's title (usually the first or largest text at the top; it may be "
        "several words), or none.\n"
        "ORDER\n"
        "The IDs of the text in the order it should be read, so that the slide's text reads logically. IDs on one "
        "line are shown together on one line, so put the IDs that belong together (one bullet, one label with its "
        "box, one cluster of a diagram) on the same line and leave a blank line between groups of related lines. "
        "Example:\nT2 T3\nT4\n\nO1 O2 O3\nO4 O5\n\nA1\n"
        "A range is O5-O12. Order: the main text (for a flow chart, in the order of the flow; items tagged 'step' are "
        "numbered, keep them in number order), then the text inside each image as its own group; for a diagram, go "
        "part by part so each label stays with the part it names. The reader's notes (A items, and text in a "
        "different colour) go on their own line right after the slide text they refer to. Use each ID once and leave "
        "out junk OCR lines. Do not include the title here.\n\n"
        "Text items:\n" + "\n".join(item_line(d, it) for it in items) + "\n\n" + neighbour_block(d, prev, nxt)
    )
    img = labeled_render(src, d, outdir)
    out = llm.generate(prompt, [img.read_bytes()], None, f"{d['page']:02d}_scan", FULL_DESC_BYTES + 400 + 8 * len(items))
    desc, layout, title = parse_scan(out, items)
    d["slide"] = {"description": shorten(desc, FULL_DESC_BYTES), "title": shorten(title, 90) if title else None}
    d["layout"] = layout


def is_small(d, im):
    x0, y0, x1, y1 = im["bbox"]
    return (x1 - x0) < SMALL_IMAGE * d["width"] and (y1 - y0) < SMALL_IMAGE * d["height"]


def guess_title(d):
    """Title for a slide that was not scanned: the first text block when it is short, near the top and set larger
    than the body text. Returns the block or None."""
    sizes = sorted(l["size"] for b in d["text"] for l in b["lines"] for _ in range(max(1, len(l["text"]) // 10)))
    if not sizes:
        return None
    body = sizes[len(sizes) // 2]
    for b in d["text"]:
        text = " ".join(b["text"].split())
        if not re.search(r"[A-Za-z]{3}", text):
            continue  # a page number or stray mark: look at the next block
        size = max(l["size"] for l in b["lines"])
        if len(text.split()) <= TITLE_WORDS and b["bbox"][1] < TITLE_TOP * d["height"] and size >= TITLE_SIZE * body:
            return b
        return None  # the first real text is not a title
    return None


def slide_picture(src, d, outdir):
    """The slide as one picture for the model (the PDF page is the screenshot; nothing is drawn over it)."""
    doc = fitz.open(src)
    p = outdir / "pages" / f"p{d['page']:02d}_scan.png"
    render(doc[d["page"] - 1], max_px=SCAN_IMAGE_PX, dpi=150).save(p)
    doc.close()
    return p




def parse_scan_shot(out, items):  # returns (description, title id or None)
    """Split the model's plain-text answer: DESCRIPTION <prose, may mention items by id>  TITLE <id of the title>.
    Ids in the description are replaced by their text. (The reading order of the text is NOT taken from the model.)"""
    by_id = {it["id"]: it["text"] for it in items}
    desc, title = out, None
    t = re.search(r"(?im)^\W*title\W*$", out)
    if t:
        tid = re.search(r"\b([TAO]\d+)\b", out[t.end():])
        if tid and tid.group(1) in by_id:
            title = tid.group(1)
        desc = out[:t.start()]
    desc = re.sub(r"(?im)^\W*description\W*", "", desc.strip(), count=1)
    desc = re.sub(r"\[?\b([TAO])(\d+)\b\]?", lambda x: f'"{by_id[x.group(1) + x.group(2)]}"'
                  if x.group(1) + x.group(2) in by_id else x.group(0), desc)
    return " ".join(desc.split()), title


def guess_title_id(items, page_height):
    """Title when the model gave none: the tallest text in the top third, if it is clearly larger than the body."""
    if not items:
        return None
    sizes = sorted(it["size"] for it in items)
    body = sizes[len(sizes) // 2]
    top = [it for it in items if it["bbox"][1] < TITLE_TOP * page_height and len(it["text"].split()) <= TITLE_WORDS
           and re.search(r"[A-Za-z]{3}", it["text"])]
    best = max(top, key=lambda it: it["size"], default=None)
    return best["id"] if best and best["size"] >= SHOT_TITLE_SIZE * body else None


def build_layout(d, title_id=None):
    """The slide's text as groups of lines in reading order, from the OCR boxes alone: one group per block of
    order_lines(); the title (if any) is left out because it goes into the heading. Returns (layout, title text)."""
    items = slide_items(d)
    if not items:
        return None, None
    ids = {it["id"] for it in items}
    if title_id not in ids:
        title_id = guess_title_id(items, d["height"])
    groups, title = {}, None
    for it in items:
        text = it["text"].replace(" / ", " ")
        if it["id"] == title_id:
            title = text.strip()
        else:
            groups.setdefault(it["block"], []).append(text)
    return [g for _, g in sorted(groups.items())] or None, title


SHOT_TITLE_SIZE = 1.05  # screenshots: a title is at least this much taller than the typical OCR line (box heights are noisy)

SCAN_RULES = (
    "This is a screenshot of a presentation slide: the whole page is one picture, with no real text in it. Below is "
    "every piece of text a program (OCR) found in it, each with an ID (O1, O2, ...), its position (x and y, as a "
    "percentage of the slide from the top-left) and its height. The OCR can misread characters, split or merge "
    "lines, and pick up noise from diagrams or photos, so trust the picture over the text where they disagree. "
    "The IDs are already in reading order and the text is shown to the reader as it is, so do not retype or "
    "summarise it.")


def full_scan_shot(llm, d, src, outdir, prev, nxt):
    """Whole-slide pass: the model sees the slide picture and every OCR line as an id'd item and answers in plain
    text with a description and the id of the title. Reading order is decided in code (order_lines), not here."""
    items = slide_items(d)
    prompt = (
        SCAN_RULES + "\n\n"
        "Answer in plain text (no JSON, no markdown) in exactly this format:\n"
        "DESCRIPTION\n"
        f"What the slide shows that the text does NOT already say, up to about {FULL_DESC_BYTES // 250} sentences. "
        "Be specific: for a chart give the axes and how each series compares (what is highest, lowest, where lines "
        "cross); for a diagram name its parts, how they connect and which way arrows point; for a photo or "
        "screenshot say what it shows. If the slide is only text, one or two sentences on what kind of slide it is. "
        "You may point at a text item by its ID (for example 'the curve labelled O14') instead of retyping it. " +
        BASE_RULES + "\n"
        "TITLE\n"
        "The ID of the text that is the slide's title (usually the first or largest text at the top; it may be "
        "several lines), or none.\n\n"
        "Text items:\n" + ("\n".join(item_line(d, it) for it in items) or "(no text found)") + "\n\n" +
        neighbour_block(d, prev, nxt)
    )
    img = slide_picture(src, d, outdir)
    out = llm.generate(prompt, [img.read_bytes()], None, f"{d['page']:02d}_scan", FULL_DESC_BYTES + 400)
    desc, title_id = parse_scan_shot(out, items)
    d["slide"] = {"description": shorten(desc, FULL_DESC_BYTES), "title_id": title_id}


def describe_page_shot(llm, d, src, outdir, prev, nxt):
    n = len(real_images(d))
    if n == 0:
        log(f"== slide {d['page']}: skipped (no image on the page)")
        return
    log(f"== slide {d['page']}: whole-slide scan")
    full_scan_shot(llm, d, src, outdir, prev, nxt)



def describe_page(llm, d, src, outdir, prev, nxt, full_all):
    if SCREENSHOTS:
        return describe_page_shot(llm, d, src, outdir, prev, nxt)
    real = real_images(d)
    n = len(real)
    frag = fragmented(native_context(d))
    drawn = d["connectors"] >= MIN_CONNECTORS  # a diagram drawn with lines / boxes
    notes = any(a["text"] for a in d["annotations"])  # the reader's own notes: where they sit matters
    diagram = drawn or notes or (full_all and n >= 1)  # --full-scan also covers every slide with an image
    if n == 0 and not (frag or diagram):
        log(f"== slide {d['page']}: skipped (no images, nothing to scan)")
        return
    if n > MAX_IMAGES or n == 0 or (n == 1 and is_small(d, real[0])):
        log(f"== slide {d['page']}: {n} image(s), {d['connectors']} lines/boxes -> whole-slide scan")
        full_scan(llm, d, src, outdir, prev, nxt)
        return
    log(f"== slide {d['page']}: {n} image(s) -> {n} image call(s)" + (" + whole-slide scan" if n > 1 or diagram or frag else ""))
    for im in real:
        describe_image(llm, d, im, prev, nxt)
    if n > 1 or diagram or frag:
        try:
            full_scan(llm, d, src, outdir, prev, nxt)
        except Exception as e:  # not fatal: the slide keeps its image descriptions
            log(f"  !! whole-slide scan failed: {e}")


# --------------------------------------------------------------------------- step 3: outputs
def add_text_layer(src, dst, pages):
    """Insert invisible (render mode 3) text at each new OCR line so it can be selected/searched."""
    doc = fitz.open(src)
    n = 0
    for d in pages:
        page = doc[d["page"] - 1]
        if page.rotation:
            log(f"text layer: page {d['page']} is rotated, skipping")
            continue
        # Firefox-added text boxes live only in the annotation, which PDF viewers don't search: add the same text
        # as invisible page text at the exact line positions
        for a in d["annotations"]:
            if a["type"] != "FreeText" or not a["text"]:
                continue
            na = norm(a["text"])
            rows = [(l["bbox"], l["text"]) for b in d["text"] for l in b["lines"]
                    if overlap_frac(l["bbox"], a["bbox"]) > 0.8 and norm(l["text"]) in na]
            if not rows:  # fall back to spreading the annotation's lines evenly over its box
                ls = [t for t in a["text"].splitlines() if t.strip()]
                x0, y0, x1, y1 = a["bbox"]
                step = (y1 - y0) / max(len(ls), 1)
                rows = [([x0, y0 + i * step, x1, y0 + (i + 1) * step], t) for i, t in enumerate(ls)]
            for (x0, y0, x1, y1), t in rows:
                t = t.encode("latin-1", "replace").decode("latin-1")
                w, h = x1 - x0, y1 - y0
                base = fitz.get_text_length(t, fontname="helv", fontsize=10)
                if base <= 0 or w <= 0:
                    continue
                fs = max(2.0, min(10 * w / base, h * 1.3))
                page.insert_text((x0, y1 - 0.2 * h), t, fontname="helv", fontsize=fs, render_mode=3)
                n += 1
        for im in d["images"]:
            for l in im["ocr"]:
                if not l.get("in_layer"):
                    continue
                x0, y0, x1, y1 = l["bbox"]
                w, h = x1 - x0, y1 - y0
                try:
                    if l.get("poly"):  # angled text: place along the detected baseline
                        tl, tr, _, bl = [fitz.Point(*q) for q in l["poly"]]
                        w, h = abs(tr - tl), abs(bl - tl)
                        base = fitz.get_text_length(l["text"], fontname="helv", fontsize=10)
                        if base <= 0 or w <= 0:
                            continue
                        fs = max(2.0, min(10 * w / base, h * 1.3))
                        p0 = bl + (tl - bl) * 0.2
                        page.insert_text(p0, l["text"], fontname="helv", fontsize=fs, render_mode=3,
                                         morph=(p0, fitz.Matrix(-l["angle"])))
                        n += 1
                        continue
                    base = fitz.get_text_length(l["text"], fontname="helv", fontsize=10)
                    if base <= 0 or w <= 0:
                        continue
                    fs = max(2.0, min(10 * w / base, h * 1.3))  # fit width so selection boxes line up
                    page.insert_text((x0, y1 - 0.2 * h), l["text"], fontname="helv", fontsize=fs, render_mode=3)
                    n += 1
                except Exception as e:
                    log(f"text layer: skipped {l['text']!r}: {e}")
    doc.save(dst, deflate=True)
    log(f"text layer: inserted {n} invisible text line(s)")


def figure_index(pdf):
    """[(struct element, page_index, {(page_index, image_objnum), ...})] for every /Figure, in tree order.
    None if the PDF is untagged."""
    root = pdf.Root.get("/StructTreeRoot")
    if root is None:
        return None
    page_ids = [p.objgen for p in pdf.pages]

    mcid_xref = {}  # (page_index, mcid) -> image object number
    for pi, page in enumerate(pdf.pages):
        res = page.get("/Resources", {})
        xobjs, props = res.get("/XObject", {}), res.get("/Properties", {})
        stack = []
        for operands, op in pikepdf.parse_content_stream(page):
            o = str(op)
            if o in ("BDC", "BMC"):
                mcid = None
                if o == "BDC" and len(operands) == 2:
                    pl = operands[1]
                    if isinstance(pl, pikepdf.Name):
                        pl = props.get(str(pl))
                    if isinstance(pl, pikepdf.Dictionary) and "/MCID" in pl:
                        mcid = int(pl["/MCID"])
                stack.append(mcid)
            elif o == "EMC":
                if stack:
                    stack.pop()
            elif o == "Do":
                xo = xobjs.get(str(operands[0]))
                if xo is not None and xo.get("/Subtype") == "/Image":
                    cur = next((m for m in reversed(stack) if m is not None), None)
                    if cur is not None:
                        mcid_xref[(pi, cur)] = xo.objgen[0]

    figs, seen = [], set()

    def mcids_of(k, pg):
        if isinstance(k, int):
            yield pg, k
        elif isinstance(k, pikepdf.Array):
            for x in k:
                yield from mcids_of(x, pg)
        elif isinstance(k, pikepdf.Dictionary) and "/MCID" in k:
            p = k.get("/Pg")
            yield (page_ids.index(p.objgen) if p is not None and p.objgen in page_ids else pg), int(k["/MCID"])

    def visit(el, pg):
        if isinstance(el, pikepdf.Array):
            for x in el:
                visit(x, pg)
            return
        if not isinstance(el, pikepdf.Dictionary):
            return
        if el.objgen != (0, 0):
            if el.objgen in seen:
                return
            seen.add(el.objgen)
        p = el.get("/Pg")
        if p is not None and p.objgen in page_ids:
            pg = page_ids.index(p.objgen)
        if el.get("/S") == "/Figure":
            keys = set()
            for pgi, mcid in mcids_of(el.get("/K"), pg):
                if (pgi, mcid) in mcid_xref:
                    keys.add((pgi, mcid_xref[(pgi, mcid)]))
            figs.append((el, pg, keys))
        if "/K" in el:
            visit(el["/K"], pg)

    visit(root.get("/K"), None)
    return figs


def _dhash(doc, xref):
    """64-bit difference hash of an embedded image, so one logo at two resolutions still matches."""
    import cv2
    import numpy as np

    pix = fitz.Pixmap(doc, xref)
    if pix.colorspace is None or pix.colorspace.n != 3 or pix.alpha:
        pix = fitz.Pixmap(fitz.csRGB, pix)
    arr = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[..., :3].mean(axis=2)
    g = cv2.resize(arr.astype(np.float32), (9, 8), interpolation=cv2.INTER_AREA)
    return (g[:, 1:] > g[:, :-1]).flatten()


def find_repeated_logos(doc, min_pt):
    """(page index, xref) of every small corner image that recurs at the same spot on LOGO_REPEATS+ pages of the
    document (a logo), plus corner images elsewhere that are the same picture at another size (a title-slide logo)."""
    cand = {}  # xref -> [(page index, rounded bbox)]
    for pi, page in enumerate(doc):
        pw, ph = page.rect.width, page.rect.height
        for info in page.get_image_info(xrefs=True):
            r = fitz.Rect(info["bbox"]) & page.rect
            xref = info.get("xref", 0)
            if not xref or r.width < min_pt or r.height < min_pt or r.width * r.height > LOGO_AREA * pw * ph:
                continue
            cx, cy = (r.x0 + r.x1) / 2 / pw, (r.y0 + r.y1) / 2 / ph
            if min(cx, 1 - cx) <= LOGO_CORNER and min(cy, 1 - cy) <= LOGO_CORNER:
                cand.setdefault(xref, []).append((pi, tuple(round(v / 4) for v in r)))
    found, logos = set(), []
    for xref, lst in cand.items():
        spots = {}
        for pi, box in lst:
            spots.setdefault(box, set()).add(pi)
        for pgs in spots.values():
            if len(pgs) >= LOGO_REPEATS:
                found |= {(pi, xref) for pi in pgs}
                logos.append(xref)
    if logos:
        try:
            ref = [_dhash(doc, x) for x in logos]
            for xref, lst in cand.items():
                if xref not in logos and any(int((_dhash(doc, xref) != h).sum()) <= LOGO_HASH_BITS for h in ref):
                    found |= {(pi, xref) for pi, _ in lst}
        except Exception as e:  # the exact-repeat result is still good
            log(f"logo matching across sizes skipped: {e}")
    return found


def classify_images(src, pages, skip_decorative, repeated=frozenset()):
    """In a tagged PDF, images that are not inside a /Figure (box fills, backgrounds) are decorative.
    Only applied on pages that have /Figure tags at all. Renumbers: real images I1.., decorative D1.."""
    pdf = pikepdf.open(src)
    figs = figure_index(pdf)
    pdf.close()
    per_page, keys = {}, set()
    for _, pg, k in figs or []:
        per_page[pg] = per_page.get(pg, 0) + 1
        keys |= k
    for d in pages:
        pi = d["page"] - 1
        i = j = 0
        for im in d["images"]:
            embedded = im["source"] == "embedded image"  # inline images (xref 0) can't be tagged -> decorative
            im["decorative"] = (skip_decorative and bool(per_page.get(pi) and embedded and (pi, im["xref"]) not in keys)) \
                or (embedded and (pi, im["xref"]) in repeated)
            if im["decorative"]:
                j += 1
                im["id"] = f"D{j}"
                im["vision"] = {"description": ""}
            else:
                i += 1
                im["id"] = f"I{i}"
        if j:
            log(f"page {d['page']}: {j} image(s) not tagged as a figure -> treated as decorative (logo or untagged figure)")


def add_alt_text(src, dst, pages):
    """Write /Alt on /Figure tags: image descriptions on the figure holding that image; for pages with a
    whole-slide description but no matched image (vector diagrams), the description goes on the page's first /Figure."""
    pdf = pikepdf.open(src)
    figs = figure_index(pdf)
    if figs is None:
        log("alt text: no /StructTreeRoot (untagged PDF) - skipping")
        pdf.save(dst)
        return
    alts = {(d["page"] - 1, im["xref"]): im["vision"]["description"]
            for d in pages for im in d["images"] if im["xref"] and im["vision"].get("description")}
    slide_alt = {d["page"] - 1: d["slide"]["description"] for d in pages if d.get("slide", {}).get("description")}
    processed = {d["page"] - 1 for d in pages}

    done, unmatched_by_page, matched_pages = 0, {}, set()
    for el, pg, keys in figs:
        if pg not in processed:
            continue
        hit = next((alts[k] for k in keys if k in alts), None)
        if hit:
            el["/Alt"] = pikepdf.String(hit)
            done += 1
            matched_pages.add(pg)
        else:
            unmatched_by_page.setdefault(pg, []).append(el)
    slide_level = 0
    for pg, els in unmatched_by_page.items():
        if pg in slide_alt and pg not in matched_pages:
            els[0]["/Alt"] = pikepdf.String(slide_alt[pg])
            slide_level += 1
    left = sum(len(v) for v in unmatched_by_page.values()) - slide_level
    pdf.save(dst)
    log(f"alt text: {done} figure(s) got their image's description; {slide_level} page(s) got the whole-slide "
        f"description on their first figure; {left} other /Figure tag(s) on the processed pages left as they were")


def write_report(pages, path, pdfname, model):
    L = [f"# {pdfname}", f"_Vision model: {model or 'none (--no-llm)'}_", ""]
    for d in pages:
        title = d.get("slide", {}).get("title")
        L += [f"## Slide {d['page']} - {title}" if title else f"## Slide {d['page']}", ""]
        if d.get("slide", {}).get("description"):
            L += ["### Slide description", "", d["slide"]["description"], ""]

        described = [im for im in real_images(d) if im["vision"].get("description")]
        # added text boxes (Firefox edits): attach to the nearest image / text block if close, else end of "Text"
        by_image, by_text, loose = {}, {}, []
        for a in d["annotations"]:
            if not a["text"] or a["duplicate_of"]:
                continue
            cands = [(gap(a["bbox"], im["bbox"])[0], "i", im["id"]) for im in described]
            cands += [(gap(a["bbox"], b["bbox"])[0], "t", b["id"]) for b in d["text"]]
            best = min(cands, default=None)
            if best and best[0] <= NEAR_PT:
                (by_image if best[1] == "i" else by_text).setdefault(best[2], []).append(a["text"])
            else:
                loose.append(a["text"])
        flat = lambda t: t.replace("\n", " / ")
        if d.get("layout"):
            by_image = {}  # added text boxes are items of the scan already

        if described:
            L += ["### Images", ""]
            for im in described:
                L += [f"- **{im['id']}:** {im['vision']['description']}"]
                new = [l["text"] for l in im["ocr"] if l["status"] == "new"]
                if new and not d.get("layout"):  # the organised text already holds it
                    L.append("  - Text in image: " + " / ".join(new))
                L += [f"  - **Added text: {flat(t)}**" for t in by_image.get(im["id"], [])]
            L.append("")

        if d.get("layout"):
            L += ["### Text", ""]
            for g in d["layout"]:
                L += [f"- {line}" for line in g] + [""]
            loose = []  # added text boxes are items of the scan already
        else:
            L += ["### Text", ""]
            for b in d["text"]:
                if b["id"] == d.get("slide", {}).get("title_id"):
                    continue  # the title is in the heading
                L.append(f"- {flat(b['text'])}")
                L += [f"  - **Added text: {flat(t)}**" for t in by_text.get(b["id"], [])]
        L += [f"- **Added text: {flat(t)}**" for t in loose]
        if not d["text"] and not loose and not d.get("layout"):
            L.append("- (none)")
        L.append("")
    path.write_text("\n".join(L))


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf", nargs="+", help="one or more PDFs; they are processed one after another")
    ap.add_argument("--vision-model", default="gemma4:12b")
    ap.add_argument("--no-llm", action="store_true", help="OCR + text layer only; no model calls")
    ap.add_argument("--pages", help="e.g. 8 or 1-4,7 (1-based); applies to every PDF given")
    ap.add_argument("--outdir", help="output folder (single PDF only; default <name>_out_<model>)")
    ap.add_argument("--min-image-pt", type=float, default=40, help="ignore images smaller than this (PDF points)")
    ap.add_argument("--ocr-min-score", type=float, default=0.7, help="drop OCR lines below this confidence")
    ap.add_argument("--full-scan", action="store_true",
                    help="also run the whole-slide scan on every slide that has an image (diagrams drawn with arrows and "
                         "fragmented-text slides are scanned anyway; plain text-only slides never are)")
    ap.add_argument("--screenshots", action="store_true",
                    help="every page is a screenshot of a slide (see images_to_pdf.py): all text comes from OCR, one whole-slide "
                         "scan per slide with a screenshot prompt, reading order decided in code")
    ap.add_argument("--skip-decorative", action="store_true",
                    help="in a tagged PDF, ignore images that are not /Figure-tagged (watermarks, backgrounds)")
    ap.add_argument("--keep-repeated", action="store_true",
                    help="do not drop logos and footer text that repeat on many slides (default: they are left out)")
    ap.add_argument("--ocr-angles", default="45,-45,90,-90",
                    help="extra OCR passes on images rotated by these degrees (angled/vertical text); 'none' to disable")
    ap.add_argument("--no-text-layer", action="store_true")
    ap.add_argument("--no-alt", action="store_true")
    ap.add_argument("--force", action="store_true", help="ignore cached model outputs")
    a = ap.parse_args()
    global SCREENSHOTS
    SCREENSHOTS = a.screenshots

    global OCR_ANGLES
    OCR_ANGLES = [] if a.ocr_angles.strip().lower() == "none" else [float(x) for x in a.ocr_angles.split(",")]
    if a.outdir and len(a.pdf) > 1:
        sys.exit("--outdir only works with a single PDF (each PDF gets its own <name>_out_<model> folder otherwise)")
    results = {}
    for n, name in enumerate(a.pdf, 1):
        src = Path(name)
        log(f"=== PDF {n} of {len(a.pdf)}: {src.name} ===")
        if not src.is_file():
            log(f"  !! {src} not found; skipping it")
            results[src.name] = "not found"
            continue
        try:
            results[src.name] = process(a, src)
        except Exception as e:
            log(f"  !! {src.name} failed ({e}); continuing with the next PDF")
            results[src.name] = "failed"
        if results[src.name] == "interrupted":
            log("queue stopped; remaining PDFs were not started")
            for rest in a.pdf[n:]:
                results[Path(rest).name] = "not started"
            break
    if len(a.pdf) > 1:
        log("queue summary:")
        for k, v in results.items():
            log(f"  {v:>24}  {k}")


def process(a, src):
    """Run the whole pipeline on one PDF; returns its final status."""
    slug = "ocr-only" if a.no_llm else re.sub(r"[^A-Za-z0-9.]+", "-", a.vision_model).strip("-")
    outdir = Path(a.outdir or f"{src.stem}_out_{slug}")
    (outdir / "raw").mkdir(parents=True, exist_ok=True)

    lock = open(outdir / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("  !! another run is using this output dir (and its model); skipping this PDF")
        return "skipped (in use)"

    stamp = datetime.now()
    progress = outdir / f"progress_{stamp:%Y%m%d-%H%M%S}.txt"
    stem = src.stem
    model = None if a.no_llm else a.vision_model

    doc = fitz.open(src)
    want = parse_pages(a.pages, len(doc))
    need = sorted({q for p_ in want for q in (p_ - 1, p_, p_ + 1) if 0 <= q < len(doc)})  # + neighbours (context)
    footers = set() if a.keep_repeated else find_repeated_footers(doc)
    if footers:
        log(f"repeated footer text found ({len(footers)} line type(s)); left out of the report")
    allp = extract(doc, need, outdir, a.min_image_pt, footers)
    repeated = set() if a.keep_repeated else find_repeated_logos(doc, a.min_image_pt)
    if repeated:
        log(f"repeated logo(s) found: {len({x for _, x in repeated})} image(s) on {len({pi for pi, _ in repeated})} page(s)")
    classify_images(src, allp, a.skip_decorative, repeated)
    by_page = {d["page"]: d for d in allp}
    pages = [by_page[p_ + 1] for p_ in want]
    done, failed = [], []
    try:  # slides finished by an earlier run in this folder: kept in the outputs until this run redoes them
        prior = {d["page"]: d for d in json.loads((outdir / f"{stem}.json").read_text())}
    except Exception:
        prior = {}

    def all_slides():
        mine = {d["page"]: d for d in done}
        return [mine.get(k) or prior[k] for k in sorted(set(mine) | set(prior))]

    def ocr_once(d):
        if d and not d.get("ocr_done"):
            run_ocr([d], a.ocr_min_score)
            d["ocr_done"] = True

    def checkpoint(status):
        """Rewrite every output from the slides completed so far. Each file is written to a temp name and
        renamed into place, so the outputs are always whole files, even if the run is killed mid-write."""
        if not done:
            return
        slides = all_slides()
        tmp = outdir / "_tmp"
        tmp.mkdir(exist_ok=True)
        (tmp / "d.json").write_text(json.dumps(slides, indent=2))
        os.replace(tmp / "d.json", outdir / f"{stem}.json")
        write_report(slides, tmp / "d.md", src.name, model)
        os.replace(tmp / "d.md", outdir / f"{stem}.description.md")
        cur = src
        if not a.no_text_layer:
            add_text_layer(cur, tmp / "layer.pdf", slides)
            cur = tmp / "layer.pdf"
        if not a.no_alt and not a.no_llm:
            add_alt_text(cur, tmp / "final.pdf", slides)
            cur = tmp / "final.pdf"
        if cur == src:
            (tmp / "final.pdf").write_bytes(src.read_bytes())
            cur = tmp / "final.pdf"
        os.replace(cur, outdir / f"{stem}_scanned.pdf")
        (tmp / "layer.pdf").unlink(missing_ok=True)
        write_progress(status)

    def write_progress(status):
        nums = [d["page"] for d in done]
        tmp = progress.with_suffix(".tmp")
        tmp.write_text(f"run started: {stamp:%Y-%m-%d %H:%M:%S}\nstatus: {status}\n"
                       f"updated: {datetime.now():%Y-%m-%d %H:%M:%S}\n"
                       f"slides completed this run ({len(nums)} of {len(pages)} requested): {nums}\n"
                       + (f"slides kept from an earlier run (not redone yet): "
                          f"{sorted(set(prior) - set(nums))}\n" if prior else "")
                       + (f"slides FAILED (re-run to retry them): {failed}\n" if failed else ""))
        os.replace(tmp, progress)

    write_progress("running")
    old_sigint = signal.getsignal(signal.SIGINT)
    status = "failed"
    llm = None
    try:
        if not a.no_llm:
            check_model(a.vision_model)
            unload_all()  # guarantee a single model resident at a time
            llm = LLM(a.vision_model, outdir / "cache.json", outdir / "raw", a.force)
        for d in pages:
            prev, nxt = by_page.get(d["page"] - 1), by_page.get(d["page"] + 1)
            ocr_once(d)
            if llm:
                ocr_once(prev)  # neighbours' OCR text is part of the context
                ocr_once(nxt)
                try:
                    describe_page(llm, d, src, outdir, prev, nxt, a.full_scan)
                except Exception as e:
                    log(f"  !! slide {d['page']} failed ({e}); skipping it, continuing with the next slide")
                    failed.append(d["page"])
                    continue
            if SCREENSHOTS:  # reading order + title from the OCR boxes, in code
                d["layout"], title = build_layout(d, (d.get("slide") or {}).get("title_id"))
                if title:
                    d["slide"] = dict(d.get("slide") or {}, title=shorten(title, 90))
            elif not d.get("layout"):  # not scanned: the model gave no title, so guess one from the text
                tb = guess_title(d)
                if tb:
                    d["slide"] = dict(d.get("slide") or {}, title=shorten(" ".join(tb["text"].split()), 90), title_id=tb["id"])
            real = real_images(d)
            done.append(d)  # only reached when the whole slide finished
            if real:
                checkpoint("running")
        status = "completed" if not failed else "completed with failures"
    except KeyboardInterrupt:
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # don't let a second Ctrl-C break the save below
        status = "interrupted"
        log("Ctrl-C: stopping; saving the slides finished so far ...")
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            if llm:
                unload_all()
        except Exception as e:
            log(f"could not unload model: {e}")
        checkpoint(status)
        write_progress(status)
        shutil.rmtree(outdir / "_tmp", ignore_errors=True)
    if done:
        log(f"{status}: {len(done)} slide(s) done this run, {len(all_slides())} in the saved outputs -> "
            f"{outdir / (stem + '_scanned.pdf')}")
    else:
        log(f"{status}: no slides finished, existing outputs left untouched")
    if status != "interrupted":
        signal.signal(signal.SIGINT, old_sigint)  # the next PDF in the queue must still react to Ctrl-C
    return status


if __name__ == "__main__":
    main()
