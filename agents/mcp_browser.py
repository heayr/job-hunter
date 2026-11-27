import json
import urllib.request
import urllib.error
from typing import Any, Dict, List, Optional


class MCPBrowserError(Exception):
    """Raised when BrowserOS MCP communication fails."""


class MCPBrowserClient:
    """
    Lightweight Streamable HTTP / JSON-RPC 2.0 client for BrowserOS MCP (MCPD).
    Connects to BrowserOS's built-in local MCP server (default: http://127.0.0.1:9200/mcp)
    using Python's standard library so it requires zero external dependencies.
    """

    def __init__(self, mcp_url: str = "http://127.0.0.1:9200/mcp", timeout: float = 20.0):
        self.mcp_url = mcp_url.rstrip("/")
        self.timeout = timeout
        self.session_id: Optional[str] = None
        self._req_id = 0
        self._tools_cache: Optional[List[Dict[str, Any]]] = None

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _parse_mcp_response(self, raw_body: str, content_type: str = "") -> Dict[str, Any]:
        """Parses either standard application/json or SSE (text/event-stream) MCP responses."""
        body = raw_body.strip()
        if not body:
            return {}

        if "text/event-stream" in content_type.lower() or body.startswith("data:") or body.startswith("event:"):
            last_json: Dict[str, Any] = {}
            for line in body.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    payload_str = line[5:].strip()
                    if not payload_str or payload_str == "[DONE]":
                        continue
                    try:
                        parsed = json.loads(payload_str)
                        if isinstance(parsed, dict):
                            last_json = parsed
                    except json.JSONDecodeError:
                        continue
            if last_json:
                return last_json
            raise MCPBrowserError(f"Could not parse SSE response from MCP server: {body[:200]}")

        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise MCPBrowserError(f"Invalid JSON from MCP server: {exc}") from exc

    def _rpc_call(self, method: str, params: Optional[Dict[str, Any]] = None, is_notification: bool = False) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": method,
        }
        if not is_notification:
            payload["id"] = self._next_id()
        if params is not None:
            payload["params"] = params

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        req = urllib.request.Request(
            self.mcp_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                session_hdr = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if session_hdr:
                    self.session_id = session_hdr
                if is_notification:
                    return {}
                raw_body = resp.read().decode("utf-8", errors="replace")
                content_type = resp.headers.get("Content-Type", "")
                parsed = self._parse_mcp_response(raw_body, content_type)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            raise MCPBrowserError(f"HTTP {exc.code} calling {method}: {err_body[:300]}") from exc
        except urllib.error.URLError as exc:
            raise MCPBrowserError(f"Cannot reach BrowserOS MCP at {self.mcp_url}: {exc.reason}") from exc

        if "error" in parsed and parsed["error"]:
            err = parsed["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise MCPBrowserError(f"MCP error in {method}: {msg}")

        return parsed.get("result", parsed)

    def initialize(self) -> Dict[str, Any]:
        """Performs MCP handshake and caches tool list."""
        result = self._rpc_call(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "job-hunter-local-agent", "version": "1.0.0"},
            },
        )
        try:
            self._rpc_call("notifications/initialized", is_notification=True)
        except MCPBrowserError:
            pass
        self._tools_cache = None
        return result

    def is_available(self) -> bool:
        """Returns True if BrowserOS MCP server responds to initialize/tools_list."""
        try:
            self.initialize()
            return True
        except MCPBrowserError:
            return False

    def list_tools(self, refresh: bool = False) -> List[Dict[str, Any]]:
        """Lists all tools exposed by BrowserOS MCP."""
        if self._tools_cache is not None and not refresh:
            return self._tools_cache
        if not self.session_id:
            self.initialize()
        res = self._rpc_call("tools/list", {})
        tools = res.get("tools", []) if isinstance(res, dict) else []
        self._tools_cache = tools
        return tools

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Invokes an MCP tool by exact name and returns normalized output."""
        if not self.session_id:
            self.initialize()
        res = self._rpc_call("tools/call", {"name": name, "arguments": arguments or {}})
        text_parts: List[str] = []
        if isinstance(res, dict):
            for item in res.get("content", []) or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    text_parts.append(item.get("text", ""))
            is_error = bool(res.get("isError", False))
        else:
            is_error = False
        return {
            "success": not is_error,
            "raw": res,
            "text": "\n".join(text_parts).strip(),
        }

    def resolve_tool(self, candidates: List[str]) -> Optional[str]:
        """Finds the first matching tool name exposed by the connected BrowserOS MCP server."""
        tools = self.list_tools()
        available = {t.get("name", ""): t.get("name", "") for t in tools if t.get("name")}
        lower_map = {k.lower(): v for k, v in available.items()}

        for cand in candidates:
            if cand in available:
                return cand
            if cand.lower() in lower_map:
                return lower_map[cand.lower()]
        for cand in candidates:
            c_low = cand.lower()
            for name_low, orig in lower_map.items():
                if c_low in name_low:
                    return orig
        return None

    def _call_first_available(self, candidates: List[str], arg_variants: List[Dict[str, Any]]) -> Dict[str, Any]:
        tool_name = self.resolve_tool(candidates)
        if not tool_name:
            return {
                "success": False,
                "error": f"No matching MCP tool found for {candidates}",
            }
        last_err: Optional[str] = None
        for args in arg_variants:
            try:
                return self.call_tool(tool_name, args)
            except MCPBrowserError as exc:
                last_err = str(exc)
        return {"success": False, "error": last_err or f"Failed calling {tool_name}"}

    # ── High-level BrowserOS operations ───────────────────────────────────────

    def navigate(self, url: str, tab_id: Optional[Any] = None) -> Dict[str, Any]:
        candidates = ["browser_navigate", "navigate", "open_url", "goto", "go_to_url"]
        variants: List[Dict[str, Any]] = [{"url": url}]
        if tab_id is not None:
            variants.insert(0, {"url": url, "tabId": tab_id})
            variants.insert(1, {"url": url, "tab_id": tab_id})
        return self._call_first_available(candidates, variants)

    def get_page_content(self, tab_id: Optional[Any] = None) -> Dict[str, Any]:
        candidates = [
            "browser_get_page_content",
            "get_page_content",
            "browser_snapshot",
            "snapshot",
            "get_dom",
            "get_page_text",
            "read_page",
        ]
        variants: List[Dict[str, Any]] = [{}]
        if tab_id is not None:
            variants.insert(0, {"tabId": tab_id})
        return self._call_first_available(candidates, variants)

    def click(self, selector_or_ref: str, tab_id: Optional[Any] = None) -> Dict[str, Any]:
        candidates = ["browser_click", "click", "click_element"]
        variants: List[Dict[str, Any]] = [
            {"selector": selector_or_ref},
            {"ref": selector_or_ref},
            {"element": selector_or_ref},
        ]
        if tab_id is not None:
            variants = [{**v, "tabId": tab_id} for v in variants] + variants
        return self._call_first_available(candidates, variants)

    def fill(self, selector_or_ref: str, text: str, tab_id: Optional[Any] = None) -> Dict[str, Any]:
        candidates = ["browser_type", "browser_fill", "type", "fill", "input_text"]
        variants: List[Dict[str, Any]] = [
            {"selector": selector_or_ref, "text": text},
            {"selector": selector_or_ref, "value": text},
            {"ref": selector_or_ref, "text": text},
            {"element": selector_or_ref, "text": text},
        ]
        if tab_id is not None:
            variants = [{**v, "tabId": tab_id} for v in variants] + variants
        return self._call_first_available(candidates, variants)

    def evaluate_js(self, script: str, tab_id: Optional[Any] = None) -> Dict[str, Any]:
        candidates = ["browser_evaluate", "evaluate", "execute_script", "run_js"]
        variants: List[Dict[str, Any]] = [
            {"script": script},
            {"code": script},
            {"expression": script},
            {"function": script},
        ]
        if tab_id is not None:
            variants = [{**v, "tabId": tab_id} for v in variants] + variants
        return self._call_first_available(candidates, variants)

    def list_tabs(self) -> Dict[str, Any]:
        candidates = ["browser_tab_list", "list_tabs", "get_tabs", "tabs"]
        return self._call_first_available(candidates, [{}])

