"""Smoke test for the Anchorage Municipal Code MCP server.

Exercises the JSON-RPC surface, the transport rules, the caller-error codes
and the structured-output contract end-to-end against a running deployment.
Read-only; paces calls to stay under the API Gateway rate limit (15 rps) and
the WAF per-IP cap (2000/5min).

    python scripts/smoke_prod.py                      # prod (custom domain)
    python scripts/smoke_prod.py http://localhost:8000/mcp

WHAT THIS DOES NOT ASSERT, on purpose
-------------------------------------
eCode360 republishes the Anchorage code -- it was last updated 2026-08-12
while this was being written -- so anything pinned to the CONTENT of the
code is a test that will fail one day for being right. There are no
assertions here that a query returns N results, that a given section is the
third hit, or that a chapter has a particular number of children.

What is asserted instead is the CAPABILITY: that a search returns rows at
all, that every guid a search hands back is one get_section accepts, that a
section reports back the same guid it was asked for, and that
structuredContent is present on both a hit and a miss. Those hold whatever
the code says this week.
"""

import json
import sys
import time
import urllib.error
import urllib.request

DEFAULT_URL = "https://anchorage-ecode.codeforanchorage.org/mcp"
URL = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL

PASS = "PASS"
FAIL = "FAIL"
results = []
_id = [0]

try:
    from jsonschema import ValidationError, validate

    HAVE_JSONSCHEMA = True
except ImportError:  # pragma: no cover - smoke script runs outside the venv too
    HAVE_JSONSCHEMA = False


def check(label, ok, detail=""):
    results.append((label, ok))
    mark = PASS if ok else FAIL
    print(f"[{mark}] {label}" + (f" -- {detail}" if detail else ""))


