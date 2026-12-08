"""Fixes from a review of the plugin (1.24.3).

- An explicit null for an optional argument means "not supplied".
- A search the upstream refuses is not reported as a wrong guid.
(The PDF text check after a code update is in test_ecode_attachment_find.)
"""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tests.test_ecode_audit_2026_11_18 import _route
from tests.test_ecode_audit_2026_11_18 import plugin  # noqa: F401
from tests.test_ecode_chapters_and_attachments import (
    GOOD_URL,
    _attachment_plugin,
    _pdf_response,
)


class TestExplicitNull:
    @pytest.mark.asyncio
    async def test_browse_structure_guid_null_is_the_top(self, plugin):  # noqa: F811
        paths = []

        def upstream(path, params):
            paths.append(path)
            return {"guid": "AN6998", "title": "Code", "type": "code",
                    "children": []}

        _route(plugin, upstream)
        result = await plugin.execute_tool("browse_structure", {"guid": None})
        assert result.success, result.error_message
        assert paths

    @pytest.mark.asyncio
    async def test_get_section_guid_null_is_still_required(self, plugin):  # noqa: F811
        result = await plugin.execute_tool("get_section", {"guid": None})
        assert not result.success
        assert "guid is required" in result.error_message

    @pytest.mark.asyncio
    async def test_read_attachment_layout_null_is_the_default(self):
        p = _attachment_plugin(_pdf_response(["A kennel"]))
        result = await p.execute_tool(
            "read_attachment", {"url": GOOD_URL, "layout": None}
        )
        assert result.success, result.error_message
        assert result.structured_content["layout"] is True


class TestSearchRefusedUpstream:
    @pytest.mark.asyncio
    async def test_a_400_on_search_does_not_blame_a_guid(self, plugin):  # noqa: F811
        async def get(path, params=None, **_):
            return httpx.Response(
                400,
                json={"message": "bad query"},
                request=httpx.Request("GET", "https://api.ecode360.com" + path),
            )

        plugin.client = MagicMock()
        plugin.client.get = AsyncMock(side_effect=get)
        result = await plugin.execute_tool("search_code", {"query": "snow"})
        assert not result.success
        assert "refused the search" in result.error_message
        assert "guid" not in result.error_message
