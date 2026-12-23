"""The MCP server: JSON-RPC, tools, tokens and the dashboard's settings."""
import json
import os
import unittest

from hdlinux import mcp
from tests.test_areas import Server


class CoreTest(unittest.TestCase):
    def test_validate(self):
        t = next(x for x in mcp.TOOLS if x.name == "read_text_file")
        self.assertEqual(mcp.validate(t.schema, {"path": "a"}), "Missing argument: root")
        self.assertEqual(mcp.validate(t.schema, {"root": "home", "path": "a", "x": 1}), "Unknown argument: x")
        self.assertEqual(mcp.validate(t.schema, {"root": "Bad!", "path": "a"}), "root has an invalid format")
        self.assertEqual(mcp.validate(t.schema, {"root": "home", "path": "a", "maxBytes": 0}), "maxBytes must be at least 1")
        self.assertIsNone(mcp.validate(t.schema, {"root": "home", "path": "a"}))

    def test_hidden(self):
        self.assertTrue(mcp.hidden_path("home", "jay/.ssh/id_ed25519"))
        self.assertTrue(mcp.hidden_path("home", "x/../.bash_history"))
        self.assertFalse(mcp.hidden_path("www", ".well-known"))

    def test_rpc(self):
        srv = mcp.RpcServer("1", lambda: mcp.tools(False), lambda t, a: "ran " + t.name)
        r = json.loads(srv.handle('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}'))
        self.assertEqual(r["result"]["protocolVersion"], "2024-11-05")
        names = [t["name"] for t in json.loads(srv.handle('{"jsonrpc":"2.0","id":2,"method":"tools/list"}'))["result"]["tools"]]
        self.assertNotIn("restart_service", names)
        r = json.loads(srv.handle('{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_status"}}'))
        self.assertEqual(r["result"]["content"][0]["text"], "ran get_status")
        r = json.loads(srv.handle('{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"restart_service","arguments":{"name":"x"}}}'))
        self.assertEqual(r["error"]["code"], mcp.INVALID_PARAMS)
        self.assertIsNone(srv.handle('{"jsonrpc":"2.0","method":"notifications/initialized"}'))
        self.assertEqual(json.loads(srv.handle("nope"))["error"]["code"], mcp.PARSE_ERROR)
        self.assertEqual(len(json.loads(srv.handle('[{"jsonrpc":"2.0","id":1,"method":"ping"},{"jsonrpc":"2.0","id":2,"method":"ping"}]'))), 2)

    def test_agent_queues_changes(self):
        replies = iter([{"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "a", "function": {"name": "get_status", "arguments": "{}"}},
            {"id": "b", "function": {"name": "restart_service", "arguments": '{"name":"x"}'}}]}}]},
            {"choices": [{"message": {"content": "Queued a restart."}}]}])
        out = mcp.agent([], mcp.TOOLS, lambda m: next(replies), lambda t, a: "ok", lambda t, a: "p1")
        self.assertEqual(out["reply"], "Queued a restart.")
        self.assertEqual(out["toolCalls"][1], {"name": "restart_service", "args": {"name": "x"}, "pending": True, "id": "p1"})


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()

    def tearDown(self):
        self.s.close()

    def rpc(self, body, token):
        return self.s.req("POST", "/mcp", raw=json.dumps(body), headers={"Authorization": "Bearer " + token, "Cookie": "",
                                                                         "Content-Type": "application/json"})

    def test_off_then_on(self):
        s = self.s
        self.assertEqual(self.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"}, "x")[0], 404)
        st, _, body = s.req("POST", "/api/mcp/settings", {"enabled": True})
        self.assertTrue(json.loads(body)["enabled"])
        token = json.loads(s.req("GET", "/api/mcp/token")[2])["token"]
        self.assertTrue(token.startswith("hdm_"))
        self.assertEqual(self.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"}, "hdm_wrong")[0], 401)
        st, _, body = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_files"}}, token)
        self.assertEqual(st, 200, body)
        self.assertIn("home", json.loads(body)["result"]["content"][0]["text"])
        os.makedirs(os.path.join(s.home, ".ssh"))
        with open(os.path.join(s.home, ".ssh", "id"), "w") as f:
            f.write("secret")
        with open(os.path.join(s.home, "note.txt"), "w") as f:
            f.write("hello")
        call = lambda args: json.loads(self.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                 "params": {"name": "read_text_file", "arguments": args}}, token)[2])["result"]
        self.assertEqual(call({"root": "home", "path": "note.txt"})["content"][0]["text"], "hello")
        self.assertTrue(call({"root": "home", "path": ".ssh/id"})["isError"])
        listing = json.loads(self.rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                       "params": {"name": "list_files", "arguments": {"root": "home"}}}, token)[2])
        self.assertNotIn(".ssh", listing["result"]["content"][0]["text"])
        entries = json.loads(s.req("GET", "/api/mcp/audit")[2])["entries"]
        self.assertEqual([e["tool"] for e in entries][-1], "list_files")
        self.assertEqual(s.req("POST", "/api/mcp/agent", {"message": "hi"})[0], 409)


if __name__ == "__main__":
    unittest.main()
