"""Regression tests for the FAA's 2026-12-24 site template (AIM and PCG).

The AIM and Pilot/Controller Glossary editions effective 2026-12-24 were
republished in a new HTML template, and the daily sync failed from
2026-12-24 at ``far-aim parse aim`` (and would have at ``parse pcg``). The
fixtures under ``tests/fixtures/aim/aim_html_2026_12_24/`` and
``tests/fixtures/pcg/pcg_html_2026_12_24/`` are verbatim pages of that
edition, cut down to a few paragraph articles / terms (everything else on
each page — navigation, headers, footers — byte-for-byte as published).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from far_aim.generate.aim_markdown import render_aim_blocks
from far_aim.generate.pcg_notes import render_pcg_blocks
from far_aim.parsers import aim as aim_parser
from far_aim.parsers import pcg as pcg_parser

FIXTURES = Path(__file__).parent / "fixtures"
AIM_PAGES = FIXTURES / "aim" / "aim_html_2026_12_24"
PCG_PAGES = FIXTURES / "pcg" / "pcg_html_2026_12_24"
FIGURES = {"aim_sym_snowflake.svg": "sha256:" + "0" * 64}


def _aim(name: str) -> str:
    return (AIM_PAGES / name).read_text(encoding="utf-8")


def _section(name: str) -> aim_parser.SectionPage:
    return aim_parser.parse_section_page(name, _aim(name), FIGURES)


def _find(blocks: list[dict], kind: str) -> list[dict]:
    found: list[dict] = []
    for block in blocks:
        if block["type"] == kind:
            found.append(block)
        if block["type"] == "list":
            for item in block["items"]:
                found.extend(_find(item["blocks"], kind))
        elif block["type"] in ("note", "figure"):
            found.extend(_find(block.get("blocks", []), kind))
    return found


def _lossless(parsed: aim_parser.SectionPage) -> None:
    built: list[str] = []
    aim_parser._block_words(parsed.content, built)
    for para in parsed.paragraphs:
        built.extend(aim_parser._words(f"{para['paragraph']}. {para['heading']}"))
        aim_parser._block_words(para["content"], built)
    aim_parser._verify_lossless("page", parsed.source_words, built)


# ---------------------------------------------------------------------------
# AIM: links and anchors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("href", "number"),
    [
        ("chap1_section_1.html#1-1-1", "1-1-1"),  # editions to 2026-07-09 Change 3
        ("./chap1_section_1.html#c_general_1_1_1", "1-1-1"),
        ("chap7_section_6.html#c_vfr_in_congested_areas_7_6_3", "7-6-3"),
        # The FAA cuts long slugs (here mid-word) before the number.
        (
            "chap1_section_2.html#c_use_of_suitable_area_navigation_rnav_systems_on_convent_1_2_3",
            "1-2-3",
        ),
        ("chap1_section_1.html#c_general", None),
        ("chap1_section_1.html#c_navaid_service_volumes_1_1_8__c_x-fig_1", None),
    ],
)
def test_paragraph_href_reads_both_anchor_styles(href, number):
    assert aim_parser._paragraph_href(href) == number


def test_new_style_link_into_another_page_fails():
    with pytest.raises(aim_parser.ParseError, match="outside its own page"):
        aim_parser._paragraph_href("chap1_section_2.html#c_general_1_1_1")


@pytest.mark.parametrize(
    ("href", "target"),
    [
        (
            "chap1_section_1.html#c_navaid_service_volumes_1_1_8__c_navaid_service_volumes-fig_1",
            "aim-1-1-8",
        ),
        (
            "chap1_section_1.html#c_navaid_service_volumes_1_1_8__c_navaid_service_volumes_1_1_8"
            "-tbl_2",
            "aim-1-1-8",
        ),
        (
            "chap5_section_4.html#c_instrument_approach_procedure_iap_charts_5_4_5__c_instrument_"
            "approach_procedure_iap_charts-fig_11a",
            "aim-5-4-5",
        ),
        (
            "chap5_section_4.html#c_procedure_turn_and_hold_in_lieu_of_procedure_turn_5_4_9__fig_"
            "fqy_jjg_nkc",
            "aim-5-4-9",
        ),
    ],
)
def test_figure_and_table_links_target_their_paragraph(href, target):
    known = {target, aim_parser.anchor_key(href)}
    [resolved] = aim_parser._resolve_refs([{"href": href, "text": "FIG"}], known, "owner")
    assert resolved["target"] == target
    assert resolved["source"] == {"href": href}


def test_new_style_anchor_must_exist_on_its_page(monkeypatch):
    monkeypatch.setattr(aim_parser, "REQUIRE_RESOLVED_REFERENCES", True)
    href = "./chap1_section_1.html#c_general_1_1_1"
    refs = [{"href": href, "text": "1-1-1"}]
    known = {"aim-1-1-1"}
    with pytest.raises(aim_parser.ParseError, match="names an anchor its page does not have"):
        aim_parser._resolve_refs(refs, known, "owner")
    known.add("chap1_section_1.html#c_general_1_1_1")
    assert aim_parser._resolve_refs(refs, known, "owner")[0]["target"] == "aim-1-1-1"


def test_chapter_contents_with_article_anchors():
    chapter = aim_parser.parse_chapter_page("chap_1.html", _aim("chap_1.html"))
    assert [s.page for s in chapter.sections] == ["chap1_section_1.html", "chap1_section_2.html"]
    assert chapter.sections[0].entries[0] == ("1-1-1", "General")
    assert chapter.sections[0].entries[-1] == (
        "1-1-20",
        "Precision Approach Systems other than ILS and GLS",
    )
    assert len(chapter.sections[0].entries) == 20


# ---------------------------------------------------------------------------
# AIM: section pages
# ---------------------------------------------------------------------------


def test_paragraph_articles_flatten_into_paragraphs():
    parsed = _section("chap9_section_1.html")
    assert [p["paragraph"] for p in parsed.paragraphs] == ["9-1-1", "9-1-2"]
    assert parsed.content == []
    assert "c_obtaining_aeronautical_charts_9_1_2" in parsed.anchors
    _lossless(parsed)


def test_text_wrapping_div_reads_as_paragraph_text():
    """AIM 9-1-2 wraps its text in ``div.div`` inside ``p.p``."""
    para = _section("chap9_section_1.html").paragraphs[1]
    [text] = para["content"]
    assert text["type"] == "text"
    assert text["text"].startswith("Public sales of charts and publications are available")
    assert text["text"].endswith(
        "https://www.faa.gov/air_traffic/flight_info/aeronav/print_providers/"
    )


def test_authored_marker_lists_keep_the_faa_numbers():
    """AIM 4-4-10's EXAMPLE/NOTE pairs number 1, 2, 3 … across separate lists."""
    para = _section("chap4_section_4.html").paragraphs[0]
    assert para["paragraph"] == "4-4-10"
    authored = [
        lst for lst in _find(para["content"], "list") if any("marker" in i for i in lst["items"])
    ]
    assert [lst["items"][0]["marker"] for lst in authored][:6] == [
        "1.",
        "1.",
        "2.",
        "2.",
        "3.",
        "3.",
    ]
    first = authored[0]
    assert first["level"] == 1 and first["html_type"] == "a"
    assert first["items"][0]["blocks"] == [
        {"type": "text", "text": "“United Four Seventeen, descend and maintain six thousand.”"}
    ]
    rendered = "\n\n".join(render_aim_blocks([authored[2]]))
    assert rendered.startswith("- **2.** “United Four Seventeen, descend at pilot’s discretion")
    _lossless(_section("chap4_section_4.html"))


