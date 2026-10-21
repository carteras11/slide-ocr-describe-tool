#!/usr/bin/env python3
"""Second pass over a describe_pdf.py report: remove text that only repeats the slide description.

Usage:   .venv/bin/python clean_summary.py "<out dir>/<name>.description.md"
         .venv/bin/python clean_summary.py "<...>.description.md" --pages 14,23 --model gemma4:e4b

Per slide (slides without a slide description are skipped), the model sees the slide description, the image
descriptions and every text line with an id (T1, T2, ...), and answers in plain text:
    REMOVE           ids of text lines that are already (nearly verbatim) in the slide description
    SLASHES          ids (S = the slide description) whose ' / ' are just line-break markers
    TITLE            the id of the line that is the slide's title (usually T1), or none: the slide's heading
                     becomes '## Slide 30 - <title>' (otherwise it stays '## Slide 30')
    NEW DESCRIPTION  only if the slide has image descriptions that repeat part of it: the slide description
                     rewritten without what the image descriptions already say (otherwise it is left alone)
The program applies that. The first text line (the title) is never removed.

Writes, next to the input (which is never modified):
    <name>.cleaned.md            the cleaned report (always complete: cleaned slides + the untouched rest)
    <name>.cleaned.removed.txt   everything that was removed or replaced, so you can check it
It is rewritten after every slide, so Ctrl-C is safe. Model answers are cached, so re-running resumes quickly.
"""

import argparse
import os
import re
import signal
from pathlib import Path

from describe_pdf import LLM, check_model, log, parse_pages, unload_all

SLASH_RE = re.compile(r"\s+/\s+")
ID_RE = re.compile(r"\b(S|T\d+)\b", re.I)


def split_report(text):
    """-> (header lines, [(slide number, [lines of that slide's section])]); joining them with "\\n" gives the file back"""
    lines = text.split("\n")
    starts = [i for i, l in enumerate(lines) if re.match(r"^## Slide \d+\b", l)]
    header = lines[: starts[0]] if starts else lines
    slides = []
    for k, st in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else len(lines)
        slides.append((int(lines[st].split()[2]), lines[st:end]))
    return header, slides


def parse_slide(lines):
    """-> dict: desc (line indexes of the slide description), images ([image description texts]),
    text ({id: (line index, text)} for every bullet line of the Text section, in order)"""
    sec, desc, images, text = None, [], [], {}
    for i, line in enumerate(lines):
        if line.startswith("### "):
            sec = line[4:].strip()
            continue
        if not line.strip():
            continue
        if sec == "Slide description":
            desc.append(i)
        elif sec == "Images":
            m = re.match(r"^- \*\*(I\d+):\*\* (.*)$", line)
            if m:
                images.append(f"{m.group(1)}: {m.group(2)}")
        elif sec == "Text":
            m = re.match(r"^\s*- (.*)$", line)
            if m and not m.group(1).startswith("**Not placed"):
                text[f"T{len(text) + 1}"] = (i, m.group(1))
    return {"desc": desc, "images": images, "text": text}


def build_prompt(desc, images, text):
    return (
        "Below is the text extracted from one presentation slide: a slide description, descriptions of its images "
        "(if any), and the text lines that are on the slide, each with an id. The same information is often "
        "repeated. Line breaks inside wrapped text were marked with ' / '.\n\n"
        f"SLIDE DESCRIPTION [S]:\n{desc}\n\n"
        + ("IMAGE DESCRIPTIONS:\n" + "\n".join(images) + "\n\n" if images else "")
        + "TEXT LINES:\n" + "\n".join(f"[{k}] {t}" for k, (_, t) in text.items()) + "\n\n"
        "Answer in plain text (no JSON, no markdown) in exactly this format:\n"
        "REMOVE\n"
        "the ids of text lines that are already in the slide description, nearly word for word (for example the "
        "description quotes the line, or lists it). Keep any line that has something the description does not "
        "say. Never remove the first line [T1]. Write 'none' if there are none.\n"
        "SLASHES\n"
        "the ids (S for the slide description) whose ' / ' only mark line breaks inside wrapped text and should "
        "become a space. Leave out lines where the slash is really part of the text (for example 'ASIC / CPU "
        "path'). Write 'none' if there are none.\n"
        "TITLE\n"
        "the id of the line that is the title of the slide (usually [T1]). Write 'none' if no line is a good title "
        "(for example the first line is a page number, a stray label or a long sentence).\n"
        + ("NEW DESCRIPTION\n"
           "ONLY if the image descriptions repeat part of the slide description: the slide description rewritten "
           "without what the image descriptions already say, keeping everything else in the same wording and "
           "removing the line-break ' / ' markers. If they do not repeat anything, write 'none' and the slide "
           "description will be left as it is.\n" if images else ""))


