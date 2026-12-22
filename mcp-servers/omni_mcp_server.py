#!/usr/bin/env python3
"""Stdio MCP server exposing Omni AI Super-API tools to Unified CLI."""

import json
import os
import sys
import time
import requests

OMNI_URL = os.environ.get("OMNI_API_URL", "http://127.0.0.1:5050").rstrip("/")
SERPER_API_KEY = os.environ.get("SERPER_API_KEY", "").strip()
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "").strip()

TOOLS = [
    {
        "name": "omni_web_search",
        "description": "Search the live internet via Omni Search API and return synthesized answer with source URLs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "max_results": {"type": "integer", "default": 5},
                "lang": {"type": "string", "default": "hinglish"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "omni_vision_ask",
        "description": "Analyze a local image file or image URL using GPT-4o Vision and answer a question about it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image": {"type": "string", "description": "Local image file path or http(s) URL"},
                "question": {"type": "string", "default": "Describe this image in detail"},
                "lang": {"type": "string", "default": "hinglish"},
            },
            "required": ["image"],
        },
    },
    {
        "name": "omni_ocr",
        "description": "Extract text from an image/scanned document (supports eng+hin) or answer a question about it via OCR.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "Local path to image"},
                "lang": {"type": "string", "default": "eng+hin"},
                "question": {"type": "string", "default": ""},
            },
            "required": ["image_path"],
        },
    },
    {
        "name": "omni_file_ask",
        "description": "Analyze a PDF, document, or large file using Omni Document Intelligence and answer a question.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Local file path (PDF, txt, code, etc.)"},
                "question": {"type": "string", "description": "Question or instruction about the file"},
                "lang": {"type": "string", "default": "hinglish"},
            },
            "required": ["file_path", "question"],
        },
    },
    {
        "name": "omni_generate_image",
        "description": "Generate an image with ChatOn DALL-E and save it to disk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Image generation prompt"},
                "style": {"type": "string", "default": "photographic"},
                "ratio": {"type": "string", "default": "1:1"},
                "output_path": {"type": "string", "default": ""},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "omni_stella_image",
        "description": "Generate a Meta AI Stella image (text-to-image or restyle preset) and save it to disk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Image prompt"},
                "style": {"type": "string", "default": "photorealistic"},
                "preset": {"type": "string", "default": "", "description": "Optional restyle preset like golden_hour, cyberpunk, anime"},
                "output_path": {"type": "string", "default": ""},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "omni_enhance_face",
        "description": "Enhance face quality in a photo using Remini CodeFormer and save the result.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "Local path to photo"},
                "output_path": {"type": "string", "default": ""},
            },
            "required": ["image_path"],
        },
    },
    {
        "name": "omni_passport_photo",
        "description": "Convert a photo into a formal passport-style photo and save it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "Local path to photo"},
                "custom_prompt": {"type": "string", "default": ""},
                "output_path": {"type": "string", "default": ""},
            },
            "required": ["image_path"],
        },
    },
]


def _download_if_present(res_json, default_prefix, output_path=""):
    dl_url = res_json.get("download_url")
    if not dl_url:
        return json.dumps(res_json, ensure_ascii=False)
    out = output_path or f"{default_prefix}_{int(time.time())}_{os.path.basename(dl_url)}"
    r = requests.get(f"{OMNI_URL}{dl_url}", timeout=60)
    r.raise_for_status()
    with open(out, "wb") as f:
        f.write(r.content)
    return json.dumps({"saved_to": os.path.abspath(out), "download_url": dl_url, "bytes": len(r.content)}, ensure_ascii=False)


def _search_searxng(query, num):
    base = os.environ.get("SEARXNG_URL", "http://127.0.0.1:8080").rstrip("/")
    r = requests.get(
        f"{base}/search",
        params={"q": query, "format": "json"},
        timeout=(1.5, 15),
    )
    r.raise_for_status()
    d = r.json()
    results = (d.get("results") or [])[:num]
    if not results:
        return ""
    lines = [
        f"{i}. {item.get('title', '')}\n   URL: {item.get('url', '')}\n   {item.get('content', '') or item.get('snippet', '')}"
        for i, item in enumerate(results, 1)
    ]
    return "Engine: SearXNG (local free)\n\nResults:\n" + "\n".join(lines)


