import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from agents.mcp_browser import MCPBrowserClient, MCPBrowserError
from filter.resume_matcher import ResumeMatcher
from mcp_daily_runner import MCPDailyRunner


SAMPLE_RESUMES = [
    {
        "id": "frontend",
        "title": "Frontend Developer",
        "hh_resume_title": "Frontend разработчик (React)",
        "search_queries": ["Frontend React"],
        "target_roles": ["frontend", "фронтенд"],
        "keywords": ["react", "typescript", "next.js", "javascript"],
        "negative_keywords": ["1c", "php", "только backend"],
        "min_score": 2.0,
        "cover_letter_template": "Frontend template for {title} at {company}.",
    },
    {
        "id": "fullstack",
        "title": "Fullstack Developer",
        "hh_resume_title": "Fullstack разработчик",
        "search_queries": ["Fullstack разработчик"],
        "target_roles": ["fullstack", "full-stack", "фуллстек"],
        "keywords": ["react", "typescript", "node.js", "python", "postgresql"],
        "negative_keywords": ["1c", "php"],
        "min_score": 2.0,
        "cover_letter_template": "Fullstack template for {title} at {company}.",
    },
    {
        "id": "support_admin",
        "title": "Системный администратор / Инженер поддержки",
        "hh_resume_title": "Системный администратор",
        "search_queries": ["Системный администратор"],
        "target_roles": ["системный администратор", "инженер поддержки", "helpdesk"],
        "keywords": ["linux", "nginx", "docker", "vpn", "поддержка пользователей"],
        "negative_keywords": ["1c", "холодные звонки"],
        "min_score": 2.0,
        "cover_letter_template": "Support/Admin template for {title} at {company}.",
    },
]


class _FakeHTTPResponse:
    def __init__(self, body: str, headers: dict | None = None):
        self._body = body.encode("utf-8")
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestMCPBrowserClient(unittest.TestCase):
    def test_initialize_list_tools_and_call_json_and_sse(self):
        responses = [
            _FakeHTTPResponse(
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2024-11-05"}}),
                headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-123"},
            ),
            _FakeHTTPResponse("", headers={"Content-Type": "application/json"}),
            _FakeHTTPResponse(
                "event: message\ndata: "
                + json.dumps({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "tools": [
                            {"name": "browser_navigate"},
                            {"name": "browser_evaluate"},
                        ]
                    },
                })
                + "\n\n",
                headers={"Content-Type": "text/event-stream"},
            ),
            _FakeHTTPResponse(
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
                })
            ),
        ]

        client = MCPBrowserClient("http://127.0.0.1:9200/mcp")
        with patch("urllib.request.urlopen", side_effect=responses):
            init_res = client.initialize()
            self.assertEqual(init_res["protocolVersion"], "2024-11-05")
            self.assertEqual(client.session_id, "sess-123")

            tools = client.list_tools()
            self.assertEqual(len(tools), 2)

            nav_res = client.navigate("https://hh.ru")
            self.assertTrue(nav_res["success"])
            self.assertEqual(nav_res["text"], "ok")

    def test_resolve_tool_falls_back_to_substring(self):
        client = MCPBrowserClient()
        client.session_id = "s"
        client._tools_cache = [{"name": "browseros_run_js_code"}]
        self.assertEqual(client.resolve_tool(["evaluate", "run_js"]), "browseros_run_js_code")


