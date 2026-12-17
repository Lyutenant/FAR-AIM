"""Note builders: canonical documents → complete vault notes (plan §10).

Each builder returns a :class:`Note` — vault-relative path, schema-ordered
frontmatter, and Markdown body. Official wording flows through the
``markdown`` renderers verbatim; everything else here (H1 composition, the
Source callout, index listings) is derived display text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from far_aim.generate import BuildError, enrich, naming
from far_aim.generate.frontmatter import Value
from far_aim.generate.hierarchy import TEXT_CSS_CLASS
from far_aim.generate.markdown import ECFR_BASE_URL, escape_md, render_blocks
from far_aim.links import citations as cites
from far_aim.links import definitions

if TYPE_CHECKING:  # the history module imports the ledger, which imports this module
    from far_aim.history import History, Transition

FAR_DIR = "FAR"
TITLE_INDEX_STEM = "Title 14"
SOURCE_STATUS_STEM = "Source Status"
HOME_STEM = "Home"
WHAT_CHANGED_STEM = "What Changed"

# Curated entry notes (Phase 7): committed, user-editable notes the generator
# links to but never writes. Their stems are registered as link targets so the
# generated Home note may point at them; everything under their folders is
# curated territory the sync never touches (it only owns FAR/AIM/PCG and the
# root status/home notes). Renaming these files breaks Home's links — Obsidian
# shows them unresolved — but never the build of the file itself.
CURATED_ENTRIES = (
    ("Collections", ("Collections", "Collections.md")),
    ("Topics", ("Topics", "Topics.md")),
    ("Study", ("Study", "Study.md")),
)

# Sections addressable by the eCFR point-in-time section URL; ranges and
# part-local numbers fall back to the part URL.
_SECTION_URL_RE = re.compile(r"^[0-9]+[a-z]?\.[0-9]+[a-z]?$")


@dataclass(frozen=True)
class Note:
    kind: str
    path_parts: tuple[str, ...]
    frontmatter: list[tuple[str, Value]]
    body: str


def display_heading(heading: str) -> str:
    """Display form of an official heading: exactly one trailing ``.`` stripped.

    The verbatim heading (period included) remains in canonical JSON, the
    source of truth (plan §32.4); this transform is display-only.
    """
    return heading[:-1] if heading.endswith(".") else heading


def link_display(text: str) -> str:
    """Sanitize display text for use inside a wikilink alias position."""
    return text.replace("[", "").replace("]", "").replace("|", "/")


def is_global_numbering(section: str, part: str) -> bool:
    return section == part or section.startswith(f"{part}.")


def ecfr_part_url(version: str, part: str) -> str:
    return f"{ECFR_BASE_URL}/on/{version}/title-14/part-{part}"


def ecfr_doc_url(version: str, doc: dict) -> str:
    section = doc.get("section")
    if section is not None and _SECTION_URL_RE.match(section):
        return f"{ECFR_BASE_URL}/on/{version}/title-14/section-{section}"
    return ecfr_part_url(version, doc["part"])


def _source_callout(version: str, url: str, extra_lines: list[str] | None = None) -> str:
    lines = [
        "> [!info] Source",
        f"> eCFR Title 14, issue {version} — [view on eCFR]({url})",
    ]
    lines.extend(f"> {line}" for line in extra_lines or [])
    return "\n".join(lines)


def _part_value(part: str) -> int | str:
    return int(part) if part.isdigit() else part


def section_display(sec: dict) -> str:
    """``§ 91.155 — Basic VFR weather minimums`` (index display text)."""
    marker = sec["head_marker"] or ("§" if is_global_numbering(sec["section"], sec["part"]) else "")
    head = f"{marker} {sec['section']}" if marker else sec["section"]
    return f"{head} — {display_heading(sec['heading'])}"


def _labelled(label: str, text: str) -> str:
    return f"**{label}:** {escape_md(text)}"


def _pending_amendment_chunks(note: dict | None) -> list[str]:
    """The eCFR's "Link to an amendment published at …" pointers attached to
    an authority/source/editorial note (present only when the source carries
    one — see ``parsers.ecfr._parse_hed_pspace``)."""
    entries = (note or {}).get("amendment_notes") or []
    if not entries:
        return []
    return ["**Amendment notes:**", *(escape_md(entry) for entry in entries)]


def _source_notes_chunks(
    authority: str | None,
    lists: list[tuple[str, list[str]]],
    editorial_notes: list[dict],
) -> list[str]:
    chunks: list[str] = []
    if authority:
        chunks.append(_labelled("Section authority", authority))
    for label, entries in lists:
        if entries:
            chunks.append(f"**{label}:**")
            chunks.extend(escape_md(entry) for entry in entries)
    for note in editorial_notes:
        chunks.append(f"**{escape_md(note['heading'])}** {escape_md(note['text'])}")
        chunks.extend(_pending_amendment_chunks(note))
    return chunks


def _xref_chunks(
    content: list[dict],
    known_sections: set[str],
    self_section: str | None,
    known_parts: set[str] | None = None,
    self_part: str | None = None,
) -> list[str]:
    """Sections the text cites (natural order), then parts (part order).

    A number this document attributes to another CFR title anywhere in its
    text is never linked as Title 14, even from a bare ``§``/``part``
    elsewhere. Parts count only in their CFR-qualified forms (``part 121 of
    this chapter``, ``14 CFR part 121``): Title 14 text also says ``Part 1``
    of an ICAO Annex or an IEC standard, or heads an appendix's own parts.
    The document's own section and part are never listed.
    """
    tokens: list[str] = []
    banned: set[str] = set()
    parts: list[str] = []
    banned_parts: set[str] = set()
    for text in cites.collect_text(content):
        tokens.extend(cites.extract_citations(text))
        banned.update(cites.extract_other_title_citations(text))
        if known_parts:
            parts.extend(cites.extract_part_citations(text, qualified_only=True))
            banned_parts.update(cites.extract_other_title_parts(text))
    tokens = [token for token in tokens if token not in banned]
    parts = [part for part in parts if part not in banned_parts and part != self_part]
    resolved = cites.resolve(tokens, known_sections, exclude=self_section)
    items = [f"- [[{sec}|§ {sec}]]" for sec in resolved]
    for part in cites.resolve_parts(parts, known_parts or set()):
        items.append(f"- [[{naming.part_index_stem(part)}]]")
    if not items:
        return []
    return ["## Explicit Cross-References", "\n".join(items)]


def _official_text_chunks(content: list[dict], *, reserved: bool) -> list[str]:
    """``## Official Text`` section chunks; empty when there is nothing to say.

    ``[Reserved]`` is emitted only for documents the source itself marks
    reserved — a non-reserved document with no content (e.g. a section whose
    text exists only as a pending amendment link) must not gain fabricated
    wording (plan §32.1/§32.3); its note simply carries no Official Text
    section.
    """
    # Every definition carries a block id so notes can link the definition
    # itself (``[[1.1#^def-night]]``), whether or not it is a link target.
    chunks = render_blocks(content, definitions.block_ids(content))
    if chunks:
        return ["## Official Text", *chunks]
    if reserved:
        return ["## Official Text", escape_md("[Reserved]")]
    return []


def _defined_terms_chunks(doc: dict, index: definitions.DefinitionIndex | None) -> list[str]:
    """``## Defined Terms``: the definitions in force for this document that
    its official text uses (plan §12.2, §37).

    A lexical, Tier 2 relationship in its own section — never among the
    FAA's explicit cross-references. ``index`` is the compiled sources
    covering the document (``DefinitionLinks.index_for``). Sorted by term;
    each link lands on the definition's own block and names the section
    that defines it, so a part-local override reads as such.
    """
    if index is None:
        return []
    found = index.find(cites.collect_text(doc["content"]))
    # A definitions section never lists a wider definition of a term it
    # defines itself (§ 139.5's *Airport* is the one in force there).
    own = {
        label.casefold()
        for label in definitions.definition_labels(
            list(definitions.iter_definitions(doc["content"]))
        )
    }
    targets = sorted(
        (index.targets[key] for key in found if index.targets[key].label.casefold() not in own),
        key=lambda t: (t.label.casefold(), naming.natural_key(t.section), t.block_id),
    )
    if not targets:
        return []
    items = "\n".join(
        f"- [[{naming.section_stem(t.section)}#^{t.block_id}|{link_display(t.label)}]]"
        f" (§ {t.section})"
        for t in targets
    )
    return [definitions.SECTION_HEADING, items]


def build_section_note(
    sec: dict,
    aliases: list[str],
    known_sections: set[str],
    known_parts: set[str] | None = None,
    *,
    definitions_index: definitions.DefinitionIndex | None = None,
    related: enrich.RelatedIndex | None = None,
    related_targets: enrich.Targets | None = None,
    study: str | None = None,
) -> Note:
    part = sec["part"]
    section = sec["section"]
    version = sec["source"]["source_version"]
    global_num = is_global_numbering(section, part)
    marker = sec["head_marker"] or ("§" if global_num else "")
    disp = display_heading(sec["heading"])
    if global_num:
        citation = f"14 CFR {marker} {section}"
    elif marker:
        citation = f"14 CFR part {part}, {marker} {section}"
    else:
        citation = f"14 CFR part {part}, {section}"

    frontmatter: list[tuple[str, Value]] = [
        ("id", sec["id"]),
        ("type", "regulation"),
        ("citation", citation),
        ("title_number", sec["title_number"]),
        ("part", _part_value(part)),
        ("section", section),
        ("source", "ecfr"),
        ("source_version", version),
        ("canonical_hash", sec["canonical_hash"]),
        ("generated", True),
        ("title", disp),
    ]
    if aliases:
        frontmatter.append(("aliases", aliases))
    frontmatter.append(("tags", ["far", "regulation"]))
    frontmatter.append(("cssclasses", [TEXT_CSS_CLASS]))

    head = f"{marker} {section}" if marker else section
    chunks = [
        f"# {head} — {escape_md(disp)}",
        _source_callout(version, ecfr_doc_url(version, sec)),
        # The curated study aid (plan §39.4.7) precedes the text it summarizes,
        # labelled so it is never mistaken for it.
        *([study] if study else []),
        *_official_text_chunks(sec["content"], reserved=sec["reserved"]),
    ]
    source_notes = _source_notes_chunks(
        sec["section_authority"],
        [
            ("Citations", sec["citations"]),
            ("Approvals", sec["approvals"]),
            ("Amendment notes", sec["amendment_notes"]),
        ],
        sec["editorial_notes"],
    )
    if source_notes:
        chunks.extend(["## Source Notes", *source_notes])
    xrefs = _xref_chunks(sec["content"], known_sections, section, known_parts, sec["part"])
    chunks.extend(xrefs)
    chunks.extend(_defined_terms_chunks(sec, definitions_index))
    # Tier 4 last, visibly separate, and never repeating an explicit reference.
    chunks.extend(
        enrich.related_chunks(
            sec["id"], related, related_targets or {}, exclude=enrich.linked_stems(xrefs)
        )
    )

    return Note(
        kind="regulation",
        path_parts=(FAR_DIR, naming.part_folder_name(part), f"{naming.section_stem(section)}.md"),
        frontmatter=frontmatter,
        body="\n\n".join(chunks) + "\n",
    )


def build_appendix_note(
    apx: dict,
    aliases: list[str],
    known_sections: set[str],
    known_parts: set[str] | None = None,
    *,
    definitions_index: definitions.DefinitionIndex | None = None,
) -> Note:
    part = apx["part"]
    version = apx["source"]["source_version"]
    label = naming.appendix_label(part, apx["id"])
    stem = naming.appendix_stem(part, apx["id"])
    disp = display_heading(apx["heading"])

    frontmatter: list[tuple[str, Value]] = [
        ("id", apx["id"]),
        ("type", "appendix"),
        ("citation", f"14 CFR Part {part}, {label}"),
        ("title_number", apx["title_number"]),
        ("part", _part_value(part)),
        ("appendix", label),
        ("source", "ecfr"),
        ("source_version", version),
        ("canonical_hash", apx["canonical_hash"]),
        ("generated", True),
        ("title", disp),
    ]
    if aliases:
        frontmatter.append(("aliases", aliases))
    frontmatter.append(("tags", ["far", "regulation"]))
    frontmatter.append(("cssclasses", [TEXT_CSS_CLASS]))

    chunks = [
        f"# {escape_md(apx['heading'])}",
        _source_callout(version, ecfr_part_url(version, part)),
        *_official_text_chunks(apx["content"], reserved=apx["reserved"]),
    ]
    source_notes = _source_notes_chunks(
        apx["section_authority"],
        [
            ("Citations", apx["citations"]),
            ("Amendment notes", apx.get("amendment_notes") or []),
        ],
        apx["editorial_notes"],
    )
    if source_notes:
        chunks.extend(["## Source Notes", *source_notes])
    chunks.extend(_xref_chunks(apx["content"], known_sections, None, known_parts, apx["part"]))
    chunks.extend(_defined_terms_chunks(apx, definitions_index))

    return Note(
        kind="appendix",
        path_parts=(FAR_DIR, naming.part_folder_name(part), f"{stem}.md"),
        frontmatter=frontmatter,
        body="\n\n".join(chunks) + "\n",
    )


def _contents_chunks(part_doc: dict) -> list[str]:
    """The ``## Contents`` listing, mirroring ``children`` in document order."""
    chunks: list[str] = []
    items: list[str] = []

    def flush() -> None:
        if items:
            chunks.append("\n".join(items))
            items.clear()

    def emit(children: list[dict]) -> None:
        for child in children:
            doc_type = child.get("document_type")
            if doc_type == "cfr_section":
                display = link_display(section_display(child))
                items.append(f"- [[{naming.section_stem(child['section'])}|{display}]]")
            elif doc_type == "cfr_appendix":
                stem = naming.appendix_stem(child["part"], child["id"])
                display = link_display(display_heading(child["heading"]))
                items.append(f"- [[{stem}|{display}]]")
            elif child.get("type") == "subpart":
                flush()
                heading = f"### Subpart {child['label']} — {escape_md(child['heading'])}"
                chunks.append(heading)
                if child["authority"]:
                    chunks.append(_labelled("Authority", child["authority"]["text"]))
                    chunks.extend(_pending_amendment_chunks(child["authority"]))
                if child["source_note"]:
                    chunks.append(_labelled("Source", child["source_note"]["text"]))
                    chunks.extend(_pending_amendment_chunks(child["source_note"]))
                for note in child["editorial_notes"]:
                    chunks.append(f"**{escape_md(note['heading'])}** {escape_md(note['text'])}")
                    chunks.extend(_pending_amendment_chunks(note))
                emit(child["children"])
            elif child.get("type") == "subject_group":
                flush()
                chunks.append(f"**{escape_md(child['heading'])}**")
                emit(child["sections"])
            elif child.get("type") == "heading":
                flush()
                chunks.append(f"**{escape_md(child['text'])}**")
            else:
                kind = doc_type or child.get("type")
                raise BuildError(f"unknown part child {kind!r} in part {part_doc['part']!r}")
        flush()

    emit(part_doc["children"])
    return chunks


