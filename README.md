# Literature Map Codex Skill

`literature-map` is a Codex skill for turning a literature list into a local, auditable related-work workspace. It can parse loose GPT or ChatGPT paper lists, download public PDFs when reachable, index records, create placeholder notes, match existing Zotero items through the local Zotero API, and build a clickable `related_work/related-work.html` map.

## Repository Layout

```text
literature-map/
  SKILL.md
  agents/openai.yaml
  references/
  scripts/litmap.py
examples/
  literature_list.md
requirements.txt
```

Install the `literature-map/` folder into your Codex skills directory, for example:

```bash
mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills"
cp -R literature-map "${CODEX_HOME:-$HOME/.codex}/skills/literature-map"
```

Install Python dependencies:

```bash
python3 -m pip install -r requirements.txt
```

## Quick Test After Install

From any project directory:

```bash
SKILL_DIR="${CODEX_HOME:-$HOME/.codex}/skills/literature-map"
python3 "$SKILL_DIR/scripts/litmap.py" init --project-root .
python3 "$SKILL_DIR/scripts/litmap.py" validate --project-root .
```

To test the metadata-only sample from the repository root before installing:

```bash
tmpdir="$(mktemp -d)"
SKILL_DIR="$PWD/literature-map"
python3 "$SKILL_DIR/scripts/litmap.py" ingest-list --project-root "$tmpdir" --input examples/literature_list.md
```

The output is written under `related_work/` in the project root. Replace the sample with real public PDF, arXiv, OpenReview, or DOI links when you want downloads.

## Privacy And Access Boundaries

- The script only downloads directly reachable public PDFs from supplied links, arXiv, OpenReview, DOI landing pages, or clearly linked public PDF anchors.
- It does not bypass paywalls, log in to publisher websites, or defeat access controls.
- Zotero matching is local and read-only by default through `http://127.0.0.1:23119`.
- It does not import PDFs or records into Zotero unless the user explicitly asks for a Zotero library write.
- Generated project data such as PDFs, notes, records, and reports live in the target project's `related_work/` folder and should not be committed accidentally.

## License

No license is included in this prepared copy. Add the license you want before publishing the repository publicly.
