# document-ocr

Make a slide-style PDF **searchable and accessible**, entirely locally:

- text that lives inside images becomes selectable/searchable (invisible OCR text layer),
- every figure gets a written description (PDF alt text), including arrows and what points to what,
- a Markdown report lists everything found, with bounding boxes.

The original PDF is never modified. Results go in a new `<name>_scanned.pdf`.

## Install

Requirements: Linux/macOS, Python 3.10+, [Ollama](https://ollama.com) running locally, ~10 GB free RAM for the vision model.

```bash
# 1. Vision model (about 7.6 GB). Any Ollama vision model works, gemma4:12b gave the best results here.
ollama pull gemma4:12b

# 2. Python packages (global, no venv)
sudo apt install -y git python3-pip python3-requests python3-pil python3-numpy python3-opencv
pip install --user --break-system-packages pymupdf pikepdf rapidocr onnxruntime
```

| Package | Used for |
|---|---|
| `pymupdf` | reading text/annotations/images with positions, rendering, inserting the invisible text layer |
| `pikepdf` | reading the PDF's tag tree and writing `/Alt` text onto figures |
| `rapidocr` + `onnxruntime` | fast CPU OCR of image contents (about 1-3 s per image) |
| `requests` | talking to Ollama's local API |

No GPU or CUDA is needed. (The DeepSeek-OCR / vLLM / CUDA instructions found online are for NVIDIA GPUs and are not used.)

## Making a PDF from screenshots (`images_to_pdf.py`)

```bash
python3 images_to_pdf.py shots/ -o deck.pdf        # shots/ = folder of png/jpg/webp/... files
```

One image per page, in plain alphabetical filename order (so `10.png` sorts before `2.png`; zero-pad the names, or use timestamps as screenshot tools do). Pages are 16:9 (960 x 540 pt). Each image is scaled up or down, without stretching, to fit with the same minimum margin on every slide (`--margin`, percent of page height, default 4): the limiting side sits one margin from the edge and the other side is centred. Images are embedded as they are. Other options: `--width` (page width in points), `--force` (overwrite). Needs only `pymupdf`.

## Usage

```bash
# one slide, to try it out
python3 describe_pdf.py "deck.pdf" --pages 8

# a range / list of slides
python3 describe_pdf.py "deck.pdf" --pages 8-12,27

# the whole deck
python3 describe_pdf.py "deck.pdf" --vision-model gemma4:12b

# OCR + text layer only, no model calls (fast; good for checking the OCR step)
python3 describe_pdf.py "deck.pdf" --no-llm
```

```bash
# several PDFs queued in one command (done one after another; each gets its own <name>_out_<model> folder)
python3 describe_pdf.py "a.pdf" "b.pdf" "c.pdf" --skip-decorative
```

With several PDFs, `--pages` applies to all of them and `--outdir` is not allowed. A missing file or a PDF that fails is skipped and the queue goes on; Ctrl-C saves the current PDF and stops the queue. A summary of each PDF's status is printed at the end.

For long runs: `nohup python3 describe_pdf.py "deck.pdf" > run.log 2>&1 &` then `tail -f run.log`.
Model answers are cached, so if a run is interrupted, re-running the same command resumes where it stopped.

### Options

| Option | Default | Meaning |
|---|---|---|
| `--pages` | all | 1-based, e.g. `8`, `1-4,7` |
| `--vision-model` | `gemma4:12b` | any Ollama vision model |
| `--no-llm` | off | OCR + text layer only |
| `--keep-repeated` | off | keep repeated logos and footer text (see below) |
| `--screenshots` | off | every page is a screenshot of a slide: one whole-slide scan per slide, OCR text ordered in code (see [Screenshots mode](#screenshots-mode---screenshots)) |
| `--ocr-min-score` | 0.7 | OCR lines below this confidence are dropped |
| `--min-image-pt` | 40 | ignore images smaller than this (PDF points) |
| `--full-scan` | off | also run the whole-slide scan on every slide that has an image (shape-drawn diagrams and fragmented-text slides are scanned anyway) |
| `--ocr-angles` | `45,-45,90,-90` | extra OCR passes on rotated copies of each image, for angled/vertical text; `none` to disable (about 5 s extra per image) |
| `--skip-decorative` | off | in a tagged PDF, ignore images that are not `/Figure`-tagged (watermarks, backgrounds). By default they are described too |
| `--no-text-layer` / `--no-alt` | off | skip that output |
| `--force` | off | ignore cached model answers |
| `--outdir` | `<pdf>_out_<model>` | output folder |

The program's structure and every option are drawn in [FLOWCHART.md](FLOWCHART.md) (Mermaid). It is kept up to date with each change to the scripts.

## Screenshots mode (`--screenshots`)

For PDFs whose pages are only a screenshot of a slide (made with `images_to_pdf.py`): no native text, no tags, so all text comes from OCR. Everything above still applies; what changes:

```bash
python3 describe_pdf.py deck.pdf --screenshots
```

1. **One whole-slide scan per slide**, always (a page with no image is skipped). No per-image calls and no routing by diagrams, notes or fragmented text.
2. **Screenshot prompt.** The model is told the page is a screenshot, that every text item is an OCR line (`O1`, `O2`...) that may be misread, split, merged or noise, that the picture wins when they disagree, and that the ids are already in reading order. It answers only `DESCRIPTION` (ids in it become text) and `TITLE` (an id). It is **not asked to order the text** (that did not work well).
3. **Reading order in code.** OCR lines are merged into blocks (lines stacked with a small gap and aligned or overlapping in x, or fragments on one row; different box heights never merge, so a title stays apart from the body; angled lines stand alone). The blocks are ordered by recursive XY-cut: split at the widest empty gutter, horizontal (bands, top to bottom) or vertical (columns, left to right), and recurse. Each block is one group in the report's text list; ids are numbered in this order. Nothing can be left out by the model, since the text list comes from the OCR. Constants `BLOCK_*` at the top of `describe_pdf.py`.
4. **Title.** The model's `TITLE` id; if it gives none (or with `--no-llm`) the tallest line in the top 30% of the page, at most 12 words and at least 5% taller than the typical line.
5. OCR runs on a larger render (`OCR_PX`, 2000 px) than the default.

### Possible improvements (found by reading the first decks' reports)

Prompt changes (small):
- **Doubled quotes in descriptions.** Ids in the description are replaced by their text, so when the model writes `the legend T3 identifies "aggressor row"` the report says `the legend "aggressor row" identifies as the "aggressor row"`. Tell the model to use an id only instead of retyping text, never next to the text itself (or only replace an id when it is not already followed by its quoted text).
- **Filler openings** ("This is a title slide...", "The slide is a technical presentation slide about..."), and slides whose description just narrates the layout ("a text block on the left, three boxes on the right"). Ask for the content and the relations between parts only, and for one sentence when the slide is only text.
- **Multi-line titles.** Only the one id the model names leaves the text list, so a title wrapped over two lines (`GPUHammer: Rowhammer` / `Attacks on GPU Memories are Practical`) leaves its second line in the text. Allow several ids in `TITLE`, or treat every line in the title's block as the title.
- Ask the model to say when an OCR line is clearly misread and what it should be (names such as "luhasz" for "Lukas" were kept as OCR returned them), without changing the text list.

Code (larger):
- Paragraphs: wrapped lines of one paragraph are separate bullets; joining the lines of a block that has no bullet marker would read better.
- Stat boxes and labels (`110/129` ... `DDR3 modules with errors`) can end up in different groups when a text block sits between them in the XY-cut; tables are read column by column.
- OCR drops some characters (a `/` between words became a space); a second OCR pass or a model-checked correction could help.

## Repeated logos and footers

A logo that repeats on the slides (the same image at the same spot in a corner, on 3 or more pages of the PDF, found from the whole document even when you only run a few pages) is treated as decorative: no description, no OCR, nothing in the report. The same picture at another size (for example a bigger copy on the title slide) is dropped too, and the whole-slide scan prompt tells the model to ignore any logo in a top corner. Text that repeats in the bottom 12% of the slides (course name, term, slide number; compared with digits ignored, on 3 or more pages) is left out of the report the same way. `--keep-repeated` turns both off.

## Output

In `<pdf-stem>_out_<model>/` (one folder per model, so runs can be compared):

| File | Contents |
|---|---|
| `<stem>_scanned.pdf` | the new PDF: invisible OCR text + `/Alt` descriptions on figures |
| `<stem>.description.md` | per-slide report: short descriptions, Firefox annotations, new OCR text |
| `<stem>.json` | all of the above with bounding boxes (PDF points, origin top-left) |
| `pages/`, `images/`, `raw/` | slide renders, image crops, raw model answers (look here if something seems off) |
| `cache.json` | cached model calls |

## How it works

1. **Read the PDF (no model).** Native text blocks and lines with bounding boxes; annotations (the text boxes added in the Firefox PDF editor are stored as `FreeText` annotations with an exact box and text); embedded images with their position on the slide. Each embedded image is rendered to a PNG crop.
2. **Decorative images (only with `--skip-decorative`).** In a tagged PDF, images that are not inside a `/Figure` tag (box fills, backgrounds, inline images) are treated as decorative and are not described.
3. **OCR each image** (also on copies rotated by `--ocr-angles`, to catch angled and vertical text) with RapidOCR, which returns text lines with boxes. A line is dropped as a duplicate if it overlaps text that is already selectable in the PDF at the same place and the words match (small OCR misreads are tolerated). Low-confidence lines are skipped. What remains is the "new" image text.
4. **Describe with the vision model** (thinking off, one request at a time, only one model resident in Ollama). By real images per slide: **1-2** a longer description per image (up to ~2000 bytes), plus a whole-slide scan when there are 2; **3+** a whole-slide scan only; a lone image under half the slide in width and height also gets the scan; **0** nothing, unless the text is fragmented (more than 5 lines of 10 characters or fewer), the slide has at least 4 drawn lines/curves/boxes (a diagram; a page-sized background box does not count), or you added notes with Firefox/PDF text boxes (where a note sits matters). `--full-scan` additionally scans every slide that has an image. Slides that are not scanned get a title from the code instead: the first text block, if it is at most 12 words, starts in the top 30% of the page and is set at least 15% larger than the body text; it goes into the heading and leaves the text list. The scan sees the slide picture (images boxed and labelled I1, I2...) and every piece of text as an id'd item: `T` PDF text, `A` a reader's note (a T item the editor duplicated as a note is tagged READER'S NOTE; notes are shown as bold "Added text"), `O` OCR line, each with position, size and unusual colour/angle (numbered flow-chart steps are joined with their labels in code first). On a text-only slide (no images, no diagram) the description is limited to two sentences, so it does not restate the text. On slides whose images were already described, the scan is given those descriptions with their positions and told not to repeat them (it may cite I1/I2). The model answers in plain text (no JSON): a `DESCRIPTION` (up to ~2500 bytes, specific about charts and diagrams; it may point at items by id) a `TITLE` (the id of the title text; it becomes the heading `## Slide N - title` and leaves the text list) and an `ORDER` section listing the ids in reading order, ids that belong together on one line and a blank line between groups. The script turns the ids back into text, so the model never retypes it, which keeps its output short and fast; any id it leaves out is listed at the end under "Not placed by the model" so you can check that no text is lost. Slides with under 100 characters of text also get the previous/next slide's text as "context only". The limits are constants at the top of `describe_pdf.py`.

5. **Write outputs.** Text boxes added in the Firefox editor exist only as annotations, which viewers don't search, so their text is also inserted as invisible page text at their exact line positions (Ctrl-F finds them). Invisible text (render mode 3) is inserted at each new OCR line's box, sized so selection boxes match the image text. `/Alt` is written onto the matching `/Figure` tags (images are matched to tags through the page's marked-content IDs). For 3+ image slides the whole-slide description goes on the page's first `/Figure` tag.

## Cleaning up a finished report (`clean_summary.py`)

Second pass over a `.description.md`. Run `python3 clean_summary.py "<out dir>/<name>.description.md" [--pages 14,23] [--model gemma4:e4b]`. Slides without a slide description are skipped. For each other slide the model sees the slide description, the image descriptions and every text line with an id (`T1`, `T2`...) and answers in plain text: `REMOVE` (ids of text lines already nearly verbatim in the slide description), `SLASHES` (ids, `S` for the description, whose ` / ` are only line breaks, to become spaces) `TITLE` (the id of the line that is the slide's title, usually `T1`, or `none`; the heading then becomes `## Slide 30 - <title>`), and, if the slide has image descriptions, `NEW DESCRIPTION` (the slide description rewritten without what the image descriptions already say; `none` leaves it alone, and a rewrite that is not shorter or adds new words is rejected). The first text line is never removed from the Text list. It writes `<name>.cleaned.md` and `<name>.cleaned.removed.txt` (everything removed or replaced, for checking) next to the input; the input is not modified. The output is rewritten after every slide, so Ctrl-C is safe.

## Failures

A failed model call is retried once; if it fails again the slide is skipped, the run continues, and the progress file lists it under `slides FAILED` (re-run the same command to retry just those, as the rest comes from the cache). A failed supplementary whole-slide scan (after per-image calls) only skips the scan.

## Interrupting (Ctrl-C) and progress

After every slide that has images, all outputs (`_scanned.pdf`, `.description.md`, `.json`) are rewritten from the slides finished so far, each via a temp file and an atomic rename, so they are never half-written. The `_scanned.pdf` is the original plus the finished slides only. Ctrl-C finishes the save, unloads the model and exits cleanly.

Each run also writes `progress_<start timestamp>.txt` in the output folder: status (`running` / `completed` / `interrupted` / `failed`) and the list of completed slides. Re-running the same command resumes quickly from the model cache. Slides finished by an earlier run in the same output folder stay in the outputs until the new run redoes them, so an interrupted re-run (or a `--pages 8` run) never shrinks a complete result; the progress file lists them under "kept from an earlier run". If a run finishes no slide, the outputs are left untouched.

## Notes and limitations

- **Speed.** On CPU only (i7-13700H, no discrete GPU) the vision model takes roughly 30 s per image call; descriptions are now short, so calls are much faster. A 57-slide deck planned about 46 model calls. OCR is a few seconds per image.
- **Model choice.** `gemma4:12b` was faster and gave better descriptions than `qwen3-vl:8b` here. Qwen3-VL returns its answer in Ollama's `thinking` field with `response` empty; the script handles that, so other models can be tried with `--vision-model`. DeepSeek-OCR added little over RapidOCR for this content and was dropped.
- **Text layer.** The inserted text is not part of the PDF's tag tree, and only Latin-1 characters are inserted (other scripts, e.g. Chinese printed on a chip photo, appear in the report only). Check selection alignment in your viewer.
- **Firefox edits** sometimes also exist as native text at the same spot; the report marks such an annotation as a duplicate of the native block.
- **Descriptions are model output** and can be wrong (especially exact numbers or small labels). Review before relying on them.
- Only text inside **embedded images** is OCR'd; text that is already real text in the PDF is used as is.
- Rotated pages are skipped for the text layer.

## Troubleshooting

- `Model '...' not found` - run `ollama pull <model>` / check `ollama list`.
- `Another run is using this output dir` - a previous run is still going (or use a different `--outdir`).
- Out of memory in Ollama - lower `NUM_CTX` at the top of `describe_pdf.py`.
- JSON parse warnings - the raw answer is in `raw/`; rerun with `--force`.
- Alt text count looks low - the log line `alt text: ...` says how many figures were filled; untagged PDFs get no alt text (the text layer and report still work).
