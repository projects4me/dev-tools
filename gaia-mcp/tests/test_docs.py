"""Docs in gaia-mcp: Gaia's doc reads, links and backlinks, doc creation, the collab-server content write and the
tools on top, against a fake Gaia HTTP layer and a fake collab server.
Run: python -m unittest discover -s tests (from dev-tools/gaia-mcp)"""

import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402

PROJECTS = [{"id": "p-1", "name": "A Gaia", "shortCode": "agaia"}, {"id": "p-2", "name": "A Hermes", "shortCode": "ah"}]
DOCS = {
    "d-1": {"title": "Observability", "projectId": "p-1", "locked": False, "dateModified": "2026-12-12 10:00:00"},
    "d-2": {"title": "Clock", "projectId": "p-2", "locked": False},
    "d-3": {"title": "Durable runtime", "projectId": "p-1", "locked": True},
}


def resource(type_, id_, attributes, **rels):
    out = {"type": type_, "id": id_, "attributes": attributes}
    if rels:
        out["relationships"] = {k: {"data": {"type": t, "id": v}} for k, (t, v) in rels.items()}
    return out


def doclink(id_, source, target, type_, **extra):
    return resource("doclink", id_, dict({"type": type_, "sourceDocId": source, "targetDocId": target,
                                          "projectId": DOCS[source]["projectId"],
                                          "targetProjectId": DOCS[target]["projectId"]}, **extra),
                    sourceDoc=("doc", source), targetDoc=("doc", target))


class FakeHttp:
    """Answers Gaia._http: projects, docs, their content and doclinks, and the doc/doclink writes."""

    def __init__(self, links=(), content=None, post_reply=None):
        self.links, self.content, self.post_reply, self.calls = list(links), content, post_reply, []

    def __call__(self, method, path, params=None, body=None, **kw):
        self.calls.append((method, path, params, body))
        query = (params or {}).get("query") or ""
        if method == "GET" and path == "project":
            return 200, {"data": [resource("project", p["id"], p) for p in PROJECTS]}
        if method == "GET" and path == "user":
            return 200, {"data": [resource("user", "u-me", {"email": "agent@example.test", "name": "Agent"})]}
        if method == "GET" and path == "doc":
            if "Doc.id" in query:
                i = query.split(":")[1].strip(" )")
                if i not in DOCS:
                    return 200, {"data": []}
                return 200, {"data": [resource("doc", i, dict(DOCS[i], ownerId="u-me"), owner=("user", "u-me"))],
                             "included": [resource("user", "u-me", {"name": "Agent"})]}
            return 200, {"data": [resource("doc", i, d) for i, d in DOCS.items() if d["projectId"] in query]}
        if method == "GET" and path == "doccontent":
            return 200, {"data": [resource("doccontent", "c-1", self.content)] if self.content else []}
        if method == "GET" and path == "doclink":
            ids = {l["relationships"][r]["data"]["id"] for l in self.links for r in ("sourceDoc", "targetDoc")}
            return 200, {"data": self.links, "included": [resource("doc", i, DOCS[i]) for i in sorted(ids)]}
        if method == "POST" and path == "doc":
            return 201, {"data": resource("doc", "d-new", dict(body["data"]["attributes"], locked=False))}
        if method == "POST" and path == "doclink":
            return self.post_reply or (201, {"data": resource("doclink", "dl-new", {})})
        if method == "DELETE":
            return 204, {}
        return 404, {}


def gaia(http):
    g = server.Gaia()
    g.email = "agent@example.test"
    g._http = http
    g.token = lambda: "tok"
    return g


class FakeCollab:
    """Answers Collab._http with queued (status, payload) replies and records each request."""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        return self.replies.pop(0)


def collab(*replies, g=None):
    c = server.Collab(g or gaia(FakeHttp()), base="https://collab.test")
    c._http = FakeCollab(*replies)
    return c