def build_part_index(part_doc: dict) -> Note:
    part = part_doc["part"]
    version = part_doc["source"]["source_version"]
    hierarchy = [
        escape_md(heading)
        for heading in (
            part_doc["subtitle_heading"],
            part_doc["chapter_heading"],
            part_doc["subchapter_heading"],
        )
        if heading
    ]

    frontmatter: list[tuple[str, Value]] = [
        ("id", part_doc["id"]),
        ("type", "index"),
        ("citation", f"14 CFR Part {part}"),
        ("title_number", part_doc["title_number"]),
        ("part", _part_value(part)),
        ("source", "ecfr"),
        ("source_version", version),
        ("canonical_hash", part_doc["canonical_hash"]),
        ("generated", True),
        ("title", part_doc["heading"]),
        ("tags", ["far"]),
    ]

    chunks = [
        f"# Part {part} — {escape_md(part_doc['heading'])}",
        _source_callout(version, ecfr_part_url(version, part), hierarchy),
    ]
    if part_doc["authority"]:
        chunks.append(_labelled("Authority", part_doc["authority"]["text"]))
        chunks.extend(_pending_amendment_chunks(part_doc["authority"]))
    if part_doc["source_note"]:
        chunks.append(_labelled("Source", part_doc["source_note"]["text"]))
        chunks.extend(_pending_amendment_chunks(part_doc["source_note"]))
    for note in part_doc["editorial_notes"]:
        chunks.append(f"**{escape_md(note['heading'])}** {escape_md(note['text'])}")
        chunks.extend(_pending_amendment_chunks(note))
    chunks.extend(render_blocks(part_doc["notes"]))
    for xref in part_doc["cross_references"]:
        chunks.append(f"**{escape_md(xref['heading'])}** {escape_md(xref['text'])}")
        chunks.extend(_pending_amendment_chunks(xref))
    if part_doc["reserved"]:
        chunks.append(escape_md("[Reserved]"))
    contents = _contents_chunks(part_doc)
    if contents:
        chunks.extend(["## Contents", *contents])

    return Note(
        kind="index",
        path_parts=(FAR_DIR, naming.part_folder_name(part), f"{naming.part_index_stem(part)}.md"),
        frontmatter=frontmatter,
        body="\n\n".join(chunks) + "\n",
    )