class TestResumeMatcher(unittest.TestCase):
    def setUp(self):
        self.matcher = ResumeMatcher(
            resumes=SAMPLE_RESUMES,
            stop_words=["стажер", "intern", "1с"],
            company_blacklist=["BadCorp"],
            llm_config={"enabled": False},
        )

    def test_matches_each_role_accurately_without_mixing_up(self):
        m_fe = self.matcher.match("Senior Frontend Developer (React / TypeScript)", "Acme", "React, Next.js")
        self.assertTrue(m_fe.matched)
        self.assertEqual(m_fe.resume["id"], "frontend")

        m_fs = self.matcher.match("Fullstack Developer (React + Node.js)", "Acme", "TypeScript, PostgreSQL")
        self.assertTrue(m_fs.matched)
        self.assertEqual(m_fs.resume["id"], "fullstack")

        m_adm = self.matcher.match("Системный администратор Linux", "Acme", "Nginx, Docker, VPN")
        self.assertTrue(m_adm.matched)
        self.assertEqual(m_adm.resume["id"], "support_admin")

    def test_rejects_stop_words_blacklist_and_irrelevant(self):
        self.assertFalse(self.matcher.match("Frontend Intern", "Acme", "React").matched)
        self.assertFalse(self.matcher.match("Frontend Developer", "BadCorp", "React").matched)
        self.assertFalse(self.matcher.match("Бухгалтер 1С", "Acme", "1С Предприятие").matched)

    def test_llm_tie_breaker_picks_valid_id_and_falls_back_on_garbage(self):
        matcher = ResumeMatcher(
            resumes=SAMPLE_RESUMES,
            llm_config={"enabled": True, "provider": "lm_studio", "lm_studio_url": "http://127.0.0.1:1234/v1"},
        )
        # Ambiguous React + TypeScript vacancy that matches both frontend and fullstack closely
        with patch("filter.resume_matcher.call_chat_completion", return_value='{"resume_id": "fullstack"}'):
            res = matcher.match("Developer (React, TypeScript)", "Acme", "React, TypeScript, Node.js", use_llm=True)
            self.assertTrue(res.matched)
            self.assertEqual(res.resume["id"], "fullstack")
            self.assertTrue(res.used_llm)

        # Invalid/hallucinated ID from local LLM must fall back safely to deterministic top match
        with patch("filter.resume_matcher.call_chat_completion", return_value='{"resume_id": "invented_role"}'):
            res2 = matcher.match("Developer (React, TypeScript)", "Acme", "React, TypeScript", use_llm=True)
            self.assertTrue(res2.matched)
            self.assertIn(res2.resume["id"], {"frontend", "fullstack"})


class TestMCPDailyRunner(unittest.TestCase):
    def test_dry_run_selects_correct_resumes_and_respects_time_budget(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "jobs.db")
            mock_mcp = MagicMock(spec=MCPBrowserClient)
            mock_mcp.mcp_url = "http://127.0.0.1:9200/mcp"
            mock_mcp.is_available.return_value = True
            mock_mcp.navigate.return_value = {"success": True}
            mock_mcp.evaluate_js.side_effect = [
                {
                    "success": True,
                    "text": json.dumps([
                        {
                            "title": "Frontend Developer (React)",
                            "url": "https://hh.ru/vacancy/111",
                            "company": "GoodTech",
                            "snippet": "React, TypeScript",
                            "already_applied": False,
                        },
                        {
                            "title": "Системный администратор Linux",
                            "url": "https://hh.ru/vacancy/222",
                            "company": "InfraCo",
                            "snippet": "Linux, Nginx, Docker",
                            "already_applied": False,
                        },
                    ]),
                },
                {"success": True, "text": "[]"},
                {"success": True, "text": "[]"},
            ]

            cfg = {
                "mcp": {"url": "http://127.0.0.1:9200/mcp"},
                "search": {"stop_words": ["intern"], "company_blacklist": []},
                "resumes": SAMPLE_RESUMES,
                "safety": {"max_daily_applies": 10, "max_duration_minutes": 15, "delay_min_seconds": 0, "delay_max_seconds": 0},
                "llm": {"enabled": False},
            }

            with patch("tracker.history.DB_PATH", db_path), \
                 patch("mcp_daily_runner.get_daily_applied_count", return_value=0), \
                 patch("mcp_daily_runner.is_already_processed", return_value=False):
                runner = MCPDailyRunner(config=cfg, mcp_client=mock_mcp, dry_run=True, use_llm=False)
                summary = runner.run(platform="hh")

            self.assertEqual(summary["applied"], 2)
            self.assertEqual(summary["stopped_reason"], "completed")

    def test_stops_immediately_when_time_budget_exhausted(self):
        mock_mcp = MagicMock(spec=MCPBrowserClient)
        mock_mcp.is_available.return_value = True
        cfg = {
            "resumes": SAMPLE_RESUMES,
            "safety": {"max_daily_applies": 10, "max_duration_minutes": 0},
            "llm": {"enabled": False},
        }
        with patch("mcp_daily_runner.get_daily_applied_count", return_value=0):
            runner = MCPDailyRunner(config=cfg, mcp_client=mock_mcp, dry_run=True, use_llm=False, duration_minutes=0)
            summary = runner.run(platform="hh")
        self.assertEqual(summary["applied"], 0)
        self.assertEqual(summary["stopped_reason"], "time_budget_reached")


if __name__ == "__main__":
    unittest.main()

