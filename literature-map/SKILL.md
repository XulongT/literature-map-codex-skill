---
name: literature-map
description: Download and organize research papers from a GPT Pro or ChatGPT literature list, create a project-local related_work folder, fetch open-access PDFs from direct links, arXiv, OpenReview, DOI landing pages, and similar public sources, match indexed papers to the user's local Zotero library, generate Zotero-opening HTML links, create per-paper records and notes, build a clickable HTML related-work map, validate links, create weekly literature summaries, and draft related work from indexed papers. Use when the user asks to ingest a literature list, download papers, scan a related work folder, update a literature map, open papers in Zotero from HTML, summarize new PDFs, or write related work from project papers.
---

# Literature Map

## Core Rule

Use this skill to turn a literature list into a local, auditable related-work workspace under the current project. Default to `related_work/` in the current working directory unless the user provides another project root.

Do not bypass paywalls, log in to publisher sites, defeat access controls, or use non-public sources. Download only PDFs that are directly and publicly reachable from the supplied list, arXiv, OpenReview, DOI landing pages, or clearly linked public PDF anchors.

When Zotero Desktop is running with the local API enabled, match records to existing Zotero items by DOI or title. HTML title clicks should open Zotero first: use `zotero://open-pdf/library/items/<attachmentKey>` when a PDF attachment is found, then `zotero://select/library/items/<itemKey>`, then fall back to the local PDF.

## Project Layout

Create and maintain this structure:

```text
related_work/
  papers/                 # downloaded PDFs; never delete user-provided files
  sources/                # original GPT Pro literature lists
  records/                # one JSON record per paper
  notes/auto/             # Codex-generated notes
  notes/human/            # user notes; never modify automatically
  weekly/                 # append-only weekly summaries
  drafts/                 # related-work drafts
  run_reports/            # one report per run
  state/manifest.json     # hashes, processing state, source metadata
  registry.json           # current paper index
  related-work.html       # clickable visual map; titles prefer Zotero links
```

## Quick Start

When the user provides a GPT Pro literature list in chat or points to a file:

1. Save the list to a temporary or project file if it is not already on disk.
2. Resolve `SKILL_DIR` to the directory containing this `SKILL.md`, then run:

```bash
python3 "$SKILL_DIR/scripts/litmap.py" ingest-list --project-root . --input <list-file>
```

3. Read the generated run report in `related_work/run_reports/`.
4. For newly downloaded papers, inspect `related_work/records/*.json` and `related_work/notes/auto/*.md`.
5. Fill summaries for new records using the schema in `references/summary_schema.md`.
6. Run validation and rebuild HTML:

```bash
python3 "$SKILL_DIR/scripts/litmap.py" build-html --project-root .
python3 "$SKILL_DIR/scripts/litmap.py" validate --project-root .
```

7. Give the user the path to `related_work/related-work.html` and report unresolved downloads, Zotero unmatched papers, or papers needing review.

## Modes

### Initialize

Use when a project has no `related_work/` folder:

```bash
python3 "$SKILL_DIR/scripts/litmap.py" init --project-root .
```

### Ingest A GPT Pro List

Use for a pasted list, Markdown list, CSV-like list, or text file containing titles, URLs, DOI strings, arXiv IDs, OpenReview links, or direct PDF links:

```bash
python3 "$SKILL_DIR/scripts/litmap.py" ingest-list --project-root . --input literature_list.md
```

The script downloads public PDFs when possible, records unresolved items in the run report, creates `needs_pdf` metadata-only records when a DOI/title cannot yield a public PDF, indexes every PDF, and builds `related_work/related-work.html`.

During ingest the script also tries to match the records to the user's existing Zotero library. This is read-only. It does not import PDFs into Zotero.

### Scan Existing PDFs

Use when the user manually added PDFs under `related_work/papers/`:

```bash
python3 "$SKILL_DIR/scripts/litmap.py" scan --project-root .
```

Only new or changed hashes should receive new records. Do not resummarize existing records unless the user explicitly asks.

### Link Zotero

Use after the user imports papers into Zotero or wants HTML title clicks to open Zotero:

```bash
python3 "$SKILL_DIR/scripts/litmap.py" link-zotero --project-root .
```

This reads Zotero through `http://127.0.0.1:23119`, matches existing Zotero items by DOI or title, stores `zotero.open_pdf_uri` or `zotero.select_uri` in each record, and rebuilds `related_work/related-work.html`.

### Weekly Summary

Use for recurring or manual literature check-ins:

```bash
python3 "$SKILL_DIR/scripts/litmap.py" weekly --project-root .
```

Then edit the newly created `related_work/weekly/YYYY-MM-DD.md` only to add synthesis from the existing records. Do not rewrite older weekly files.

### Related Work Drafting

When writing related work, read `references/summary_schema.md` and `references/related_work_workflow.md`. Use `records/`, `notes/auto/`, and `notes/human/` as the source of truth. Verify any strong claim against the local PDF before using it in a draft.

## Hard Safety Rules

- Never modify, rename, or delete existing PDFs unless the user explicitly asks.
- Never modify anything under `related_work/notes/human/`.
- Never claim a paper was downloaded if it is only listed as unresolved.
- Never infer a paper's findings from title alone. Mark missing summaries as `needs_summary`.
- Never silently merge suspected duplicates. Mark them in records or reports.
- Never replace old weekly summaries. Create a new dated file.
- Prefer relative links in HTML so the folder can move across machines.
- All paper titles shown in `related-work.html` must be hyperlinks when any target exists. Prefer Zotero PDF links, then Zotero item links, then local PDF links, then DOI/source page links.
- Do not import records or PDFs into Zotero unless the user explicitly asks for a Zotero library write.

## Summary Work

The script creates deterministic records and placeholder notes. Codex must add intellectual summaries after reading the PDF or extracted text. For each new paper, fill:

- research question
- method or system
- data, participants, task, or evaluation setting
- key findings
- limitations
- relation to the user's project
- one safe related-work sentence
- evidence entries with page numbers where possible
- tags

Keep summaries claim-bounded. If the paper text does not support a field, write `not found` or `needs review`.

## Validation

Before finishing any run:

```bash
python3 "$SKILL_DIR/scripts/litmap.py" validate --project-root .
```

Report:

- number of PDFs
- number of records
- newly downloaded papers
- unresolved downloads
- Zotero matched and unmatched counts
- duplicate candidates
- records with `needs_review` or `needs_summary`
- path to the HTML map

## Automation Prompt

For a recurring automation, use:

```text
Use $literature-map in this project. Scan for new PDFs or newly supplied literature-list files, download only open-access PDFs into related_work/papers, match records to existing Zotero items through the local Zotero API, update records and the HTML map so paper titles open in Zotero when matched, validate links, and create a run report. Do not modify related_work/notes/human, do not rewrite older weekly reports, do not import anything into Zotero unless explicitly requested, and do not resummarize unchanged papers unless their hash changed.
```