def parse_answer(out):
    """-> (ids to remove, ids to de-slash, title id or None, new description or None)"""
    pos = {}
    for key, pat in (("remove", r"remove"), ("slashes", r"slashes?"), ("title", r"title"), ("desc", r"new\s+description")):
        m = re.search(rf"(?im)^\W*{pat}\b\W*", out)
        if m:
            pos[key] = m
    parts = {}
    order = sorted(pos.items(), key=lambda kv: kv[1].start())
    for k, (key, m) in enumerate(order):
        end = order[k + 1][1].start() if k + 1 < len(order) else len(out)
        parts[key] = out[m.end():end].strip()
    ids = lambda s: {x.upper() for x in ID_RE.findall(s)}
    new = parts.get("desc", "").strip().strip('"')
    title = [x for x in ids(parts.get("title", "")) if x != "S"]
    return (ids(parts.get("remove", "")), ids(parts.get("slashes", "")), title[0] if title else None,
            (new if new.lower() != "none" else "") or None)


def rewrite_ok(old, new):
    """A rewritten description must be shorter than the old one and made of the old one's words (no new content)."""
    ow, nw = re.findall(r"\w+", old.lower()), re.findall(r"\w+", new.lower())
    return 0 < len(nw) < len(ow) and sum(w in set(ow) for w in nw) / len(nw) >= 0.85


def clean_slide(llm, num, lines):
    """-> (new lines, removed [str]) or None if the slide is skipped."""
    info = parse_slide(lines)
    if not info["desc"]:
        return None
    desc = " ".join(lines[i].strip() for i in info["desc"])
    out = llm.generate(build_prompt(desc, info["images"], info["text"]), (), None, f"{num:03d}_clean",
                       len(desc.encode()) + 500)
    rm, slashes, title_id, new_desc = parse_answer(out)
    rm.discard("T1")  # the title stays
    rm &= set(info["text"])

    new, removed = list(lines), []
    deslash = lambda t: SLASH_RE.sub(" ", t)
    for k, (i, t) in info["text"].items():
        if k in rm:
            new[i] = None
            removed.append(f"{k}: {t}")
        elif k in slashes and SLASH_RE.search(t):
            new[i] = lines[i].replace(t, deslash(t))
    if info["images"] and new_desc and rewrite_ok(desc, new_desc):
        removed.append(f"S (replaced): {desc}")
        final = new_desc
    else:
        final = deslash(desc) if "S" in slashes else desc
    first, *rest = info["desc"]
    new[first] = final
    for i in rest:
        new[i] = None
    if title_id in info["text"]:  # '## Slide 30' -> '## Slide 30 - <title>'
        title = " ".join(deslash(info["text"][title_id][1]).split())
        if title:
            new[0] = f"## Slide {num} - {title[:90]}" + ("..." if len(title) > 90 else "")
    return [l for l in new if l is not None], removed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("report", help="the .description.md written by describe_pdf.py")
    ap.add_argument("--model", default="gemma4:e4b")
    ap.add_argument("--pages", help="only these slides, e.g. 14,23 or 10-20 (the others are copied unchanged)")
    ap.add_argument("--force", action="store_true", help="ignore cached model answers")
    a = ap.parse_args()

    src = Path(a.report)
    stem = re.sub(r"\.description$", "", src.stem)
    dst = src.with_name(f"{stem}.cleaned.md")
    removed_log = src.with_name(f"{stem}.cleaned.removed.txt")
    header, slides = split_report(src.read_text())
    todo = None
    if a.pages:
        todo = {p + 1 for p in parse_pages(a.pages, max(n for n, _ in slides) + 1)}

    check_model(a.model)
    unload_all()
    rawdir = src.with_name(f"{stem}.cleaned.raw")
    rawdir.mkdir(exist_ok=True)
    llm = LLM(a.model, src.with_name(f"{stem}.cleaned.cache.json"), rawdir, a.force)

    result = {n: ls for n, ls in slides}
    removed = {}

    def save():
        tmp = dst.with_suffix(".tmp")
        tmp.write_text("\n".join(header + [l for n, _ in slides for l in result[n]]))
        os.replace(tmp, dst)
        tmp = removed_log.with_suffix(".tmp")
        tmp.write_text("\n\n".join(f"slide {n}:\n  " + "\n  ".join(r) for n, r in removed.items() if r) + "\n")
        os.replace(tmp, removed_log)

    n_changed = 0
    try:
        for n, ls in slides:
            if todo is not None and n not in todo:
                continue
            try:
                res = clean_slide(llm, n, ls)
            except Exception as e:
                log(f"  !! slide {n} failed ({e}); left unchanged")
                continue
            if res is None:
                log(f"slide {n}: no slide description, skipped")
                continue
            new, gone = res
            result[n], removed[n] = new, gone
            changed = new != ls
            n_changed += changed
            log(f"slide {n}: {len(gone)} piece(s) removed" + ("" if changed else " (no change)"))
            if changed:
                save()
    except KeyboardInterrupt:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        log("Ctrl-C: saving what is done so far ...")
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            unload_all()
        except Exception as e:
            log(f"could not unload model: {e}")
        save()
        signal.signal(signal.SIGINT, signal.SIG_DFL)
    log(f"done: {n_changed} slide(s) changed")
    log(f"cleaned report: {dst}")
    log(f"what was removed or replaced: {removed_log}")


if __name__ == "__main__":
    main()
