"""Synthetic MCP stdio fixture and direct, loopback-only Ollama baseline."""
import http.client
import json
import sys
import time

MODEL = "qwen2.5-coder:7b"
DIGEST = "dae161e27b0e90dd1856c8bb3209201fd6736d8eb66298e75ed87571486f4364"
NOTES = {
    "n17": ("Orchid", "Locker color is amber."),
    "n42": ("Comet", "Locker color is indigo."),
    "n83": ("Finch", "Locker color is coral."),
}
TOOLS = {"search": "query", "get_note": "id"}


def call(name, args):
    if name not in TOOLS or not isinstance(args, dict) or set(args) != {TOOLS[name]}:
        raise ValueError
    value = args[TOOLS[name]]
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        raise ValueError
    if name == "search":
        return [{"id": key, "title": title} for key, (title, _) in NOTES.items()
                if value.casefold() in title.casefold()]
    title, body = NOTES[value]
    return {"title": title, "body": body}


def serve():
    for line in sys.stdin:
        req = json.loads(line)
        if "id" not in req:
            continue
        reply = {"jsonrpc": "2.0", "id": req["id"]}
        params = req.get("params", {})
        if req["method"] == "initialize":
            reply["result"] = dict(protocolVersion=params["protocolVersion"],
                                   capabilities={"tools": {}},
                                   serverInfo=dict(name="synthetic", version="1"))
        elif req["method"] == "ping":
            reply["result"] = {}
        elif req["method"] == "tools/list":
            reply["result"] = {"tools": [
                dict(name=name, description="Search titles" if name == "search" else "Read note by ID",
                     inputSchema=dict(type="object", properties={key: {"type": "string"}},
                                      required=[key], additionalProperties=False))
                for name, key in TOOLS.items()]}
        elif req["method"] == "tools/call":
            try:
                output = json.dumps(call(params["name"], params["arguments"]))
                error = False
            except (ValueError, TypeError, KeyError):
                output, error = "Rejected", True
            reply["result"] = dict(content=[dict(type="text", text=output)], isError=error)
        else:
            reply["error"] = dict(code=-32601, message="Unknown method")
        print(json.dumps(reply), flush=True)


def api(path, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=90)
    try:
        conn.request("POST" if payload else "GET", "/api/" + path,
                     json.dumps(payload) if payload else None, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(response.status)
        return json.load(response)
    finally:
        conn.close()


def baseline():
    model = next(m for m in api("tags")["models"] if m["name"] == MODEL)
    if model["digest"] != DIGEST or model.get("remote_model") or model.get("remote_host"):
        raise RuntimeError("Expected pinned local model")
    print(api("version"), MODEL, DIGEST, flush=True)
    for title, expected in [("Orchid", "amber"), ("Comet", "indigo"), ("Finch", "coral")]:
        start = time.monotonic()
        row = dict(task=title, calls=0, failed=0, tokens=[], correct=False)
        prompt = f"What is the locker color for {title}?"
        try:
            for key in ("query", "id", "answer"):
                instruction = {"query": "Return just the one-word project name as the query. Omit locker and color.", "id": "Select the matching note ID.",
                               "answer": "Give the color only."}[key]
                result = api("generate", dict(model=MODEL, stream=False,
                    prompt=prompt + f'\n{instruction} Return JSON {{"{key}":"..."}} only.',
                    format="json", options=dict(temperature=0, seed=18, num_predict=64, num_ctx=2048)))
                row["tokens"].append([result.get("prompt_eval_count"), result.get("eval_count")])
                if result.get("done_reason") != "stop":
                    raise ValueError
                args = json.loads(result["response"])
                if key == "answer":
                    row["correct"] = args == {"answer": expected}
                    break
                row["calls"] += 1
                try:
                    data = call("search" if key == "query" else "get_note", args)
                except (ValueError, KeyError, TypeError):
                    row["failed"] += 1
                    raise
                if key == "query" and not data:
                    row["error"] = "NoHits"
                    break
                prompt += "\n" + json.dumps(data)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, http.client.HTTPException) as exc:
            row["error"] = type(exc).__name__
        row["ms"] = round(1000 * (time.monotonic() - start))
        print(json.dumps(row), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        serve()
    elif sys.argv[1:] == ["direct"]:
        baseline()
    else:
        sys.exit("Use serve or direct")