def build_title_index(part_docs: dict[str, dict], version: str, title_hash: str) -> Note:
    frontmatter: list[tuple[str, Value]] = [
        ("id", "cfr-14"),
        ("type", "index"),
        ("citation", "14 CFR"),
        ("title_number", 14),
        ("source", "ecfr"),
        ("source_version", version),
        ("canonical_hash", title_hash),
        ("generated", True),
        ("title", "Aeronautics and Space"),
        ("tags", ["far"]),
    ]

    chunks = [
        "# Title 14 — Aeronautics and Space",
        _source_callout(version, f"{ECFR_BASE_URL}/on/{version}/title-14"),
    ]
    last_chapter: str | None = None
    last_subchapter: tuple[str | None, str | None] = (None, None)
    items: list[str] = []

    def flush() -> None:
        if items:
            chunks.append("\n".join(items))
            items.clear()

    for part in sorted(part_docs, key=naming.part_sort_key):
        doc = part_docs[part]
        if doc["chapter"] != last_chapter:
            flush()
            chunks.append(f"## {escape_md(doc['chapter_heading'])}")
            last_chapter = doc["chapter"]
            last_subchapter = (None, None)
        subchapter = (doc["chapter"], doc["subchapter"])
        if doc["subchapter"] is not None and subchapter != last_subchapter:
            flush()
            chunks.append(f"### {escape_md(doc['subchapter_heading'])}")
        last_subchapter = subchapter
        display = link_display(f"Part {part} — {doc['heading']}")
        items.append(f"- [[{naming.part_index_stem(part)}|{display}]]")
    flush()

    return Note(
        kind="index",
        path_parts=(FAR_DIR, f"{TITLE_INDEX_STEM}.md"),
        frontmatter=frontmatter,
        body="\n\n".join(chunks) + "\n",
    )


