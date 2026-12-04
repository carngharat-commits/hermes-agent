#!/usr/bin/env python3
"""Convert CricHeroes leaderboard PDFs (batting / bowling / fielding) to CSV.

Usage:
  python3 cricheroes_pdf_to_csv.py OUT_DIR file1.pdf [file2.pdf ...] [--season "Season 6"]

Needs `pdftotext` (poppler-utils) on PATH, or the `pypdf` package. Each PDF
becomes OUT_DIR/<kind>_<season>.csv with a Season and Tournament column, ready
for auction_analyzer.py. Byte-identical or row-identical duplicates are skipped.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROW_RE = re.compile(r"^\s*\d+\s{2,}\S")
FOOTER_RE = re.compile(r"cricheroes\.com|\d+\s+of\s+\d+\s*$", re.I)


def pdf_text(path: Path) -> str:
    if shutil.which("pdftotext"):
        out = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True,
                             text=True, check=True)
        return out.stdout
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError:
        raise SystemExit("error: needs `pdftotext` (install poppler-utils) or `pip install pypdf`; "
                         "or export the leaderboard as CSV/Excel instead")
    reader = PdfReader(str(path))
    return "\n".join(p.extract_text(extraction_mode="layout") or "" for p in reader.pages)


def season_from_title(title: str) -> str | None:
    m = re.search(r"season[\s\-_]*0*(\d{1,2})(?!\d)", title, re.I)
    if m:
        return f"Season {int(m.group(1))}"
    m = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", title)
    return m.group(1) if m else None


def _is_num(tok: str) -> bool:
    return bool(re.fullmatch(r"-|[\d.]+\*?", tok.strip()))


def parse(text: str) -> dict:
    title, kind, header, rows, problems = "", "", [], [], []
    for line in text.splitlines():
        s = line.strip()
        if not s or FOOTER_RE.search(s) and not ROW_RE.match(line):
            continue
        m = re.match(r"(BATTING|BOWLING|FIELDING)\s+LEADERBOARD", s, re.I)
        if m:
            kind = m.group(1).lower()
            continue
        if s.lower().startswith("rank") and not header:
            header = re.split(r"\s{2,}", s)
            continue
        if ROW_RE.match(line) and header:
            toks = re.split(r"\s{2,}", s)
            if len(toks) != len(header):
                toks = _repair(toks, header)
                if toks is None:
                    problems.append(s)
                    continue
            rows.append(toks)
            continue
        if not header and not title:
            title = s
    return {"title": title, "kind": kind or "leaderboard", "header": header, "rows": rows,
            "problems": problems}


def _repair(toks: list[str], header: list[str]) -> list[str] | None:
    """Fix rows where pdftotext left a single space between two columns.

    The numeric tail (Mat onwards) is re-split on single spaces; the text
    columns before it (rank, name, team, hand/style) keep their 2-space split.
    """
    first_num_col = next((i for i, h in enumerate(header) if h.lower() in ("mat", "matches", "m")), None)
    if first_num_col is None:
        return None
    n_tail = len(header) - first_num_col
    flat = " ".join(toks).split()
    tail = flat[-n_tail:]
    if len(flat) <= n_tail or not all(_is_num(t) for t in tail):
        return None
    need, used, text_cols = len(flat) - n_tail, 0, []
    for t in toks:
        words = t.split()
        if used + len(words) <= need:
            text_cols.append(t)
            used += len(words)
        else:
            if need - used > 0:
                text_cols.append(" ".join(words[: need - used]))
            break
    return text_cols + tail if len(text_cols) == first_num_col else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out_dir")
    ap.add_argument("pdfs", nargs="+")
    ap.add_argument("--season", help="override the season label for all files")
    args = ap.parse_args(argv)
    out = Path(args.out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    seen: dict[str, str] = {}
    written: dict[str, int] = {}
    for f in args.pdfs:
        p = Path(f).expanduser()
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        if digest in seen:
            print(f"skip  {p.name}: identical to {seen[digest]}")
            continue
        seen[digest] = p.name
        data = parse(pdf_text(p))
        if not data["header"] or not data["rows"]:
            print(f"warn  {p.name}: no leaderboard table found")
            continue
        season = args.season or season_from_title(data["title"]) or "Unknown"
        row_digest = hashlib.sha256(repr((data["kind"], season, data["rows"])).encode()).hexdigest()
        if row_digest in seen:
            print(f"skip  {p.name}: same rows as {seen[row_digest]}")
            continue
        seen[row_digest] = p.name
        slug = re.sub(r"[^a-z0-9]+", "-", season.lower()).strip("-")
        name = f"{data['kind']}_{slug}.csv"
        if name in written:
            written[name] += 1
            name = f"{data['kind']}_{slug}_{written[name]}.csv"
        else:
            written[name] = 1
        with open(out / name, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["Season", "Tournament"] + data["header"])
            for r in data["rows"]:
                w.writerow([season, data["title"]] + r)
        print(f"wrote {name}: {len(data['rows'])} rows, {data['kind']}, season '{season}' "
              f"(from \"{data['title']}\")")
        for bad in data["problems"]:
            print(f"warn  {p.name}: could not split row: {bad}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
