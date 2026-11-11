#!/usr/bin/env python3
"""Build a 16:9 slide PDF from a folder of screenshots (one image per page, filename order).

Usage:   python3 images_to_pdf.py <folder> [-o out.pdf] [--margin 4] [--width 960] [--force]

Pages are 16:9 (default 960 x 540 pt). Every image is scaled uniformly (never stretched) so that it fits inside the
page with the SAME minimum margin on every slide: the limiting side sits exactly one margin from the page edge and the
other side is centred (a square image gets wider side gaps). Small images are scaled up to fill. Images are embedded
as they are (no recompression). Files are taken in plain alphabetical order of their names (so 10 sorts before 2
unless the names are zero-padded). Needs only PyMuPDF.
"""
import argparse
import sys
from pathlib import Path

import pymupdf as fitz

EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}


def place(img_w, img_h, page_w, page_h, margin):
    """Rect (x0, y0, x1, y1) for an img_w x img_h picture: largest uniform scale inside the margins, centred."""
    s = min((page_w - 2 * margin) / img_w, (page_h - 2 * margin) / img_h)
    w, h = img_w * s, img_h * s
    x0, y0 = (page_w - w) / 2, (page_h - h) / 2
    return (x0, y0, x0 + w, y0 + h)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path)
    ap.add_argument("-o", "--output", type=Path, help="output PDF (default: <folder>.pdf next to the folder)")
    ap.add_argument("--margin", type=float, default=4.0, help="minimum margin, %% of the page height (default 4)")
    ap.add_argument("--width", type=float, default=960, help="page width in PDF points; height is width*9/16 (default 960)")
    ap.add_argument("--force", action="store_true", help="overwrite the output if it exists")
    a = ap.parse_args()

    files = sorted(p for p in a.folder.iterdir() if p.is_file() and p.suffix.lower() in EXTS)
    if not files:
        sys.exit(f"no images ({', '.join(sorted(EXTS))}) in {a.folder}")
    out = a.output or a.folder.resolve().with_suffix(".pdf")
    if out.exists() and not a.force:
        sys.exit(f"{out} exists (use --force to overwrite)")

    pw, ph = a.width, a.width * 9 / 16
    margin = ph * a.margin / 100
    doc = fitz.open()
    for f in files:
        pix = fitz.Pixmap(str(f))  # only to read the size; the original bytes are what gets embedded
        iw, ih = pix.width, pix.height
        page = doc.new_page(width=pw, height=ph)
        page.insert_image(fitz.Rect(*place(iw, ih, pw, ph, margin)), filename=str(f))
        print(f"{len(doc):3d}  {f.name}  {iw}x{ih}")
    doc.save(out, deflate=True)
    print(f"wrote {out} ({len(doc)} pages, {pw:g}x{ph:g} pt, margin {margin:.1f} pt)")


if __name__ == "__main__":
    main()
