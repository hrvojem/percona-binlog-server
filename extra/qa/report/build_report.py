#!/usr/bin/env python3
# Copyright (c) 2026 Percona and/or its affiliates.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin St, Fifth Floor, Boston, MA 02110-1301  USA

"""Builds the bug-ticket report page from extra/qa/report/.

  header.md          the page's title, lede and fixed facts
  changelog.md       one '- YYYY-MM-DD: ...' line per status update
  tickets/NNN-*.md   one ticket each: 'key: value' front matter between
                     '---' lines, then the description in Markdown
  template.html      the page's style and script, with {{...}} slots

usage: build_report.py [--out report.html] [--check]

Markdown understood (no library needed):
  blocks   '### Heading', paragraphs, '- ' and '1. ' list items, ```
           fences (a <pre><code> block), '@verified ' paragraphs (the
           grey 'verified on' note), and any block starting with '<'
           (raw HTML, e.g. a table)
  inline   `code`, **bold**, *italic*, [text](url), raw tags such as
           <var> or <sup>, and two kinds of references:
             [[N]]    report ticket N: a link to its Jira issue, or to its
                      place on the page when it has none
             PBS-123  a Jira issue: linked
Ticket front matter: number, anchor, title, short_title (the overview's,
if shorter), type, component_line, jira (comma list), jira_overview, status (open | partly | fixed | closed),
status_text, article_status (if the article's differs), priority (High |
Medium | Low), priority_note, component, related, reached, 'field.<Name>' for any other
header field and 'field_order' (Name|Name|...) when the fields are not in
the usual order. Text values are Markdown inline.

The lede in header.md may use {total}, {open}, {partly}, {fixed} and
{closed}: counts as English words, computed from the tickets ({Total}
etc. capitalised).
"""

import argparse
import html
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
JIRA = "https://perconadev.atlassian.net/browse/"
WORDS = ("zero one two three four five six seven eight nine ten eleven "
         "twelve thirteen fourteen fifteen sixteen seventeen eighteen "
         "nineteen").split()
TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()


def number_words(n: int) -> str:
    if n < 20:
        return WORDS[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        return TENS[tens - 2] + ("" if ones == 0 else "-" + WORDS[ones])
    hundreds, rest = divmod(n, 100)
    return (f"a hundred" if hundreds == 1 else
            f"{WORDS[hundreds]} hundred") + (
        "" if rest == 0 else " and " + number_words(rest))


# --------------------------------------------------------------------------
# reading

def read_front_matter(path: Path) -> "tuple[dict, str]":
    text = path.read_text()
    if not text.startswith("---\n"):
        raise SystemExit(f"{path}: no front matter")
    head, body = text[4:].split("\n---\n", 1)
    fields = {}
    for line in head.splitlines():
        if not line.strip():
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields, body


class Tickets:
    def __init__(self, directory: Path):
        self.items = []
        for path in sorted(directory.glob("*.md")):
            fields, body = read_front_matter(path)
            fields["number"] = int(fields["number"])
            fields["jira"] = [key.strip() for key in
                              fields.get("jira", "").split(",")
                              if key.strip()]
            fields["body"] = body
            fields["path"] = path
            self.items.append(fields)
        self.items.sort(key=lambda t: t["number"])
        self.by_number = {t["number"]: t for t in self.items}
        numbers = [t["number"] for t in self.items]
        if len(set(numbers)) != len(numbers):
            raise SystemExit("duplicate ticket numbers")


# --------------------------------------------------------------------------
# Markdown -> HTML

def escape_code(text: str) -> str:
    return html.escape(text, quote=False)


def render_inline(text: str, tickets: Tickets, links: bool = True) -> str:
    """'links': False for titles (they sit inside a link already, and their
    text is copied as the Jira summary): no Jira keys are linked."""
    protected = []

    def keep(fragment: str) -> str:
        protected.append(fragment)
        return f"\x00{len(protected) - 1}\x00"

    # code spans (``x`` or `x`)
    def code_span(m):
        inner = m[1] if m[1] is not None else m[2]
        if m[1] is not None and inner.startswith(" ") and \
                inner.endswith(" "):
            inner = inner[1:-1]           # ``  x  `` pads a backtick
        return keep("<code>" + escape_code(inner) + "</code>")
    text = re.sub(r"``(.+?)``|`([^`]+)`", code_span, text)
    # raw anchors already in HTML
    text = re.sub(r"<a\s[^>]*>.*?</a>", lambda m: keep(m[0]), text,
                  flags=re.S)

    def ticket_ref(m):
        number = int(m[1])
        ticket = tickets.by_number.get(number)
        if ticket is None:
            raise SystemExit(f"[[{number}]]: no such ticket")
        if ticket["jira"]:
            key = ticket["jira"][0]
            return keep(f'<a href="{JIRA}{key}">{key}</a>')
        return keep(f'<a href="#{ticket["anchor"]}">ticket {number}</a>')
    text = re.sub(r"\[\[(\d+)\]\]", ticket_ref, text)

    # [text](url)
    def link(m):
        inner = render_inline(m[1], tickets) if "[[" not in m[1] else m[1]
        return keep(f'<a href="{m[2]}">{inner}</a>')
    text = re.sub(r"\[([^\[\]]+)\]\(([^()\s]+)\)", link, text)
    # bare Jira keys, outside tags
    if links:
        text = re.sub(r"(?<![\w/#-])(PBS-\d+)\b(?![^<]*>)",
                      lambda m: keep(f'<a href="{JIRA}{m[1]}">{m[1]}</a>'),
                      text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])",
                  r"<em>\1</em>", text)
    while "\x00" in text:
        text = re.sub(r"\x00(\d+)\x00", lambda m: protected[int(m[1])],
                      text)
    return text