class DocReadTest(unittest.TestCase):
    def test_a_missing_doc_is_an_error(self):
        with self.assertRaises(server.GaiaError):
            gaia(FakeHttp()).doc("d-9")

    def test_links_and_backlinks_name_the_other_doc_and_its_project(self):
        out = gaia(FakeHttp([doclink("dl-1", "d-1", "d-2", "references"),
                             doclink("dl-2", "d-3", "d-1", "relates")])).doc_links_of("d-1")
        self.assertEqual(out["links"], [{"linkId": "dl-1", "type": "references",
                                         "doc": {"id": "d-2", "title": "Clock", "project": "ah"}}])
        self.assertEqual(out["backlinks"], [{"linkId": "dl-2", "type": "relates",
                                             "doc": {"id": "d-3", "title": "Durable runtime", "project": "agaia"}}])

    def test_one_doclink_query_covers_both_ends_and_deleted_links_are_skipped(self):
        http = FakeHttp([doclink("dl-1", "d-1", "d-2", "references", deleted="1")])
        out = gaia(http).doc_links_of("d-1")
        self.assertEqual(out, {"links": [], "backlinks": []})
        reads = [c for c in http.calls if c[1] == "doclink"]
        self.assertEqual(len(reads), 1)
        self.assertIn("sourceDocId : d-1", reads[0][2]["query"])
        self.assertIn("targetDocId : d-1", reads[0][2]["query"])


class DocWriteGaiaTest(unittest.TestCase):
    def test_a_doc_is_created_in_the_project_owned_by_me(self):
        http = FakeHttp()
        created = gaia(http).create_doc("p-1", "Clock")
        post = next(c for c in http.calls if c[0] == "POST")
        self.assertEqual(post[3]["data"]["attributes"], {"projectId": "p-1", "ownerId": "u-me", "title": "Clock"})
        self.assertEqual(created["id"], "d-new")

    def test_a_link_is_posted_with_the_doc_ids(self):
        http = FakeHttp()
        out = gaia(http).link_docs("d-1", "d-2", "references")
        post = next(c for c in http.calls if c[0] == "POST")
        self.assertEqual(post[1], "doclink")
        self.assertEqual(post[3]["data"]["attributes"], {"sourceDocId": "d-1", "targetDocId": "d-2",
                                                         "type": "references"})
        self.assertEqual(out["linkId"], "dl-new")

    def test_an_unknown_link_type_is_refused_before_any_call(self):
        http = FakeHttp()
        with self.assertRaises(server.GaiaError):
            gaia(http).link_docs("d-1", "d-2", "blocks")
        self.assertEqual(http.calls, [])

    def test_a_link_gaia_did_not_confirm_is_an_error(self):
        with self.assertRaises(server.GaiaError) as e:
            gaia(FakeHttp(post_reply=(201, {"data": []}))).link_docs("d-1", "d-2", "relates")
        self.assertIn("did not confirm the new doc link", str(e.exception))

    def test_gaias_refusal_keeps_its_message(self):
        http = FakeHttp(post_reply=(422, {"messages": ["A doc cannot be linked to itself."]}))
        with self.assertRaises(server.GaiaValidationError) as e:
            gaia(http).link_docs("d-1", "d-1", "relates")
        self.assertIn("A doc cannot be linked to itself.", str(e.exception))

    def test_unlink_deletes_the_link(self):
        http = FakeHttp()
        gaia(http).unlink_docs("dl-1")
        self.assertEqual(http.calls[0][:2], ("DELETE", "doclink/dl-1"))


