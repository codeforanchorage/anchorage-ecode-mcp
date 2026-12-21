"""Searches that are asked for together, and find_definition(within=...).

eCode360's search sometimes pauses about five seconds, and requests sent
together pause together. So independent searches go out at once: the rest
of a scoped scan's window in one wave, find_ordinance's PDF search beside
its lookup, and the first two pages of its citing-sections search.

A common term is defined in dozens of places, and the definition that
applies is the one for the area of law in question; find_definition looks
past the first page of title matches, lists what it does not print, and
takes `within` to print the definitions in one title or chapter.
"""

import asyncio

import pytest
from jsonschema import validate

from plugins.ecode.plugin import (
    CAVEAT_MORE_DEFINITIONS,
    CAVEAT_NO_DEFINITION_FOUND,
    DEFINITION_OUTPUT_SCHEMA,
    DEFINITION_SCAN_PAGES,
    MAX_DEFINITIONS,
    PENDING_ORDINANCE_QUERY,
    SCOPE_SCAN_EAGER_PAGES,
    SCOPE_SCAN_PAGES,
)
from tests.test_ecode_find_ordinance import _find, _plugin_with_pdfs
from tests.test_ecode_scoped_search import (
    DEF_LOT,
    DEF_VEHICLE,
    DUI,
    _hit,
    _plugin,
)


def _track_searches(plugin, delay=0.02):
    """Wrap the client so each search takes `delay` seconds; record the
    most searches in flight at once and the order they started in."""
    inner = plugin.client.get.side_effect
    state = {"now": 0, "max": 0, "started": []}

    async def fake_get(path, params=None, **kw):
        if not path.endswith("/search"):
            return await inner(path, params=params, **kw)
        state["now"] += 1
        state["max"] = max(state["max"], state["now"])
        state["started"].append((params["query"], int(params["page"])))
        try:
            await asyncio.sleep(delay)
            return await inner(path, params=params, **kw)
        finally:
            state["now"] -= 1

    plugin.client.get.side_effect = fake_get
    return state


class TestScanWaves:
    @pytest.mark.asyncio
    async def test_rest_of_the_window_goes_out_in_one_wave(self):
        pages = {n: [] for n in range(SCOPE_SCAN_PAGES)}
        pages[0] = [DUI]
        p = _plugin(pages, total=500, max_pages=25)
        state = _track_searches(p)

        result = await p.execute_tool(
            "search_code", {"query": "vehicle", "within": "Title 9"}
        )

        assert result.success, result.error_message
        # the first pages together (page 0 gives the total), then the
        # rest of the window together: two waves, never one page at a time
        started = [page for _query, page in state["started"]]
        assert sorted(started[:SCOPE_SCAN_EAGER_PAGES]) == list(
            range(SCOPE_SCAN_EAGER_PAGES)
        )
        assert sorted(started) == list(range(SCOPE_SCAN_PAGES))
        assert state["max"] == SCOPE_SCAN_PAGES - SCOPE_SCAN_EAGER_PAGES


class TestFindOrdinanceSearchesTogether:
    @pytest.mark.asyncio
    async def test_pdf_search_runs_beside_the_citing_search(self):
        p = _plugin_with_pdfs()
        state = _track_searches(p, delay=0.05)

        sc, _text = await _find("AO 2026-108(S)", p)

        assert sc["found"] is False
        assert sorted(state["started"]) == sorted([
            (PENDING_ORDINANCE_QUERY, 0),
            ('"2026-108"', 0),
            ('"2026-108"', 1),
        ])
        # the PDF search and both citing pages were in flight at once
        assert state["max"] == 3

    @pytest.mark.asyncio
    async def test_a_failed_lookup_does_not_leave_the_pdf_search_running(
        self,
    ):
        p = _plugin_with_pdfs()
        _track_searches(p, delay=0.05)

        async def boom(*_a, **_kw):
            raise RuntimeError("table unavailable")

        p._fetch_section_titled = boom
        result = await p.execute_tool(
            "find_ordinance", {"ordinance": "AO 2026-108(S)"}
        )

        assert result.success is False
        await asyncio.sleep(0)
        pending = [
            t for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done()
            and "pending_ordinances" in repr(t.get_coro())
        ]
        assert pending == []


