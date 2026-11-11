# Program flowchart

Kept in sync with `describe_pdf.py`, `images_to_pdf.py` and `clean_summary.py` (update it with every change to either script).

```mermaid
flowchart TD
    SHOTS(["folder of screenshots"]) --> I2P["images_to_pdf.py<br/>filename order, 16:9 pages (960x540 pt)<br/>one scale per image, equal minimum margin (--margin 4%),<br/>centred on the other axis"]
    I2P --> PDF0[("deck.pdf")]
    PDF0 --> CMD
    CMD(["describe_pdf.py a.pdf b.pdf ...<br/>--outdir only with one PDF"]) --> QUEUE

    subgraph DESCRIBE["describe_pdf.py"]
        QUEUE["Queue: take the next PDF<br/>missing file / failure / folder in use -> skip, go on<br/>Ctrl-C -> save this PDF, stop the queue"]
        QUEUE --> ARGS["Per PDF: output folder name_out_model<br/>--pages --force --vision-model (gemma4:12b)"]
        ARGS --> RESUME["Load prior results + cache.json<br/>(slides from an earlier run are kept)"]
        RESUME --> EXTRACT["Per page: extract native text, images,<br/>colours, angles<br/>--min-image-pt (40)"]
        EXTRACT --> FOOT["Find repeated footer text in the WHOLE document<br/>same line (digits ignored) in the bottom 12%, 3+ pages<br/>-> left out of the report (course, term, slide number)"]
        FOOT --> LOGO["Find repeated logos in the WHOLE document<br/>same image, same corner spot, 3+ pages<br/>(+ same picture at another size)<br/>-> decorative: no description, no OCR<br/>--keep-repeated turns this off"]
        LOGO --> OCR["RapidOCR on the remaining images<br/>--ocr-min-score (0.7)<br/>--ocr-angles (45,-45,90,-90 or none)"]
        OCR --> ORDER["Reading order IN CODE (not by the model)<br/>merge OCR lines into blocks, then XY-cut on the blocks<br/>(bands top to bottom, columns left to right)<br/>ids O1, O2... numbered in this order"]
        ORDER --> NOLLM{"--no-llm?"}
        NOLLM -- yes --> GUESS
        NOLLM -- no --> ROUTE{"Page has an image?"}
        ROUTE -- no --> GUESS
        ROUTE -- yes --> FULL
        FULL["Whole-slide scan (every slide, one call)<br/>prompt: this is a screenshot, all text is OCR (may be misread, split, noisy),<br/>the picture wins, ids are already in reading order<br/>sees the slide picture + every OCR line as an id'd item (position, height)<br/>+ neighbour slides' OCR text as context<br/>answers DESCRIPTION (may cite ids) and TITLE id (no ORDER)"]
        FULL --> PARSE["Code turns ids in the description into text<br/>title id -> heading '## Slide N - title'"]
        PARSE --> GUESS["Code builds the text list from the blocks (one group per block)<br/>no model title: tallest line near the top (title guess)<br/>title leaves the text list"]
        GUESS --> CHK

        CHK["Checkpoint after each slide<br/>progress file + atomic writes"]
        CHK --> LAYER

        LAYER{"--no-text-layer?"}
        LAYER -- no --> TL["Add invisible OCR text layer<br/>+ make Firefox notes searchable"]
        LAYER -- yes --> ALT
        TL --> ALT
        ALT{"--no-alt?"}
        ALT -- no --> AL["Write /Alt on tagged /Figure elements"]
        ALT -- yes --> REP
        AL --> REP
        REP["Write the outputs"]
        REP --> NEXT{"More PDFs in the queue?"}
        NEXT -- yes --> QUEUE
        NEXT -- no --> SUMMARY["Print queue summary"]
    end

    REP --> OUT1[".pdf (searchable, accessible)"]
    REP --> OUT2[".description.md"]
    REP --> OUT3[".json + progress file + cache.json"]

    OUT2 -.-> CS

    subgraph CLEAN["clean_summary.py (optional second pass, one report at a time)"]
        CS["Parse report into slides<br/>--pages --force --model (gemma4:e4b)"]
        CS --> HAS{"Slide has a description?"}
        HAS -- no --> COPY["Copy unchanged"]
        HAS -- yes --> ASK["Model sees description, image descriptions, text lines T1..Tn<br/>answers REMOVE / SLASHES / TITLE / NEW DESCRIPTION"]
        ASK --> APPLY["Remove duplicate lines<br/>' / ' -> space<br/>Heading becomes '## Slide N - title'<br/>Rewrite description only if images cover it"]
        APPLY --> SAVE["Rewrite after each changed slide"]
        COPY --> SAVE
    end

    SAVE --> OUT4[".cleaned.md"]
    SAVE --> OUT5[".cleaned.removed.txt + raw answers + cache"]
```