def render_blocks(markdown: str, tickets: Tickets, indent: str) -> str:
    lines = markdown.strip("\n").split("\n")
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if line.startswith("```"):
            j = i + 1
            while not lines[j].startswith("```"):
                j += 1
            code = "\n".join(lines[i + 1:j])
            out.append(f"{indent}<pre><code>{escape_code(code)}"
                       "</code></pre>")
            i = j + 1
            continue
        if line.startswith("<"):
            j = i
            while j < len(lines) and lines[j].strip():
                j += 1
            out.append("\n".join(lines[i:j]))
            i = j
            continue
        if line.startswith("### "):
            out.append(f"{indent}<h3>{render_inline(line[4:], tickets)}"
                       "</h3>")
            i += 1
            continue
        list_kind = ("ul" if line.startswith("- ") else
                     "ol" if re.match(r"\d+\. ", line) else None)
        if list_kind:
            items = []
            while i < len(lines) and (
                    (list_kind == "ul" and lines[i].startswith("- ")) or
                    (list_kind == "ol" and re.match(r"\d+\. ", lines[i]))):
                item = re.sub(r"^(- |\d+\. )", "", lines[i])
                i += 1
                # continuation lines (indented) belong to the item
                while i < len(lines) and lines[i].startswith("  ") and \
                        lines[i].strip():
                    item += "\n" + lines[i][2:]
                    i += 1
                items.append(item)
            out.append(f"{indent}<{list_kind}>")
            for item in items:
                out.append(f"{indent}  <li>{render_li(item, tickets)}</li>")
            out.append(f"{indent}</{list_kind}>")
            continue
        j = i
        while j < len(lines) and lines[j].strip() and not (
                lines[j].startswith(("### ", "- ", "```", "<")) or
                re.match(r"\d+\. ", lines[j])):
            j += 1
        paragraph = "\n".join(lines[i:j])
        if paragraph.startswith("@verified "):
            out.append(f'{indent}<p class="verified">'
                       f"{render_inline(paragraph[10:], tickets)}</p>")
        else:
            out.append(f"{indent}<p>{render_inline(paragraph, tickets)}</p>")
        i = j
    return "\n".join(out)


def render_li(item: str, tickets: Tickets) -> str:
    """A list item: inline text, possibly followed by a fenced block."""
    if "```" not in item:
        return render_inline(item, tickets)
    before, _, rest = item.partition("```")
    code, _, after = rest.partition("```")
    code = code.split("\n", 1)[1] if "\n" in code else code
    return (render_inline(before.rstrip("\n"), tickets) +
            f"\n          <pre><code>{escape_code(code.rstrip(chr(10)))}"
            "</code></pre>" + render_inline(after.lstrip("\n"), tickets))


# --------------------------------------------------------------------------
# the page

STATUS_CLASS = {"open": "open", "partly": "open", "fixed": "fixed",
                "closed": "closed"}


def jira_links(ticket: dict, tickets: Tickets) -> str:
    """The parenthesis after an overview row's title: 'jira_overview' if
    the ticket gives one (e.g. 'PBS-105, duplicate PBS-107'), else its
    Jira keys."""
    text = ticket.get("jira_overview") or ", ".join(ticket["jira"])
    return f" ({render_inline(text, tickets)})" if text else ""


def overview_row(ticket: dict, tickets: Tickets) -> str:
    resolved = ticket["status"] in ("fixed", "closed")
    cls = ' class="resolved"' if resolved else ""
    title = render_inline(ticket.get("short_title") or ticket["title"],
                          tickets, links=False)
    return (f'          <tr{cls}><td class="num">{ticket["number"]}</td>'
            f'<td><a href="#{ticket["anchor"]}">{title}</a>'
            f'{jira_links(ticket, tickets)}</td>'
            f'<td><span class="sev {ticket["priority"].lower()}">'
            f'{ticket["priority"]}</span></td>'
            f'<td><span class="status {STATUS_CLASS[ticket["status"]]}">'
            f'{render_inline(ticket["status_text"], tickets)}</span></td>'
            f'<td>{render_inline(ticket["reached"], tickets)}</td></tr>')


