"""Vault build orchestration: plan, verify, sync (plan §22 Phase 3).

The build renders every note in memory first and verifies the whole plan —
link resolution, counts, filename policy, frontmatter schemas — before a
single byte is written (plan §32.13). Sync then writes only changed files,
deletes stale generated notes, and never touches curated material
(plan §32.5): a file is provably generator-owned only if its frontmatter
says ``generated: true``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from far_aim.config import Config
from far_aim.generate import (
    BuildError,
    acs_notes,
    aim_notes,
    concept_notes,
    enrich,
    naming,
    notes,
    pcg_notes,
    prep_notes,
)
from far_aim.generate.aim_markdown import collect_asset_names
from far_aim.generate.aim_markdown import collect_text as collect_aim_text
from far_aim.generate.enrich import EnrichmentLayer
from far_aim.generate.frontmatter import emit_frontmatter, frontmatter_defect
from far_aim.history import History
from far_aim.links import definitions, glossary, semantic, study
from far_aim.links.citations import collect_text as collect_far_text
from far_aim.models import acs as acs_model
from far_aim.models import aim as aim_model
from far_aim.models import cfr as cfr_model
from far_aim.models import pcg as pcg_model
from far_aim.parsers import acs as acs_parser
from far_aim.parsers import aim as aim_parser
from far_aim.parsers import ecfr as ecfr_parser
from far_aim.parsers import pcg as pcg_parser

_WIKILINK_TARGET_RE = re.compile(r"\[\[([^\]|#]+)")
_WIKILINK_BLOCK_RE = re.compile(r"\[\[([^\]|#]+)#\^([A-Za-z0-9-]+)")
_GENERATED_MARKER = "generated: true"
# Binary assets carry no frontmatter, so generator ownership is recorded in
# a ledger inside the assets directory: filename → sha256 of the bytes the
# generator wrote. Only files the ledger lists (with unchanged bytes) are
# ever deleted or overwritten; anything else in the directory is curated.
ASSET_LEDGER = ".generated.json"
# The ledger proves its own ownership the way notes do with frontmatter: a
# file at the reserved path without this marker is curated and never touched.
_LEDGER_MARKER = "far_aim_asset_ledger"


@dataclass
class Registry:
    """Everything the render pass needs to link and alias globally."""

    section_numbers: set[str] = field(default_factory=set)
    part_numbers: set[str] = field(default_factory=set)
    stems: dict[str, tuple[str, ...]] = field(default_factory=dict)
    aliases: dict[str, list[str]] = field(default_factory=dict)
    section_count: int = 0
    appendix_count: int = 0
    # FAR: section id → (stem, display) link targets (derived links, concepts).
    far_targets: dict[str, tuple[str, str]] = field(default_factory=dict)
    # AIM: id → (stem, display) link targets, note count, asset filenames.
    aim_targets: dict[str, tuple[str, str]] = field(default_factory=dict)
    aim_note_count: int = 0
    aim_assets: set[str] = field(default_factory=set)
    # PCG: id → (stem, display) link targets and note count.
    pcg_targets: dict[str, tuple[str, str]] = field(default_factory=dict)
    pcg_note_count: int = 0
    # ACS (plan §39): id → (stem, display) link targets, note count, and every
    # element code the layer holds (block-link targets on task notes).
    acs_targets: dict[str, tuple[str, str]] = field(default_factory=dict)
    acs_note_count: int = 0
    acs_element_codes: set[str] = field(default_factory=set)
    # Enrichment (plan §36): concept note count (incl. the Concept Map) and
    # the curated stems on disk registered as link targets only.
    concept_note_count: int = 0
    curated_stems: set[str] = field(default_factory=set)
    # Phase 10b (plan §39.4): generated exam-prep notes under Prep/, and the
    # non-note exports there (the Anki file, plan §39.5).
    prep_note_count: int = 0
    prep_export_count: int = 0


@dataclass(frozen=True)
class AimLayer:
    """The verified canonical AIM layer plus the archived figure bytes."""

    docs: dict[str, dict]
    title_hash: str
    assets: dict[str, bytes]


@dataclass(frozen=True)
class PcgLayer:
    """The verified canonical PCG layer, plus the committed glossary gate."""

    docs: dict[str, dict]
    title_hash: str
    gate: glossary.Gate = field(default_factory=glossary.Gate)


@dataclass(frozen=True)
class AcsLayer:
    """The verified canonical ACS layer (plan §39.2)."""

    docs: dict[str, dict]
    title_hash: str


def _iter_acs_documents(docs: dict[str, dict]):
    """(kind, document) for every ACS note-bearing document, in document order."""
    areas = sorted(
        (d for d in docs.values() if d.get("document_type") == acs_model.DOCUMENT_TYPE_AREA),
        key=lambda d: d["number"],
    )
    for area in areas:
        yield "area", area
        for task in area["tasks"]:
            yield "task", task
    appendices = sorted(
        (d for d in docs.values() if d.get("document_type") == acs_model.DOCUMENT_TYPE_APPENDIX),
        key=lambda d: d["number"],
    )
    for appendix in appendices:
        yield "appendix", appendix
    for key, doc in docs.items():
        kind = doc.get("document_type")
        if kind not in (
            acs_model.DOCUMENT_TYPE_AREA,
            acs_model.DOCUMENT_TYPE_APPENDIX,
            acs_model.DOCUMENT_TYPE_PUBLICATION,
        ):
            raise BuildError(f"unknown ACS document type {kind!r} in {key!r}")


def _iter_pcg_terms(docs: dict[str, dict]):
    """Term documents of the PCG layer, in letter/document order."""
    for key in sorted(docs):
        doc = docs[key]
        kind = doc.get("document_type")
        if kind == pcg_model.DOCUMENT_TYPE_LETTER:
            yield from doc["terms"]
        elif kind == pcg_model.DOCUMENT_TYPE_PUBLICATION:
            continue  # rendered into the PCG index note, not a note of its own
        else:
            raise BuildError(f"unknown PCG document type {kind!r} in {key!r}")


def _iter_aim_documents(docs: dict[str, dict]):
    """(kind, document) for every AIM note-bearing document, in citation order."""
    for key in sorted(docs, key=_aim_doc_key):
        doc = docs[key]
        kind = doc.get("document_type")
        if kind == aim_model.DOCUMENT_TYPE_CHAPTER:
            yield "chapter", doc
            for section in doc["sections"]:
                yield "section", section
                for para in section["paragraphs"]:
                    yield "paragraph", para
        elif kind == aim_model.DOCUMENT_TYPE_APPENDIX:
            yield "appendix", doc
        elif kind == aim_model.DOCUMENT_TYPE_PUBLICATION:
            continue  # rendered into the AIM index note, not a note of its own
        else:
            raise BuildError(f"unknown AIM document type {kind!r} in {key!r}")


def _aim_doc_key(key: str) -> tuple[int, int]:
    doc_kind, _, number = key.partition("-")
    if doc_kind == "publication":
        return (-1, 0)
    return (0 if doc_kind == "chapter" else 1, int(number))


def aim_asset_hashes(docs: dict[str, dict]) -> dict[str, str]:
    """Figure asset filename → sha256 recorded in the canonical AIM layer.

    The same file referenced with two different checksums is a defect: the
    vault can hold only one asset under that name.
    """
    hashes: dict[str, str] = {}

    def record(src: str, sha: str) -> None:
        name = src.rsplit("/", 1)[-1]
        if hashes.setdefault(name, sha) != sha:
            raise BuildError(f"AIM figure {name!r} is referenced with two different checksums")

    def walk(blocks: list[dict]) -> None:
        for block in blocks:
            kind = block["type"]
            if kind == "figure":
                if "blocks" in block:
                    walk(block["blocks"])
                else:
                    record(block["image"]["source"]["src"], block["image"]["sha256"])
            elif kind == "image":
                record(block["source"]["src"], block["sha256"])
            elif kind == "list":
                for item in block["items"]:
                    walk(item["blocks"])
            elif kind == "note":
                walk(block["blocks"])
            elif kind == "table":
                for rows in (block["header_rows"], block["rows"], block["foot_rows"]):
                    for row in rows:
                        for cell in row:
                            walk(cell["blocks"])

    for kind, doc in _iter_aim_documents(docs):
        if kind != "chapter":
            walk(doc["content"])
    for blocks in _publication_blocks(docs):
        walk(blocks)
    return hashes


def _publication_blocks(docs: dict[str, dict]) -> list[list[dict]]:
    """Block lists of the ``aim_publication`` document (index front matter), if any."""
    for doc in docs.values():
        if doc.get("document_type") == aim_model.DOCUMENT_TYPE_PUBLICATION:
            return [doc["description"], doc["summary"]]
    return []


def _iter_documents(part_doc: dict):
    """Sections and appendices of a part, in document order."""

    def walk(children: list[dict]):
        for child in children:
            doc_type = child.get("document_type")
            if doc_type in (cfr_model.DOCUMENT_TYPE_SECTION, cfr_model.DOCUMENT_TYPE_APPENDIX):
                yield child
            elif child.get("type") == "subpart":
                yield from walk(child["children"])
            elif child.get("type") == "subject_group":
                yield from walk(child["sections"])
            elif child.get("type") == "heading":
                continue
            else:
                kind = doc_type or child.get("type")
                raise BuildError(f"unknown part child {kind!r} in part {part_doc['part']!r}")

    yield from walk(part_doc["children"])


def _add_stem(
    registry: Registry,
    seen: dict[str, str],
    stem: str,
    parts: tuple[str, ...],
    *,
    pattern: re.Pattern[str] = naming.STEM_RE,
) -> None:
    if not pattern.match(stem) or stem.endswith((" ", ".")):
        raise BuildError(f"filename stem violates naming policy: {stem!r}")
    folded = stem.casefold()
    if folded in seen:
        raise BuildError(f"filename collision: {stem!r} vs {seen[folded]!r}")
    seen[folded] = stem
    registry.stems[stem] = parts


def build_registry(
    docs: dict[str, dict],
    aim: AimLayer | None = None,
    pcg: PcgLayer | None = None,
    enrichment: EnrichmentLayer | None = None,
    acs: AcsLayer | None = None,
) -> Registry:
    """Pass 1: stems, link targets, and alias candidates for every note.

    All corpora share one namespace: filename stems and aliases are checked
    for uniqueness across FAR, AIM, PCG and the concept notes together
    (plan §17.4). Curated notes on disk join as link targets only.
    """
    registry = Registry()
    seen: dict[str, str] = {}
    citation_aliases: dict[str, list[str]] = {}
    heading_candidates: dict[str, str] = {}

    _add_stem(
        registry, seen, notes.TITLE_INDEX_STEM, (notes.FAR_DIR, f"{notes.TITLE_INDEX_STEM}.md")
    )
    _add_stem(registry, seen, notes.SOURCE_STATUS_STEM, (f"{notes.SOURCE_STATUS_STEM}.md",))
    _add_stem(registry, seen, notes.HOME_STEM, (f"{notes.HOME_STEM}.md",))
    _add_stem(registry, seen, notes.WHAT_CHANGED_STEM, (f"{notes.WHAT_CHANGED_STEM}.md",))
    # Curated entry notes are link targets, not planned files: registering
    # them lets generated notes link there and keeps their names out of the
    # alias namespace (a heading alias equal to "Collections" must drop).
    for stem, parts in notes.CURATED_ENTRIES:
        _add_stem(registry, seen, stem, parts)
    if enrichment is not None:
        _register_enrichment(registry, seen, enrichment, docs, acs is not None)
    if aim is not None:
        _register_aim(registry, seen, citation_aliases, heading_candidates, aim)
    if pcg is not None:
        _register_pcg(registry, seen, citation_aliases, heading_candidates, pcg)
    if acs is not None:
        _register_acs(registry, seen, citation_aliases, acs)
    for part, doc in docs.items():
        folder = naming.part_folder_name(part)
        stem = naming.part_index_stem(part)
        _add_stem(registry, seen, stem, (notes.FAR_DIR, folder, f"{stem}.md"))
        registry.part_numbers.add(part)
        for child in _iter_documents(doc):
            if child["document_type"] == cfr_model.DOCUMENT_TYPE_SECTION:
                registry.section_count += 1
                section = child["section"]
                stem = naming.section_stem(section)
                _add_stem(registry, seen, stem, (notes.FAR_DIR, folder, f"{stem}.md"))
                registry.section_numbers.add(section)
                registry.far_targets[child["id"]] = (stem, notes.section_display(child))
                cite: list[str] = []
                marker = child["head_marker"]
                if marker:
                    cite.append(f"{marker} {section}")
                elif notes.is_global_numbering(section, part):
                    cite.append(f"§ {section}")
                if notes.is_global_numbering(section, part):
                    cite.append(f"14 CFR {section}")
                citation_aliases[child["id"]] = cite
                heading_candidates[child["id"]] = notes.display_heading(child["heading"])
            else:
                registry.appendix_count += 1
                stem = naming.appendix_stem(part, child["id"])
                _add_stem(registry, seen, stem, (notes.FAR_DIR, folder, f"{stem}.md"))
                citation_aliases[child["id"]] = []
                heading_candidates[child["id"]] = notes.display_heading(child["heading"])

    _resolve_alias_collisions(registry, citation_aliases, heading_candidates)
    if enrichment is not None and enrichment.concepts is not None:
        # A concept title equal to a heading would silently strip that
        # note's alias (stems win); make the collision loud instead.
        headings = {h.casefold(): h for h in heading_candidates.values()}
        for alias_list in registry.aliases.values():
            headings.update((a.casefold(), a) for a in alias_list)
        for concept in enrichment.concepts.concepts:
            clash = headings.get(concept.title.casefold())
            if clash is not None:
                raise BuildError(
                    f"concept title {concept.title!r} collides with the note heading or "
                    f"alias {clash!r}; rename the concept in {concept_notes.CONCEPTS_SOURCE}"
                )
    return registry


def _register_enrichment(
    registry: Registry,
    seen: dict[str, str],
    enrichment: EnrichmentLayer,
    docs: dict[str, dict],
    has_acs: bool,
) -> None:
    """Concept notes are planned files; curated notes on disk are link targets.

    Curated stems are registered permissively: no naming-policy check (the
    files are the user's, not the generator's) and a stem already taken by
    a generated note is simply left to that note — the link resolves either
    way, and the full-title test is where such collisions are reported.
    """
    for stem in sorted(enrichment.curated_notes):
        folded = stem.casefold()
        if folded in seen:
            continue
        seen[folded] = stem
        registry.stems[stem] = enrichment.curated_notes[stem]
        registry.curated_stems.add(stem)
    if enrichment.study is not None:
        present = [p for p in prep_notes.MAP_PARTS if p in docs]
        oral_areas = enrichment.study.oral_areas() if has_acs else []
        for stem, parts in prep_notes.prep_paths(present, oral_areas, has_acs):
            _add_stem(registry, seen, stem, parts)
            registry.prep_note_count += 1
        registry.prep_export_count += 1  # the Anki import file
    if enrichment.concepts is None:
        return
    map_stem = concept_notes.CONCEPT_MAP_STEM
    _add_stem(registry, seen, map_stem, (concept_notes.CONCEPTS_DIR, f"{map_stem}.md"))
    registry.concept_note_count += 1
    for concept in enrichment.concepts.concepts:
        _add_stem(registry, seen, concept.title, concept_notes.concept_path(concept))
        registry.concept_note_count += 1


def _register_aim(
    registry: Registry,
    seen: dict[str, str],
    citation_aliases: dict[str, list[str]],
    heading_candidates: dict[str, str],
    aim: AimLayer,
) -> None:
    index_stem = aim_notes.AIM_INDEX_STEM
    _add_stem(registry, seen, index_stem, (aim_notes.AIM_DIR, f"{index_stem}.md"))
    registry.aim_note_count += 1
    for kind, doc in _iter_aim_documents(aim.docs):
        registry.aim_note_count += 1
        if kind == "chapter":
            stem = naming.aim_chapter_stem(doc["chapter"])
            folder = naming.aim_chapter_folder(doc["chapter"])
            _add_stem(registry, seen, stem, (aim_notes.AIM_DIR, folder, f"{stem}.md"))
            registry.aim_targets[doc["id"]] = (stem, aim_notes.chapter_display(doc))
            citation_aliases[doc["id"]] = []
        elif kind == "section":
            stem = naming.aim_section_stem(doc["chapter"], doc["section"])
            folder = naming.aim_chapter_folder(doc["chapter"])
            _add_stem(registry, seen, stem, (aim_notes.AIM_DIR, folder, f"{stem}.md"))
            registry.aim_targets[doc["id"]] = (stem, aim_notes.section_display(doc))
            citation_aliases[doc["id"]] = []
            collect_asset_names(doc["content"], registry.aim_assets)
        elif kind == "paragraph":
            stem = naming.aim_paragraph_stem(doc["paragraph"])
            folder = naming.aim_chapter_folder(doc["chapter"])
            _add_stem(registry, seen, stem, (aim_notes.AIM_DIR, folder, f"{stem}.md"))
            registry.aim_targets[doc["id"]] = (stem, aim_notes.paragraph_display(doc))
            citation_aliases[doc["id"]] = [f"AIM {doc['paragraph']}"]
            collect_asset_names(doc["content"], registry.aim_assets)
        else:
            stem = naming.aim_appendix_stem(doc["appendix"])
            _add_stem(
                registry, seen, stem, (aim_notes.AIM_DIR, aim_notes.APPENDICES_DIR, f"{stem}.md")
            )
            registry.aim_targets[doc["id"]] = (stem, aim_notes.appendix_display(doc))
            citation_aliases[doc["id"]] = []
            collect_asset_names(doc["content"], registry.aim_assets)
        heading_candidates[doc["id"]] = doc["heading"]
    for blocks in _publication_blocks(aim.docs):
        collect_asset_names(blocks, registry.aim_assets)
    missing = sorted(registry.aim_assets - set(aim.assets))
    if missing:
        raise BuildError(f"AIM figures missing from the archived snapshot: {missing[:5]}")
    # Asset filenames are link targets too (``![[file]]`` embeds).
    for name in sorted(registry.aim_assets):
        _add_stem(
            registry,
            seen,
            name,
            (aim_notes.AIM_DIR, aim_notes.ASSETS_DIR, name),
            pattern=naming.ASSET_NAME_RE,
        )


def _register_pcg(
    registry: Registry,
    seen: dict[str, str],
    citation_aliases: dict[str, list[str]],
    heading_candidates: dict[str, str],
    pcg: PcgLayer,
) -> None:
    index_stem = pcg_notes.PCG_INDEX_STEM
    _add_stem(registry, seen, index_stem, (pcg_notes.PCG_DIR, f"{index_stem}.md"))
    registry.pcg_note_count += 1
    for term_doc in _iter_pcg_terms(pcg.docs):
        registry.pcg_note_count += 1
        term = term_doc["term"]
        stem = naming.pcg_term_stem(term)
        folder = naming.pcg_letter_folder(term_doc["letter"].lower())
        _add_stem(
            registry,
            seen,
            stem,
            (pcg_notes.PCG_DIR, folder, f"{stem}.md"),
            pattern=naming.PCG_STEM_RE,
        )
        registry.pcg_targets[term_doc["id"]] = (stem, pcg_notes.term_display(term_doc))
        citation_aliases[term_doc["id"]] = []
        # The verbatim term is an alias candidate when sanitization changed
        # it — filtered through the global collision rule like heading
        # aliases (plan §17.4): a reserved term's verbatim form can equal
        # another note's stem (the term ``AIM`` vs the AIM index note), and
        # an ambiguous alias must be dropped, not emitted.
        if term != stem:
            heading_candidates[term_doc["id"]] = term


def _register_acs(
    registry: Registry,
    seen: dict[str, str],
    citation_aliases: dict[str, list[str]],
    acs: AcsLayer,
) -> None:
    """ACS notes are named by code; titles are display text, never aliases (§39.1)."""
    folder = (acs_notes.ACS_DIR, acs_notes.ACS_FOLDER)
    index_stem = acs_notes.ACS_INDEX_STEM
    _add_stem(registry, seen, index_stem, (*folder, f"{index_stem}.md"))
    registry.acs_note_count += 1
    for kind, doc in _iter_acs_documents(acs.docs):
        registry.acs_note_count += 1
        if kind == "area":
            stem = acs_notes.area_stem(doc["code"])
            display = acs_notes.area_display(doc)
        elif kind == "task":
            stem = acs_notes.task_stem(doc["code"])
            display = f"{doc['code']} — {doc['title']}"
            for section in ("knowledge", "risk", "skills"):
                for element in doc[section]["elements"]:
                    code = element["code"]
                    if code in registry.acs_element_codes:
                        raise BuildError(f"ACS element code {code} appears twice")
                    registry.acs_element_codes.add(code)
        else:
            stem = acs_notes.appendix_stem(doc["number"])
            display = acs_notes.appendix_display(doc)
        _add_stem(registry, seen, stem, (*folder, f"{stem}.md"))
        registry.acs_targets[doc["id"]] = (stem, display)
        citation_aliases[doc["id"]] = []


def _resolve_alias_collisions(
    registry: Registry,
    citation_aliases: dict[str, list[str]],
    heading_candidates: dict[str, str],
) -> None:
    """Global alias uniqueness (plan §17.4): ambiguous heading aliases drop.

    Citation-form aliases are collision-free by section-number uniqueness;
    a heading alias survives only if no other note claims the same name.
    """
    taken = {stem.casefold() for stem in registry.stems}
    for aliases in citation_aliases.values():
        taken.update(alias.casefold() for alias in aliases)
    counts: dict[str, int] = {}
    for candidate in heading_candidates.values():
        folded = candidate.casefold()
        counts[folded] = counts.get(folded, 0) + 1
    for note_id, cite in citation_aliases.items():
        aliases = list(cite)
        heading = heading_candidates.get(note_id)
        if heading is not None:
            folded = heading.casefold()
            if counts[folded] == 1 and folded not in taken:
                aliases.append(heading)
        registry.aliases[note_id] = aliases


def assemble_note(note: notes.Note) -> bytes:
    """Schema-check a note and render its exact on-disk bytes."""
    defect = frontmatter_defect(note.kind, note.frontmatter)
    if defect is not None:
        raise BuildError(f"{'/'.join(note.path_parts)}: frontmatter: {defect}")
    text = emit_frontmatter(note.frontmatter) + "\n" + note.body
    if "\r" in text:
        raise BuildError(f"{'/'.join(note.path_parts)}: carriage return in output")
    return text.encode("utf-8")


def plan_vault(
    docs: dict[str, dict],
    version: str,
    title_hash: str,
    sources: dict[str, object],
    aim: AimLayer | None = None,
    pcg: PcgLayer | None = None,
    enrichment: EnrichmentLayer | None = None,
    definitions_gate: definitions.DefinitionsGate | None = None,
    acs: AcsLayer | None = None,
    history: History | None = None,
) -> dict[tuple[str, ...], bytes]:
    """Render the complete vault in memory and verify it (nothing written).

    The plan maps vault-relative path parts to bytes: Markdown notes plus,
    when an AIM layer is given, the archived figure assets it embeds.
    ``definitions_gate`` curates the FAR defined-term links; it is used only
    when ``docs`` hold a definitions source (an empty gate otherwise stands
    in, for partial builds and tests).
    """
    registry = build_registry(docs, aim, pcg, enrichment, acs)
    plan: dict[tuple[str, ...], bytes] = {}
    related = _verified_related(enrichment, registry, title_hash, aim)
    study_context = _study_context(enrichment, registry, docs, aim, acs)
    callouts: dict[str, str] = {}
    if study_context is not None and study_context.guide is not None:
        callouts = {
            stem: prep_notes.study_callout(entry, study_context)
            for stem, entry in study_context.guide.entries.items()
        }
    related_targets = {**registry.far_targets, **registry.aim_targets}
    definition_links = definitions.DefinitionLinks.build(docs, definitions_gate)

    def add(note: notes.Note) -> None:
        if note.path_parts in plan:
            raise BuildError(f"duplicate note path {'/'.join(note.path_parts)}")
        plan[note.path_parts] = assemble_note(note)

    for part in sorted(docs, key=naming.part_sort_key):
        doc = docs[part]
        add(notes.build_part_index(doc))
        for child in _iter_documents(doc):
            aliases = registry.aliases[child["id"]]
            if child["document_type"] == cfr_model.DOCUMENT_TYPE_SECTION:
                add(
                    notes.build_section_note(
                        child,
                        aliases,
                        registry.section_numbers,
                        registry.part_numbers,
                        definitions_index=(
                            definition_links.index_for(child, doc) if definition_links else None
                        ),
                        related=related,
                        related_targets=related_targets,
                        study=callouts.get(child["section"]),
                    )
                )
            else:
                add(
                    notes.build_appendix_note(
                        child,
                        aliases,
                        registry.section_numbers,
                        registry.part_numbers,
                        definitions_index=(
                            definition_links.index_for(child, doc) if definition_links else None
                        ),
                    )
                )
    add(notes.build_title_index(docs, version, title_hash))
    add(notes.build_source_status(sources))
    add(notes.build_what_changed(history if history is not None else History(), registry.stems))
    has_concepts = enrichment is not None and enrichment.concepts is not None
    add(
        notes.build_home(
            has_aim=aim is not None,
            has_pcg=pcg is not None,
            has_concepts=has_concepts,
            has_definitions=definition_links is not None,
            has_acs=acs is not None,
            has_prep=study_context is not None and study_context.guide is not None,
        )
    )

    glossary_index = glossary.GlossaryIndex.build(pcg.docs, pcg.gate) if pcg is not None else None
    if aim is not None:
        targets = registry.aim_targets
        far = aim_notes.FarTargets(
            sections=frozenset(registry.section_numbers),
            parts=frozenset(registry.part_numbers),
        )
        glossary_links = None
        if pcg is not None and glossary_index is not None:
            glossary_links = aim_notes.GlossaryLinks(glossary_index, registry.pcg_targets)
        for kind, doc in _iter_aim_documents(aim.docs):
            aliases = registry.aliases[doc["id"]]
            if kind == "chapter":
                add(aim_notes.build_chapter_note(doc, aliases))
            elif kind == "section":
                add(aim_notes.build_section_note(doc, aliases, targets, far, glossary_links))
            elif kind == "paragraph":
                add(
                    aim_notes.build_paragraph_note(
                        doc,
                        aliases,
                        targets,
                        far,
                        glossary_links,
                        related=related,
                        related_targets=related_targets,
                        study=callouts.get(doc["paragraph"]),
                    )
                )
            else:
                add(aim_notes.build_appendix_note(doc, aliases, targets, far, glossary_links))
        add(aim_notes.build_aim_index(aim.docs, aim.title_hash))
        generated = {name: aim.assets[name] for name in sorted(registry.aim_assets)}
        for name, data in generated.items():
            plan[(aim_notes.AIM_DIR, aim_notes.ASSETS_DIR, name)] = data
        plan[(aim_notes.AIM_DIR, aim_notes.ASSETS_DIR, ASSET_LEDGER)] = asset_ledger_bytes(
            generated
        )

    if pcg is not None:
        refer_targets = pcg_notes.ReferTargets(
            far=aim_notes.FarTargets(
                sections=frozenset(registry.section_numbers),
                parts=frozenset(registry.part_numbers),
            ),
            aim_index_stem=aim_notes.AIM_INDEX_STEM if aim is not None else None,
        )
        for term_doc in _iter_pcg_terms(pcg.docs):
            aliases = registry.aliases[term_doc["id"]]
            add(pcg_notes.build_term_note(term_doc, aliases, registry.pcg_targets, refer_targets))
        add(pcg_notes.build_pcg_index(pcg.docs, pcg.title_hash))

    if acs is not None:
        publication = next(
            d
            for d in acs.docs.values()
            if d["document_type"] == acs_model.DOCUMENT_TYPE_PUBLICATION
        )
        context = acs_notes.AcsContext(
            publication=publication,
            far=acs_notes.FarTargets(parts=frozenset(registry.part_numbers)),
            aim_index_stem=aim_notes.AIM_INDEX_STEM if aim is not None else None,
            glossary=(
                acs_notes.GlossaryLinks(glossary_index, registry.pcg_targets)
                if glossary_index is not None
                else None
            ),
            study_map=study_context.acs_map if study_context is not None else None,
            study_targets=study_context.targets if study_context is not None else None,
        )
        for kind, doc in _iter_acs_documents(acs.docs):
            aliases = registry.aliases[doc["id"]]
            if kind == "area":
                add(acs_notes.build_area_note(doc, aliases, publication))
                for task in doc["tasks"]:
                    add(acs_notes.build_task_note(task, doc, registry.aliases[task["id"]], context))
            elif kind == "appendix":
                add(acs_notes.build_appendix_note(doc, aliases, publication))
        add(
            acs_notes.build_acs_index(
                acs.docs, acs.title_hash, frozenset(registry.acs_element_codes)
            )
        )

    if study_context is not None and study_context.guide is not None:
        for note in prep_notes.build_prep_notes(study_context, docs):
            add(note)
        plan[prep_notes.anki_path()] = prep_notes.build_anki(study_context)

    if has_concepts:
        assert enrichment is not None and enrichment.concepts is not None
        graph = enrichment.concepts
        concept_targets = concept_notes.ConceptTargets(
            far={
                **{stem: display for stem, display in registry.far_targets.values()},
                **{
                    naming.part_index_stem(part): naming.part_index_stem(part)
                    for part in registry.part_numbers
                },
            },
            aim={
                **{stem: display for stem, display in registry.aim_targets.values()},
                **(
                    {aim_notes.AIM_INDEX_STEM: "Aeronautical Information Manual"}
                    if aim is not None
                    else {}
                ),
            },
            pcg={
                **{stem: display for stem, display in registry.pcg_targets.values()},
                **(
                    {pcg_notes.PCG_INDEX_STEM: "Pilot/Controller Glossary"}
                    if pcg is not None
                    else {}
                ),
            },
            all_stems=frozenset(registry.stems),
        )
        concept_notes.verify_targets(graph, concept_targets)
        for concept in graph.concepts:
            add(concept_notes.build_concept_note(concept, graph, concept_targets))
        add(concept_notes.build_concept_map(graph))

    _verify_plan(plan, registry, docs, aim, pcg, acs)
    return plan


def _study_context(
    enrichment: EnrichmentLayer | None,
    registry: Registry,
    docs: dict[str, dict],
    aim: AimLayer | None,
    acs: AcsLayer | None,
) -> prep_notes.StudyContext | None:
    """Verify the curated exam-prep files against the built layers (plan §39.6).

    Every stem they name must be a generated note, every ACS code an element
    of the accepted ACS, every Knowledge/Risk element covered, and every
    quoted number verbatim in the official text it cites — or the build
    fails before anything is written (§32.13).
    """
    if enrichment is None or (enrichment.acs_map is None and enrichment.study is None):
        return None
    by_kind: dict[str, set[str]] = {"far": set(), "aim": set(), "pcg": set(), "concepts": set()}
    targets: dict[str, str] = {}
    for stem, parts in registry.stems.items():
        root = parts[0]
        if root == notes.FAR_DIR:
            by_kind["far"].add(stem)
            targets.setdefault(stem, stem)
        elif root == aim_notes.AIM_DIR and parts[-1].endswith(".md"):
            by_kind["aim"].add(stem)
            targets.setdefault(stem, stem)
        elif root == pcg_notes.PCG_DIR:
            by_kind["pcg"].add(stem)
            targets.setdefault(stem, stem)
    for stem, display in registry.far_targets.values():
        targets[stem] = display
    for stem, display in registry.aim_targets.values():
        targets[stem] = display
    for stem, display in registry.pcg_targets.values():
        targets[stem] = display
    if enrichment.concepts is not None:
        for concept in enrichment.concepts.concepts:
            by_kind["concepts"].add(concept.title)
            targets[concept.title] = concept.title

    def stem_exists(kind: str, stem: str) -> bool:
        return stem in by_kind.get(kind, set())

    far_sections = {
        child["section"]: child
        for doc in docs.values()
        for child in _iter_documents(doc)
        if child["document_type"] == cfr_model.DOCUMENT_TYPE_SECTION
    }
    aim_paragraphs = (
        {
            doc["paragraph"]: doc
            for kind, doc in _iter_aim_documents(aim.docs)
            if kind == "paragraph"
        }
        if aim is not None
        else {}
    )

    def official_text(stem: str, where: str | None) -> str | None:
        if stem in far_sections:
            return study.far_paragraph_text(far_sections[stem], where, collect_far_text)
        if stem in aim_paragraphs and where is None:
            return " ".join(collect_aim_text(aim_paragraphs[stem]["content"]))
        return None

    coverage: tuple[study.Coverage, ...] = ()
    if enrichment.acs_map is not None:
        if acs is None:
            raise BuildError(
                f"{study.ACS_MAP_SOURCE} is present but no ACS layer is built; run "
                "`far-aim fetch acs` and `far-aim parse acs`, or remove the map"
            )
        coverage = tuple(enrichment.acs_map.verify(acs.docs, stem_exists))
    if enrichment.study is not None:
        enrichment.study.verify(
            stem_exists=stem_exists,
            official_text=official_text,
            acs_codes=registry.acs_element_codes if acs is not None else None,
        )
    tasks: dict[str, tuple[str, str, str]] = {}
    areas: dict[str, str] = {}
    area_docs: list[dict] = []
    if acs is not None:
        for kind, doc in _iter_acs_documents(acs.docs):
            if kind == "area":
                areas[doc["roman"]] = doc["title"]
                area_docs.append(doc)
                for task in doc["tasks"]:
                    tasks[task["code"]] = (doc["roman"], doc["title"], task["title"])
    return prep_notes.StudyContext(
        guide=enrichment.study,
        acs_map=enrichment.acs_map,
        coverage=coverage,
        targets=targets,
        element_codes=frozenset(registry.acs_element_codes),
        tasks=tasks,
        areas=areas,
        acs_areas=tuple(area_docs),
    )


def _verified_related(
    enrichment: EnrichmentLayer | None,
    registry: Registry,
    title_hash: str,
    aim: AimLayer | None,
) -> semantic.RelatedIndex | None:
    """The related-links index, or None; stale or dangling files fail (§32.13)."""
    if enrichment is None or enrichment.related is None:
        return None
    related = enrichment.related
    expected = related_inputs(title_hash, aim.title_hash if aim is not None else None)
    if related.inputs != expected:
        raise BuildError(
            "related-links file is stale: its inputs do not match the accepted canonical "
            "layers; run `far-aim enrich`"
        )
    related.verify_ids([*registry.far_targets, *registry.aim_targets])
    return related


def related_inputs(title_hash: str, aim_hash: str | None) -> dict[str, str]:
    """The provenance a ``related.json`` must carry to match these layers."""
    inputs = {"ecfr": title_hash}
    if aim_hash is not None:
        inputs["aim"] = aim_hash
    return inputs


def collect_units(docs: dict[str, dict], aim_docs: dict[str, dict] | None) -> list[enrich.Unit]:
    """Similarity units (plan §36.3): FAR sections, then AIM paragraphs."""
    units: list[enrich.Unit] = []
    for part in sorted(docs, key=naming.part_sort_key):
        for child in _iter_documents(docs[part]):
            if child["document_type"] != cfr_model.DOCUMENT_TYPE_SECTION:
                continue
            text = enrich.unit_text(child["heading"], list(collect_far_text(child["content"])))
            units.append(enrich.Unit(child["id"], semantic.CORPUS_FAR, text))
    if aim_docs is not None:
        for kind, doc in _iter_aim_documents(aim_docs):
            if kind != "paragraph":
                continue
            text = enrich.unit_text(doc["heading"], list(collect_aim_text(doc["content"])))
            units.append(enrich.Unit(doc["id"], semantic.CORPUS_AIM, text))
    return units


def is_note_path(parts: tuple[str, ...]) -> bool:
    return parts[-1].endswith(".md")


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def asset_ledger_bytes(assets: dict[str, bytes]) -> bytes:
    """Deterministic ledger content for the generated assets."""
    ledger = {name: _sha256(data) for name, data in sorted(assets.items())}
    payload = {_LEDGER_MARKER: 1, "generated": ledger}
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _load_ledger(path: Path) -> dict | None:
    """The parsed generator-owned ledger at ``path``, or None (absent, unreadable,
    or a file without the ownership marker — i.e. curated)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get(_LEDGER_MARKER) != 1:
        return None
    return data


