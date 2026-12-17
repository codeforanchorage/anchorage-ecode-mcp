"""Fewer upstream waits, and one clearer refusal (1.25.2).

1. A subsection reference ("9.28.020B.2") is read from the outline with
   no search first. The search could only answer that no section has
   that number, and eCode360's search stalls for about 5 s one time in
   eight.
2. Requests through the short-lived response cache are shared while on
   their way: a batch of three subsections of one section fetched the
   section three times at once.
3. `within` given an ordinance number points at find_ordinance.
4. The list of ordinance PDFs (adopted, not yet codified) is kept like
   the outline, and in the shared cache, instead of being searched for on
   every find_ordinance and recent_ordinances call.
"""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

import plugins.ecode.plugin as ecode_mod
from plugins.ecode.plugin import EcodeAPIError, EcodePlugin
from tests.test_ecode_find_ordinance import (
    LAW_HITS,
    PDF_108,
    _find,
    _plugin_with_pdfs,
)
from tests.test_ecode_outline_sections import _contents, _plugin, _searches
from tests.test_ecode_shared_cache import FakeS3

REQ = httpx.Request("GET", "https://api.ecode360.com/v1/x")
CODE_DATE = "2026-11-10"
PENDING_KEY = "v1/pending-ordinances.json"


# ── 1. A subsection reference needs no search ────────────────────────────


@pytest.mark.outline_sections
class TestSubsectionFromTheOutline:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "ref", ["9.28.020B", "9.28.020B.2", "§ 9.28.020b2a", "9.28.020(B)(2)"]
    )
    async def test_no_search(self, ref):
        p = _plugin()
        result = await p.execute_tool("get_section", {"guid": ref})

        assert result.success, result.error_message
        assert _searches(p) == []
        assert _contents(p) == ["s928020"]

    @pytest.mark.asyncio
    async def test_a_batch_of_subsections_of_one_section(self):
        p = _plugin()
        result = await p.execute_tool(
            "get_sections",
            {"sections": ["9.28.020A", "9.28.020C", "9.28.020D.2"]},
        )

        assert result.success, result.error_message
        assert _searches(p) == []
        # The section once, though three subsections of it were asked for.
        assert _contents(p) == ["s928020"]

    @pytest.mark.asyncio
    async def test_a_numeric_tail_still_asks_search(self):
        """'9.28.020.5' may be a building-code section of its own, which
        search can find when the outline does not list it."""
        p = _plugin(search_hits=[("part5", "§ 9.28.020.5")])
        result = await p.execute_tool("get_section", {"guid": "9.28.020.5"})

        assert result.success, result.error_message
        assert len(_searches(p)) == 1
        assert _contents(p) == ["part5"]

    @pytest.mark.asyncio
    async def test_without_the_outline_search_still_answers(self):
        p = _plugin(toc_status=500)
        result = await p.execute_tool("get_section", {"guid": "9.28.020B"})

        # The section cannot be found without either; the point is that a
        # failed outline does not turn into a server fault.
        assert result.success is False
        assert "No section numbered" in result.error_message
        assert _searches(p)

    @pytest.mark.asyncio
    async def test_a_charter_reference_is_left_alone(self):
        p = _plugin()
        await p.execute_tool("get_section", {"guid": "Charter 4.01B"})
        assert "/code/content/s928020" not in " ".join(p.calls)


# ── 2. One request for callers asking for the same thing at once ────────


def _counting_plugin(fail=False, delay=0.02):
    p = _plugin()
    sent = []

    async def fake_get(path, params=None, **_kw):
        sent.append(path)
        await asyncio.sleep(delay)
        if fail:
            return httpx.Response(500, json={"message": "down"}, request=REQ)
        return httpx.Response(200, json={"id": "1", "content": "x"},
                              request=REQ)

    p.client.get = AsyncMock(side_effect=fake_get)
    p.sent = sent
    return p


class TestRequestsOnTheirWay:
    @pytest.mark.asyncio
    async def test_one_request_for_three_callers(self):
        p = _counting_plugin()
        path = "/customer/AN6998/code/content/1"
        results = await asyncio.gather(
            *(p._get_recent_json(path) for _ in range(3))
        )

        assert len(p.sent) == 1
        assert results[0] is results[1] is results[2]
        assert ecode_mod._RECENT_INFLIGHT == {}

    @pytest.mark.asyncio
    async def test_different_paths_are_not_shared(self):
        p = _counting_plugin()
        await asyncio.gather(
            p._get_recent_json("/customer/AN6998/code/content/1"),
            p._get_recent_json("/customer/AN6998/code/content/2"),
        )
        assert len(p.sent) == 2

    @pytest.mark.asyncio
    async def test_a_failure_reaches_every_caller_and_is_not_kept(
        self, monkeypatch
    ):
        monkeypatch.setattr(ecode_mod, "RETRY_ONLY_WITHIN_S", 0)
        p = _counting_plugin(fail=True)
        path = "/customer/AN6998/code/content/1"
        results = await asyncio.gather(
            p._get_recent_json(path),
            p._get_recent_json(path),
            return_exceptions=True,
        )

        assert all(isinstance(r, EcodeAPIError) for r in results)
        assert ecode_mod._RECENT_INFLIGHT == {}
        assert ecode_mod._RECENT_CACHE == {}

    @pytest.mark.asyncio
    async def test_one_caller_giving_up_does_not_stop_the_others(self):
        p = _counting_plugin(delay=0.05)
        path = "/customer/AN6998/code/content/1"
        first = asyncio.ensure_future(p._get_recent_json(path))
        second = asyncio.ensure_future(p._get_recent_json(path))
        await asyncio.sleep(0.01)
        first.cancel()

        assert (await second)["id"] == "1"
        assert len(p.sent) == 1