def test_figure_made_of_tables():
    """FIG 7-3-1 is a set of tables, not an image (``figure > div.div > tables``)."""
    para = _section("chap7_section_3.html").paragraphs[0]
    [figure] = [b for b in _find(para["content"], "figure") if "blocks" in b]
    assert figure["number"] == "FIG 7−3−1"
    assert figure["title"] == "Example Cold Temperature Restricted Airport List - Required Segments"
    assert "image" not in figure
    assert {b["type"] for b in figure["blocks"]} == {"table"}
    rendered = render_aim_blocks([figure])
    assert (
        rendered[0]
        == "**FIG 7−3−1** *Example Cold Temperature Restricted Airport List - Required Segments*"
    )
    assert "KBTM" in "\n".join(rendered[1:])
    _lossless(_section("chap7_section_3.html"))


def _swap(page: str, old: str, new: str) -> str:
    html = _aim(page)
    assert old in html
    return html.replace(old, new, 1)


def test_paragraph_article_id_must_match_its_title():
    html = _swap(
        "chap9_section_1.html",
        'id="c_obtaining_aeronautical_charts_9_1_2"',
        'id="c_obtaining_aeronautical_charts_9_1_3"',
    )
    with pytest.raises(aim_parser.ParseError, match="does not name paragraph '9-1-2'"):
        aim_parser.parse_section_page("chap9_section_1.html", html, FIGURES)


