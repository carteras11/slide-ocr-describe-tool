# slide-ocr-describe-tool

Make slide PDFs **searchable and accessible**, entirely on your own machine (no cloud, no GPU needed):

- **Searchable text.** Text that only exists inside images is read with OCR and added as an invisible, selectable text layer.
- **Descriptions.** A local vision model (via [Ollama](https://ollama.com)) describes each figure and slide, including charts, diagrams and which arrow points where. The descriptions are written into the PDF as alt text where the PDF is tagged.
- **A Markdown report** of every slide: title, description and all of its text in reading order (plus a JSON file with bounding boxes).
- **Screenshot decks.** `images_to_pdf.py` turns a folder of slide screenshots into a 16:9 PDF, and `--screenshots` mode handles PDFs where every page is just a picture.

The original PDF is never modified. Results go in a new `<name>_scanned.pdf` next to the report.

**Why.** The main goal is to turn slide decks into **text that a larger LLM (Claude, ChatGPT, ...) can read cheaply**. Sending slides to a big model as images uses a lot of usage per page; doing the image work once, locally, with a small vision model and OCR leaves a compact Markdown report that carries the same information as plain text. The searchable, accessible PDF is a useful side effect.

> **Status:** this works, but the code has grown by adding features one at a time and is fairly bloated (two modes, many heuristics, some overlapping options). It will be simplified and refined at some point.

![Program flowchart](docs/flowchart.png)

(The diagram's source is [FLOWCHART.md](FLOWCHART.md), which GitHub also renders.)

## Contents

- [Install](#install)
- [Quick start](#quick-start)
- [Options](#options)
- [Output](#output)
- [How it works](#how-it-works)
- [Screenshots mode](#screenshots-mode---screenshots)
- [Cleaning up a report](#cleaning-up-a-report-clean_summarypy)
- [Long runs, interruptions and failures](#long-runs-interruptions-and-failures)
- [Notes and limitations](#notes-and-limitations)
- [Troubleshooting](#troubleshooting)
- [Possible improvements](#possible-improvements)

## Install

Requirements: Linux or macOS, Python 3.10+, [Ollama](https://ollama.com) running locally, about 10 GB of free RAM for the vision model.

```bash
# 1. Vision model (about 8 GB). Any Ollama vision model works; gemma4:12b gave the best results here.
ollama pull gemma4:12b

# 2. Python packages, installed globally (Debian/Ubuntu shown)
sudo apt install -y git python3-pip python3-requests python3-pil python3-numpy python3-opencv
pip install --user --break-system-packages pymupdf pikepdf rapidocr onnxruntime
```

| Package | Used for |
|---|---|
| `pymupdf` | reading text, annotations and images with their positions; rendering; inserting the text layer; building PDFs from screenshots |
| `pikepdf` | reading the PDF's tag tree and writing `/Alt` text onto figures |
| `rapidocr` + `onnxruntime` | fast CPU OCR (about 1-3 s per image) |
| `requests` | talking to Ollama's local API |

No GPU or CUDA is needed.

## Quick start

**A normal slide PDF** (exported from PowerPoint, LaTeX, etc.):

```bash
python3 describe_pdf.py deck.pdf --pages 8        # try one slide first
python3 describe_pdf.py deck.pdf                  # the whole deck
```

**A folder of slide screenshots:**

```bash
python3 images_to_pdf.py shots/ -o deck.pdf       # 1. one 16:9 page per image
python3 describe_pdf.py deck.pdf --screenshots    # 2. OCR + descriptions
```

More examples:

```bash
python3 describe_pdf.py deck.pdf --pages 8-12,27              # a range / list of slides
python3 describe_pdf.py deck.pdf --no-llm                     # OCR + text layer only, no model calls (fast)
python3 describe_pdf.py a.pdf b.pdf c.pdf --skip-decorative   # several PDFs, one after another
nohup python3 describe_pdf.py deck.pdf > run.log 2>&1 &       # long run in the background; watch with tail -f run.log
```

With several PDFs, `--pages` applies to all of them and `--outdir` is not allowed. A missing file or a PDF that fails is skipped and the queue goes on; a summary of each PDF's status is printed at the end.

### Making a PDF from screenshots (`images_to_pdf.py`)

- One image per page (png, jpg, webp, bmp, tiff, gif), in **plain alphabetical filename order**: `10.png` sorts before `2.png`, so zero-pad the names (`01.png`, `02.png`) or keep the timestamps screenshot tools use.
- Pages are 16:9, 960 x 540 pt by default (`--width` changes it).
- Each image is scaled up or down, never stretched, so that **the minimum margin is the same on every slide** (`--margin`, percent of the page height, default 4). The limiting side sits one margin from the page edge and the other side is centred, so a square image gets wider gaps left and right.
- Images are embedded as they are (no recompression). Output defaults to `<folder>.pdf`; `--force` overwrites.

## Options

`describe_pdf.py`:

| Option | Default | Meaning |
|---|---|---|
| `--pages` | all | 1-based, e.g. `8`, `1-4,7` |
| `--vision-model` | `gemma4:12b` | any Ollama vision model |
| `--screenshots` | off | every page is a screenshot of a slide; see [Screenshots mode](#screenshots-mode---screenshots) |
| `--no-llm` | off | OCR + text layer only, no model calls |
| `--full-scan` | off | also run the whole-slide scan on every slide that has an image (diagrams and fragmented-text slides are scanned anyway) |
| `--skip-decorative` | off | in a tagged PDF, ignore images that are not `/Figure`-tagged (watermarks, backgrounds) |
| `--keep-repeated` | off | keep logos and footer text that repeat on many slides (normally left out, see below) |
| `--ocr-min-score` | 0.7 | OCR lines below this confidence are dropped |
| `--ocr-angles` | `45,-45,90,-90` | extra OCR passes on rotated copies of each image, for angled or vertical text; `none` to disable (about 5 s per image) |
| `--min-image-pt` | 40 | ignore images smaller than this (PDF points) |
| `--no-text-layer` / `--no-alt` | off | skip that output |
| `--force` | off | ignore cached model answers |
| `--outdir` | `<pdf>_out_<model>` | output folder (single PDF only) |

`images_to_pdf.py`: `-o/--output`, `--margin` (4), `--width` (960), `--force`.
`clean_summary.py`: `--pages`, `--model` (`gemma4:e4b`), `--force`.

Tuning constants (description lengths, OCR render size, block-merging thresholds, logo/footer detection) are at the top of `describe_pdf.py`.

## Output

In `<pdf-stem>_out_<model>/` (one folder per model, so runs can be compared):

| File | Contents |
|---|---|
| `<stem>_scanned.pdf` | the new PDF: invisible OCR text + `/Alt` descriptions on figures |
| `<stem>.description.md` | per-slide report: title, descriptions, text in reading order, reader's notes |
| `<stem>.json` | all of the above with bounding boxes (PDF points, origin top-left) |
| `pages/`, `images/`, `raw/` | slide renders, image crops, raw model answers (look here if something seems off) |
| `cache.json` | cached model calls |
| `progress_<timestamp>.txt` | run status and the list of finished slides |

## How it works

The default pipeline, for normal slide PDFs:

1. **Read the PDF (no model).** Native text blocks and lines with bounding boxes; annotations (text boxes added in the Firefox PDF editor are `FreeText` annotations); embedded images with their position. Each image is rendered to a PNG crop.
2. **Drop repeated logos and footers.** A logo that repeats on 3+ pages at the same corner spot (found from the whole document, even when you run only a few pages) is decorative: no description, no OCR, nothing in the report. The same picture at another size is dropped too. Text that repeats in the bottom 12% of 3+ slides (course name, term, slide number; digits ignored) is left out the same way. `--keep-repeated` turns both off. With `--skip-decorative`, images not inside a `/Figure` tag are also dropped.
3. **OCR each image** with RapidOCR (plus rotated copies, `--ocr-angles`, for angled and vertical text). A line that overlaps the same words already selectable in the PDF is a duplicate; low-confidence lines are skipped. What remains is the "new" image text.
4. **Describe with the vision model** (thinking off, one request at a time, only one model loaded in Ollama). Routing by the number of real images on the slide:
   - **1-2 images:** a longer description per image (up to ~2000 bytes), plus a whole-slide scan when there are 2.
   - **3+ images**, or a lone image under half the slide in width and height: one whole-slide scan.
   - **No images:** skipped, unless the text is fragmented (more than 5 lines of 10 characters or fewer), the slide has 4+ drawn lines/curves/boxes (a diagram), or it has reader's notes (Firefox text boxes). Then a whole-slide scan.
   - `--full-scan` scans every slide that has an image.

   The **whole-slide scan** sees the slide picture (images boxed and labelled I1, I2...) and every piece of text as an id'd item: `T` PDF text, `A` a reader's note, `O` an OCR line, each with position, size and unusual colour or angle. Numbered flow-chart steps are joined with their labels in code first. The model answers in plain text: a `DESCRIPTION` (up to ~2500 bytes; two sentences on a text-only slide; may point at items by id), a `TITLE` id, and an `ORDER` listing the ids in reading order. The script turns ids back into text, so the model never retypes it, and any id it leaves out is listed under "Not placed by the model" so no text is lost. When images were already described, the scan is told not to repeat them. Slides with under 100 characters of text also get the neighbouring slides' text as "context only".

   Slides that are not scanned get a title from code: the first text block, if it is at most 12 words, starts in the top 30% of the page and is at least 15% larger than the body text.
5. **Write outputs.** Invisible text (render mode 3) goes at each new OCR line's box, sized so selection matches the image text. Firefox text boxes exist only as annotations, which viewers don't search, so their text is inserted as invisible page text too. `/Alt` is written onto the matching `/Figure` tags (matched through the page's marked-content IDs); for slides with 3+ images the whole-slide description goes on the page's first `/Figure`.

## Screenshots mode (`--screenshots`)

For PDFs whose pages are only a screenshot of a slide (for example made with `images_to_pdf.py`). There is no native text and no tag tree, so all text comes from OCR. Steps 1-3 and 5 above still apply; what changes:

1. **One whole-slide scan per slide**, always (a page with no image is skipped). No per-image calls and no routing.
2. **Screenshot prompt.** The model is told the page is a screenshot, that every text item is an OCR line (`O1`, `O2`...) that may be misread, split, merged or noise, that the picture wins when they disagree, and that the ids are already in reading order. It answers only `DESCRIPTION` and `TITLE`. It is **not asked to order the text**, which did not work well.
3. **Reading order in code.** OCR lines are merged into blocks: lines stacked with a small gap and aligned or overlapping in x, or fragments on one row. Lines of different heights never merge, so a title stays apart from the body, and angled lines stand alone. The blocks are then ordered by recursive XY-cut: split at the widest empty gutter, horizontal (bands, top to bottom) or vertical (columns, left to right), and recurse. Each block is one group in the report; the ids are numbered in this order. Since the text list comes straight from the OCR, nothing can be left out by the model.
4. **Title.** The model's `TITLE` id; if it gives none (or with `--no-llm`), the tallest line in the top 30% of the page, at most 12 words and at least 5% taller than the typical line.
5. OCR runs on a larger render (`OCR_PX`, 2000 px).

## Cleaning up a report (`clean_summary.py`)

An optional second pass over a finished `.description.md`:

```bash
python3 clean_summary.py "<out dir>/<name>.description.md" [--pages 14,23] [--model gemma4:e4b]
```

Slides without a slide description are copied unchanged. For the others the model sees the slide description, the image descriptions and every text line with an id (`T1`, `T2`...) and answers:

- `REMOVE`: ids of text lines already nearly verbatim in the description (the first line is never removed);
- `SLASHES`: ids (`S` for the description) whose ` / ` are only line breaks and become spaces;
- `TITLE`: the id of the slide's title, or `none`; the heading becomes `## Slide N - <title>`;
- `NEW DESCRIPTION` (only when the slide has image descriptions): the slide description without what the image descriptions already say. A rewrite that is not shorter or adds new words is rejected.

It writes `<name>.cleaned.md` and `<name>.cleaned.removed.txt` (everything removed or replaced, for checking) next to the input, which is not modified. The output is rewritten after every slide, so Ctrl-C is safe.

## Long runs, interruptions and failures

- **Resuming.** Model answers are cached, so re-running the same command after an interruption resumes where it stopped.
- **Checkpoints.** After every slide with images, all outputs are rewritten from the slides finished so far, each via a temp file and an atomic rename, so they are never half-written. Ctrl-C finishes the save, unloads the model and exits (in a queue, it stops the queue).
- **Progress file.** Each run writes `progress_<start timestamp>.txt`: status (`running` / `completed` / `interrupted` / `failed`) and the slides completed. Slides from an earlier run in the same folder stay in the outputs until the new run redoes them, so a re-run of a few pages never shrinks a complete result. If a run finishes no slide, the outputs are left untouched.
- **Failures.** A failed model call is retried once; if it fails again the slide is skipped, the run goes on, and the progress file lists it under `slides FAILED` (re-run the same command to retry just those). A failed supplementary whole-slide scan only skips the scan.

## Notes and limitations

- **Speed.** Measured on an AMD Ryzen 7 5825U laptop (8 cores / 16 threads, integrated Radeon graphics, no discrete GPU; Ollama runs on the CPU). On 12 screenshot decks (165 slides, one model call each), a whole-slide call took about 90 s (median; 60 s to 5 min), and OCR about 9 s per slide, so roughly 1.5-2 minutes per slide: 165 slides took about 5 hours. Run long jobs in the background (see [Quick start](#quick-start)).
- **Model choice.** Several local vision models were tried through Ollama: `gemma4:e4b` (smaller Gemma 4), `qwen3-vl:8b`, DeepSeek-OCR, Mistral 3 8B and `gemma4:12b`. **`gemma4:12b` worked best overall** (the most accurate descriptions of charts and diagrams, and it follows the plain-text answer format well) and was also reasonably fast, so it is the default. The smaller E4B is faster but less accurate, and is still the default for the lighter `clean_summary.py` pass. DeepSeek-OCR added little over RapidOCR for this content. Qwen3-VL returns its answer in Ollama's `thinking` field; the script handles that, so other models can still be tried with `--vision-model`.
- **Descriptions are model output** and can be wrong, especially exact numbers and small labels. Review before relying on them.
- **Text layer.** The inserted text is not part of the PDF's tag tree, and only Latin-1 characters are inserted (other scripts appear in the report only). Rotated pages are skipped. Check selection alignment in your viewer.
- Only text inside **images** is OCR'd; real text in the PDF is used as is.
- **Firefox edits** sometimes also exist as native text at the same spot; the report marks such an annotation as a duplicate.
- **Alt text** needs a tagged PDF; untagged PDFs (including screenshot PDFs) still get the text layer and the report.

## Troubleshooting

- `Model '...' not found`: run `ollama pull <model>` and check `ollama list`.
- `could not connect to ollama server`: start it with `ollama serve` (or the system service).
- `Another run is using this output dir`: a previous run is still going, or use a different `--outdir`.
- Out of memory in Ollama: lower `NUM_CTX` at the top of `describe_pdf.py`.
- Parse warnings: the raw answer is in `raw/`; re-run with `--force`.
- Alt text count looks low: the log line `alt text: ...` says how many figures were filled; untagged PDFs get none.

## Possible improvements

Found by reading the first screenshot decks' reports.

Prompt changes (small):

- **Doubled quotes in descriptions.** Ids in the description are replaced by their text, so when the model writes both the id and the text the report says `the legend "aggressor row" identifies as the "aggressor row"`. Tell the model to use an id *instead of* retyping text, or only replace an id when it is not already followed by its text.
- **Filler openings** ("This is a title slide...", "The slide is a technical presentation slide about...") and descriptions that only narrate the layout. Ask for the content and the relations between parts, and one sentence when the slide is only text.
- **Multi-line titles.** Only the one id the model names leaves the text list, so a title wrapped over two lines leaves its second line in the text. Allow several ids in `TITLE`, or treat every line in the title's block as the title.
- **OCR misreads.** Ask the model to point out lines that are clearly misread (such as names) and what they should be, without changing the text list.

Code (larger):

- Wrapped lines of one paragraph are separate bullets; joining the lines of a block that has no bullet marker would read better.
- Stat boxes and their labels can end up in different groups when a text block sits between them in the XY-cut, and tables are read column by column.
- OCR drops some characters (a `/` between words became a space); a second OCR pass or a model-checked correction could help.

## License

MIT, see [LICENSE](LICENSE).
