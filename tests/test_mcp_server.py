import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from db.models import Base, ETFFund, ETFHolding, ETFNav
from github_sync import (
    GitHubDatabaseManager,
    _validate_github_url,
    download_file,
    validate_github_target,
)
from mcp_server import create_mcp_server
from server import app


def _create_sample_db(db_path: str) -> None:
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as s:
        s.add_all([
            ETFFund(etf_code="00401A", name="主動摩根台灣鑫收", issuer="摩根投信", category="國內股票型"),
            ETFFund(etf_code="00757", name="統一FANG+", issuer="統一投信", category="海外股票型"),
        ])
        s.add_all([
            ETFHolding(etf_code="00401A", record_date=date(2026, 11, 13), stock_code="2330", stock_name="台積電", shares=300000, weight=20.0),
            ETFHolding(etf_code="00401A", record_date=date(2026, 11, 20), stock_code="2330", stock_name="台積電", shares=328000, weight=20.29),
            ETFHolding(etf_code="00401A", record_date=date(2026, 11, 20), stock_code="2454", stock_name="聯發科", shares=55000, weight=5.63),
            ETFHolding(etf_code="00757", record_date=date(2026, 11, 20), stock_code="NVDA", stock_name="NVIDIA CORP", shares=10000, weight=10.5),
            ETFHolding(etf_code="00757", record_date=date(2026, 11, 20), stock_code="100%TEST", stock_name="100%TEST", shares=100, weight=0.1),
        ])
        s.add_all([
            ETFNav(etf_code="00401A", record_date=date(2026, 11, 20), nav=12.10, close_price=12.05, premium_discount_pct=-0.41, prev_nav=12.0),
            ETFNav(etf_code="00757", record_date=date(2026, 11, 20), nav=100.5, close_price=101.0, premium_discount_pct=0.50, prev_nav=99.8),
        ])
        s.commit()
    engine.dispose()


