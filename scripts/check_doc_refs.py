"""Refuse a ``{ref}`label``` without a title to a label above no heading.

Sphinx takes such a reference's text from the heading under the label; a
label above a paragraph has none, and the docs build (``-W``) fails with
"A title or caption not found". This catches it in pre-commit, in a
fraction of a second, instead of in the CI docs job.

It also refuses a link to a heading of the same page, ``[text](#a-heading)``,
that the docs make no target for: only headings of level 1 and 2 get one
(``myst_heading_anchors`` in ``docs/conf.py``). Give a deeper heading a label.

Usage: ``python3 scripts/check_doc_refs.py [FILE ...]`` (default: every
``docs/**/*.md``). Labels are read from every docs page.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

DOCS = Path(__file__).resolve().parent.parent / "docs"
LABEL = re.compile(r"^\(([A-Za-z0-9_.:-]+)\)=\s*$")
#: ``{ref}`name``` only: ``{ref}`text <name>``` carries its own title.
BARE_REF = re.compile(r"\{ref\}`([^`<>]+)`")
#: A link to a target on the same page; and the headings that make one.
OWN_LINK = re.compile(r"\]\(#([^)\s]+)\)")
HEADING = re.compile(r"^#{1,2} +(.+?) *#*$")


def targets(text: str) -> set[str]:
    """What ``(#...)`` may name on a page: its labels and its headings of
    level 1 and 2, as MyST names them (GitHub's way)."""
    found: set[str] = set()
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        label, heading = LABEL.match(line), HEADING.match(line)
        if label:
            found.add(label.group(1))
        elif heading and not fenced:
            title = re.sub(r"\]\([^)]*\)", "", heading.group(1)).lower()
            name = re.sub(r"[^\w\- ]", "", title).replace(" ", "-")
            count = 1
            while name in found:
                base = name if count == 1 else name.rpartition("-")[0]
                name, count = f"{base}-{count}", count + 1
            found.add(name)
    return found


def labels() -> dict[str, tuple[Path, int, bool]]:
    """``{label: (file, line, above a heading)}`` of every docs page."""
    found: dict[str, tuple[Path, int, bool]] = {}
    for page in sorted(DOCS.rglob("*.md")):
        if "_build" in page.parts:
            continue
        lines = page.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines):
            match = LABEL.match(line)
            if not match:
                continue
            following = next((x for x in lines[number + 1 :] if x.strip()), "")
            found[match.group(1)] = (page, number + 1, following.startswith("#"))
    return found


def main(argv: list[str]) -> int:
    known = labels()
    pages = [Path(arg) for arg in argv] or sorted(DOCS.rglob("*.md"))
    problems = []
    for page in pages:
        if page.suffix != ".md" or not page.exists():
            continue
        text = page.read_text(encoding="utf-8")
        own = targets(text) | set(known)  # a label works from any page
        for number, line in enumerate(text.splitlines(), start=1):
            problems += [
                f"{page}:{number}: (#{name}) names no heading of level 1 or 2 on "
                "this page and no label; put `(a-label)=` above the heading"
                for name in OWN_LINK.findall(line)
                if name not in own
            ]
            for match in BARE_REF.finditer(line):
                name = match.group(1).strip()
                target = known.get(name)
                if target is not None and not target[2]:
                    where = f"{target[0].relative_to(DOCS.parent)}:{target[1]}"
                    problems.append(
                        f"{page}:{number}: {{ref}}`{name}` points at a label above "
                        f"no heading ({where}); write {{ref}}`some text <{name}>`"
                    )
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
