# Program flowchart

Kept in sync with `describe_pdf.py`, `images_to_pdf.py` and `clean_summary.py` (update it with every change to any of them). A rendered copy is in [docs/flowchart.png](docs/flowchart.png); re-render it after editing this file (see the end of this page).

```mermaid
flowchart TD
    SHOTS(["Folder of slide screenshots"]) --> I2P["images_to_pdf.py<br/>plain alphabetical filename order<br/>16:9 pages (--width 960 pt)<br/>one uniform scale per image, same minimum margin<br/>on every page (--margin 4%), centred on the other axis"]
    I2P --> CMD
    PDF(["Slide PDF"]) --> CMD
    CMD(["describe_pdf.py a.pdf b.pdf ...<br/>--screenshots for screenshot-only PDFs<br/>--outdir only with one PDF"]) --> QUEUE

    subgraph DESCRIBE["describe_pdf.py"]
        QUEUE["Queue: take the next PDF<br/>missing file / failure / folder in use -> skip it, go on<br/>Ctrl-C -> save this PDF, stop the queue"]
        QUEUE --> RESUME["Output folder name_out_model<br/>load earlier results + cache.json<br/>--pages --force --vision-model (gemma4:12b)"]
        RESUME --> EXTRACT["Per page: native text, annotations, images<br/>(colours, angles, drawn lines/boxes)<br/>--min-image-pt (40)"]
        EXTRACT --> REPEAT["Whole document: repeated footer text (bottom 12%, 3+ pages)<br/>and repeated corner logos (3+ pages, any size) are left out<br/>(--keep-repeated keeps them)<br/>--skip-decorative: also images not tagged /Figure"]
        REPEAT --> OCR["RapidOCR on the remaining images<br/>--ocr-min-score (0.7), --ocr-angles (45,-45,90,-90 or none)<br/>lines already in the PDF = duplicates"]
        OCR --> MODE{"--screenshots?"}

        MODE -- yes --> ORDER["Reading order in code (not by the model)<br/>OCR lines -> blocks, then XY-cut on the blocks<br/>(bands top to bottom, columns left to right)<br/>ids O1, O2... numbered in this order"]
        ORDER --> SNOLLM{"--no-llm?"}
        SNOLLM -- no --> SFULL["Whole-slide scan, one call per slide<br/>prompt: screenshot, all text is OCR and may be wrong,<br/>the picture wins, ids already in reading order<br/>+ neighbour slides' text as context<br/>answers DESCRIPTION + TITLE id (no ORDER)"]
        SFULL --> SBUILD
        SNOLLM -- yes --> SBUILD["Text list = the blocks, one group each<br/>title = the model's id, else the tallest line near the top"]
        SBUILD --> CHK

        MODE -- no --> NOLLM{"--no-llm?"}
        NOLLM -- yes --> GUESS
        NOLLM -- no --> ROUTE{"Route the slide"}
        ROUTE -- "no images, under 4 lines/boxes,<br/>no reader notes, text not fragmented" --> GUESS
        ROUTE -- "3+ images, a small lone image,<br/>or no images but a diagram / notes / fragmented text" --> FULL
        ROUTE -- "1-2 images" --> PER["Description per image<br/>(+ neighbour slides if little text)"]
        PER -- "2 images, diagram, notes,<br/>fragmented text or --full-scan" --> FULL
        PER -- otherwise --> GUESS
        FULL["Whole-slide scan<br/>sees the picture (images boxed I1, I2) + every text item:<br/>T = PDF text, A = reader's note, O = OCR line<br/>step markers joined with their labels<br/>told not to repeat image descriptions<br/>text-only slide: 2 sentences at most<br/>answers DESCRIPTION, TITLE id, ORDER"]
        FULL --> PARSE["Code turns ids into text<br/>notes marked 'Added text'<br/>ids the model left out -> 'Not placed by the model'"]
        PARSE --> CHK
        GUESS["No scan: title guessed in code<br/>(first text block if short, near the top, larger than the body)"] --> CHK

        CHK["Checkpoint after each slide<br/>progress file + atomic writes"] --> LAYER{"--no-text-layer?"}
        LAYER -- no --> TL["Invisible OCR text layer<br/>+ Firefox notes made searchable"]
        LAYER -- yes --> ALT
        TL --> ALT{"--no-alt?"}
        ALT -- no --> AL["/Alt on tagged /Figure elements"]
        ALT -- yes --> REP
        AL --> REP["Write the outputs"]
        REP --> NEXT{"More PDFs in the queue?"}
        NEXT -- yes --> QUEUE
        NEXT -- no --> SUMMARY["Print queue summary"]
    end

    REP --> OUT1["_scanned.pdf<br/>(searchable, accessible)"]
    REP --> OUT2[".description.md"]
    REP --> OUT3[".json, progress file, cache.json"]

    OUT2 -.-> CS

    subgraph CLEAN["clean_summary.py: optional second pass"]
        CS["Parse the report into slides<br/>--pages --force --model (gemma4:e4b)"]
        CS --> HAS{"Slide has a description?"}
        HAS -- no --> COPY["Copy unchanged"]
        HAS -- yes --> ASK["Model sees the description, image descriptions, text lines T1..Tn<br/>answers REMOVE / SLASHES / TITLE / NEW DESCRIPTION"]
        ASK --> APPLY["Remove duplicate lines, ' / ' -> space<br/>heading '## Slide N - title'<br/>rewrite the description only if the images cover it"]
        APPLY --> SAVE["Rewrite the output after each slide"]
        COPY --> SAVE
    end

    SAVE --> OUT4[".cleaned.md"]
    SAVE --> OUT5[".cleaned.removed.txt"]
```

## Re-rendering the PNG

Paste the Mermaid block above into <https://mermaid.live>, then *Actions -> PNG*, and save it as `docs/flowchart.png`.