def article(ticket: dict, tickets: Tickets) -> str:
    anchor = ticket["anchor"]
    ids = " · ".join([f"Ticket {ticket['number']}"] + ticket["jira"] +
                     [ticket["type"]] +
                     ([ticket["component_line"]]
                      if ticket.get("component_line") else []))
    fields = [("Status", f'<span class="status '
               f'{STATUS_CLASS[ticket["status"]]}">'
               f'{render_inline(ticket.get("article_status") or ticket["status_text"], tickets)}'
               "</span>"),
              ("Priority", f'<span class="sev {ticket["priority"].lower()}">'
               f'{ticket["priority"]}</span>' + (
                   " " + render_inline(ticket["priority_note"], tickets)
                   if ticket.get("priority_note") else "")),
              ("Component", render_inline(ticket["component"], tickets))]
    if ticket.get("related"):
        fields.append(("Related", render_inline(ticket["related"], tickets)))
    # other fields ('field.<Name>: ...'), in 'field_order' if given
    for key, value in ticket.items():
        if key.startswith("field."):
            fields.append((key[6:], render_inline(value, tickets)))
    if ticket.get("field_order"):
        named = dict(fields)
        fields = [(name, named[name])
                  for name in ticket["field_order"].split("|")]
    dl = "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in fields)
    title = render_inline(ticket["title"], tickets, links=False)
    body = render_blocks(ticket["body"], tickets, "      ")
    return f"""  <article class="ticket" id="{anchor}">
    <div class="ticket-head">
      <div>
        <div class="ticket-id">{ids}</div>
        <h2 id="{anchor}-title">{title}</h2>
        <dl class="fields">{dl}</dl>
      </div>
      <div class="actions"><button type="button" data-copy-text="{anchor}-title">Copy summary</button><button type="button" data-copy="{anchor}-body">Copy description</button></div>
    </div>
    <div class="body" id="{anchor}-body">
{body}
    </div>
  </article>"""


def header(tickets: Tickets) -> str:
    fields, body = read_front_matter(HERE / "header.md")
    counts = {
        "total": len(tickets.items),
        "open": sum(t["status"] in ("open", "partly") for t in tickets.items),
        "partly": sum(t["status"] == "partly" for t in tickets.items),
        "fixed": sum(t["status"] == "fixed" for t in tickets.items),
        "closed": sum(t["status"] == "closed" for t in tickets.items),
    }
    values = {}
    for key, n in counts.items():
        values[key] = number_words(n)
        values[key.capitalize()] = number_words(n).capitalize()
    lede = render_inline(fields["lede"].format(**values), tickets)
    filed = [t for t in tickets.items if t["jira"]]
    unfiled = [t["number"] for t in tickets.items if not t["jira"]]
    changes = [line[2:] for line in
               (HERE / "changelog.md").read_text().splitlines()
               if line.startswith("- ")]
    latest = changes[-1].split(":", 1)[0] if changes else ""
    change_items = "\n".join(
        f"          <li>{render_inline(c, tickets)}</li>"
        for c in reversed(changes))
    code = render_inline(body.strip(), tickets)
    return f"""  <header>
    <div class="eyebrow">{fields["eyebrow"]}</div>
    <h1>{fields["title"]}</h1>
    <p class="lede">{lede}</p>
    <div class="meta">
      <div>Drafted: <span>{fields["drafted"]}</span></div>
      <div>Last update: <span>{latest}</span></div>
      <div>Tickets: <span>{len(tickets.items)}, {len(filed)} filed in Jira; not filed yet: {compress(unfiled)}</span></div>
    </div>
    <details class="history">
      <summary>Code each ticket was checked against</summary>
      <p>{code}</p>
    </details>
    <details class="history">
      <summary>Status updates ({len(changes)}), newest first</summary>
      <ul>
{change_items}
      </ul>
    </details>
  </header>"""


def compress(numbers: list) -> str:
    """[4, 21, 95, 96, 97] -> '4, 21, 95–97'"""
    parts = []
    run = []
    for n in numbers:
        if run and n == run[-1] + 1:
            run.append(n)
            continue
        if run:
            parts.append(str(run[0]) if len(run) == 1 else
                         f"{run[0]}–{run[-1]}")
        run = [n]
    if run:
        parts.append(str(run[0]) if len(run) == 1 else f"{run[0]}–{run[-1]}")
    return ", ".join(parts)


def build() -> str:
    tickets = Tickets(HERE / "tickets")
    template = (HERE / "template.html").read_text()
    rows = "\n".join(overview_row(t, tickets) for t in tickets.items)
    articles = "\n\n".join(article(t, tickets) for t in tickets.items)
    return (template.replace("{{header}}", header(tickets))
            .replace("{{overview}}", rows)
            .replace("{{tickets}}", articles))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=HERE / "report.html")
    args = parser.parse_args()
    page = build()
    args.out.write_text(page)
    print(f"wrote {args.out} ({len(page):,} bytes)")


if __name__ == "__main__":
    sys.exit(main())