def build_source_status(sources: dict[str, object]) -> Note:
    """``vault/Source Status.md`` from manifest state — accepted versions only.

    The manifest's ``last_checked_at`` is deliberately not rendered: it is
    the one volatile timestamp, and generated notes carry none (plan §32.10).
    """

    def current_through(name: str) -> str:
        state = sources.get(name)
        accepted = getattr(state, "accepted_version", None)
        effective = getattr(state, "effective_date", None)
        change = getattr(state, "change", None)
        if effective and change is not None:
            edition = "Basic" if change == 0 else f"Change {change}"
            return f"{edition} — effective {effective}"
        if accepted and effective:
            return f"{accepted} — effective {effective}"
        if accepted:
            return accepted
        if effective:
            return effective
        return "not yet ingested"

    rows = [
        ("eCFR Title 14", current_through("ecfr_title_14")),
        ("AIM", current_through("aim")),
        ("Pilot/Controller Glossary", current_through("pcg")),
        ("Private Pilot Airplane ACS", current_through("acs_private_airplane")),
    ]
    table = "\n".join(
        [
            "| Source | Current Through |",
            "| --- | --- |",
            *(f"| {name} | {value} |" for name, value in rows),
        ]
    )
    return Note(
        kind="status",
        path_parts=(f"{SOURCE_STATUS_STEM}.md",),
        frontmatter=[
            ("id", "source-status"),
            ("type", "status"),
            ("generated", True),
            ("title", "Source Status"),
        ],
        body="\n\n".join(["# Source Status", table]) + "\n",
    )