def test_paragraph_article_with_extra_content_fails():
    html = _swap(
        "chap9_section_1.html",
        '<h4 class="paragraph-title" id="9-1-2">',
        '<p class="p">stray</p><h4 class="paragraph-title" id="9-1-2">',
    )
    with pytest.raises(aim_parser.ParseError, match="not a title plus one body"):
        aim_parser.parse_section_page("chap9_section_1.html", html, FIGURES)


def test_authored_item_without_number_fails():
    html = _swap("chap4_section_4.html", '<span class="ph li-number">1.</span>', "")
    with pytest.raises(aim_parser.ParseError, match="text before its number"):
        aim_parser.parse_section_page("chap4_section_4.html", html, FIGURES)


def test_phrase_span_does_not_split_words():
    """``<span class="ph">§91.144</span>(b)`` reads ``§91.144(b)`` (Explanation of Changes)."""
    node = aim_parser.parse_html(
        '<div><p class="p">under 14 CFR <span class="ph" id="x">§91.144</span>(b) for</p></div>'
    )
    assert aim_parser._source_words(node) == ["under", "14", "CFR", "§91.144(b)", "for"]


# ---------------------------------------------------------------------------
# PCG
# ---------------------------------------------------------------------------


def _letter(name: str) -> tuple[str, list[dict], list[str]]:
    return pcg_parser.parse_letter_page(name, (PCG_PAGES / name).read_text(encoding="utf-8"))


def _pcg_lossless(terms: list[dict], source_words: list[str], letter: str) -> None:
    built = [letter]
    for term in terms:
        pcg_parser._block_words(term["content"], built)
    pcg_parser._verify_lossless("page", source_words, built)


def test_letter_heading_is_an_h1():
    letter, terms, words = _letter("glossary-m.html")
    assert letter == "M"
    _pcg_lossless(terms, words, letter)


def test_term_tag_span_keeps_the_bracketed_qualifier():
    """``<span class="pcg-tag icao">[ICAO]</span>`` stays part of the term text."""
    _, [term], _ = _letter("glossary-m.html")
    assert term["term"] == "MACH TECHNIQUE [ICAO]"


def test_or_and_continued_definition_rows_are_text():
    letter, terms, words = _letter("glossary-c.html")
    [term] = terms
    assert {"type": "text", "text": "OR"} in term["content"]
    _pcg_lossless(terms, words, letter)
    letter, [icing], words = _letter("glossary-i.html")
    assert {"type": "text", "text": "Types of icing are:"} in icing["content"]
    _pcg_lossless([icing], words, letter)


def test_nested_sub_list_and_rows_inside_items():
    """VISIBILITY: RVR's sub-items nest under it; the item's See rows are hoisted."""
    letter, [term], words = _letter("glossary-v.html")
    lists = [b for b in term["content"] if b["type"] == "list"]
    rvr = next(
        i for lst in lists for i in lst["items"] if i["text"].startswith("Runway Visual Range")
    )
    assert [i["text"].split("–")[0] for i in rvr["list"]["items"]] == [
        "Touchdown RVR",
        "Mid-RVR",
        "Rollout RVR",
    ]
    assert rvr["list"]["style"] == "1"
    _pcg_lossless([term], words, letter)
    rendered = "\n\n".join(render_pcg_blocks(lists))
    assert "\n    - **1.** Touchdown RVR" in rendered


def test_notes_inside_list_items():
    """TRAFFIC PATTERN: Base Leg carries a NOTE and a REFERENCE box."""
    letter, [term], words = _letter("glossary-t.html")
    items = [i for b in term["content"] if b["type"] == "list" for i in b["items"]]
    base = next(i for i in items if i["text"].startswith("Base Leg"))
    assert [n["label"] for n in base["notes"]] == ["NOTE−", "REFERENCE−"]
    _pcg_lossless([term], words, letter)
    rendered = "\n\n".join(render_pcg_blocks([b for b in term["content"] if b["type"] == "list"]))
    assert "\n    > [!note] NOTE−" in rendered
    assert "\n    > [!cite] REFERENCE−" in rendered


def test_text_after_a_nested_block_in_an_item_fails():
    html = (PCG_PAGES / "glossary-t.html").read_text(encoding="utf-8")
    marker = "Traffic Patterns.</span></aside></li>"
    assert marker in html
    html = html.replace(marker, "Traffic Patterns.</span></aside>stray</li>", 1)
    with pytest.raises(pcg_parser.ParseError, match="text after a nested block"):
        pcg_parser.parse_letter_page("glossary-t.html", html)