def _search_termsearch(query, num):
    import subprocess
    base = os.environ.get("TERMSEARCH_URL", "http://127.0.0.1:3000").rstrip("/")
    try:
        r = requests.get(f"{base}/api/search", params={"q": query}, timeout=(1.5, 20))
    except Exception:
        # Auto-start termsearch if installed and not running
        subprocess.run(
            ["termsearch", "start"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        time.sleep(1.5)
        r = requests.get(f"{base}/api/search", params={"q": query}, timeout=(3, 20))
    r.raise_for_status()
    d = r.json()
    results = (d.get("results") or [])[:num]
    if not results:
        return ""
    lines = [
        f"{i}. {item.get('title', '')} [{item.get('engine', '')}]\n   URL: {item.get('url', '')}\n   {item.get('snippet', '')}"
        for i, item in enumerate(results, 1)
    ]
    return "Engine: TermSearch (local free)\n\nResults:\n" + "\n".join(lines)


def _search_ddgs(query, num):
    from ddgs import DDGS
    results = list(DDGS().text(query, max_results=num))
    if not results:
        return ""
    lines = [
        f"{i}. {item.get('title', '')}\n   URL: {item.get('href', '')}\n   {item.get('body', '')}"
        for i, item in enumerate(results, 1)
    ]
    return "Engine: DDGS (local free)\n\nResults:\n" + "\n".join(lines)


def _search_serper(query, num):
    r = requests.post(
        "https://google.serper.dev/search",
        headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
        json={"q": query, "num": num},
        timeout=20,
    )
    r.raise_for_status()
    d = r.json()
    parts = []
    ab = d.get("answerBox") or {}
    if ab.get("answer") or ab.get("snippet"):
        parts.append(f"Answer: {ab.get('answer') or ab.get('snippet')}")
    kg = d.get("knowledgeGraph") or {}
    if kg.get("title"):
        kg_bits = [kg["title"]]
        if kg.get("description"):
            kg_bits.append(kg["description"])
        for k, v in (kg.get("attributes") or {}).items():
            kg_bits.append(f"{k}: {v}")
        parts.append("Knowledge Graph:\n" + "\n".join(kg_bits))
    organic = d.get("organic") or []
    if organic:
        lines = []
        for i, item in enumerate(organic[:num], 1):
            lines.append(f"{i}. {item.get('title', '')}\n   URL: {item.get('link', '')}\n   {item.get('snippet', '')}")
        parts.append("Results:\n" + "\n".join(lines))
    return "\n\n".join(parts).strip()


def _search_tavily(query, num):
    r = requests.post(
        "https://api.tavily.com/search",
        json={
            "api_key": TAVILY_API_KEY,
            "query": query,
            "max_results": num,
            "include_answer": True,
        },
        timeout=25,
    )
    r.raise_for_status()
    d = r.json()
    parts = []
    if d.get("answer"):
        parts.append(f"Answer: {d['answer']}")
    results = d.get("results") or []
    if results:
        lines = []
        for i, item in enumerate(results[:num], 1):
            lines.append(f"{i}. {item.get('title', '')}\n   URL: {item.get('url', '')}\n   {item.get('content', '')}")
        parts.append("Results:\n" + "\n".join(lines))
    return "\n\n".join(parts).strip()


def handle_tool(name, args):
    if name == "omni_web_search":
        query = args["query"]
        num = int(args.get("max_results", 5))
        errors = []
        # Priority 1: Local SearXNG (no API key, unlimited)
        try:
            out = _search_searxng(query, num)
            if out:
                return out
        except Exception as e:
            errors.append(f"searxng: {e}")
        # Priority 2: Local TermSearch (zero-config Node.js, auto-starts if stopped)
        try:
            out = _search_termsearch(query, num)
            if out:
                return out
        except Exception as e:
            errors.append(f"termsearch: {e}")
        # Priority 3: Local DDGS (if compatible Python/primp available)
        try:
            out = _search_ddgs(query, num)
            if out:
                return out
        except Exception as e:
            errors.append(f"ddgs: {e}")
        # Priority 4: Omni server search
        try:
            r = requests.post(
                f"{OMNI_URL}/api/v1/search",
                json={"query": query, "max_results": num, "lang": args.get("lang", "hinglish")},
                timeout=30,
            )
            r.raise_for_status()
            d = r.json()
            sources = "\n".join(f"- {s.get('title', '')} ({s.get('url', '')})" for s in d.get("sources") or [])
            out = f"{d.get('answer', '')}\n\nSources:\n{sources}".strip()
            if out:
                return out
        except Exception as e:
            errors.append(f"omni: {e}")
        # Priority 5 (LAST RESORT - Paid/Keyed APIs): Tavily -> Serper
        if TAVILY_API_KEY:
            try:
                out = _search_tavily(query, num)
                if out:
                    return out
            except Exception as e:
                errors.append(f"tavily: {e}")
        if SERPER_API_KEY:
            try:
                out = _search_serper(query, num)
                if out:
                    return out
            except Exception as e:
                errors.append(f"serper: {e}")
        raise RuntimeError("All search backends failed: " + " | ".join(errors))

    if name == "omni_vision_ask":
        img = args["image"]
        q = args.get("question", "Describe this image in detail")
        lang = args.get("lang", "hinglish")
        if img.startswith(("http://", "https://")):
            r = requests.post(
                f"{OMNI_URL}/api/v1/chaton/describe-image/json",
                json={"image_url": img, "question": q, "lang": lang},
                timeout=60,
            )
            r.raise_for_status()
            d = r.json()
            return d.get("description") or json.dumps(d, ensure_ascii=False)
        if not os.path.isfile(img):
            raise FileNotFoundError(f"Image not found: {img}")
        with open(img, "rb") as f:
            r = requests.post(
                f"{OMNI_URL}/api/v1/vision/ask",
                files={"file": f},
                data={"question": q, "lang": lang},
                timeout=60,
            )
        r.raise_for_status()
        d = r.json()
        return d.get("description") or json.dumps(d, ensure_ascii=False)

    if name == "omni_ocr":
        path = args["image_path"]
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Image not found: {path}")
        q = (args.get("question") or "").strip()
        if q:
            r = requests.post(f"{OMNI_URL}/api/v1/ocr/chat", json={"image_path": os.path.abspath(path), "question": q}, timeout=60)
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False)
        with open(path, "rb") as f:
            r = requests.post(f"{OMNI_URL}/api/v1/ocr/extract", files={"file": f}, data={"lang": args.get("lang", "eng+hin")}, timeout=60)
        r.raise_for_status()
        d = r.json()
        return d.get("extracted_text") or json.dumps(d, ensure_ascii=False)

    if name == "omni_file_ask":
        path = args["file_path"]
        if not os.path.isfile(path):
            raise FileNotFoundError(f"File not found: {path}")
        with open(path, "rb") as f:
            r = requests.post(
                f"{OMNI_URL}/api/v1/file/ask",
                files={"file": f},
                data={"question": args["question"], "lang": args.get("lang", "hinglish")},
                timeout=60,
            )
        r.raise_for_status()
        d = r.json()
        return d.get("analysis") or json.dumps(d, ensure_ascii=False)

    if name == "omni_generate_image":
        r = requests.post(
            f"{OMNI_URL}/api/v1/chaton/generate-image",
            json={"prompt": args["prompt"], "style": args.get("style", "photographic"), "ratio": args.get("ratio", "1:1")},
            timeout=90,
        )
        r.raise_for_status()
        return _download_if_present(r.json(), "omni_img", args.get("output_path", ""))

    if name == "omni_stella_image":
        preset = (args.get("preset") or "").strip()
        if preset:
            r = requests.post(f"{OMNI_URL}/api/v1/stella/restyle", json={"preset": preset, "prompt": args["prompt"]}, timeout=90)
        else:
            r = requests.post(f"{OMNI_URL}/api/v1/stella/text-to-image", json={"prompt": args["prompt"], "style": args.get("style", "photorealistic")}, timeout=90)
        r.raise_for_status()
        return _download_if_present(r.json(), "stella_img", args.get("output_path", ""))

    if name == "omni_enhance_face":
        path = args["image_path"]
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Image not found: {path}")
        with open(path, "rb") as f:
            r = requests.post(f"{OMNI_URL}/api/v1/enhance/face", files={"file": f}, timeout=90)
        r.raise_for_status()
        return _download_if_present(r.json(), "enhanced", args.get("output_path", ""))

    if name == "omni_passport_photo":
        path = args["image_path"]
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Image not found: {path}")
        data = {}
        if args.get("custom_prompt"):
            data["custom_prompt"] = args["custom_prompt"]
        with open(path, "rb") as f:
            r = requests.post(f"{OMNI_URL}/api/v1/passport-photo", files={"file": f}, data=data, timeout=90)
        r.raise_for_status()
        return _download_if_present(r.json(), "passport", args.get("output_path", ""))

    raise ValueError(f"Unknown tool: {name}")


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "omni-super-api", "version": "1.0.0"},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            if rid is not None:
                send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                text = handle_tool(tname, targs)
                send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}]}})
            except Exception as e:
                send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True}})
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}})


if __name__ == "__main__":
    main()