def is_generated_ledger(path: Path) -> bool:
    """True only for a ledger the generator provably wrote."""
    return _load_ledger(path) is not None


def read_asset_ledger(path: Path) -> dict[str, str]:
    """Filename → sha256 recorded by an earlier build; empty unless the file
    is a generator-owned ledger."""
    data = _load_ledger(path)
    generated = data.get("generated") if data is not None else None
    if not isinstance(generated, dict):
        return {}
    return {k: v for k, v in generated.items() if isinstance(k, str) and isinstance(v, str)}


def _file_sha256(path: Path) -> str | None:
    try:
        return _sha256(path.read_bytes())
    except OSError:
        return None


def _verify_plan(
    plan: dict[tuple[str, ...], bytes],
    registry: Registry,
    docs: dict[str, dict],
    aim: AimLayer | None,
    pcg: PcgLayer | None = None,
    acs: AcsLayer | None = None,
) -> None:
    """Phase 3/4/5/10 exit-criteria gates, enforced before any write."""
    # + title index, source status, home, and what changed
    expected = len(docs) + registry.section_count + registry.appendix_count + 4
    if aim is not None:
        expected += registry.aim_note_count + len(registry.aim_assets) + 1  # + ledger
    if pcg is not None:
        expected += registry.pcg_note_count
    if acs is not None:
        expected += registry.acs_note_count
    expected += registry.concept_note_count + registry.prep_note_count
    expected += registry.prep_export_count
    if len(plan) != expected:
        raise BuildError(f"planned {len(plan)} files, expected {expected}")
    parsed_sections = sum(ecfr_parser.count_sections(doc) for doc in docs.values())
    if registry.section_count != parsed_sections:
        raise BuildError(
            f"walked {registry.section_count} sections but the canonical layer "
            f"holds {parsed_sections}"
        )
    if aim is not None:
        parsed = sum(aim_parser.count_paragraphs(doc) for doc in aim.docs.values())
        walked = sum(1 for kind, _ in _iter_aim_documents(aim.docs) if kind == "paragraph")
        if walked != parsed:
            raise BuildError(
                f"walked {walked} AIM paragraphs but the canonical layer holds {parsed}"
            )
    if pcg is not None:
        parsed = sum(pcg_parser.count_terms(doc) for doc in pcg.docs.values())
        walked = registry.pcg_note_count - 1  # minus the PCG index note
        if walked != parsed:
            raise BuildError(f"walked {walked} PCG terms but the canonical layer holds {parsed}")
    if acs is not None:
        parsed = sum(acs_parser.count_tasks(doc) for doc in acs.docs.values())
        walked = sum(1 for kind, _ in _iter_acs_documents(acs.docs) if kind == "task")
        if walked != parsed:
            raise BuildError(f"walked {walked} ACS tasks but the canonical layer holds {parsed}")
    bodies = {parts: data.decode("utf-8") for parts, data in plan.items() if is_note_path(parts)}
    for parts, body in bodies.items():
        for target in _WIKILINK_TARGET_RE.findall(body):
            if target not in registry.stems:
                raise BuildError(f"{'/'.join(parts)}: broken generated link [[{target}]]")
        # A block link must land on a block id the target note actually
        # carries (``… ^def-night`` at a line end), zero broken by construction.
        for target, block_id in _WIKILINK_BLOCK_RE.findall(body):
            target_body = bodies.get(registry.stems[target], "")
            if f" ^{block_id}\n" not in target_body + "\n":
                raise BuildError(
                    f"{'/'.join(parts)}: broken generated block link [[{target}#^{block_id}]]"
                )