_CORPUS_LABELS = {
    "FAR": "FAR — Title 14 CFR",
    "AIM": "AIM — Aeronautical Information Manual",
    "PCG": "PCG — Pilot/Controller Glossary",
    "ACS": "ACS — Private Pilot Airplane Airman Certification Standards",
}


def _edition_link(corpus: str, version: str) -> str:
    if corpus == "FAR":
        return f"[{version}]({ECFR_BASE_URL}/on/{version}/title-14)"
    return version


def _compare_link(corpus: str, stem: str, before: str, after: str) -> str | None:
    """The eCFR's side-by-side view of a section across the two issues.

    The eCFR canonicalises the compare URL as newer → older. Only whole
    sections have such a page; appendices, ranges and part-local numbers
    do not, and other corpora offer no point-in-time access at all.
    """
    if corpus != "FAR" or not _SECTION_URL_RE.match(stem):
        return None
    return f"[compare on eCFR]({ECFR_BASE_URL}/compare/{after}/to/{before}/title-14/section-{stem})"


def _announcement_line(t: Transition) -> str:
    a = t.announcement
    if a is None:
        return (
            "No change record was available for this transition, so every change "
            "counted as unexplained."
        )
    unchanged = a.get("unchanged")
    quiet = "none"
    if isinstance(unchanged, list) and unchanged:
        quiet = ", ".join(str(x) for x in unchanged)
    record = str(a.get("record", "change record"))
    if record == "eCFR amendment index":
        head = (
            f"The eCFR amendment index ({a.get('since')} → {a.get('until')}) names "
            f"{a.get('amended', 0):,} amended and {a.get('removed', 0):,} removed document(s)"
        )
    elif record == "AIM Explanation of Changes":
        head = (
            f"The Explanation of Changes (effective {a.get('effective_date')}) announces "
            f"{a.get('announced', 0):,} paragraph(s) and mentions {a.get('mentioned', 0):,}"
        )
    elif record == "ACS Major Enhancements":
        head = (
            f"The Major Enhancements page names {a.get('added', 0):,} element code(s) added and "
            f"{a.get('removed', 0):,} removed across {a.get('tasks', 0):,} Task(s)"
        )
    else:
        head = f"The {record} was cross-checked"
    return f"{head}; announced but unchanged: {quiet}."


