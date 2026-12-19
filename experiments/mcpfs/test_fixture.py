"""Exercise the fixture over stdin/stdout without a model or mount."""
import json
from pathlib import Path
import subprocess
import sys
import unittest


class FixtureTest(unittest.TestCase):
    def test_stdio(self):
        requests = [
            ("initialize", {"protocolVersion": "2025-11-25"}),
            ("tools/list", {}),
            ("tools/call", dict(name="search", arguments={"query": "comet"})),
            ("tools/call", dict(name="get_note", arguments={"id": "n42"})),
            ("tools/call", dict(name="write", arguments={"id": "n42"})),
            ("tools/call", dict(name="get_note", arguments={"id": "../outside"})),
            ("tools/call", dict(name="search", arguments={"query": "x", "path": "."})),
            ("resources/read", {}),
        ]
        lines = [json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p))
                 for i, (m, p) in enumerate(requests)]
        lines.insert(1, json.dumps(dict(jsonrpc="2.0", method="notifications/initialized")))
        run = subprocess.run([sys.executable, "-I", Path(__file__).with_name("fixture.py"), "serve"],
                             input="\n".join(lines) + "\n", text=True,
                             capture_output=True, timeout=10, check=True)
        replies = list(map(json.loads, run.stdout.splitlines()))
        self.assertEqual([r["id"] for r in replies], list(range(len(requests))))
        results = [r["result"] for r in replies[:-1]]
        self.assertEqual(results[0]["capabilities"], {"tools": {}})
        self.assertEqual([t["name"] for t in results[1]["tools"]], ["search", "get_note"])
        self.assertEqual(json.loads(results[2]["content"][0]["text"]), [{"id": "n42", "title": "Comet"}])
        self.assertEqual(json.loads(results[3]["content"][0]["text"])["body"], "Locker color is indigo.")
        for result in results[4:]:
            self.assertTrue(result["isError"])
        self.assertEqual(replies[-1]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