class CollabWriteTest(unittest.TestCase):
    def test_markdown_is_put_to_the_docs_content_endpoint(self):
        c = collab((200, {"saved": True, "checkpointVersionId": "v-1"}))
        self.assertEqual(c.write("d-1", "# Clock\n\n```mermaid\ngraph TD; A-->B\n```", "replace"),
                         {"saved": True, "checkpointVersionId": "v-1", "mode": "replace"})
        self.assertEqual(c._http.calls, [("PUT", "api/docs/d-1/content", {
            "format": "markdown", "content": "# Clock\n\n```mermaid\ngraph TD; A-->B\n```", "mode": "replace"})])

    def test_an_unknown_mode_is_refused_before_any_call(self):
        c = collab()
        with self.assertRaises(server.GaiaError):
            c.write("d-1", "x", "prepend")
        self.assertEqual(c._http.calls, [])

    def test_a_401_signs_in_again_once(self):
        g = gaia(FakeHttp())
        forgotten = []
        g.forget_token = lambda: forgotten.append(True)
        c = collab((401, {"error": "unauthorized"}), (200, {"saved": True, "checkpointVersionId": None}), g=g)
        self.assertTrue(c.write("d-1", "x", "append")["saved"])
        self.assertEqual((len(c._http.calls), forgotten), (2, [True]))

    def test_a_refusal_carries_the_servers_reason_and_status(self):
        c = collab((422, {"error": "invalid_content", "reason": "a proposed block"}))
        with self.assertRaises(server.GaiaError) as e:
            c.write("d-1", "x", "append")
        self.assertEqual(e.exception.status, 422)
        self.assertIn("does not fit the doc schema: a proposed block", str(e.exception))

    def test_a_locked_doc(self):
        c = collab((423, {"error": "doc_locked"}))
        with self.assertRaises(server.GaiaError) as e:
            c.write("d-1", "x", "append")
        self.assertIn("the doc is locked", str(e.exception))

    def test_a_200_without_saved_is_not_taken_as_written(self):
        # an older collab server answers any path with a plain "OK"
        c = collab((200, {server.NOT_JSON: "OK"}))
        with self.assertRaises(server.GaiaError) as e:
            c.write("d-1", "x", "append")
        self.assertIn("did not confirm", str(e.exception))

    def test_a_doc_id_that_is_not_an_id_is_refused_before_any_call(self):
        c = collab()
        for bad in ("../x", "", "x) OR (Doc.id : y"):
            with self.assertRaises(server.GaiaError):
                c.write(bad, "x", "append")
        self.assertEqual(c._http.calls, [])

    def test_a_second_401_is_not_retried_again(self):
        g = gaia(FakeHttp())
        g.forget_token = lambda: None
        c = collab((401, {"error": "unauthorized"}), (401, {"error": "unauthorized"}), g=g)
        with self.assertRaises(server.GaiaError) as e:
            c.write("d-1", "x", "append")
        self.assertIn("refused this server's token", str(e.exception))
        self.assertEqual(len(c._http.calls), 2)

    def test_a_200_saying_it_did_not_save_is_a_plain_refusal(self):
        c = collab((200, {"saved": False}))
        with self.assertRaises(server.GaiaError) as e:
            c.write("d-1", "x", "append")
        self.assertNotIsInstance(e.exception, server.UnconfirmedWrite)
        self.assertIn("nothing was written", str(e.exception))

    def test_a_5xx_without_an_error_code_may_have_landed(self):
        c = collab((502, {server.NOT_JSON: "Bad Gateway"}))
        with self.assertRaises(server.UnconfirmedWrite):
            c.write("d-1", "x", "append")


class CollabTransportTest(unittest.TestCase):
    def write_failing_with(self, error):
        c = server.Collab(gaia(FakeHttp()), base="https://collab.test")
        with mock.patch.object(server.urllib.request, "urlopen", side_effect=error):
            c.write("d-1", "x", "append")

    def test_an_unreachable_server_says_so(self):
        with self.assertRaises(server.GaiaError) as e:
            self.write_failing_with(server.urllib.error.URLError("refused"))
        self.assertNotIsInstance(e.exception, server.UnconfirmedWrite)
        self.assertIn("Cannot reach the collab server", str(e.exception))

    def test_a_lost_answer_may_have_landed(self):
        with self.assertRaises(server.UnconfirmedWrite) as e:
            self.write_failing_with(TimeoutError("timed out"))
        self.assertIn("may have landed", str(e.exception))