def _flag(announced: bool | None) -> str:
    if announced is None:
        return ""
    return " — announced" if announced else " — **not announced**"


def _render_transition(t: Transition, stems) -> list[str]:
    def link(stem: str, citation: str) -> str:
        text = escape_md(citation)
        return f"[[{stem}|{link_display(citation)}]]" if stem in stems else text

    lines = [
        f"### {t.before} → {t.after}",
        "",
        f"Edition {_edition_link(t.corpus, t.after)}: {t.published:,} published notes → "
        f"{t.planned:,} planned; content-changed {len(t.content_changed):,}, "
        f"provenance-only {t.provenance_only:,}, added {len(t.added):,}, "
        f"removed {len(t.removed):,}, moved {len(t.moved):,}.",
        "",
        _announcement_line(t),
    ]
    if t.accepted:
        flags = ", ".join(f"`{f}`" for f in t.accepted)
        lines += ["", f"Published over a change gate with {flags} (plan §38.5)."]
    if not t.any_content_change:
        lines += ["", "No note's official text changed."]
    if t.content_changed:
        lines += ["", f"**Content changed ({len(t.content_changed):,})**", ""]
        for n in t.content_changed:
            compare = _compare_link(t.corpus, n.stem, t.before, t.after)
            lines.append(
                f"- {link(n.stem, n.citation)}{_flag(n.announced)}"
                + (f" · {compare}" if compare else "")
            )
    if t.added:
        lines += ["", f"**Added ({len(t.added):,})**", ""]
        lines += [f"- {link(n.stem, n.citation)}" for n in t.added]
    if t.removed:
        lines += ["", f"**Removed ({len(t.removed):,})**", ""]
        lines += [f"- {escape_md(n.citation)}{_flag(n.announced)}" for n in t.removed]
    if t.moved:
        lines += ["", f"**Moved ({len(t.moved):,})**", ""]
        lines += [
            f"- {link(m.stem, m.citation)} — was {escape_md(m.from_citation)}" for m in t.moved
        ]
    return lines


def build_what_changed(history: History, stems) -> Note:
    """``vault/What Changed.md`` — the accepted edition transitions, note by note.

    Compiled from the committed change history (plan §38; ``data/changes/
    history.json``), which ``far-aim diff --record`` writes from the change
    ledger. A changed note links to its current note only while that note
    still exists (``stems``); older transitions may name notes since
    removed, which stay plain text so no generated link is ever broken.
    """
    intro = (
        "Every edition transition this vault has accepted, newest first per source, as "
        "the change ledger classified it when the new edition was compared with the "
        "published vault: a note is **content-changed** when the canonical hash of its "
        "official text moved, **provenance-only** when only the edition label did. "
        "*Announced* means the source's own change record — the eCFR amendment index, "
        "the AIM Explanation of Changes, the ACS Major Enhancements — names it; an "
        "unannounced change is real but unexplained by the source. "
        f"[[{SOURCE_STATUS_STEM}]] shows the editions in force."
    )
    sections: list[str] = [f"# {WHAT_CHANGED_STEM}", "", intro]
    any_corpus = False
    for corpus, label in _CORPUS_LABELS.items():
        transitions = history.for_corpus(corpus)
        if not transitions:
            continue
        any_corpus = True
        sections += ["", f"## {label}"]
        for t in transitions:
            sections += ["", *_render_transition(t, stems)]
    if not any_corpus:
        sections += ["", "No edition transition has been recorded yet."]
    return Note(
        kind="changelog",
        path_parts=(f"{WHAT_CHANGED_STEM}.md",),
        frontmatter=[
            ("id", "what-changed"),
            ("type", "changelog"),
            ("generated", True),
            ("title", WHAT_CHANGED_STEM),
        ],
        body="\n".join(sections) + "\n",
    )


