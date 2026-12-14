"""search_code guidance (1.4.0).

Two behaviours. eCode360 ORs side-by-side terms, so a list of words or
phrases returns hundreds of hits; and a search that returns nothing used
to come back with no explanation and no next step.

The server does not reword a query (since 1.24.4 a colon inside a quoted
phrase goes upstream as a space). It ATTACHES caveats, so every case
here also checks that the query echoed back is the one the caller sent and
that the result still conforms to the advertised schema.
"""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from jsonschema import validate

from plugins.ecode.config_schema import EcodePluginConfig
from plugins.ecode.plugin import (
    CAVEAT_MORE_PAGES,
    CAVEAT_NO_MATCH_IN_CODE,
    CAVEAT_PAGE_PAST_END,
    CAVEAT_STATE_LAW_NAMED,
    CAVEAT_TERMS_OR_COMBINED,
    CAVEAT_TITLE_FIELD_IS_HEADING,
    CAVEAT_WILDCARD_IN_QUOTES,
    OR_CAVEAT_MIN_TOTAL,
    SEARCH_OUTPUT_SCHEMA,
    EcodePlugin,
)

NOTICE_QUERY = (
    '"notice" "claim" "within" "days after" injury '
    '"municipality shall not be liable"'
)


@pytest.fixture
def plugin():
    cfg = {
        "enabled": True,
        "base_url": "https://api.ecode360.com",
        "customer_id": "AN6998",
        "city_name": "Municipality of Anchorage",
        "timeout": 20,
    }
    p = EcodePlugin(cfg)
    p.plugin_config = EcodePluginConfig(**cfg)
    return p


def _wire(plugin, payload):
    plugin.client = MagicMock()
    plugin.client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json=payload,
            request=httpx.Request("GET", "https://api.ecode360.com/v1/x"),
        )
    )


def _hits(n):
    return [
        {"id": str(49400000 + i), "number": f"1.{i:02d}.010",
         "title": "T", "text": "snippet", "type": "section"}
        for i in range(n)
    ]