class TestGitHubSyncSecurity(unittest.TestCase):
    def test_validate_github_target_rejects_traversal_and_bad_repo(self):
        self.assertEqual(
            validate_github_target("dj8111/taiwan-etf-holdings", "main"),
            ("dj8111/taiwan-etf-holdings", "main"),
        )
        for bad_repo in [
            "../evil/repo",
            "owner/..",
            "./repo",
            "dj8111/repo/extra",
            "https://evil.com/a/b",
            "bad repo/test",
            "",
        ]:
            with self.assertRaises(ValueError):
                validate_github_target(bad_repo, "main")
        for bad_branch in ["../secret", "main..evil", "main/.", "feat branch", ""]:
            with self.assertRaises(ValueError):
                validate_github_target("dj8111/taiwan-etf-holdings", bad_branch)

    def test_validate_github_url_blocks_ssrf_port_and_userinfo(self):
        _validate_github_url("https://raw.githubusercontent.com/dj8111/taiwan-etf-holdings/main/etf_data.db")
        _validate_github_url("https://api.github.com/repos/dj8111/taiwan-etf-holdings/commits/main")
        for bad_url in [
            "http://raw.githubusercontent.com/dj8111/taiwan-etf-holdings/main/etf_data.db",
            "https://raw.githubusercontent.com:8443/dj8111/taiwan-etf-holdings/main/etf_data.db",
            "https://user@raw.githubusercontent.com/dj8111/taiwan-etf-holdings/main/etf_data.db",
            "https://169.254.169.254/latest/meta-data/",
            "https://evil.com/etf_data.db",
            "file:///etc/passwd",
        ]:
            with self.assertRaises(ValueError):
                _validate_github_url(bad_url)

    def test_download_file_rejects_disallowed_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                download_file("https://evil.com/payload.db", os.path.join(tmp, "out.db"), verify_sqlite=True)

    def test_download_file_sqlite_header_chunked_and_safety_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Valid SQLite header delivered in tiny (<16B) chunks succeeds
            valid_resp = MagicMock()
            valid_resp.status_code = 200
            valid_resp.iter_content.return_value = [b"SQLite ", b"format 3\x00", b"payload"]
            valid_resp.__enter__ = lambda s: s
            valid_resp.__exit__ = lambda s, *a: False

            target_ok = os.path.join(tmp, "ok.db")
            with patch("github_sync.requests.get", return_value=valid_resp):
                self.assertTrue(
                    download_file(
                        "https://raw.githubusercontent.com/dj8111/taiwan-etf-holdings/main/etf_data.db",
                        target_ok,
                        verify_sqlite=True,
                    )
                )
            self.assertTrue(os.path.exists(target_ok))

            # 2. Invalid non-SQLite payload rejected
            bad_resp = MagicMock()
            bad_resp.status_code = 200
            bad_resp.iter_content.return_value = [b"<html>not a sqlite file</html>"]
            bad_resp.__enter__ = lambda s: s
            bad_resp.__exit__ = lambda s, *a: False

            target_bad = os.path.join(tmp, "bad.db")
            with patch("github_sync.requests.get", return_value=bad_resp):
                self.assertFalse(
                    download_file(
                        "https://raw.githubusercontent.com/dj8111/taiwan-etf-holdings/main/etf_data.db",
                        target_bad,
                        verify_sqlite=True,
                    )
                )
            self.assertFalse(os.path.exists(target_bad))

            # 3. Oversized payload rejected
            big_resp = MagicMock()
            big_resp.status_code = 200
            big_resp.iter_content.return_value = [b"SQLite format 3\x00", b"A" * 1024]
            big_resp.__enter__ = lambda s: s
            big_resp.__exit__ = lambda s, *a: False

            with patch("github_sync.requests.get", return_value=big_resp):
                self.assertFalse(
                    download_file(
                        "https://raw.githubusercontent.com/dj8111/taiwan-etf-holdings/main/etf_data.db",
                        os.path.join(tmp, "big.db"),
                        max_bytes=100,
                        verify_sqlite=True,
                    )
                )

            # 4. Redirect to disallowed host blocked before connecting
            redir_resp = MagicMock()
            redir_resp.status_code = 302
            redir_resp.headers = {"Location": "https://169.254.169.254/latest/meta-data/"}
            with patch("github_sync.requests.get", return_value=redir_resp) as mock_get:
                self.assertFalse(
                    download_file(
                        "https://raw.githubusercontent.com/dj8111/taiwan-etf-holdings/main/etf_data.db",
                        os.path.join(tmp, "redir.db"),
                    )
                )
                self.assertEqual(mock_get.call_count, 1)

    def test_readonly_sqlite_blocks_writes_and_supports_concurrent_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = GitHubDatabaseManager(cache_dir=tmp, ttl_seconds=999999)
            try:
                _create_sample_db(mgr.db_path)
                with open(mgr.status_file, "w", encoding="utf-8") as f:
                    json.dump({"last_commit_sha": "testsha", "last_sync_time": "2026-12-01 00:00:00"}, f)

                with mgr.get_session() as session:
                    count = session.query(ETFFund).count()
                    self.assertEqual(count, 2)
                    with self.assertRaises(Exception):
                        session.execute(text("DELETE FROM etf_funds"))

                def _read_worker():
                    with mgr.get_session() as s:
                        return s.query(ETFFund).count()

                with ThreadPoolExecutor(max_workers=6) as pool:
                    counts = list(pool.map(lambda _: _read_worker(), range(12)))
                self.assertEqual(counts, [2] * 12)
            finally:
                mgr.close()


