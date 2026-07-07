# Literature List Input Formats

The downloader accepts loose GPT Pro or ChatGPT output. Good inputs include:

```markdown
- Paper Title. Author et al. CHI 2024. https://arxiv.org/abs/2401.12345
- [Paper Title](https://openreview.net/forum?id=abc123)
- Paper Title - DOI: 10.1145/1234567.8901234
- Paper Title, https://example.org/paper.pdf
- arXiv:2401.12345 Paper Title
```

Prefer preserving the original GPT Pro list under `related_work/sources/`. The script also stores a timestamped copy during `ingest-list`.

If an item has no URL, DOI, or arXiv ID, keep it in the unresolved section. Do not invent download URLs from the title alone unless the user explicitly asks for web search.