# ── 3. An ordinance number as `within` ───────────────────────────────────


class TestOrdinanceNumberAsWithin:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "within, number",
        [
            ("2026-19", "2026-19"),
            ("AO 2026-19(S)", "2026-19(S)"),
            ("AO No. 2026-19", "2026-19"),
            ("Ordinance No. 85-8", "85-8"),
            (" 2026 - 19 ", "2026-19"),
        ],
    )
    async def test_points_at_find_ordinance(self, within, number):
        p = _plugin()
        result = await p.execute_tool(
            "search_code", {"query": "fence", "within": within}
        )

        assert result.success is False
        message = result.error_message
        assert "looks like an ordinance number" in message
        assert f"find_ordinance('{number}')" in message
        assert f"search_code('\"{number}\"')" in message
        assert _searches(p) == []

    @pytest.mark.asyncio
    async def test_other_names_keep_the_old_message(self):
        p = _plugin()
        result = await p.execute_tool(
            "search_code", {"query": "fence", "within": "Zoning"}
        )
        assert result.success is False
        assert "is not a title, chapter, section or guid" in (
            result.error_message
        )
        assert "ordinance" not in result.error_message


# ── 4. The list of ordinance PDFs is kept ────────────────────────────────


def _pdf_searches(p):
    return [q for q in p.queries
            if q.get("query") == ecode_mod.PENDING_ORDINANCE_QUERY]


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()

    async def dated(self):
        return CODE_DATE

    monkeypatch.setattr(EcodePlugin, "_code_last_updated", dated)
    monkeypatch.setattr(
        EcodePlugin, "_shared_cache_client", staticmethod(lambda: (fake, "bkt"))
    )
    return fake


class TestOrdinancePdfListKept:
    @pytest.mark.asyncio
    async def test_a_warm_container_searches_once(self):
        p = _plugin_with_pdfs()
        first, _ = await _find("AO 2026-108(S)", p)
        second, _ = await _find("AO 2026-108(S)", p)

        assert len(_pdf_searches(p)) == 1
        assert first["ordinance_pdfs"] == second["ordinance_pdfs"]
        assert second["ordinance_pdfs"][0]["url"] == PDF_108

    @pytest.mark.asyncio
    async def test_the_kept_list_is_not_written_to(self):
        p = _plugin_with_pdfs()
        await _find("AO 2026-108(S)", p)
        kept = next(
            v[1] for k, v in ecode_mod._STATIC_CACHE.items()
            if k[1] == ecode_mod._PENDING_ORDINANCES_KEY
        )
        assert all(set(row) == {"ordinance", "url"} for row in kept)

    @pytest.mark.asyncio
    async def test_a_failed_search_is_not_kept(self):
        p = _plugin_with_pdfs(search_status=500)
        await _find("AO 2026-108(S)", p)
        await _find("AO 2026-108(S)", p)

        assert not any(
            k[1] == ecode_mod._PENDING_ORDINANCES_KEY
            for k in ecode_mod._STATIC_CACHE
        )

    @pytest.mark.asyncio
    async def test_a_cold_container_reads_the_shared_copy(self, s3):
        await _find("AO 2026-108(S)", _plugin_with_pdfs())
        assert PENDING_KEY in s3.objects
        stored = json.loads(s3.objects[PENDING_KEY])
        assert stored["code_last_updated"] == CODE_DATE

        ecode_mod._STATIC_CACHE.clear()  # a different, cold container
        ecode_mod._RECENT_CACHE.clear()
        p = _plugin_with_pdfs()
        sc, _ = await _find("AO 2026-108(S)", p)

        assert _pdf_searches(p) == []
        assert sc["ordinance_pdfs"][0]["url"] == PDF_108

    @pytest.mark.asyncio
    async def test_an_empty_list_is_not_shared(self, s3):
        await _find("AO 2026-108(S)", _plugin_with_pdfs(hits=[]))
        assert PENDING_KEY not in s3.objects

    @pytest.mark.asyncio
    async def test_a_stored_object_of_the_wrong_shape_is_searched_again(
        self, s3
    ):
        s3.objects[PENDING_KEY] = json.dumps({
            "version": ecode_mod.SHARED_CACHE_VERSION,
            "path": ecode_mod._PENDING_ORDINANCES_SHARED_PATH,
            "code_last_updated": CODE_DATE,
            "fetched_at": __import__("time").time() - 60,
            "data": {"ordinances": [{"ordinance": 5}]},
        }).encode()
        p = _plugin_with_pdfs()
        await _find("AO 2026-108(S)", p)
        assert len(_pdf_searches(p)) == 1

    def test_law_hits_fixture_has_a_pdf(self):
        assert any(h.get("type") == "law" for h in LAW_HITS)
