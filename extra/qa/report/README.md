# Bug-ticket report

The source of the QA bug-ticket page ("Binlog Server Bug Tickets", published as a claude.ai artifact). Edit these files, never the generated page:

| File | What it holds |
|---|---|
| `tickets/NNN-<anchor>.md` | One ticket. A `---` block of `key: value` fields (number, anchor, title, Jira keys, status, priority, component, related, the overview's "reached through" text, …) and then the description in Markdown. |
| `header.md` | The page title, the lede (with `{Total}`, `{open}`, `{partly}`, `{fixed}`, `{closed}` counted from the tickets) and the code each ticket was checked against |
| `changelog.md` | One `- YYYY-MM-DD: …` line per status update, oldest first |
| `template.html` | The page's style and copy-to-Jira script, with `{{header}}`, `{{overview}}` and `{{tickets}}` slots |

Build the page with `python3 build_report.py` (no dependencies; writes `report.html`, which git ignores), then publish it.

In the Markdown:

- `[[6]]` refers to report ticket 6. It becomes a link to its Jira issue (here PBS-72), or to its place on the page if it has none.
- A bare `PBS-123` becomes a Jira link, except in titles.
- `@verified …` starts the grey "verified on" note.
- A block starting with `<` is raw HTML (the two tables).
- Markdown tables are not supported: they appear as raw `|` text. Use a list, or a raw HTML table.

Each ticket's status is one of:

| Status | Meaning |
|---|---|
| `open` | not fixed |
| `partly` | partly fixed upstream |
| `fixed` | fixed upstream |
| `closed` | closed without a fix: not a bug, won't do, or cannot reproduce |

`status_text` is the label the page shows for it.

`build_report.py`'s docstring lists every field.
