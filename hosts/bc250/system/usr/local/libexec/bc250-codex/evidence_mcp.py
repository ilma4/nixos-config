#!/usr/bin/python3
"""Minimal stdio MCP server: read/search immutable supplied evidence only."""
import json
from pathlib import Path
import sys


def inputs(evidence):
    result = []
    for package in evidence["packages"]:
        name = package["package"]["name"]
        summary = {key: value for key, value in package.items() if key not in ("files", "inventory")}
        result.append((name + "/archive-summary.json", json.dumps(summary, indent=2)))
        result.append((name + "/archive-inventory.jsonl",
                       "\n".join(json.dumps(item) for item in package["inventory"])))
        for file in package["files"]:
            result.append((name + "/archive/" + file["path"], file["contents"]))
    for digest, recipe in evidence["packaging_sources"].items():
        result.append((digest[:12] + "/source-provenance.json", json.dumps(
            {key: value for key, value in recipe.items() if key != "files"}, indent=2)))
        for file in recipe["files"]:
            result.append((digest[:12] + "/sources/" + file["path"],
                           file.get("contents", json.dumps(file))))
    return result


def tools():
    def tool(name, description, properties, required):
        return {"name": name, "description": description,
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
                "inputSchema": {
            "type": "object", "properties": properties, "required": required,
            "additionalProperties": False}}
    return [
        tool("list_evidence", "List all package and source evidence with IDs and lengths.", {}, []),
        tool("read_evidence", "Read evidence by numeric ID and line range. Reports truncation and next line.",
             {"id": {"type": "integer"}, "start_line": {"type": "integer", "minimum": 1},
              "max_lines": {"type": "integer", "minimum": 1, "maximum": 1000}}, ["id"]),
        tool("search_evidence", "Search literal text, case-insensitively, within one evidence ID or all IDs.",
             {"text": {"type": "string"}, "id": {"type": "integer"}}, ["text"]),
    ]


def call(name, args, entries):
    if name == "list_evidence":
        return [{"id": index, "path": path, "lines": len(body.splitlines()), "characters": len(body)}
                for index, (path, body) in enumerate(entries)]
    if name == "read_evidence":
        index = args["id"]
        if type(index) is not int or not 0 <= index < len(entries):
            raise ValueError("unknown evidence ID")
        path, body = entries[index]
        lines = body.splitlines()
        start = args.get("start_line", 1)
        count = args.get("max_lines", 400)
        if type(start) is not int or start < 1 or type(count) is not int or not 1 <= count <= 1000:
            raise ValueError("invalid line range")
        selected, size = [], 0
        for number in range(start - 1, min(len(lines), start - 1 + count)):
            line = str(number + 1) + ": " + lines[number]
            if len(line) > 60000:
                raise ValueError("line exceeds tool output limit; use search for this evidence")
            if size + len(line) > 60000:
                break
            selected.append(line)
            size += len(line)
        next_line = start + len(selected)
        return {"path": path, "text": "\n".join(selected), "total_lines": len(lines),
                "next_line": next_line if next_line <= len(lines) else None}
    if name == "search_evidence":
        text = args["text"]
        if not isinstance(text, str) or not text or len(text) > 200:
            raise ValueError("search text must be 1-200 characters")
        ids = [args["id"]] if "id" in args else range(len(entries))
        found = []
        size = 0
        for index in ids:
            if type(index) is not int or not 0 <= index < len(entries):
                raise ValueError("unknown evidence ID")
            path, body = entries[index]
            for line, content in enumerate(body.splitlines(), 1):
                if text.lower() in content.lower():
                    item = {"id": index, "path": path, "line": line, "text": content[:1500]}
                    size += len(json.dumps(item))
                    if len(found) >= 100 or size > 50000:
                        return {"matches": found, "truncated": True}
                    found.append(item)
        return {"matches": found, "truncated": False}
    raise ValueError("unknown tool")


def main():
    entries = inputs(json.loads(Path(sys.argv[1]).read_text()))
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request["method"]
        if method == "initialize":
            result = {"protocolVersion": request["params"]["protocolVersion"],
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "bc250-static-evidence", "version": "1.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tools()}
        elif method == "tools/call":
            try:
                params = request["params"]
                value = call(params["name"], params.get("arguments", {}), entries)
                result = {"content": [{"type": "text", "text": json.dumps(value)}]}
            except (ValueError, KeyError, TypeError) as error:
                result = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                              "error": {"code": -32601, "message": "method not supported"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