def _defs(n, prefix="9.04.010B", base=1000):
    return [
        _hit(str(base + i), f"{prefix}{{{i}}}", '"Director"')
        for i in range(n)
    ]


async def _define(plugin, **args):
    result = await plugin.execute_tool("find_definition", args)
    assert result.success, result.error_message
    sc = result.structured_content
    validate(sc, DEFINITION_OUTPUT_SCHEMA)
    text = result.content[0]["text"]
    for caveat in sc["caveats"]:
        assert caveat["message"] in text
    return sc, text


def _codes(sc):
    return [c["code"] for c in sc["caveats"]]


class TestDefinitionsPastTheFirstPage:
    @pytest.mark.asyncio
    async def test_later_pages_are_read_and_the_rest_listed(self):
        hits = _defs(20) + _defs(20, "21.15.040", base=2000) + [
            _hit("3005", "3.30.005{16}", '"Director"')
        ]
        pages = {0: hits[:20], 1: hits[20:40], 2: hits[40:]}
        p = _plugin(pages, total=41, max_pages=3)

        sc, text = await _define(p, term="director")

        searched = sorted(
            int(params["page"]) for path, params in p.calls
            if path.endswith("/search")
        )
        assert searched == list(range(DEFINITION_SCAN_PAGES))
        assert len(sc["definitions"]) == MAX_DEFINITIONS
        more = sc["more_definitions"]
        assert len(more) == 41 - MAX_DEFINITIONS
        assert more[-1]["defined_in"] == "3.30.005"
        assert "§ 3.30.005" in text and "guid: 3005" in text
        assert sc["summary"].startswith("41 definition(s) for 'director'")
        assert CAVEAT_MORE_DEFINITIONS in _codes(sc)
        more_note = next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_MORE_DEFINITIONS
        )
        assert "within" in more_note
        assert "Only the first" not in more_note  # all 41 were examined
        assert sc["within"] is None

    @pytest.mark.asyncio
    async def test_one_page_of_matches_is_one_search(self):
        p = _plugin({0: [DEF_VEHICLE, DUI]})

        sc, _text = await _define(p, term="vehicle")

        assert [
            params["page"] for path, params in p.calls
            if path.endswith("/search")
        ] == [0]
        assert sc["more_definitions"] == []
        assert CAVEAT_MORE_DEFINITIONS not in _codes(sc)

    @pytest.mark.asyncio
    async def test_matches_past_the_scan_are_reported(self):
        pages = {
            n: _defs(20, f"9.{n:02d}.010", base=1000 * (n + 1))
            for n in range(3)
        }
        p = _plugin(pages, total=180, max_pages=9)

        sc, _text = await _define(p, term="director")

        note = next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_MORE_DEFINITIONS
        )
        assert "Only the first 60 of 180 title matches" in note


class TestDefinitionWithin:
    @pytest.mark.asyncio
    async def test_only_definitions_in_scope_are_kept(self):
        p = _plugin({0: [DEF_VEHICLE, DEF_LOT, DUI]})

        sc, text = await _define(p, term="lot", within="Title 21")

        assert [d["guid"] for d in sc["definitions"]] == ["d2"]
        assert sc["within"] and "Title 21" in sc["within"]
        assert "within Title 21" in sc["summary"]
        assert sc["more_definitions"] == []

    @pytest.mark.asyncio
    async def test_scope_with_no_definition_says_to_look_code_wide(self):
        p = _plugin({0: [DEF_VEHICLE]})

        sc, _text = await _define(p, term="vehicle", within="Title 21")

        assert sc["definitions"] == []
        note = next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_NO_DEFINITION_FOUND
        )
        assert "without within" in note
        # and the search to try for a definition written inline
        assert '"vehicle" AND means' in note

    @pytest.mark.asyncio
    async def test_unknown_scope_is_a_caller_error(self):
        p = _plugin({0: [DEF_VEHICLE]})
        result = await p.execute_tool(
            "find_definition", {"term": "vehicle", "within": "Title 99"}
        )
        assert result.success is False
        assert "within" in result.error_message.lower() or (
            "99" in result.error_message
        )

    @pytest.mark.asyncio
    async def test_long_within_is_refused(self):
        p = _plugin({0: []})
        result = await p.execute_tool(
            "find_definition", {"term": "vehicle", "within": "x" * 300}
        )
        assert result.success is False
        assert "within is too long" in result.error_message
