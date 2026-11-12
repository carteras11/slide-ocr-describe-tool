# Program flowchart

Kept in sync with `describe_pdf.py`, `images_to_pdf.py` and `clean_summary.py` (update it with every change to either script).

```mermaid
flowchart TD
    SHOTS(["folder of screenshots"]) --> I2P["images_to_pdf.py<br/>filename order, 16:9 pages (960x540 pt)<br/>one scale per image, equal minimum margin (--margin 4%),<br/>centred on the other axis"]
    I2P --> PDF0[("deck.pdf")]
    PDF0 -.-> CMD
    CMD(["describe_pdf.py a.pdf b.pdf ...<br/>--outdir only with one PDF<br/>--screenshots for screenshot-only PDFs"]) --> QUEUE

    subgraph DESCRIBE["describe_pdf.py"]
        QUEUE["Queue: take the next PDF<br/>missing file / failure / folder in use -> skip, go on<br/>Ctrl-C -> save this PDF, stop the queue"]
        QUEUE --> ARGS["Per PDF: output folder name_out_model<br/>--pages --force --vision-model (gemma4:12b)"]
        ARGS --> RESUME["Load prior results + cache.json<br/>(slides from an earlier run are kept)"]
        RESUME --> EXTRACT["Per page: extract native text, images,<br/>colours, angles, connector count<br/>--min-image-pt (40)"]
        EXTRACT --> FOOT["Find repeated footer text in the WHOLE document<br/>same line (digits ignored) in the bottom 12%, 3+ pages<br/>-> left out of the report (course, term, slide number)"]
        FOOT --> LOGO["Find repeated logos in the WHOLE document<br/>same image, same corner spot, 3+ pages<br/>(+ same picture at another size)<br/>-> decorative: no description, no OCR<br/>--keep-repeated turns this off"]
        LOGO --> OCR["RapidOCR on the remaining images<br/>--ocr-min-score (0.7)<br/>--ocr-angles (45,-45,90,-90 or none)"]
        OCR --> SHOT{"--screenshots?"}
        SHOT -- yes --> ORDER["Reading order IN CODE (not by the model)<br/>merge OCR lines into blocks, then XY-cut on the blocks<br/>(bands top to bottom, columns left to right)<br/>ids O1, O2... numbered in this order"]
        ORDER --> SNOLLM{"--no-llm?"}
        SNOLLM -- yes --> SGUESS
        SNOLLM -- no --> SFULL["Whole-slide scan, every slide, one call<br/>prompt: screenshot, all text is OCR (may be misread, split, noisy),<br/>the picture wins, ids already in reading order<br/>sees slide picture + every OCR line (position, height)<br/>+ neighbour slides' OCR text<br/>answers DESCRIPTION (may cite ids) and TITLE id, no ORDER"]
        SFULL --> SGUESS["Code builds the text list from the blocks<br/>title = model's id, else tallest line near the top<br/>title leaves the text list"]
        SGUESS --> CHK
        SHOT -- no --> NOLLM{"--no-llm?"}
        NOLLM -- yes --> LAYER
        NOLLM -- no --> ROUTE{"Route page"}

        ROUTE -- "plain text slide: no images, under 4 lines/boxes,<br/>no reader notes, text not fragmented" --> SKIP["Skip model"]
        ROUTE -- "4+ drawn lines/curves/boxes, OR reader notes (Firefox),<br/>OR fragmented text, OR 3+ images, OR --full-scan" --> FULL
        ROUTE -- "1-2 real images" --> PER["Per-image description<br/>with neighbour slides for context<br/>(if native text < 100 chars)"]
        PER -- "if the slide also qualifies for a scan" --> FULL
        FULL["Full-slide scan (sees the picture + image descriptions already written)<br/>text items: T = PDF text, A / READER'S NOTE = reader's own notes,<br/>O = OCR line; step markers merged with their labels<br/>prompt: ignore corner logos, may cite I1/I2 + relative positions,<br/>do not repeat image descriptions, notes get their own line<br/>text-only slide: description limited to 2 sentences (kind of slide + what notes refer to)<br/>answers DESCRIPTION, TITLE id, ORDER (clusters on one line)"]
        FULL --> PARSE["Code turns ids into text<br/>title -> heading '## Slide N - title'<br/>notes marked 'Added text'<br/>ids the model forgot -> 'Not placed by the model' at the end"]
        PARSE --> CHK
        PER --> DECO{"--skip-decorative?"}
        DECO -- yes --> DROP["Drop images not tagged /Figure<br/>(only in PDFs that have /Figure tags)"]
        DECO -- no --> KEEP["Keep all descriptions"]

        CHK["Checkpoint after each slide<br/>progress file + atomic writes"]
        DROP --> GUESS
        KEEP --> GUESS
        SKIP --> GUESS["Slides without a scan: title guessed in code<br/>first text block if short, near the top, larger than body text<br/>-> heading '## Slide N - title'"]
        GUESS --> CHK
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
