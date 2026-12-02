"""Convert the two גלילי זהב scans with the signed-in Antigravity CLI."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


BOOK = Path(__file__).resolve().parent
REPO = BOOK.parent
PREAMBLE = (REPO / "src/llm/typst_preamble.md").read_text()
VOLUMES = {"א": (1, 211), "ב": (2, 271)}
PAGE_MARKER = re.compile(r"^// PDF_PAGE (\d+)[ \t]*$", re.MULTILINE)
END_EPISODE = re.compile(r"^// END_EPISODE.*$")
HEADING = re.compile(r"^= (.+)$")
HEBREW = re.compile(r"[א-ת]")
FRONT_MATTER = {"א": {1, 3}, "ב": {1, 2}}
HEADING_SPELLINGS = {"לך": "לך לך", "תולדות": "תלדת"}
NOTES = """
Transcribe the supplied scans of גלילי זהב into Typst. Follow the Hebrew Typst
style guide below. The scans are the source of truth; do not summarize, modernize,
fill in missing text, or omit passages. Retain Hebrew and Aramaic, prayers, poems,
and the author's introduction. For two-column pages read down the right column
first, then down the left. Omit printed folio numbers, running headers, and
isolated catchwords for the next page. Skip title pages and הסכמות only, as well
as blank or non-book pages. Keep the final errata as an appendix, with one entry
per line (original folio, side, line, printed text, correction).

Use a level-one heading for an actual new parashah, introduction, or standalone
discourse (including a mid-page start). A repeated running header is not a
heading. An isolated scan may start mid-section: in that case start with its
continuation and do not invent a heading. Use END_EPISODE at actual section
boundaries only, never just because an input batch or page ends. Use level-two
headings for subdivisions. Preserve doubtful words and mark them with the style
guide's typo comment. Use #q[...] for direct quotations and retain bracketed
references. Produce body markup only, with no executable Typst except #q and
comments. Escape characters as necessary so the result compiles.
Close every #q bracket within the same page. If a quotation continues onto
another page, close it on the first page and reopen it on the next page.