def build_home(
    *,
    has_aim: bool,
    has_pcg: bool,
    has_concepts: bool = False,
    has_definitions: bool = False,
    has_acs: bool = False,
    has_prep: bool = False,
) -> Note:
    """``vault/Home.md`` — the vault's entry point and reader's guide (plan §22 Phase 7).

    Static navigation and orientation only: edition details live in ``Source
    Status`` so this note never changes on a source update. Corpus links and
    the prose that describes a layer appear only for the layers actually
    built (a FAR-only build must not emit broken links or describe notes it
    did not render); the curated entry links always verify because their
    stems are registered unconditionally (:data:`CURATED_ENTRIES`).
    """
    sources = [f"- [[{TITLE_INDEX_STEM}|Title 14, Code of Federal Regulations (the FARs)]]"]
    if has_aim:
        sources.append("- [[AIM|Aeronautical Information Manual]]")
    if has_pcg:
        sources.append("- [[PCG|Pilot/Controller Glossary]]")
    if has_acs:
        sources.append(
            "- [[ACS Private Pilot Airplane|Private Pilot for Airplane Category Airman "
            "Certification Standards (ACS)]]"
        )
    sources.append(f"- [[{SOURCE_STATUS_STEM}]] — the editions this vault is built from")
    sources.append(
        f"- [[{WHAT_CHANGED_STEM}]] — what each accepted edition changed, note by note"
    )

    # Orientation: what each folder is, who writes it, and when to open it.
    generated = [
        "- `FAR/` — Title 14 CFR, one note per section named by citation "
        "(`91.155`), plus one index per part. This is the regulation itself."
    ]
    if has_aim:
        generated.append(
            "- `AIM/` — the Aeronautical Information Manual, one note per "
            "paragraph named by citation (`4-1-9`), figures embedded. "
            "Procedures and guidance, not regulation."
        )
    if has_pcg:
        generated.append(
            "- `PCG/` — the Pilot/Controller Glossary, one note per term, named "
            "by the term. Definitions as controllers and the AIM use them."
        )
    if has_acs:
        generated.append(
            "- `ACS/` — the Private Pilot for Airplane Category Airman Certification "
            "Standards, one note per Task named by its code (`PA.I.A`), every "
            "Knowledge, Risk Management and Skill element verbatim. What the "
            "knowledge test samples and the checkride examines."
        )
    if has_prep:
        generated.append(
            "- `Prep/` — the Private Pilot exam-prep layer: [[Private Pilot Prep]] "
            "(coverage of the ACS, study entries by training stage), the Part 61 "
            "and Part 91 number-pattern maps, a Numbers Sheet, a Where Do I Look "
            "index, a Reading Path, Oral Prep scenarios per Area of Operation, an "
            "ACS Checklist to copy into `Study/`, and an Anki import file under "
            "`anki/`. Rendered from curated files; covered regulations and AIM "
            "paragraphs also open with a labelled study aid."
        )
    if has_concepts:
        generated.append(
            "- `Concepts/` — one note per study concept: what it builds on, and "
            "the regulations, AIM guidance and glossary terms that define it. "
            "Rendered from the curated concept graph, so edit the graph, not "
            "the notes. Start at the [[Concept Map]] for a suggested study "
            "order."
        )
    curated = [
        "- [[Collections]] — reading lists for one certificate, rating or "
        "operation: a subject page per topic, each a curated list of links "
        "into the official notes. Use one as a checklist of what to read.",
        "- [[Topics]] — one concept followed across every source: where it is "
        "defined, every rule built on the definition, and the AIM guidance "
        "around it. Use one when a single idea turns up in many places.",
        "- [[Study]] — freeform working notes: lesson debriefs, checkride "
        "questions, scratch calculations. Organize it however you like.",
    ]

    # Anatomy of an official-text note, top to bottom.
    anatomy = [
        "- A **Source** callout naming the edition and linking the official "
        "page, so every note can be checked against its origin.",
        "- The **official text**, verbatim, as a nested list that mirrors the "
        "paragraph hierarchy. Headings are display-only; wording is never "
        "altered.",
        "- **Explicit Cross-References** — the sections and parts the text "
        "itself cites, linked when the target note exists."
        + (
            " Glossary terms list their own See/Refer references under **See Also** instead."
            if has_pcg
            else ""
        ),
    ]
    if has_definitions:
        anatomy.append(
            "- **Defined Terms** (FAR notes only) — the definitions in force "
            "for the section that its text uses: 14 CFR Part 1's chapter-wide "
            "terms and abbreviations, and the part's or subpart's own "
            "definitions section where it has one (a part's definition "
            "outranks Part 1's). Each is linked to the definition itself and "
            "names the section that defines it."
        )
    if has_aim and has_pcg:
        anatomy.append(
            "- **Glossary Terms** (AIM notes only) — the glossary terms the "
            "paragraph uses. FAR notes carry none, because the regulation "
            "defines its own vocabulary in Part 1 and glossary definitions "
            "can differ."
        )
    if has_concepts:
        anatomy.append(
            "- **Related (derived)** — similarity-based suggestions between "
            "regulations and AIM paragraphs. A study aid, never a citation: "
            "the text does not refer to these notes."
        )

    finding = [
        "- **Search** any citation (`91.155`, `AIM 4-1-9`) or heading — "
        "citation forms and headings are note aliases, so the quick switcher "
        "finds a section by number or by name.",
        "- **Backlinks** on any note list every note that cites it — open a "
        "glossary term or a definition to see everything that depends on it.",
        "- **Follow the links at the bottom** of a note before searching: "
        "the cross-references are what the text itself points to.",
    ]
    if has_acs:
        finding.append(
            "- **Search an ACS code** (`PA.I.A.K1`) from a knowledge-test report "
            "to land on the element itself, inside its Task, with the regulations "
            "the Task references."
        )

    writing = [
        "- Write in [[Study]], add a page under [[Topics]], or copy the "
        "[[Collections]] layout for a new certificate. These folders are "
        "never touched by a rebuild.",
        "- Link by citation — double square brackets around the number, "
        "`91.155` — or transclude a passage by putting `!` in front of such a "
        "link, instead of retyping a rule: official wording then lives in one "
        "place, and your note appears in the rule's backlinks.",
        "- Do not edit generated notes: the next rebuild overwrites them. "
        "A wrong link or parse belongs in the pipeline, not the vault.",
    ]

    chunks = [
        "# FAR/AIM Knowledge Vault",
        "Reference notes generated from official U.S. aviation sources, plus a"
        " curated study layer. Official wording is never altered; every"
        " generated note records the source edition it came from.",
        "## Sources",
        "\n".join(sources),
        "## What is here",
        "Two kinds of note live side by side. **Generated** notes hold the"
        " official text and are rewritten on every rebuild; **curated** notes"
        " are written by hand, point into the generated ones, and are never"
        " touched by a rebuild.",
        "Generated:",
        "\n".join(generated),
        "Curated:",
        "\n".join(curated),
        "## Where to start",
        (
            "Pick a [[Collections|collection]] for your certificate and read its"
            " subject pages in order, or follow the [[Concept Map]] and open each"
            " concept's prerequisites first. Either route ends at the official text."
            if has_concepts
            else "Pick a [[Collections|collection]] for your certificate and read"
            " its subject pages in order; every page ends at the official text."
        )
        + (
            " Preparing for the Private Pilot written or checkride: start at"
            " [[Private Pilot Prep]]."
            if has_prep
            else ""
        ),
        "## Reading a note",
        "Every regulation"
        + (" and AIM paragraph" if has_aim else "")
        + " note has the same shape, top to bottom:",
        "\n".join(anatomy),
        "## Finding things",
        "\n".join(finding),
        "## Writing your own notes",
        "\n".join(writing),
    ]
    return Note(
        kind="home",
        path_parts=(f"{HOME_STEM}.md",),
        frontmatter=[
            ("id", "home"),
            ("type", "home"),
            ("generated", True),
            ("title", "FAR/AIM Knowledge Vault"),
        ],
        body="\n\n".join(chunks) + "\n",
    )