class TestMCPServerTools(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.mgr = GitHubDatabaseManager(cache_dir=self._tmp.name, ttl_seconds=999999)
        _create_sample_db(self.mgr.db_path)
        with open(self.mgr.status_file, "w", encoding="utf-8") as f:
            json.dump({"last_commit_sha": "e646406", "last_sync_time": "2026-12-01 23:15:00"}, f)
        self.mcp = create_mcp_server(db_manager=self.mgr, force_sync_cooldown_seconds=30)

    async def asyncTearDown(self):
        self.mgr.close()
        self._tmp.cleanup()

    async def test_tools_and_resources_registered(self):
        tools = await self.mcp.list_tools()
        names = {t.name for t in tools}
        expected = {
            "sync_github_data",
            "get_market_stats",
            "list_etfs",
            "get_etf_summary",
            "get_etf_holdings",
            "get_etf_nav_history",
            "compare_etf_holdings",
            "search_stock_in_etfs",
            "get_stock_weight_history",
            "query_knowledge_graph",
        }
        self.assertTrue(expected.issubset(names))

    async def test_all_query_tools_and_wildcard_escaping(self):
        res_stats = await self.mcp.call_tool("get_market_stats", {})
        stats = json.loads(res_stats.content[0].text)
        self.assertEqual(stats["total_funds"], 2)
        self.assertEqual(stats["github"]["commit_sha"], "e646406")

        res_list = await self.mcp.call_tool("list_etfs", {"query": "00401A", "has_holdings_only": True})
        list_data = json.loads(res_list.content[0].text)
        self.assertEqual(list_data["total_matched"], 1)
        self.assertEqual(list_data["items"][0]["etf_code"], "00401A")

        res_sum = await self.mcp.call_tool("get_etf_summary", {"etf_code": "00401A"})
        sum_data = json.loads(res_sum.content[0].text)
        self.assertEqual(sum_data["issuer"], "摩根投信")
        self.assertEqual(sum_data["latest_nav"]["nav"], 12.10)

        res_nav = await self.mcp.call_tool("get_etf_nav_history", {"etf_code": "00757", "limit": 10})
        nav_data = json.loads(res_nav.content[0].text)
        self.assertEqual(nav_data["count"], 1)
        self.assertEqual(nav_data["records"][0]["nav"], 100.5)

        res_holdings = await self.mcp.call_tool("get_etf_holdings", {"etf_code": "00401a"})
        holdings = json.loads(res_holdings.content[0].text)
        self.assertEqual(holdings["etf_code"], "00401A")
        self.assertEqual(holdings["holdings"][0]["stock_code"], "2330")

        res_hist = await self.mcp.call_tool("get_stock_weight_history", {"etf_code": "00401A", "stock_keyword": "2330"})
        hist_data = json.loads(res_hist.content[0].text)
        self.assertEqual(hist_data["count"], 2)

        res_search = await self.mcp.call_tool("search_stock_in_etfs", {"keyword": "nvda"})
        search_data = json.loads(res_search.content[0].text)
        self.assertEqual(search_data["count"], 1)
        self.assertEqual(search_data["results"][0]["etf_code"], "00757")

        # LIKE wildcard '%' should only match literal '%', not every stock
        res_wild = await self.mcp.call_tool("search_stock_in_etfs", {"keyword": "%"})
        wild_data = json.loads(res_wild.content[0].text)
        self.assertEqual(wild_data["count"], 1)
        self.assertEqual(wild_data["results"][0]["stock_code"], "100%TEST")

        res_diff = await self.mcp.call_tool(
            "compare_etf_holdings",
            {"etf_code": "00401A", "date_old": "2026-11-13", "date_new": "2026-11-20"},
        )
        diff_data = json.loads(res_diff.content[0].text)
        self.assertEqual(len(diff_data["added"]), 1)
        self.assertEqual(diff_data["added"][0]["stock_code"], "2454")
        self.assertEqual(diff_data["added"][0]["stock_name"], "聯發科")

        # Non-forced sync hits TTL cache cleanly
        res_sync = await self.mcp.call_tool("sync_github_data", {"force": False})
        sync_data = json.loads(res_sync.content[0].text)
        self.assertEqual(sync_data["repo"], "dj8111/taiwan-etf-holdings")

        # Knowledge graph: ETF focus, Stock focus, and Market overview
        res_g_etf = await self.mcp.call_tool("query_knowledge_graph", {"etf_code": "00401A"})
        g_etf = json.loads(res_g_etf.content[0].text)
        self.assertEqual(g_etf["mode"], "etf_focus")
        self.assertEqual(g_etf["focus"]["id"], "etf:00401A")
        self.assertEqual(g_etf["summary"]["etf_count"], 1)
        self.assertEqual(g_etf["summary"]["stock_count"], 2)

        res_g_stock = await self.mcp.call_tool("query_knowledge_graph", {"stock_keyword": "NVDA"})
        g_stock = json.loads(res_g_stock.content[0].text)
        self.assertEqual(g_stock["mode"], "stock_focus")
        self.assertEqual(g_stock["focus"]["id"], "stock:NVDA")
        self.assertEqual(g_stock["summary"]["etf_count"], 1)

        res_g_all = await self.mcp.call_tool("query_knowledge_graph", {"top_etfs": 10, "top_holdings_per_etf": 5})
        g_all = json.loads(res_g_all.content[0].text)
        self.assertEqual(g_all["mode"], "market_overview")
        self.assertEqual(g_all["summary"]["etf_count"], 2)

    async def test_mcp_resources(self):
        stats_res = await self.mcp.read_resource("etf://stats")
        self.assertIn("total_funds", str(stats_res))
        graph_res = await self.mcp.read_resource("etf://graph")
        self.assertIn("nodes", str(graph_res))
        holdings_res = await self.mcp.read_resource("etf://etf/00401A/holdings")
        self.assertIn("2330", str(holdings_res))
        with self.assertRaises(ResourceError):
            await self.mcp.read_resource("etf://etf/INVALID!/holdings")

    async def test_force_sync_cooldown(self):
        with patch.object(self.mgr, "ensure_synced", return_value={"repo": "r", "branch": "b", "sync_result": {}, "status": {}}):
            await self.mcp.call_tool("sync_github_data", {"force": True})
            with self.assertRaises(ToolError):
                await self.mcp.call_tool("sync_github_data", {"force": True})

    async def test_input_validation_errors(self):
        for bad_tool, bad_args in [
            ("get_etf_holdings", {"etf_code": "../etc/passwd"}),
            ("get_etf_holdings", {"etf_code": "00401A", "record_date": "2026/11/20"}),
            ("get_etf_holdings", {"etf_code": "00401A", "record_date": "2026-01-01"}),
            ("compare_etf_holdings", {"etf_code": "NOTFOUND", "date_old": "2026-11-13", "date_new": "2026-11-20"}),
            ("get_stock_weight_history", {"etf_code": "NOTFOUND", "stock_keyword": "2330"}),
            ("query_knowledge_graph", {"etf_code": "NOTFOUND"}),
            ("query_knowledge_graph", {"min_weight": -1.0}),
            ("query_knowledge_graph", {"min_weight": float("nan")}),
            ("search_stock_in_etfs", {"keyword": "   "}),
            ("search_stock_in_etfs", {"keyword": "A" * 101}),
        ]:
            with self.assertRaises(ToolError, msg=f"Expected ToolError for {bad_tool} with {bad_args}"):
                await self.mcp.call_tool(bad_tool, bad_args)

        # LIKE wildcard '%' in query_knowledge_graph stock_keyword should only match literal '%'
        res_g_wild = await self.mcp.call_tool("query_knowledge_graph", {"stock_keyword": "%"})
        g_wild = json.loads(res_g_wild.content[0].text)
        self.assertEqual(g_wild["summary"]["stock_count"], 1)
        self.assertEqual(g_wild["nodes"][1]["code"], "100%TEST")


class TestFastAPISecurity(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_get_github_sync_method_not_allowed(self):
        resp = self.client.get("/api/github/sync")
        self.assertEqual(resp.status_code, 405)

    def test_invalid_etf_code_rejected(self):
        resp = self.client.get("/api/etf/bad!code/summary")
        self.assertEqual(resp.status_code, 400)

    def test_cors_blocks_arbitrary_origin_credentials(self):
        resp = self.client.get("/api/stats", headers={"Origin": "https://evil.example.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.headers.get("access-control-allow-origin"))
        self.assertNotEqual(resp.headers.get("access-control-allow-credentials"), "true")

    def test_graph_endpoint(self):
        resp = self.client.get("/api/graph?etf_code=00401A")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["mode"], "etf_focus")
        self.assertGreater(len(data["nodes"]), 0)
        self.assertEqual(self.client.get("/api/graph?etf_code=../bad").status_code, 400)
        self.assertEqual(self.client.get("/api/graph?etf_code=NOTFOUND").status_code, 404)
        self.assertEqual(self.client.get("/api/graph?min_weight=-1").status_code, 422)
        self.assertEqual(self.client.get("/api/graph?top_etfs=0").status_code, 422)
        self.assertEqual(self.client.get("/api/graph?top_etfs=81").status_code, 422)


@unittest.skipUnless(os.environ.get("RUN_LIVE_TESTS") == "1", "Set RUN_LIVE_TESTS=1 to run live GitHub network tests")
class TestLiveGitHubMCPIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_live_github_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = GitHubDatabaseManager(cache_dir=tmp, ttl_seconds=300)
            mcp = create_mcp_server(db_manager=mgr)
            try:
                res = await mcp.call_tool("get_etf_holdings", {"etf_code": "00401A", "top_n": 5})
                self.assertFalse(res.is_error)
                payload = json.loads(res.content[0].text)
                self.assertEqual(payload["etf_code"], "00401A")
                self.assertGreater(payload["total_count"], 0)

                res_nvda = await mcp.call_tool("search_stock_in_etfs", {"keyword": "NVDA", "limit": 5})
                self.assertFalse(res_nvda.is_error)
                nvda_data = json.loads(res_nvda.content[0].text)
                self.assertGreater(nvda_data["count"], 0)
            finally:
                mgr.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