def raw(body, headers=None, method="POST"):
    """Return (status, parsed_body_or_None). Does not raise on 4xx/5xx."""
    req = urllib.request.Request(
        URL,
        data=body.encode() if body is not None else None,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            payload = r.read().decode()
            status = r.status
    except urllib.error.HTTPError as e:
        payload = e.read().decode()
        status = e.code
    time.sleep(0.4)  # pace well under 15 rps
    try:
        return status, json.loads(payload) if payload else None
    except json.JSONDecodeError:
        return status, None


def rpc(method, params=None, headers=None):
    _id[0] += 1
    payload = {"jsonrpc": "2.0", "id": _id[0], "method": method}
    if params is not None:
        payload["params"] = params
    _status, body = raw(json.dumps(payload), headers=headers)
    return body or {}


def call_tool(name, args):
    return rpc("tools/call", {"name": f"ecode__{name}", "arguments": args})


def text_of(resp):
    return resp["result"]["content"][0]["text"]


def structured_of(resp):
    return resp.get("result", {}).get("structuredContent")


# ── 1. transport ───────────────────────────────────────────────────────────

try:
    r = rpc("ping")
    # The spec defines the ping result as an empty object -- the liveness
    # signal is the successful response itself, not its body.
    check("ping returns {}", r.get("result") == {} and "error" not in r,
          str(r.get("result")))
except Exception as e:
    check("ping returns {}", False, repr(e))

try:
    r = rpc(
        "initialize",
        {"protocolVersion": "2025-11-25", "capabilities": {},
         "clientInfo": {"name": "smoke", "version": "1.0"}},
    )
    si = r["result"]["serverInfo"]
    pv = r["result"]["protocolVersion"]
    # The current revision must be echoed back, not negotiated down.
    check(
        "initialize negotiates 2025-11-25",
        si["name"] == "Anchorage Municipal Code MCP" and pv == "2025-11-25",
        json.dumps({"serverInfo": si, "protocolVersion": pv}),
    )
    check("initialize carries instructions", bool(r["result"].get("instructions")))
except Exception as e:
    check("initialize negotiates 2025-11-25", False, repr(e))

PING = '{"jsonrpc":"2.0","id":99,"method":"ping"}'

for label, headers, expect in [
    ("no Origin is allowed (native clients)", {}, 200),
    ("allowlisted Origin is allowed", {"Origin": "https://claude.ai"}, 200),
    ("disallowed Origin is refused", {"Origin": "https://evil.example"}, 403),
    ("unknown protocol version is refused",
     {"MCP-Protocol-Version": "2026-07-28"}, 400),
    ("supported protocol version passes",
     {"MCP-Protocol-Version": "2025-11-25"}, 200),
]:
    try:
        status, _body = raw(PING, headers=headers)
        check(label, status == expect, f"HTTP {status} (expected {expect})")
    except Exception as e:
        check(label, False, repr(e))

try:
    status, _body = raw(None, method="GET")
    check("GET /mcp is not allowed", status == 405, f"HTTP {status}")
except Exception as e:
    check("GET /mcp is not allowed", False, repr(e))


# ── 2. caller errors are caller errors, not server faults ──────────────────

try:
    r = rpc("server/discover")
    err = r.get("error", {})
    check("unknown method -> -32601", err.get("code") == -32601, str(err.get("code")))
except Exception as e:
    check("unknown method -> -32601", False, repr(e))

try:
    r = rpc("tools/call", {"name": "ecode__no_such_tool", "arguments": {}})
    err = r.get("error", {})
    # The available-tool list rides in `data` so a model can self-correct.
    check(
        "unknown tool -> -32602 with the available list",
        err.get("code") == -32602 and "search_code" in str(err.get("data")),
        str(err.get("code")),
    )
except Exception as e:
    check("unknown tool -> -32602 with the available list", False, repr(e))

try:
    r = rpc("tools/call", {"arguments": {}})
    check("tools/call with no name -> -32602",
          r.get("error", {}).get("code") == -32602, str(r.get("error")))
except Exception as e:
    check("tools/call with no name -> -32602", False, repr(e))

try:
    r = rpc("tools/call", {"name": "ecode__search_code", "arguments": "query=dogs"})
    err = r.get("error", {})
    # Before the fix this reached the plugin and came back as a tool RESULT
    # reading "'str' object has no attribute 'get'".
    check(
        "non-object arguments -> -32602, not a tool result",
        err.get("code") == -32602 and "result" not in r,
        str(err.get("code")),
    )
except Exception as e:
    check("non-object arguments -> -32602, not a tool result", False, repr(e))

try:
    r = call_tool("search_code", {"query": "dog", "page": "two"})
    msg = text_of(r)
    check(
        "bad page names the argument and the value",
        "page" in msg and "two" in msg and "invalid literal" not in msg,
        msg[:70],
    )
except Exception as e:
    check("bad page names the argument and the value", False, repr(e))

try:
    r = call_tool("get_section", {"guid": "99.99.999"})
    msg = text_of(r)
    check(
        "unknown section number is named as such",
        "section NUMBER" in msg and "search_code" in msg,
        msg[:70],
    )
except Exception as e:
    check("unknown section number is named as such", False, repr(e))

try:
    r = call_tool("get_section", {"guid": "§ 21.05.010"})
    sc = structured_of(r) or {}
    codes = [c.get("code") for c in sc.get("caveats", [])]
    check(
        "section number resolves to its guid",
        sc.get("guid") == "49422044"
        and "resolved_from_section_number" in codes,
        f"guid={sc.get('guid')} caveats={codes}",
    )
except Exception as e:
    check("section number resolves to its guid", False, repr(e))


# ── 3. tool metadata ───────────────────────────────────────────────────────

schemas = {}
tools = {}
try:
    r = rpc("tools/list")
    tools = {t["name"]: t for t in r["result"]["tools"]}
    schemas = {n: t.get("outputSchema") for n, t in tools.items()}

    check("tools/list returns the eCode tool set",
          set(tools) == {
              "ecode__search_code",
              "ecode__get_section",
              "ecode__get_sections",
              "ecode__find_definition",
              "ecode__find_references",
              "ecode__recent_ordinances",
              "ecode__find_ordinance",
              "ecode__read_attachment",
              "ecode__browse_structure",
              "ecode__get_table_of_contents",
              "ecode__get_customer_info",
          },
          f"{len(tools)} tools")

    check("every tool has a display title",
          all(t.get("title") for t in tools.values()),
          ", ".join(sorted(t.get("title", "?") for t in tools.values())))

    check(
        "every tool is read-only without idempotentHint",
        all(
            t.get("annotations", {}).get("readOnlyHint") is True
            and "idempotentHint" not in t.get("annotations", {})
            for t in tools.values()
        ),
    )

    with_schema = {n for n, s in schemas.items() if s}
    check(
        "every tool declares an outputSchema",
        with_schema == set(tools),
        ", ".join(sorted(with_schema)),
    )
except Exception as e:
    check("tools/list returns the eCode tool set", False, repr(e))


def conforms(tool_name, structured):
    """Validate against the schema the server itself advertised."""
    if not HAVE_JSONSCHEMA or not schemas.get(tool_name):
        return True, "jsonschema unavailable; shape not validated"
    try:
        validate(structured, schemas[tool_name])
        return True, ""
    except ValidationError as e:
        return False, e.message[:80]


# ── 4. structured output: a hit, a miss, and a page past the end ───────────

first_guid = None
try:
    r = call_tool("search_code", {"query": "dog license", "page": 0})
    sc = structured_of(r)
    ok = sc is not None and len(sc.get("rows", [])) > 0
    if ok:
        # Capability, not scope: every row must be chainable, whatever the
        # code happens to say this week.
        ok = all(row.get("guid") and row.get("url") for row in sc["rows"])
        first_guid = sc["rows"][0]["guid"]
    valid, why = conforms("ecode__search_code", sc) if sc else (False, "no structured")
    check("search hit: structuredContent present and conforming",
          bool(ok and valid), why or f"{len(sc.get('rows', [])) if sc else 0} rows")
except Exception as e:
    check("search hit: structuredContent present and conforming", False, repr(e))

try:
    r = call_tool("search_code", {"query": "zzzqqxnotarealword", "page": 0})
    sc = structured_of(r)
    valid, why = conforms("ecode__search_code", sc) if sc else (False, "no structured")
    # A search that ran and matched nothing is a KNOWN, COMPLETE count of 0 --
    # not null, which would mean unmeasured.
    check(
        "search miss: structuredContent present, rows [], total_count 0",
        sc is not None and sc.get("rows") == [] and sc.get("total_count") == 0
        and valid,
        why or f"total_count={sc.get('total_count') if sc else None!r}",
    )
    codes = [c.get("code") for c in (sc or {}).get("caveats", [])]
    check("search miss: carries the no_match_in_code caveat",
          "no_match_in_code" in codes, f"caveats={codes}")
except Exception as e:
    check("search miss: structuredContent present, rows [], total_count 0",
          False, repr(e))

try:
    # Side-by-side terms are OR'd upstream; a flooded result set must say so.
    r = call_tool(
        "search_code",
        {"query": '"sidewalk" "snow" "occupant"', "page": 0},
    )
    sc = structured_of(r)
    codes = [c.get("code") for c in (sc or {}).get("caveats", [])]
    check("OR-flooded search carries terms_or_combined",
          "terms_or_combined" in codes,
          f"total={sc.get('total_count') if sc else None} caveats={codes}")
except Exception as e:
    check("OR-flooded search carries terms_or_combined", False, repr(e))

try:
    # `within` filters server-side (eCode360 has no scoped search). Capability,
    # not content: whatever matches, every row must sit in the named title.
    r = call_tool(
        "search_code", {"query": '"emergency vehicle"', "within": "Title 9"}
    )
    sc = structured_of(r)
    valid, why = conforms("ecode__search_code", sc) if sc else (False, "no structured")
    rows = (sc or {}).get("rows", [])
    refs = [(row.get("ref") or "").replace("§", "").strip() for row in rows]
    scope = (sc or {}).get("within") or {}
    check(
        "search within Title 9 returns only Title 9 rows",
        bool(valid and rows) and all(
            ref.startswith(("9.", "Ch 9.", "Ttl 9")) for ref in refs
        ) and scope.get("query_total", 0) > len(rows),
        why or f"{len(rows)} rows of {scope.get('query_total')} hits",
    )
except Exception as e:
    check("search within Title 9 returns only Title 9 rows", False, repr(e))

try:
    r = call_tool("search_code", {"query": "dog", "within": "17.05"})
    msg = text_of(r)
    check("ambiguous within is refused, naming both candidates",
          "Chapter 17.05" in msg and "Charter Section 17.05" in msg, msg[:120])
except Exception as e:
    check("ambiguous within is refused, naming both candidates", False, repr(e))

try:
    r = call_tool("search_code", {"query": "dog license", "page": 999})
    sc = structured_of(r)
    # A page past the end must not report a complete count of zero for a
    # query that has matches -- that says "no such law exists" about law
    # that does.
    check(
        "page past the end reports the real total, not a false zero",
        sc is not None and sc.get("rows") == [] and (sc.get("total_count") or 0) > 0,
        f"total_count={sc.get('total_count') if sc else None!r}",
    )
except Exception as e:
    check("page past the end reports the real total, not a false zero",
          False, repr(e))


# ── 5. the round trip that makes search useful ─────────────────────────────

if first_guid:
    try:
        r = call_tool("get_section", {"guid": first_guid})
        sc = structured_of(r)
        valid, why = conforms("ecode__get_section", sc) if sc else (
            False, "no structured")
        # The section must report back the guid it was asked for. A citation
        # that names a different section than the one read is this server's
        # worst failure mode, and it would look completely normal.
        check(
            "a search guid resolves and reports its own guid back",
            bool(sc and sc.get("guid") == first_guid and sc.get("url") and valid),
            why or f"guid={sc.get('guid') if sc else None!r}",
        )
        check(
            "the section carries a citable ref and full text",
            bool(sc and sc.get("text") and sc.get("url", "").startswith("http")),
            f"ref={sc.get('ref') if sc else None!r}",
        )
    except Exception as e:
        check("a search guid resolves and reports its own guid back", False, repr(e))


# ── 6. outline tools ───────────────────────────────────────────────────────

try:
    r = call_tool("browse_structure", {"guid": "ROOT"})
    sc = structured_of(r)
    valid, why = conforms("ecode__browse_structure", sc) if sc else (
        False, "no structured")
    ok = bool(sc and sc.get("children") and valid)
    if ok:
        # Every child must be walkable, and must say what KIND of node it is.
        ok = all(c.get("guid") for c in sc["children"])
        ok = ok and any(c.get("label") for c in sc["children"])
    check("browse_structure(ROOT): walkable children with a node kind", ok,
          why or f"{len(sc.get('children', [])) if sc else 0} children")
except Exception as e:
    check("browse_structure(ROOT): walkable children with a node kind",
          False, repr(e))

try:
    r = call_tool("get_table_of_contents", {})
    sc = structured_of(r)
    valid, why = conforms("ecode__get_table_of_contents", sc) if sc else (
        False, "no structured")
    check("table of contents: structuredContent present and conforming",
          bool(sc and sc.get("children") and valid),
          why or f"{len(sc.get('children', [])) if sc else 0} entries")
    # Three levels: parts -> titles -> chapters, and no sections.
    titles = [t for part in sc["children"] for t in part.get("children", [])]
    chapters = [c for t in titles for c in t.get("children", [])]
    check("table of contents: parts, titles and chapters, no sections",
          len(titles) > 20 and len(chapters) > 100
          and not any("children" in c for c in chapters)
          and "Sections are not listed" in sc.get("summary", ""),
          f"{len(sc['children'])} parts, {len(titles)} titles, "
          f"{len(chapters)} chapters")
except Exception as e:
    check("table of contents: structuredContent present and conforming",
          False, repr(e))


# ── 7. customer info: prose plus conforming structuredContent ──────────────

try:
    r = call_tool("get_customer_info", {})
    txt = text_of(r)
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__get_customer_info", sc)
    check(
        "customer info: structuredContent present and conforming",
        ok
        and "AN6998" in txt
        and sc.get("customer_id") == "AN6998"
        and bool(sc.get("last_updated")),
        why or f"last_updated={sc.get('last_updated')}",
    )
except Exception as e:
    check("customer info: structuredContent present and conforming", False,
          repr(e))


# ── 7b. batch read: several sections, one of them missing ─────────────────

try:
    r = call_tool(
        "get_sections",
        {"sections": ["21.05.010", "49422044", "99.99.999"]},
    )
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__get_sections", sc)
    rows = sc.get("sections") or []
    check(
        "get_sections: found sections returned, missing one reported in place",
        ok
        and not r["result"].get("isError")
        and [s.get("found") for s in rows] == [True, True, False]
        and rows[0].get("guid") == "49422044"
        and bool(rows[0].get("text"))
        and bool(rows[2].get("error")),
        why or f"found={[s.get('found') for s in rows]}",
    )
except Exception as e:
    check(
        "get_sections: found sections returned, missing one reported in place",
        False, repr(e))

try:
    r = call_tool("get_sections", {"sections": []})
    check("get_sections: empty list is a tool error, not a crash",
          bool(r.get("result", {}).get("isError")), text_of(r)[:80])
except Exception as e:
    check("get_sections: empty list is a tool error, not a crash", False,
          repr(e))


# ── 7d. chapter / title references ────────────────────────────────────────

try:
    # A node longer than one response must say how to read on, and the
    # offset it gives must work and return different text.
    import re as _re

    r = call_tool("get_section", {"guid": "Chapter 9.28"})
    first = text_of(r)
    found = _re.search(r"INCOMPLETE.*?offset=(\d+)", first, _re.S)
    more = ""
    if found:
        more = text_of(
            call_tool(
                "get_section",
                {"guid": "Chapter 9.28", "offset": int(found.group(1))},
            )
        )
    check(
        "long node is marked INCOMPLETE and continues from its offset",
        bool(found) and "characters" in more and more[-200:] != first[-200:],
        f"offset={found.group(1) if found else None} next={len(more)} chars",
    )
except Exception as e:
    check("long node is marked INCOMPLETE and continues from its offset",
          False, repr(e))

try:
    r = call_tool("get_section", {"guid": "Chapter 17.05"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__get_section", sc)
    check("chapter reference resolves ('Chapter 17.05')",
          ok and sc.get("guid") == "49401712", why or f"guid={sc.get('guid')}")
except Exception as e:
    check("chapter reference resolves ('Chapter 17.05')", False, repr(e))

try:
    r = call_tool("get_section", {"guid": "17.05"})
    txt = text_of(r)
    check(
        "bare '17.05' is reported as ambiguous (chapter vs Charter section)",
        bool(r["result"].get("isError"))
        and "49401712" in txt and "48977514" in txt,
        txt[:90],
    )
except Exception as e:
    check("bare '17.05' is reported as ambiguous (chapter vs Charter section)",
          False, repr(e))


# ── 7e. PDF attachment: find the use table by search, then read it ────────

try:
    r = call_tool("search_code", {"query": '"Table 21.05-1"'})
    pdf_rows = [row for row in (structured_of(r) or {}).get("rows", [])
                if row.get("is_pdf")]
    pdf_url = pdf_rows[0]["url"] if pdf_rows else ""
    r = call_tool("read_attachment", {"url": pdf_url})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__read_attachment", sc)
    first = (sc.get("pages") or [{}])[0].get("text", "")
    check(
        "read_attachment: Table 21.05-1 PDF found by search and read",
        ok
        and sc.get("page_count", 0) >= 1
        and "TABLE OF ALLOWED USES" in first.upper()
        and "R-1" in first,
        why or f"pages={sc.get('page_count')} url={pdf_url[:60]}",
    )
except Exception as e:
    check("read_attachment: Table 21.05-1 PDF found by search and read",
          False, repr(e))

# A PDF attached to a whole title is listed on a section whose note
# points to it (the Charter Commission Commentary on Charter § 3.01).
try:
    r = call_tool("get_section", {"guid": "Charter Section 3.01"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__get_section", sc)
    listed = sc.get("title_attachments") or []
    commentary = [a for a in listed if "Commentary" in a.get("name", "")]
    lines = (sc.get("text") or "").splitlines()
    check(
        "get_section: Charter 3.01 lists the Commission Commentary PDF",
        ok
        and len(commentary) == 1
        and any(c["code"] == "title_attachments" for c in sc["caveats"])
        # ... and the editor's note is a line of its own, not run into
        # the law.
        and len(lines) == 2
        and lines[0].endswith("attachment to this title.")
        and lines[1].startswith("The municipality may exercise"),
        why or f"listed={[a.get('name') for a in listed]} lines={len(lines)}",
    )
    r = call_tool("read_attachment", {"url": commentary[0]["url"]})
    first = ((structured_of(r) or {}).get("pages") or [{}])[0].get("text", "")
    check("read_attachment: the Commission Commentary url is readable",
          "COMMISSION COMMENTARY" in first.upper(), text_of(r)[:80])
except Exception as e:
    check("get_section: Charter 3.01 lists the Commission Commentary PDF",
          False, repr(e))

# A building-code heading has no text of its own; its parts are separate
# sections, and the read names them.
try:
    r = call_tool("get_section", {"guid": "23.70.705"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__get_section", sc)
    refs = [p.get("ref") for p in sc.get("parts") or []]
    check("get_section: a heading section lists the sections under it",
          ok
          and any(c["code"] == "section_text_in_parts"
                  for c in sc["caveats"])
          and bool(refs)
          and all((ref or "").replace("\xa0", " ").startswith("§ 23.70.705.")
                  for ref in refs),
          why or f"parts={refs}")
except Exception as e:
    check("get_section: a heading section lists the sections under it",
          False, repr(e))

# The same when the heading carries a history note and nothing else.
try:
    r = call_tool("get_section", {"guid": "23.70.703"})
    sc = structured_of(r) or {}
    refs = [p.get("ref") for p in sc.get("parts") or []]
    check("get_section: a heading with only a history note lists its parts",
          len(refs) >= 2 and bool(sc.get("history")), f"parts={refs}")
except Exception as e:
    check("get_section: a heading with only a history note lists its parts",
          False, repr(e))

# A search limited to one section that finds nothing there is checked
# against the section's own text (a defined term escapes a phrase search).
try:
    r = call_tool("search_code", {"query": '"private interest"',
                                  "within": "1.15.180"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__search_code", sc)
    codes = [c["code"] for c in sc.get("caveats") or []]
    check("search_code: words the search missed in a section are reported",
          ok and (bool(sc.get("rows")) or "scope_text_has_terms" in codes),
          why or f"caveats={codes}")
except Exception as e:
    check("search_code: words the search missed in a section are reported",
          False, repr(e))

# A search within a heading section takes in the sections numbered under it.
try:
    r = call_tool("search_code", {"query": '"render interpretations"',
                                  "within": "23.70.703"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__search_code", sc)
    refs = [row.get("ref") for row in sc.get("rows") or []]
    check("search_code: within a heading section covers its parts",
          ok and any("23.70.703.1" in (ref or "") for ref in refs),
          why or f"rows={refs}")
except Exception as e:
    check("search_code: within a heading section covers its parts",
          False, repr(e))

# A Charter section is a scope when cited the usual way, without "Section".
try:
    r = call_tool("search_code", {"query": "assembly",
                                  "within": "Charter 4.01"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__search_code", sc)
    check("search_code: 'Charter 4.01' is accepted as a scope",
          ok and not r.get("isError") and bool(sc.get("rows")),
          why or f"rows={len(sc.get('rows') or [])}")
except Exception as e:
    check("search_code: 'Charter 4.01' is accepted as a scope",
          False, repr(e))

# A section longer than one response shows its history note up front.
try:
    # The Title 21 definitions: far longer than one response.
    r = call_tool("get_section", {"guid": "21.15.040"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__get_section", sc)
    length = sc.get("length") or {}
    cut = length.get("shown_to", 0) < length.get("text_chars", 0)
    check("get_section: a section cut short shows its history note",
          ok and cut and "history note (printed at the end" in text_of(r),
          why or f"cut={cut}")
    # ... and its structured text is the part shown, not the whole
    # section again.
    check("get_section: structured text of a cut section is the part shown",
          cut
          and len(sc.get("text") or "")
          == length["shown_to"] - length["shown_from"]
          and (sc.get("text") or "")[:200] in text_of(r),
          f"text={len(sc.get('text') or '')} length={length}")
except Exception as e:
    check("get_section: a section cut short shows its history note",
          False, repr(e))

try:
    r = call_tool("search_code", {"query": "commentary", "within": "Charter"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__search_code", sc)
    check("search within the Charter keeps the PDF attached to that title",
          ok and any("Commentary" in (row.get("title") or "")
                     and ".pdf" in (row.get("url") or "").lower()
                     for row in sc.get("rows") or []),
          why or text_of(r)[:120])
except Exception as e:
    check("search within the Charter keeps the PDF attached to that title",
          False, repr(e))

try:
    r = call_tool("read_attachment",
                  {"url": "https://example.com/attachment/1/a.pdf"})
    check("read_attachment: a non-eCode360 url is refused",
          bool(r["result"].get("isError")), text_of(r)[:80])
except Exception as e:
    check("read_attachment: a non-eCode360 url is refused", False, repr(e))

# An attachment's id changes when its page is republished; eCode360 then
# redirects the old address to a sign-in page.
try:
    r = call_tool("read_attachment", {
        "url": "https://live.ecode360.com/attachment/339626/AN6998-CHAb%20"
               "Commission%20Commentary%20on%20Anchorage%20Municipal%20"
               "Charter.pdf"})
    text = r["result"]["content"][0]["text"]
    check("read_attachment: an outdated link says to take the current one",
          r["result"].get("isError") is True and "current" in text, text[:120])
except Exception as e:
    check("read_attachment: an outdated link says to take the current one",
          False, repr(e))


# ── 7c. definitions: a defined term, and a term with no definition ────────

try:
    r = call_tool("find_definition", {"term": "minor offense"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__find_definition", sc)
    defs = sc.get("definitions") or []
    check(
        "find_definition: 'minor offense' returns its published definition",
        ok
        and bool(defs)
        and defs[0].get("exact_match") is True
        and "means" in (defs[0].get("text") or "")
        and bool(defs[0].get("defined_in")),
        why or f"{len(defs)} definition(s)",
    )
except Exception as e:
    check("find_definition: 'minor offense' returns its published definition",
          False, repr(e))

# A term defined in many titles: `within` prints the definitions in one.
try:
    r = call_tool("find_definition", {"term": "director",
                                      "within": "Title 3"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__find_definition", sc)
    where = [d.get("defined_in") for d in sc.get("definitions") or []]
    check(
        "find_definition: within='Title 3' gives the Title 3 definitions",
        ok
        and not r["result"].get("isError")
        and "3.30.005" in where
        and all((w or "").startswith("3.") for w in where),
        why or f"defined_in={where}",
    )
except Exception as e:
    check("find_definition: within='Title 3' gives the Title 3 definitions",
          False, repr(e))

# Nothing is titled with the longer name: the shorter one is looked up,
# and the answer says which term its definitions are of.
try:
    r = call_tool("find_definition", {"term": "licensed motor vehicle"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__find_definition", sc)
    defs = sc.get("definitions") or []
    codes = [c.get("code") for c in sc.get("caveats") or []]
    check(
        "find_definition: a longer name falls back to the shorter term",
        ok
        and sc.get("shorter_term") == "motor vehicle"
        and bool(defs)
        and not any(d.get("exact_match") for d in defs)
        and "shorter_term_defined" in codes,
        why or f"shorter_term={sc.get('shorter_term')!r} codes={codes}",
    )
except Exception as e:
    check("find_definition: a longer name falls back to the shorter term",
          False, repr(e))

# A chapter's listing says the chapter reads in one call.
try:
    r = call_tool("browse_structure", {"guid": "Chapter 9.28"})
    sc = structured_of(r) or {}
    codes = [c.get("code") for c in sc.get("caveats") or []]
    check(
        "browse_structure: a chapter says it can be read in one call",
        not r["result"].get("isError")
        and "chapter_read_whole" in codes
        and "get_section(" in text_of(r),
        f"codes={codes}",
    )
except Exception as e:
    check("browse_structure: a chapter says it can be read in one call",
          False, repr(e))

# A building-code section number keeps the full stop before its last part.
try:
    r = call_tool("find_references", {"section": "23.10.104.15"})
    sc = structured_of(r) or {}
    check(
        "find_references: a four-part number is searched for whole",
        sc.get("query") == "23.10.104.15*",
        f"query={sc.get('query')!r}",
    )
except Exception as e:
    check("find_references: a four-part number is searched for whole",
          False, repr(e))

# A longer number that begins with the one asked for is another section.
try:
    r = call_tool("find_references", {"section": "23.10.104.1"})
    sc = structured_of(r) or {}
    longer = [
        x.get("ref") for x in sc.get("references") or []
        if "23.10.104.1" in (x.get("snippet") or "")
        and not __import__("re").search(
            r"23\.10\.104\.1(?!\d)", x.get("snippet") or "")
    ]
    check(
        "find_references: longer numbers are not listed as citations",
        not r["result"].get("isError") and not longer,
        f"listed={longer}",
    )
except Exception as e:
    check("find_references: longer numbers are not listed as citations",
          False, repr(e))

# An argument of another tool is refused, not dropped.
try:
    r = call_tool("find_references",
                  {"section": "9.14.040", "within": "Title 9"})
    check(
        "find_references: `within` is refused",
        bool(r["result"].get("isError"))
        and "does not take" in text_of(r),
        text_of(r)[:80],
    )
except Exception as e:
    check("find_references: `within` is refused", False, repr(e))

# One subsection, written after the section number, comes back alone.
try:
    r = call_tool("get_section", {"guid": "24.80.090B"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__get_section", sc)
    check(
        "get_section: '24.80.090B' is subsection B alone",
        ok
        and (sc.get("subsection") or {}).get("path") == "B"
        and "unlawful" in (sc.get("text") or "")
        and "rebuttable presumption" not in (sc.get("text") or ""),
        why or f"subsection={sc.get('subsection')}",
    )
except Exception as e:
    check("get_section: '24.80.090B' is subsection B alone", False, repr(e))

# A subsection written in parentheses is read the same way.
try:
    r = call_tool("get_section", {"guid": "9.28.019(B)(1)"})
    sc = structured_of(r) or {}
    check(
        "get_section: '9.28.019(B)(1)' is subsection B.1",
        (sc.get("subsection") or {}).get("path") == "B.1",
        f"subsection={sc.get('subsection')}",
    )
except Exception as e:
    check("get_section: '9.28.019(B)(1)' is subsection B.1", False, repr(e))

# An ordinance number as `within` is pointed at find_ordinance.
try:
    r = call_tool("search_code", {"query": "fence", "within": "2026-19"})
    check(
        "search_code: an ordinance number as within points at find_ordinance",
        bool(r["result"].get("isError"))
        and "find_ordinance('2026-19')" in text_of(r),
        text_of(r)[:80],
    )
except Exception as e:
    check(
        "search_code: an ordinance number as within points at find_ordinance",
        False,
        repr(e),
    )

# find= lists the paragraphs of a section that contain a phrase.
try:
    r = call_tool(
        "get_section", {"guid": "24.80.090", "find": "rebuttable presumption"}
    )
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__get_section", sc)
    refs = [m.get("ref") for m in (sc.get("find") or {}).get("matches") or []]
    check(
        "get_section: find names the paragraph a phrase is in",
        ok and "24.80.090C" in refs,
        why or f"refs={refs}",
    )
except Exception as e:
    check(
        "get_section: find names the paragraph a phrase is in",
        False,
        repr(e),
    )

# A colon inside a quoted phrase does not cost the phrases after it.
try:
    r = call_tool("search_code", {"query": '"8:00 a.m." OR "5:00 p.m."'})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__search_code", sc)
    check(
        "search_code: two quoted times joined by OR both match",
        ok and (sc.get("total_count") or 0) >= 10,
        why or f"total_count={sc.get('total_count')}",
    )
except Exception as e:
    check(
        "search_code: two quoted times joined by OR both match",
        False,
        repr(e),
    )

# AND beside OR without parentheses is pointed out.
try:
    r = call_tool("search_code", {"query": "fence OR hedge AND height"})
    sc = structured_of(r) or {}
    codes = [c.get("code") for c in sc.get("caveats") or []]
    check(
        "search_code: AND beside OR without parentheses is noted",
        "and_or_without_parentheses" in codes,
        f"caveats={codes}",
    )
except Exception as e:
    check(
        "search_code: AND beside OR without parentheses is noted",
        False,
        repr(e),
    )

# A regulations title is accepted by its number alone.
try:
    r = call_tool("search_code", {"query": "fee", "within": "R21"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__search_code", sc)
    check(
        "search_code: within='R21' is Title R21",
        ok
        and not r["result"].get("isError")
        and "R21" in ((sc.get("within") or {}).get("display") or ""),
        why or f"within={sc.get('within')}",
    )
except Exception as e:
    check("search_code: within='R21' is Title R21", False, repr(e))

try:
    r = call_tool("find_definition", {"term": "zzqx nonexistent term"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__find_definition", sc)
    codes = [c.get("code") for c in sc.get("caveats") or []]
    check(
        "find_definition: unknown term is an empty, explained success",
        ok
        and not r["result"].get("isError")
        and sc.get("definitions") == []
        and "no_definition_found" in codes,
        why or f"caveats={codes}",
    )
except Exception as e:
    check("find_definition: unknown term is an empty, explained success",
          False, repr(e))


# ── 7d. references: the fine schedule cites a subsection of 9.14.040 ──────

try:
    r = call_tool("find_references", {"section": "9.14.040"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__find_references", sc)
    refs = sc.get("references") or []
    check(
        "find_references: 9.14.040 leads with its fine schedule row",
        ok
        and bool(refs)
        and refs[0].get("kind") == "fine_or_penalty"
        and "9.14.040A" in (refs[0].get("snippet") or "")
        and all("9.14.040" not in (x.get("ref") or "") for x in refs),
        why or f"{len(refs)} reference(s), first={refs[0].get('ref') if refs else None}",
    )
except Exception as e:
    check("find_references: 9.14.040 leads with its fine schedule row",
          False, repr(e))

# ── 7e. recent ordinances and section history ─────────────────────────────

try:
    r = call_tool("recent_ordinances", {"within": "Title 21", "limit": 5})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__recent_ordinances", sc)
    rows = sc.get("ordinances") or []
    dates = [x.get("adopted") for x in rows if x.get("adopted")]
    check(
        "recent_ordinances: Title 21 rows are dated, newest first, in Title 21",
        ok
        and bool(rows)
        and len(rows) <= 5
        and dates == sorted(dates, reverse=True)
        and all(
            any(ch.split(".")[0] == "21" for ch in x.get("chapters") or [])
            for x in rows
        )
        and (sc.get("covers") or {}).get("count", 0) >= len(rows),
        why or f"{len(rows)} row(s), dates={dates}",
    )
except Exception as e:
    check(
        "recent_ordinances: Title 21 rows are dated, newest first, in Title 21",
        False, repr(e),
    )

# AO 2011-113(S) rewrote Title 9: a large, old, stable entry of the
# Ordinance Disposition Table, so the check does not age.
try:
    r = call_tool("find_ordinance", {"ordinance": "AO 2011-113"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__find_ordinance", sc)
    found = sc.get("matches") or []
    first = found[0] if found else {}
    check(
        "find_ordinance: AO 2011-113 lists its Title 9 sections",
        ok
        and sc.get("found") is True
        and first.get("ordinance") == "2011-113(S)"
        and first.get("entry_count", 0) >= 150
        and "9.06.010" in (first.get("sections") or [])
        and any(e.get("action") == "repealed" for e in first.get("entries") or []),
        why or f"found={sc.get('found')} entries={first.get('entry_count')}",
    )
except Exception as e:
    check("find_ordinance: AO 2011-113 lists its Title 9 sections",
          False, repr(e))

try:
    r = call_tool("find_ordinance", {"ordinance": "2099-1"})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__find_ordinance", sc)
    codes = [c.get("code") for c in sc.get("caveats") or []]
    check(
        "find_ordinance: an unlisted number is reported, not an error",
        ok and sc.get("found") is False and sc.get("matches") == []
        and "ordinance_not_in_table" in codes,
        why or f"found={sc.get('found')} caveats={codes}",
    )
except Exception as e:
    check("find_ordinance: an unlisted number is reported, not an error",
          False, repr(e))

try:
    r = call_tool("get_section", {"guid": "9.28.020"})
    history = (structured_of(r) or {}).get("history") or {}
    entries = history.get("entries") or []
    check(
        "get_section: 9.28.020 carries a parsed history with a latest date",
        len(entries) >= 20
        and (history.get("latest_date") or "") >= "2024-09-10"
        and any(e.get("effective_date") for e in entries),
        f"{len(entries)} entries, latest={history.get('latest_date')}",
    )
except Exception as e:
    check("get_section: 9.28.020 carries a parsed history with a latest date",
          False, repr(e))

try:
    r = call_tool("find_references", {"section": "9.28"})
    check("find_references: a chapter number is refused",
          bool(r["result"].get("isError")), text_of(r)[:80])
except Exception as e:
    check("find_references: a chapter number is refused", False, repr(e))


# ── 7e. output audit 2026-11-18 ───────────────────────────────────────────

try:
    r = call_tool("get_section", {"guid": "48977253"})
    sc = structured_of(r) or {}
    body = sc.get("text") or ""
    a, b, c = (body.find("within two months from:"), body.find("(1) Adoption"),
               body.find("If the assembly determines"))
    check("Charter 4.01: list item sits between its lead-in and the closing sentence",
          0 <= a < b < c and body.rstrip().endswith(")")
          and "list_position_inferred" in [x.get("code") for x in sc.get("caveats") or []],
          f"positions {a}, {b}, {c}")
except Exception as e:
    check("Charter 4.01: list item sits between its lead-in and the closing sentence",
          False, repr(e))

try:
    r = call_tool("get_section", {"guid": "3.70.140"})
    sc = structured_of(r) or {}
    body = sc.get("text") or ""
    check("3.70.140: heading appears once, subsections carry only their label",
          "Unfair labor practices" not in body
          and text_of(r).count("Unfair labor practices.") == 1
          and "A. Prohibited acts by municipality." in body
          and body.find("6. Engage in any illegal effort") < body.find("Notwithstanding the above")
          and sc.get("length", {}).get("text_chars") == len(body),
          f"{len(body)} chars")
except Exception as e:
    check("3.70.140: heading appears once, subsections carry only their label",
          False, repr(e))

try:
    r = call_tool("search_code", {"query": '"Labor agreement means"'})
    sc = structured_of(r) or {}
    ok, why = conforms("ecode__search_code", sc)
    defs = sc.get("related_definitions") or []
    check("search miss 'Labor agreement means': definition found, relaxed match labelled",
          ok and sc.get("rows") == [] and sc.get("total_count") == 0
          and bool(defs) and defs[0].get("defined_in") == "3.70.010"
          and bool((sc.get("relaxed_match") or {}).get("rows"))
          and "does not appear" not in text_of(r),
          why or f"{len(defs)} definition(s)")
except Exception as e:
    check("search miss 'Labor agreement means': definition found, relaxed match labelled",
          False, repr(e))

try:
    r = call_tool("get_section", {"guid": "Title 21"})
    sc = structured_of(r) or {}
    ln = sc.get("length") or {}
    check("Title 21: every reported length is labelled and consistent",
          ln.get("shown_to", 0) - ln.get("shown_from", 0)
          == len(sc.get("text") or "")
          and ln.get("shown_to", 0) < ln.get("text_chars", 0)
          and (ln.get("whole_node_chars") or 0) > ln.get("text_chars", 0)
          and "Three different lengths apply" in text_of(r),
          json.dumps(ln))
except Exception as e:
    check("Title 21: every reported length is labelled and consistent", False, repr(e))


# ── 8. modern era (MCP 2026-07-28, stateless, per-request _meta) ──────────
# Everything above rides the legacy initialize handshake. claude.ai and
# Claude Code open with this era instead, so a regression here is invisible
# to the legacy checks yet breaks every real session.

MODERN = "2026-07-28"
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "smoke", "version": "1.0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def modern(method, params=None, rid=None, name=None, version=MODERN):
    """A modern-era request: _meta stamped, the three mirrored headers set.

    Returns (status, body) via raw(), so a 4xx comes back as data, not an
    exception -- half of these checks are about the 4xx.
    """
    _id[0] += 1
    params = dict(params or {})
    params["_meta"] = {
        **MODERN_META,
        "io.modelcontextprotocol/protocolVersion": version,
    }
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if name:
        headers["Mcp-Name"] = name
    return raw(
        json.dumps({
            "jsonrpc": "2.0",
            "id": rid if rid is not None else _id[0],
            "method": method,
            "params": params,
        }),
        headers=headers,
    )


# 20. server/discover: the modern replacement for initialize
try:
    status, r = modern("server/discover")
    res = r.get("result", {})
    server_info = res.get("_meta", {}).get(
        "io.modelcontextprotocol/serverInfo", {}
    )
    ok = (
        status == 200
        and res.get("supportedVersions", [None])[0] == MODERN
        and "2025-03-26" in res.get("supportedVersions", [])
        and res.get("resultType") == "complete"
        and res.get("cacheScope") == "public"
        and isinstance(res.get("ttlMs"), int)
        and server_info.get("name") == "Anchorage Municipal Code MCP"
        and bool(res.get("instructions"))
    )
    check("modern: server/discover", ok,
          f"status={status} versions={res.get('supportedVersions')}")
except Exception as e:
    check("modern: server/discover", False, repr(e))

# 21. tools/list carries the CacheableResult hints and resultType, and
#     lists exactly the tool set the legacy era did (section 3)
try:
    status, r = modern("tools/list")
    res = r.get("result", {})
    names = [t["name"] for t in res.get("tools", [])]
    ok = (
        status == 200
        and bool(tools)
        and set(names) == set(tools)
        and res.get("resultType") == "complete"
        and res.get("ttlMs") == 300_000
        and res.get("cacheScope") == "public"
        and all("title" in t and "annotations" in t
                for t in res.get("tools", []))
    )
    check("modern: tools/list cache hints + titles", ok,
          f"status={status} n={len(names)} ttlMs={res.get('ttlMs')}")
    # Deterministic order (spec SHOULD): a second listing must match.
    _status2, r2 = modern("tools/list")
    names2 = [t["name"] for t in r2.get("result", {}).get("tools", [])]
    check("modern: tools/list order is deterministic", names == names2,
          "identical" if names == names2 else "order differs between calls")
except Exception as e:
    check("modern: tools/list cache hints + titles", False, repr(e))

# 22. tools/call with mirrored Mcp-Name header; result stamped resultType
try:
    tool = "ecode__get_customer_info"
    status, r = modern("tools/call", {"name": tool, "arguments": {}}, name=tool)
    res = r.get("result", {})
    ok = (
        status == 200
        and res.get("resultType") == "complete"
        and not res.get("isError")
        and "AN6998" in res["content"][0]["text"]
        and "io.modelcontextprotocol/serverInfo" in res.get("_meta", {})
    )
    check("modern: tools/call get_customer_info", ok, f"status={status}")
except Exception as e:
    check("modern: tools/call get_customer_info", False, repr(e))

# 23. ping is gone in this era: 404 + -32601, not a silent {}
try:
    status, r = modern("ping")
    ok = status == 404 and r["error"]["code"] == -32601
    check("modern: ping -> 404/-32601", ok,
          f"status={status} body={json.dumps(r)[:80]}")
except Exception as e:
    check("modern: ping -> 404/-32601", False, repr(e))

# 24. unsupported version -> 400 / -32022 listing what we serve, id echoed
try:
    status, r = modern("tools/list", rid=4242, version="2099-01-01")
    err = r.get("error", {})
    ok = (
        status == 400
        and err.get("code") == -32022
        and err.get("data", {}).get("requested") == "2099-01-01"
        and MODERN in err.get("data", {}).get("supported", [])
        and r.get("id") == 4242
    )
    check("modern: unsupported version -> 400/-32022 (id echoed)", ok,
          f"status={status} id={r.get('id')} code={err.get('code')}")
except Exception as e:
    check("modern: unsupported version -> 400/-32022 (id echoed)", False,
          repr(e))

# 25. header/body disagreement -> 400 / -32020 HeaderMismatch
try:
    status, r = raw(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                    "params": {"_meta": MODERN_META}}),
        headers={"MCP-Protocol-Version": MODERN, "Mcp-Method": "ping"},
    )
    ok = status == 400 and r["error"]["code"] == -32020
    check("modern: header mismatch -> 400/-32020", ok, f"status={status}")
except Exception as e:
    check("modern: header mismatch -> 400/-32020", False, repr(e))

# 26. missing clientCapabilities -> malformed, 400 / -32602
try:
    status, r = raw(
        json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/list",
            "params": {"_meta": {
                "io.modelcontextprotocol/protocolVersion": MODERN,
            }},
        }),
        headers={"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"},
    )
    ok = status == 400 and r["error"]["code"] == -32602
    check("modern: missing clientCapabilities -> 400/-32602", ok,
          f"status={status}")
except Exception as e:
    check("modern: missing clientCapabilities -> 400/-32602", False, repr(e))

# 27. transport hygiene: GET is 405 (no standalone SSE stream in 2026-07-28),
#     a disallowed Origin is 403
try:
    status, _ = raw(None, headers={"Accept": "text/event-stream"}, method="GET")
    check("transport: GET /mcp -> 405", status == 405, f"status={status}")
    status, _ = raw(PING, headers={"Origin": "https://evil.example"})
    check("transport: bad Origin -> 403", status == 403, f"status={status}")
except Exception as e:
    check("transport hygiene", False, repr(e))


print("\n=== SUMMARY ===")
print(f"target: {URL}")
if not HAVE_JSONSCHEMA:
    print("note: jsonschema not installed -- structured shapes were NOT validated")
n_pass = sum(1 for _, ok in results if ok)
print(f"{n_pass}/{len(results)} checks passed")
for label, ok in results:
    if not ok:
        print(f"  FAILED: {label}")
sys.exit(0 if n_pass == len(results) else 1)