def _page(query, total, n_rows=20):
    return {
        "results": _hits(n_rows if total else 0),
        "query": query,
        "page": "0",
        "maxPages": max(1, -(-total // 20)),
        "totalResultCount": total,
    }


async def _search(plugin, query, total, page=0, payload=None):
    _wire(plugin, payload or _page(query, total))
    result = await plugin.execute_tool(
        "search_code", {"query": query, "page": page}
    )
    assert result.success, result.error_message
    sc = result.structured_content
    validate(sc, SEARCH_OUTPUT_SCHEMA)
    # The upstream was asked for exactly what the caller wrote.
    # (A phrase that matches nothing may be followed by clearly labelled
    # follow-up searches; the FIRST call is always the caller's own.)
    sent = plugin.client.get.call_args_list[0].kwargs["params"]["query"]
    assert sent == query, "the server rewrote the caller's query"
    return sc, result.content[0]["text"]


def _codes(sc):
    return [c["code"] for c in sc["caveats"]]


# --------------------------------------------------------------------------
# FIX 1 -- terms_or_combined
# --------------------------------------------------------------------------


class TestTermsOrCombined:
    @pytest.mark.asyncio
    async def test_three_bare_terms_over_threshold(self, plugin):
        q = "transportation right-of-way district"
        sc, text = await _search(plugin, q, 803)
        assert CAVEAT_TERMS_OR_COMBINED in _codes(sc)
        msg = next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_TERMS_OR_COMBINED
        )
        assert "803 sections matched" in msg
        # The suggestion is the caller's first two terms, in their order.
        assert "e.g. transportation AND right-of-way, then add" in msg
        assert "AND district" not in msg
        assert msg in text, "caveat missing from the human-readable text"

    @pytest.mark.asyncio
    async def test_same_query_with_and_gets_no_caveat(self, plugin):
        q = "transportation AND right-of-way AND district"
        sc, _ = await _search(plugin, q, 803)
        assert CAVEAT_TERMS_OR_COMBINED not in _codes(sc)

    @pytest.mark.asyncio
    async def test_six_term_query(self, plugin):
        sc, _ = await _search(plugin, NOTICE_QUERY, 1743)
        msg = next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_TERMS_OR_COMBINED
        )
        # ANDing all six returns nothing; the first two return a short
        # list.
        assert 'e.g. "notice" AND "claim", then add more terms' in msg
        assert '"within"' not in msg
        # Still a normal page of results with the usual paging caveat.
        assert CAVEAT_MORE_PAGES in _codes(sc)
        assert len(sc["rows"]) == 20

    @pytest.mark.asyncio
    async def test_two_terms_qualify(self, plugin):
        sc, _ = await _search(plugin, '"sidewalk" "snow"', 250)
        msg = next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_TERMS_OR_COMBINED
        )
        # Two terms: the suggestion is the whole query, with no "add more".
        assert 'e.g. "sidewalk" AND "snow".' in msg
        assert "add more terms" not in msg

    @pytest.mark.asyncio
    async def test_below_threshold_no_caveat(self, plugin):
        sc, _ = await _search(
            plugin, '"sidewalk" "snow"', OR_CAVEAT_MIN_TOTAL - 1
        )
        assert CAVEAT_TERMS_OR_COMBINED not in _codes(sc)

    @pytest.mark.asyncio
    async def test_at_threshold_caveat(self, plugin):
        sc, _ = await _search(
            plugin, '"sidewalk" "snow"', OR_CAVEAT_MIN_TOTAL
        )
        assert CAVEAT_TERMS_OR_COMBINED in _codes(sc)

    @pytest.mark.asyncio
    async def test_single_term_no_caveat(self, plugin):
        sc, _ = await _search(plugin, "municipality", 2404)
        assert CAVEAT_TERMS_OR_COMBINED not in _codes(sc)

    @pytest.mark.asyncio
    async def test_single_phrase_no_caveat(self, plugin):
        sc, _ = await _search(plugin, '"right of way"', 500)
        assert CAVEAT_TERMS_OR_COMBINED not in _codes(sc)

    @pytest.mark.parametrize(
        "query",
        [
            '"sidewalk" and "snow" "occupant"',  # lowercase and works live
            '+"sidewalk" +"snow" occupant',
            '"sidewalk" NOT "snow" occupant',
            '"sidewalk" not "snow" occupant',
            '"sidewalk" -"snow" occupant',
            '("notice of claim" OR "claim for damages") AND municipality',
        ],
    )
    @pytest.mark.asyncio
    async def test_any_narrowing_operator_suppresses(self, plugin, query):
        sc, _ = await _search(plugin, query, 900)
        assert CAVEAT_TERMS_OR_COMBINED not in _codes(sc)

    @pytest.mark.parametrize(
        "query,terms,narrowed",
        [
            (NOTICE_QUERY, 6, False),
            ('"information technology" software approval', 3, False),
            ("a OR b c", 3, False),
            ('title:"notice of claim" injury', 2, False),
            ("claim AND notice", 2, True),
        ],
    )
    def test_query_terms(self, query, terms, narrowed):
        got_terms, got_narrowed = EcodePlugin._query_terms(query)
        assert len(got_terms) == terms
        assert got_narrowed is narrowed


# --------------------------------------------------------------------------
# FIX 2 -- informative empty results
# --------------------------------------------------------------------------