Output each page once in input order. Start each with the exact line
`// PDF_PAGE N`, where N is the supplied physical PDF page number. Leave all its
text under that marker, even if a paragraph or section continues onto the next
page. For a skipped page, put `// SKIP` below its marker. No fences, preface, or
summary. Return the transcription as your final answer; do not write files.
"""


def write_atomic(path, text):
    pending = path.with_suffix(path.suffix + ".part")
    pending.write_text(text)
    pending.replace(path)


def close_open_quotes(body):
    brackets = []
    repairs = []
    for token in re.finditer(r"/\*[\s\S]*?\*/|//[^\n]*|\\[^\n]|#q\[|\[|\]", body):
        value = token[0]
        if value in ("[", "#q["):
            brackets.append(token)
        elif value == "]" and brackets:
            brackets.pop()
    for token in brackets:
        if token[0] != "#q[":
            continue
        end = re.search(r"\n\s*\n|\n(?== )|\Z", body[token.end():])
        stop = token.end() + end.start()
        reference = re.search(r"[,.;]?\s+\[[^\]\n]+\]", body[token.end():stop])
        if reference:
            stop = token.end() + reference.start()
        repairs.append(stop)
    for stop in sorted(repairs, reverse=True):
        body = body[:stop] + "]" + body[stop:]
    return body


def convert_pages(volume, pages, cache, model, scratch):
    number, _ = VOLUMES[volume]
    pdf = BOOK / volume / "source" / f"gliley_zahav_{number}.pdf"
    with tempfile.TemporaryDirectory(prefix="gliley-zahav-", dir=scratch) as work:
        scans = []
        for page in pages:
            name = f"page-{page}"
            subprocess.run(
                ["pdftocairo", "-png", "-gray", "-r", "190", "-singlefile",
                 "-f", str(page), "-l", str(page), str(pdf), name],
                cwd=work, check=True,
            )
            scans.append(f"PDF page {page}: @{name}.png")
        prompt = "\n\n".join([NOTES, PREAMBLE, "\n".join(scans)])
        result = subprocess.run(
            ["agy", "--mode", "plan", "--model", model, "--disable-slash-commands",
             "--print-timeout", "480s", "--output-format", "json", "--print", prompt],
            cwd=work, capture_output=True, text=True, timeout=500,
        )
        try:
            reply = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(result.stderr.strip() or result.stdout[-1200:] or str(error)) from error
        if result.returncode or reply.get("status") != "SUCCESS":
            raise RuntimeError(str(reply)[-1200:])

    text = reply["response"].strip()
    text = re.sub(r"\A```(?:typst)?\s*|\s*```\Z", "", text)
    markers = list(PAGE_MARKER.finditer(text))
    if [int(marker[1]) for marker in markers] != pages:
        raise ValueError(f"Expected page markers {pages}, got {[m[1] for m in markers]}")
    fragments = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        fragment = text[marker.end():end].strip()
        if not fragment or (fragment != "// SKIP" and not re.search(r"[א-ת]", fragment)):
            raise ValueError(f"Page {marker[1]} has no transcription or skip marker")
        fragments.append(fragment)
    for page, fragment in zip(pages, fragments):
        if fragment == "// SKIP" and page not in FRONT_MATTER[volume]:
            print(f"{volume}: check unexpected skip on PDF page {page}", flush=True)
        write_atomic(cache / f"{page:03}.typ", fragment + "\n")
    print(f"{volume}: saved PDF pages {pages[0]}–{pages[-1]}", flush=True)


def assemble(volume, cache, total):
    directory = BOOK / volume
    chapters = directory / "typst"
    chapters.mkdir(exist_ok=True)
    existing_layout = (REPO / "src/main.rs").read_text()
    template = re.search(r'const MAIN_TYP_BOILERPLATE: &str = r#"(.*?)"#;', existing_layout, re.S)[1]
    template = template.replace('"utils.typ"', '"../utils.typ"')
    utils = re.search(r'const UTILS_TYP: &str = r#"(.*?)"#;', existing_layout, re.S)[1]
    write_atomic(BOOK / "utils.typ", utils)
    includes, fragments, pages = [], [], []
    title = None

    def finish():
        if not fragments:
            return
        name = f"episode_{len(includes) + 1:03}.typ"
        source = ", ".join(map(str, pages))
        body = fragments[0]
        for fragment in fragments[1:]:
            ends_sentence = body.endswith((".", "!", "?", ":", "׃", "…", "]"))
            starts_heading = fragment.startswith(("= ", "== "))
            separator = "\n\n" if ends_sentence or starts_heading else "\n"
            body += separator + fragment
        body = close_open_quotes(body)
        write_atomic(chapters / name, f'#import "../../utils.typ": q\n\n// pdf-pages: {source}\n\n{body}\n')
        includes.append(f'#include "typst/{name}"')
        fragments.clear()
        pages.clear()

    last_page = 0
    for page in range(1, total + 1):
        path = cache / f"{page:03}.typ"
        if not path.exists():
            break
        last_page = page
        text = path.read_text().strip()
        if text == "// SKIP":
            continue
        content = []

        def append():
            body = "\n".join(content).strip()
            if body:
                fragments.append(body)
                if not pages or pages[-1] != page:
                    pages.append(page)
            content.clear()

        for line in text.splitlines():
            heading = HEADING.fullmatch(line)
            if END_EPISODE.fullmatch(line):
                append()
                finish()
                title = None
            elif heading:
                heading_title = HEADING_SPELLINGS.get(heading[1], heading[1])
                if heading_title != title:
                    append()
                    finish()
                    title = heading_title
                    content.append(f"= {title}")
            else:
                content.append(line)
        append()
    finish()
    coverage = f"// Source: גלילי זהב, חלק {volume}. Physical PDF pages assembled: {last_page}/{total}.\n\n"
    metadata = f'#set document(title: "גלילי זהב — חלק {volume}")\n\n'
    write_atomic(directory / "main.typ", coverage + metadata + template + "\n".join(includes) + "\n")
    print(f"{volume}: assembled pages 1–{last_page} of {total} ({len(includes)} sections)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=10)
    parser.add_argument("--batch-size", type=int, default=6)
    parser.add_argument("--volume", choices=VOLUMES, help="Process one volume instead of both")
    parser.add_argument("--start", type=int, default=1, help="Start at this physical PDF page")
    parser.add_argument("--limit", type=int, help="Stop at this physical PDF page")
    parser.add_argument("--redo", action="store_true", help="Replace saved results in the selected page range")
    parser.add_argument("--assemble-only", action="store_true", help="Build Typst files from saved pages without calling agy")
    parser.add_argument("--audit", action="store_true", help="Compare saved page lengths with the PDF text layer")
    parser.add_argument("--model", default="gemini-4-neon-low")
    parser.add_argument("--scratch", type=Path, default=Path(os.environ.get("TMPDIR") or REPO.parents[1] / "tmp"))
    args = parser.parse_args()
    if min(args.jobs, args.batch_size, args.start) < 1 or (args.limit is not None and args.limit < args.start):
        parser.error("jobs, batch size, and start must be positive, and limit cannot precede start")
    if args.redo and (not args.volume or args.limit is None):
        parser.error("--redo requires an explicit volume and page limit")
    args.scratch.mkdir(parents=True, exist_ok=True)
    volumes = {args.volume: VOLUMES[args.volume]} if args.volume else VOLUMES

    if args.audit:
        for volume, (number, total) in volumes.items():
            directory = BOOK / volume
            pdf = directory / "source" / f"gliley_zahav_{number}.pdf"
            embedded = subprocess.check_output(["pdftotext", "-raw", str(pdf), "-"], text=True).split("\f")
            missing = []
            for page in range(1, total + 1):
                path = directory / "pages" / f"{page:03}.typ"
                if not path.exists():
                    missing.append(page)
                    continue
                expected = len(HEBREW.findall(embedded[page - 1]))
                actual = len(HEBREW.findall(path.read_text()))
                if page not in FRONT_MATTER[volume] and expected > 150 and actual < 0.85 * expected:
                    print(f"{volume} page {page}: {actual} Hebrew letters vs. {expected} in PDF text layer")
            print(f"{volume}: {total - len(missing)}/{total} PDF pages cached")
        return 0

    failed = False
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        jobs = {}
        batches = []
        for volume, (_, total) in volumes.items():
            cache = BOOK / volume / "pages"
            cache.mkdir(exist_ok=True)
            if args.assemble_only:
                continue
            limit = min(args.limit or total, total)
            for start in range(args.start, limit + 1, args.batch_size):
                pages = [page for page in range(start, min(start + args.batch_size, limit + 1))
                         if args.redo or not (cache / f"{page:03}.typ").exists()]
                if pages:
                    batches.append((pages[0], volume, pages, cache))
        for _, volume, pages, cache in sorted(batches):
            job = pool.submit(convert_pages, volume, pages, cache, args.model, args.scratch)
            jobs[job] = volume, pages
        for job in as_completed(jobs):
            try:
                job.result()
            except Exception as error:
                failed = True
                print(f"{jobs[job]}: {error}", flush=True)
    for volume, (_, total) in volumes.items():
        assemble(volume, BOOK / volume / "pages", total)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