class DocToolsTest(unittest.TestCase):
    def tools(self, http=None, *replies):
        t = server.Tools(gaia(http or FakeHttp()), collab=collab(*replies))
        t.ui = "https://app.test"
        return t

    def test_the_tools_are_registered(self):
        names = {t[0] for t in server.TOOLS}
        self.assertTrue({"gaia_list_docs", "gaia_get_doc", "gaia_create_doc", "gaia_update_doc_content",
                         "gaia_link_docs", "gaia_unlink_docs"} <= names)

    def test_list_docs_filters_by_project_and_plain_title_text(self):
        http = FakeHttp()
        out = self.tools(http).list_docs({"project": "agaia", "title": "Clock'); DROP"})
        read = next(c for c in http.calls if c[1] == "doc")
        self.assertEqual(read[2]["query"], "((Doc.projectId : p-1) AND (Doc.title CONTAINS Clock    DROP))")
        self.assertEqual([d["id"] for d in out["docs"]], ["d-1", "d-3"])
        self.assertEqual(out["docs"][0]["url"], "https://app.test/app/project/agaia/docs/d-1")

    def test_get_doc_returns_text_content_and_links(self):
        http = FakeHttp([doclink("dl-1", "d-1", "d-2", "references")],
                        content={"plainText": "Observe all the things", "html": "<p>Observe all the things</p>"})
        out = self.tools(http).get_doc({"doc": "d-1"})
        self.assertEqual((out["title"], out["project"], out["owner"]), ("Observability", "agaia", "Agent"))
        self.assertEqual(out["text"], "Observe all the things")
        self.assertNotIn("html", out)
        self.assertEqual([l["doc"]["id"] for l in out["links"]], ["d-2"])
        self.assertEqual(out["backlinks"], [])

    def test_get_doc_as_html_and_before_its_first_save(self):
        out = self.tools(FakeHttp(content=None)).get_doc({"doc": "d-1", "format": "html"})
        self.assertEqual(out["html"], "")

    def test_create_doc_appends_its_content_through_the_collab_server(self):
        t = self.tools(None, (200, {"saved": True, "checkpointVersionId": None}))
        out = t.create_doc({"project": "agaia", "title": "Clock", "content": "# Clock"})
        self.assertEqual((out["id"], out["project"], out["contentWritten"]), ("d-new", "agaia", True))
        self.assertEqual(t.collab._http.calls[0][1:], ("api/docs/d-new/content",
                                                       {"format": "markdown", "content": "# Clock", "mode": "append"}))

    def test_create_doc_without_content_does_not_call_the_collab_server(self):
        t = self.tools()
        self.assertNotIn("contentWritten", t.create_doc({"project": "agaia", "title": "Clock"}))
        self.assertEqual(t.collab._http.calls, [])

    def test_create_doc_says_the_doc_exists_when_its_content_was_refused(self):
        t = self.tools(None, (422, {"error": "invalid_content", "reason": "bad"}))
        with self.assertRaises(server.GaiaError) as e:
            t.create_doc({"project": "agaia", "title": "Clock", "content": "x"})
        self.assertIn("Created doc d-new", str(e.exception))
        self.assertIn("gaia_update_doc_content", str(e.exception))

    def test_create_doc_says_the_content_may_be_there_when_the_write_was_unconfirmed(self):
        t = self.tools(None, (200, {server.NOT_JSON: "OK"}))
        with self.assertRaises(server.UnconfirmedWrite) as e:
            t.create_doc({"project": "agaia", "title": "Clock", "content": "x"})
        self.assertIn("may not have been written", str(e.exception))
        self.assertIn("gaia_get_doc", str(e.exception))

    def test_create_doc_refuses_bad_content_before_creating_the_doc(self):
        http = FakeHttp()
        t = self.tools(http)
        for bad in ("  ", ["x"]):
            with self.assertRaises(server.GaiaError):
                t.create_doc({"project": "agaia", "title": "Clock", "content": bad})
        self.assertFalse([c for c in http.calls if c[0] == "POST"])

    def test_update_doc_content_without_a_mode_names_the_modes(self):
        t = self.tools()
        with self.assertRaises(server.GaiaError) as e:
            t.update_doc_content({"doc": "d-1", "content": "x"})
        self.assertIn("replace, append", str(e.exception))

    def test_update_doc_content_needs_content(self):
        t = self.tools()
        with self.assertRaises(server.GaiaError):
            t.update_doc_content({"doc": "d-1", "content": "  ", "mode": "append"})
        self.assertEqual(t.collab._http.calls, [])

    def test_update_doc_content_writes_through_the_collab_server(self):
        t = self.tools(None, (200, {"saved": True, "checkpointVersionId": "v-2"}))
        self.assertEqual(t.update_doc_content({"doc": "d-1", "content": "more", "mode": "replace"}),
                         {"saved": True, "checkpointVersionId": "v-2", "doc": "d-1", "mode": "replace"})

    def test_link_and_unlink_tools(self):
        http = FakeHttp()
        t = self.tools(http)
        self.assertEqual(t.link_docs({"source": "d-1", "target": "d-2", "type": "relates"})["linkId"], "dl-new")
        self.assertEqual(t.unlink_docs({"link_id": "dl-new"}), {"unlinked": "dl-new"})


if __name__ == "__main__":
    unittest.main()