class TestNoMatchInCode:
    @pytest.mark.asyncio
    async def test_empty_quoted_phrase(self, plugin):
        sc, text = await _search(plugin, '"tort claim"', 0)
        assert sc["total_count"] == 0
        assert sc["rows"] == []
        # The plain summary is unchanged.
        assert sc["summary"] == "No results for query '\"tort claim\"'."
        assert text.startswith(sc["summary"])
        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_CODE]
        msg = sc["caveats"][0]["message"]
        assert msg in text
        assert "eCode360 library AN6998" in msg
        assert "Municipality of Anchorage" in msg
        assert "state law" in msg and "repealed" in msg
        assert "browse_structure" in msg and "OR between synonyms" in msg

    @pytest.mark.asyncio
    async def test_wording_is_neutral(self, plugin):
        """Say no section MATCHED, never that the text or the law does not
        exist ('"Labor agreement means"' -> 0 although § 3.70.010 defines
        the term)."""
        sc, _ = await _search(plugin, '"purchasing card"', 0)
        msg = sc["caveats"][0]["message"].lower()
        assert "matched this query as written" in msg
        assert "not proof the text is absent" in msg
        assert "quotation marks around a defined term" in msg
        for claim in ("does not appear", "does not exist", "no such law",
                      "is not the law"):
            assert claim not in msg

    @pytest.mark.parametrize(
        "query,cite",
        [
            ('"Public Employment Relations Act"', '"AS 23.40"'),
            ('"public employment relations act" leave', '"AS 23.40"'),
            ('"AS 39.25"', '"AS 23.40"'),
            ('"Alaska Statutes" tort', '"AS 23.40"'),
        ],
    )
    @pytest.mark.asyncio
    async def test_state_law_hint(self, plugin, query, cite):
        sc, text = await _search(plugin, query, 0)
        assert _codes(sc) == [
            CAVEAT_NO_MATCH_IN_CODE,
            CAVEAT_STATE_LAW_NAMED,
        ]
        hint = sc["caveats"][1]["message"]
        assert hint in text
        assert cite in hint

    @pytest.mark.parametrize(
        "query",
        ['"administrative leave"', '"as 5 parcels"', '"claim for damages"'],
    )
    @pytest.mark.asyncio
    async def test_no_state_law_hint_otherwise(self, plugin, query):
        sc, _ = await _search(plugin, query, 0)
        assert CAVEAT_STATE_LAW_NAMED not in _codes(sc)

    @pytest.mark.asyncio
    async def test_page_past_end_is_not_no_match(self, plugin):
        """618 matches exist; the caller just paged too far. Saying the code
        lacks the text would be false."""
        payload = {
            "results": [], "query": "dog license", "page": "999",
            "maxPages": 31, "totalResultCount": 618,
        }
        sc, _ = await _search(
            plugin, "dog license", 618, page=999, payload=payload
        )
        assert _codes(sc) == [CAVEAT_PAGE_PAST_END]

    @pytest.mark.parametrize("tool, args", [
        ("search_code", {"query": "dog license"}),
        ("search_code", {"query": "dog license", "within": "Title 17"}),
        ("find_references", {"section": "9.28.019"}),
    ])
    @pytest.mark.parametrize("page", [100_001, 2**31 - 1, 10**20])
    @pytest.mark.asyncio
    async def test_absurd_page_is_refused_without_a_request(
        self, plugin, tool, args, page
    ):
        """eCode360 answers 500 once page x 20 overflows 32 bits; that was
        retried three times and logged as a server fault. It is a caller
        mistake and never goes upstream."""
        _wire(plugin, {})
        result = await plugin.execute_tool(tool, {**args, "page": page})
        assert result.success is False
        assert "page must be at most" in result.error_message
        plugin.client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_unmeasured_total_is_not_no_match(self, plugin):
        """Rows but no totalResultCount is an UNMEASURED total (null), not a
        known zero -- the no-match caveat must not fire on it."""
        payload = {"results": _hits(3), "query": "x", "page": "0"}
        sc, _ = await _search(plugin, "x", 3, payload=payload)
        assert sc["total_count"] is None
        assert CAVEAT_NO_MATCH_IN_CODE not in _codes(sc)


# --------------------------------------------------------------------------
# title:<number> is not a Title filter
# --------------------------------------------------------------------------


class TestTitleFieldIsHeading:
    @pytest.mark.parametrize(
        "query",
        [
            '"emergency vehicle" AND stationary AND title:9*',
            '"hazard lights" OR "tow truck" AND title:9',
            '"28.15" AND Title:"21"',
        ],
    )
    @pytest.mark.asyncio
    async def test_empty_result_explains_title_field(self, plugin, query):
        sc, text = await _search(plugin, query, 0)
        # (The query that mixes OR and AND also gets the note about
        # parentheses, after these two.)
        assert _codes(sc)[:2] == [
            CAVEAT_NO_MATCH_IN_CODE,
            CAVEAT_TITLE_FIELD_IS_HEADING,
        ]
        assert sc["caveats"][1]["message"] in text

    @pytest.mark.asyncio
    async def test_reported_when_results_exist_too(self, plugin):
        sc, text = await _search(plugin, "title:9", 4)
        assert _codes(sc) == [CAVEAT_TITLE_FIELD_IS_HEADING]
        assert sc["caveats"][0]["message"] in text

    @pytest.mark.parametrize(
        "query",
        [
            "title:penalty AND violation",
            'title:"notice of claim"',
            '"Title 9" AND parking',
            "subtitle:9",
        ],
    )
    @pytest.mark.asyncio
    async def test_not_reported_for_heading_words(self, plugin, query):
        sc, _ = await _search(plugin, query, 4)
        assert CAVEAT_TITLE_FIELD_IS_HEADING not in _codes(sc)


# --------------------------------------------------------------------------
# A * inside quotes returns nothing with AND
# --------------------------------------------------------------------------