@dataclass
class SyncStats:
    written: int = 0
    unchanged: int = 0
    deleted: int = 0
    warnings: list[str] = field(default_factory=list)


def write_text_atomic(path: Path, data: bytes) -> None:
    """Atomic write with world-readable permissions (vault notes are content,
    not secrets; mkstemp alone would leave them 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def is_generated_export(path: Path) -> bool:
    """A non-note generated file (the Anki export) is generator-owned only if
    it carries the export marker among its leading comment lines."""
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for _ in range(16):
                line = fh.readline()
                if not line or not line.startswith("#"):
                    return False
                if line.rstrip("\r\n") == prep_notes.EXPORT_MARKER:
                    return True
    except OSError:
        return False
    return False


def is_generated_note(path: Path) -> bool:
    """A note is generator-owned only if its frontmatter says so."""
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
            if first.rstrip("\n") != "---":
                return False
            for _ in range(64):
                line = fh.readline()
                if not line or line.rstrip("\n") == "---":
                    return False
                if line.rstrip("\n") == _GENERATED_MARKER:
                    return True
    except OSError:
        return False
    return False


def _backup_into(backup_root: Path, index: int, path: Path) -> Path:
    """Preserve ``path``'s current content under the backup dir (hard link
    when possible — os.replace unlinks the original name, not the inode)."""
    backup = backup_root / f"{index}-{path.name}"
    try:
        os.link(path, backup)
    except OSError:
        shutil.copy2(path, backup)
    return backup


def _prune_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        if Path(dirpath) == root:
            continue
        # rmdir refuses non-empty directories — curated content stays.
        with contextlib.suppress(OSError):
            os.rmdir(dirpath)


def sync_vault(config: Config, plan: dict[tuple[str, ...], bytes]) -> SyncStats:
    """Write the verified plan into ``vault/``, curated notes untouched.

    Every mutation is journaled against a backup so that a mid-sync
    filesystem failure (full disk, permissions) rolls the vault back to its
    previous state instead of leaving a mixed partial tree — the last
    known-good output is preserved on failure (plan §32.13).
    """
    vault = config.vault_dir
    paths = {vault.joinpath(*parts): data for parts, data in plan.items()}

    assets_root = vault / aim_notes.AIM_DIR / aim_notes.ASSETS_DIR
    ledger_path = assets_root / ASSET_LEDGER
    # What the previous build wrote into the assets directory: the only files
    # there the generator may overwrite or delete (plan §32.5).
    previous_ledger = read_asset_ledger(ledger_path)

    def owned_asset(path: Path) -> bool:
        recorded = previous_ledger.get(path.name)
        return recorded is not None and _file_sha256(path) == recorded

    # Refuse before writing anything if a curated file sits at a generated
    # path — regeneration must never overwrite user-authored material. Notes
    # prove ownership by frontmatter; assets by the ledger (bytes unchanged
    # since the generator wrote them). An asset that merely happens to hold
    # the same bytes is *not* adopted: recording it in the ledger would let a
    # later edition overwrite or prune a file the user placed there.
    for path, data in sorted(paths.items()):
        if not path.exists():
            continue
        if path.suffix == ".md":
            if path.read_bytes() != data and not is_generated_note(path):
                raise BuildError(
                    f"curated note at generated path {path}; move or rename it, then rebuild"
                )
        elif path == ledger_path:
            if path.read_bytes() != data and not is_generated_ledger(path):
                raise BuildError(
                    f"curated file at the reserved asset-ledger path {path}; move or rename "
                    "it, then rebuild"
                )
        elif path.parent == assets_root:
            # An asset the previous build wrote (bytes unchanged since) is the
            # generator's to overwrite, also when a new edition re-publishes
            # it under the same name with new bytes (AIM 2026-12-24).
            if not owned_asset(path):
                raise BuildError(
                    f"curated or modified file at generated asset path {path}; move or rename "
                    "it, then rebuild"
                )
        elif path.read_bytes() != data and not is_generated_export(path):
            raise BuildError(
                f"curated file at generated path {path}; move or rename it, then rebuild"
            )

    stats = SyncStats()
    owned_roots = [
        vault / notes.FAR_DIR,
        vault / aim_notes.AIM_DIR,
        vault / pcg_notes.PCG_DIR,
        vault / concept_notes.CONCEPTS_DIR,
        vault / acs_notes.ACS_DIR,
        vault / prep_notes.PREP_DIR,
    ]
    vault.mkdir(parents=True, exist_ok=True)
    backup_root = Path(tempfile.mkdtemp(dir=vault, prefix=".sync-backup-"))
    # (action, live path, backup path or None) — replayed in reverse on failure.
    journal: list[tuple[str, Path, Path | None]] = []
    try:
        for path, data in sorted(paths.items()):
            if path.exists():
                if path.read_bytes() == data:
                    stats.unchanged += 1
                    continue
                journal.append(("overwrite", path, _backup_into(backup_root, len(journal), path)))
            else:
                journal.append(("create", path, None))
            write_text_atomic(path, data)
            stats.written += 1

        # Stale generated notes (an upstream removal) go; anything else stays.
        candidates = [
            path for root in owned_roots if root.is_dir() for path in sorted(root.rglob("*.md"))
        ]
        # The Prep root also holds the generated Anki export (plan §39.5): a
        # non-note file owned only if it carries the export marker.
        prep_root = vault / prep_notes.PREP_DIR
        if prep_root.is_dir():
            candidates.extend(
                p for p in sorted(prep_root.rglob("*.txt")) if p.is_file() and p not in paths
            )
        for root_stem in (notes.SOURCE_STATUS_STEM, notes.HOME_STEM, notes.WHAT_CHANGED_STEM):
            root_note = vault / f"{root_stem}.md"
            if root_note.exists():
                candidates.append(root_note)
        if assets_root.is_dir():
            candidates.extend(
                p for p in sorted(assets_root.iterdir()) if p.is_file() and p.suffix != ".md"
            )
        for path in candidates:
            if path in paths:
                continue
            if path.parent == assets_root and path.suffix != ".md":
                if path == ledger_path:
                    if not is_generated_ledger(path):
                        stats.warnings.append(
                            f"curated file at the reserved asset-ledger path kept: {path}"
                        )
                        continue
                    generated_stale = True
                elif owned_asset(path):
                    generated_stale = True
                elif path.name in previous_ledger:
                    stats.warnings.append(f"modified generated asset kept: {path}")
                    continue
                else:
                    stats.warnings.append(f"curated file inside generated assets kept: {path}")
                    continue
            elif path.suffix == ".md":
                generated_stale = is_generated_note(path)
            else:
                generated_stale = is_generated_export(path)
            if generated_stale:
                backup = backup_root / f"{len(journal)}-{path.name}"
                os.rename(path, backup)
                journal.append(("delete", path, backup))
                stats.deleted += 1
            else:
                stats.warnings.append(f"curated note inside generated tree kept: {path}")
    except BaseException:
        for action, path, backup in reversed(journal):
            with contextlib.suppress(OSError):
                if action == "create":
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(backup, path)
        for root in owned_roots:
            _prune_empty_dirs(root)
        shutil.rmtree(backup_root, ignore_errors=True)
        raise
    shutil.rmtree(backup_root, ignore_errors=True)

    for root in owned_roots:
        _prune_empty_dirs(root)
    return stats


def build_vault(
    config: Config,
    version: str,
    title_hash: str,
    sources: dict[str, object],
    docs: dict[str, dict],
    aim: AimLayer | None = None,
    pcg: PcgLayer | None = None,
    enrichment: EnrichmentLayer | None = None,
    definitions_gate: definitions.DefinitionsGate | None = None,
    acs: AcsLayer | None = None,
    history: History | None = None,
) -> SyncStats:
    """Plan, verify, and sync the whole vault; raises BuildError on any defect."""
    plan = plan_vault(
        docs, version, title_hash, sources, aim, pcg, enrichment, definitions_gate, acs, history
    )
    return sync_vault(config, plan)