class TestWildcardInQuotes:
    @pytest.mark.asyncio
    async def test_empty_result_suggests_unquoted_form(self, plugin):
        query = '"indemnif*" AND "insurance" AND "risk"'
        sc, text = await _search(plugin, query, 0)
        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_CODE, CAVEAT_WILDCARD_IN_QUOTES]
        message = sc["caveats"][1]["message"]
        assert 'Try: indemnif* AND "insurance" AND "risk"' in message
        assert message in text
        assert sc["query"] == query
        validate(sc, SEARCH_OUTPUT_SCHEMA)

    @pytest.mark.asyncio
    async def test_wildcard_inside_a_phrase_gets_advice_without_rewrite(self, plugin):
        sc, _ = await _search(plugin, '"contract* award" AND mayor', 0)
        message = sc["caveats"][1]["message"]
        assert sc["caveats"][1]["code"] == CAVEAT_WILDCARD_IN_QUOTES
        assert "Try:" not in message

    @pytest.mark.parametrize(
        "query",
        [
            'indemnif* AND "insurance" AND "risk"',
            '"insurance" AND indemnif* AND "risk"',
            '"bus lane"',
        ],
    )
    @pytest.mark.asyncio
    async def test_not_reported_for_unquoted_wildcards(self, plugin, query):
        sc, _ = await _search(plugin, query, 0)
        assert CAVEAT_WILDCARD_IN_QUOTES not in _codes(sc)

    @pytest.mark.asyncio
    async def test_not_reported_when_results_exist(self, plugin):
        sc, _ = await _search(plugin, '"volunteer*"', 4)
        assert CAVEAT_WILDCARD_IN_QUOTES not in _codes(sc)


# --------------------------------------------------------------------------
# 1.15.0 -- a proximity search is not run as one; ordinance PDFs are named
# --------------------------------------------------------------------------


class TestProximityIgnored:
    """A proximity query such as '"notice of claim"~3' came back as an
    ordinary exact-phrase result, with nothing to say the ~3 did nothing."""

    @pytest.mark.asyncio
    async def test_noted_when_there_are_hits(self, plugin):
        query = '"notice of claim"~3'
        sc, text = await _search(
            plugin, query, 1, payload=_page(query, 1, n_rows=1)
        )

        assert "proximity_ignored" in _codes(sc)
        note = next(c for c in sc["caveats"] if c["code"] == "proximity_ignored")
        assert 'after "notice of claim" was ignored' in note["message"]
        # "of" is dropped from the suggestion: it matches everything.
        assert '("notice" AND "claim")' in note["message"]
        assert note["message"] in text

    @pytest.mark.asyncio
    async def test_noted_when_there_are_none(self, plugin):
        sc, _ = await _search(plugin, '"shall not liable"~2 AND damages', 0)
        assert "proximity_ignored" in _codes(sc)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        ['"notice of claim"', "claim~3", '"B-4" OR "I-3"', 'title:"snow"'],
    )
    async def test_not_attached_to_other_queries(self, plugin, query):
        sc, _ = await _search(plugin, query, 3, payload=_page(query, 3, 3))
        assert "proximity_ignored" not in _codes(sc)

    @pytest.mark.asyncio
    async def test_one_word_phrase_gets_no_and_suggestion(self, plugin):
        sc, _ = await _search(plugin, '"snow"~3', 2, payload=_page('"snow"~3', 2, 2))
        note = next(c for c in sc["caveats"] if c["code"] == "proximity_ignored")
        assert " AND " not in note["message"]


class TestOrdinancePdfHit:
    @pytest.mark.asyncio
    async def test_law_hit_is_labelled_an_ordinance_not_code(self, plugin):
        payload = {
            "results": [
                {"id": "LF2907762", "title": "AO No. 2026-108(S)",
                 "url": "https://live.ecode360.com/AN6998/laws/LF2907762.pdf",
                 "type": "law", "text": "AO No. 2026-108(S), As Amended",
                 "pdf": True},
                {"id": "753304506", "title": "OLD Title 21", "type": "doc",
                 "url": "https://live.ecode360.com/documents/AN6998/x.pdf",
                 "text": "old", "pdf": True},
            ],
            "query": "q", "page": "0", "maxPages": 1, "totalResultCount": 2,
        }
        sc, text = await _search(plugin, '"2026-108"', 2, payload=payload)

        law, doc = sc["rows"]
        assert law["is_pdf"] is True
        assert law["url"] == "https://live.ecode360.com/AN6998/laws/LF2907762.pdf"
        assert text.count("(Ordinance PDF") == 1
        assert "not the code itself" in text
        assert text.count("(PDF document") == 1
