#!/usr/bin/env python3
"""Publish a conservative, provider-specific USD/token price snapshot (stdlib only)."""
import argparse
import copy
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import re
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.request import Request, urlopen

SOURCES = {
    "litellm": "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json",
    "models.dev": "https://models.dev/api.json",
    "cursor": "https://cursor.com/docs/models-and-pricing",
    "devin": "https://docs.devin.ai/desktop/models.md",
    "grok": "https://docs.x.ai/developers/pricing.md",
}
RATE_FIELDS = {
    "input": "input_cost_per_token",
    "output": "output_cost_per_token",
    "reasoning": "output_cost_per_reasoning_token",
    "cache_read": "cache_read_input_token_cost",
    "cache_write": "cache_creation_input_token_cost",
    "input_audio": "input_cost_per_audio_token",
    "output_audio": "output_cost_per_audio_token",
}
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "prices.json"


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def valid_rate(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def computable(record):
    return all(valid_rate(record.get(field)) for field in
               ("input_cost_per_token", "output_cost_per_token"))


def decode(raw):
    def reject_constant(value):
        raise ValueError(f"Non-JSON numeric constant: {value}")
    return json.loads(raw, parse_constant=reject_constant)


# These are verified official Cursor model/catalog IDs, never IDs synthesized from display labels.
# Keep this allowlist explicit: new upstream labels require mapping review.
CURSOR_ID_CATALOG = "https://cursor.com/docs-static/_next/static/immutable/chunks/2gzgn5h9nqkyy.js"
CURSOR_MODELS = {
    "Claude 4 Sonnet": ("claude-sonnet-4", "standard"),
    "Claude 4.5 Haiku": ("claude-haiku-4-5", "standard"),
    "Claude 4.5 Opus": ("claude-opus-4-5", "standard"),
    "Claude 4.5 Sonnet": ("claude-sonnet-4-5", "standard"),
    "Claude 4.6 Opus": ("claude-opus-4-6", "standard"),
    "Claude 4.6 Sonnet": ("claude-sonnet-4-6", "standard"),
    "Claude 4.7 Opus": ("claude-opus-4-7", "standard"),
    "Claude Opus 4.7 (fast mode)": ("claude-opus-4-7-fast", "fast"),
    "Claude Opus 4.8": ("claude-opus-4-8", "standard"),
    "Claude Opus 5": ("claude-opus-5", "standard"),
    "Claude Sonnet 5": ("claude-sonnet-5", "standard"),
    "Claude Fable 5": ("claude-fable-5", "standard"),
    "Claude Fable 5.1": ("claude-fable-5-1", "standard"),
    "Claude Fable 5.2": ("claude-fable-5-2", "standard"),
    "Claude Haiku 5.5": ("claude-haiku-5-5", "standard"),
    "Claude Opus 5.5": ("claude-opus-5-5", "standard"),
    "Claude Sonnet 5.5": ("claude-sonnet-5-5", "standard"),
    "Composer 2.5": ("composer-2.5", "standard"),
    "Composer 2.5 (Fast)": ("composer-2.5-fast", "fast"),
    "DeepSeek V4.1 Flash 1017": ("deepseek-v41-flash-1017", "standard"),
    "GLM 5.2": ("glm-5.2", "standard"),
    "GLM 5.3": ("glm-5p3", "standard"),
    "GLM 5.3 Flash": ("glm-5p3-flash", "standard"),
    "GPT-5.6 Luna": ("gpt-5.6-luna", "standard"),
    "GPT-5.6 Sol": ("gpt-5.6-sol", "standard"),
    "GPT-5.6 Terra": ("gpt-5.6-terra", "standard"),
    "GPT-6 Astra": ("gpt-6-astra", "standard"),
    "GPT-6 Luna": ("gpt-6-luna", "standard"),
    "GPT-6 Sol": ("gpt-6-sol", "standard"),
    "GPT-6.1 Sol": ("gpt-6.1-sol", "standard"),
    "GPT-6.1 Terra": ("gpt-6.1-terra", "standard"),
    "GPT-6.2 Astra": ("gpt-6.2-astra", "standard"),
    "GPT-6.2 Sol": ("gpt-6.2-sol", "standard"),
    "Gemini 2.5 Flash": ("gemini-2.5-flash", "standard"),
    "Gemini 3 Flash": ("gemini-3-flash", "standard"),
    "Gemini 3.1 Pro": ("gemini-3.1-pro", "standard"),
    "Gemini 3.5 Flash": ("gemini-3.5-flash", "standard"),
    "Gemini 3.8 Flash": ("gemini-3.8-flash", "standard"),
    "Gemini 4 Argon": ("gemini-4-argon", "standard"),
    "Gemini 4 Carbon": ("gemini-4-carbon", "standard"),
    "Gemini 4 Hydrogen": ("gemini-4-hydrogen", "standard"),
    "Gemini 4 Neon": ("gemini-4-neon", "standard"),
    "Grok 4.5": ("grok-4.5", "standard"),
    "Grok 4.5 (Fast)": ("grok-4.5-fast", "fast"),
    "Grok 4.6": ("grok-4.6", "standard"),
    "Grok 4.6 (Fast)": ("grok-4.6-fast", "fast"),
    "Grok 4.7": ("grok-4.7", "standard"),
    "Grok 4.7 (Fast)": ("grok-4.7-fast", "fast"),
    "Grok 4.7 500k": ("grok-4.7-long", "500k"),
    "Grok 4.7 500k (Fast)": ("grok-4.7-fast-long", "500k fast"),
    "Kimi K2.7 Code": ("kimi-k2.7-code", "standard"),
    "Kimi K3": ("kimi-k3", "standard"),
    "Muse Spark 1.3": ("muse-spark-1.3", "standard"),
    "Muse Wonder": ("muse-wonder-1.0", "standard"),
}


class PricingTables(HTMLParser):
    """Read only HTML table cells; scripts and surrounding prose are not data."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.table = None
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            if self.table is not None:
                raise ValueError("cursor: nested pricing table")
            self.table = []
        elif self.table is not None and tag == "tr":
            self.row = []
        elif self.row is not None and tag in ("th", "td"):
            self.cell = []
        elif self.cell is not None and tag == "br":
            self.cell.append(" ")

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("th", "td") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None


def cursor_rate(cell):
    if cell.strip() == "Free":
        return 0.0
    if cell.strip() in ("-", "–", "—"):
        return None
    match = re.fullmatch(r"\$([0-9]+(?:\.[0-9]+)?)", cell.strip())
    if not match:
        raise ValueError(f"cursor: unrecognized USD/million price {cell!r}")
    value = float(match.group(1))
    if not valid_rate(value):
        raise ValueError("cursor: invalid price")
    return value


def parse_cursor(raw):
    parser = PricingTables()
    parser.feed(raw.decode("utf-8"))
    parser.close()
    required = ("name", "input", "cache write", "cache read", "output")
    records = {}
    unmapped = []
    rows_seen = set()
    for table in parser.tables:
        if not table:
            continue
        headers = [header.strip().lower() for header in table[0]]
        if not all(header in headers for header in required):
            continue
        positions = {header: headers.index(header) for header in required}
        for row in table[1:]:
            if not row:
                continue
            if len(row) != len(headers):
                raise ValueError("cursor: malformed pricing table row")
            label = row[positions["name"]]
            costs = {field: cursor_rate(row[positions[header]]) for field, header in
                     (("input", "input"), ("cache_write", "cache write"),
                      ("cache_read", "cache read"), ("output", "output"))}
            if costs["input"] is None or costs["output"] is None:
                raise ValueError(f"cursor: missing base token prices for {label}")
            rows_seen.add(label)
            mapped = CURSOR_MODELS.get(label)
            if mapped is None:
                unmapped.append(label)
                continue
            model_id, variant = mapped
            record = {"name": label, "cost": {k: v for k, v in costs.items()
                                               if v is not None}, "variant": variant}
            if model_id in records and records[model_id] != record:
                raise ValueError(f"cursor: conflicting duplicate model ID {model_id}")
            records[model_id] = record
    if not records:
        raise ValueError("cursor: no mapped official token pricing rows")
    return {"models": records, "pricing_rows": len(rows_seen),
            "unmapped_names": sorted(set(unmapped))}


# Verified public model_uid values and self-serve list prices from the official model catalog.
DEVIN_MODEL_CATALOG = "https://docs.devin.ai/desktop/models"
DEVIN_MODELS = {"swe-2-medium": "Medium", "swe-2-high": "High", "swe-2-max": "Max"}


def parse_devin_promo_list_prices(md_raw):
    # Mintlify can escape tab labels and dollar signs more than once.
    text = re.sub(r"\\+([\[\]$])", r"\1", md_raw.decode("utf-8"))
    section = re.search(
        r"(?:\*\*Self-serve\*\*|\[tab\][ \t]+Self-serve)(.*?)"
        r"(?:\*\*Enterprise \(ACUs\)\*\*|\[tab\][ \t]+Enterprise \(ACUs\))",
        text, re.S)
    if section is None:
        raise ValueError("devin: public self-serve section not found")
    body = section.group(1)
    dollar = r"\$([0-9]+(?:\.[0-9]+)?)"
    promo = {}

    swe2 = re.findall(
        r"\bSWE-2(?![\w.-]|[ \t]+Flash\b)[^\n]*?[Ll]ist pricing \("
        + dollar + r"/1M input, " + dollar + r"/1M output, (?:and )?" + dollar
        + r"/1M cache (?:input|reads)\) applies afterward\.", body)
    if len(swe2) == 1:
        promo["swe-2"] = dict(zip(("input", "output", "cache_read"), map(float, swe2[0])))

    swe21 = re.findall(
        r"\bSWE-2\.1[^\n]*?[Ll]ist pricing \("
        + dollar + r" input, " + dollar + r" output, (?:and )?" + dollar
        + r" cache (?:input|reads) per million tokens\) applies afterward\.", body)
    swe21 += re.findall(
        r"\bSWE-2\.1 is free[^\n]*?uses list pricing \("
        + dollar + r"/1M input, " + dollar + r"/1M output, (?:and )?" + dollar
        + r"/1M cache reads\) afterward\.", body)
    if len(swe21) == 1:
        promo["swe-2-1"] = dict(zip(("input", "output", "cache_read"), map(float, swe21[0])))

    swe2f = re.findall(
        r"\bSWE-2 Flash[^\n]*?(?:Afterward, all three variants cost "
        r"|On Free \(Medium only\) and trial plans, it costs )"
        + dollar + r" per million input tokens, " + dollar + r" per million cache reads, "
        + dollar + r" per million cache writes, and " + dollar + r" per million output tokens\.", body)
    if len(swe2f) == 1:
        promo["swe-2-flash"] = dict(
            zip(("input", "cache_read", "cache_write", "output"), map(float, swe2f[0])))

    for family, costs in promo.items():
        if not all(valid_rate(value) and value > 0 for value in costs.values()):
            raise ValueError(f"devin: invalid public list price for {family}")
    return promo


def devin_variant(model_uid):
    low = model_uid.lower()
    if low.endswith("-lightning"):
        return "ultrafast"
    if low.endswith(("-fast", "-priority")):
        return "fast"
    for suffix in ("minimal", "none", "low", "medium", "high", "xhigh", "max"):
        if re.search(rf"(?:^|-){suffix}(?:-1m)?$", low):
            return suffix
    return "standard"


def parse_devin(md_raw, catalog_raw):
    promo = parse_devin_promo_list_prices(md_raw)
    html = catalog_raw.decode("utf-8", "replace")
    match = re.search(r"const modelCostData=(\[\{.*?\}\]);", html, re.S)
    if match is None:
        raise ValueError("devin: modelCostData not found in official catalog page")
    encoded = match.group(1).replace('\\"', '"').replace("`", '"')
    encoded = re.sub(r":\.(\d)", r":0.\1", encoded)
    rows = decode(encoded)
    pro_rows = [row for row in rows if isinstance(row, dict) and row.get("tier") == "TEAMS_TIER_PRO"]
    if len(pro_rows) < 100:
        raise ValueError("devin: incomplete TEAMS_TIER_PRO modelCostData table")

    models = {}
    for row in pro_rows:
        model_uid = str(row.get("model_uid") or "").strip()
        if not model_uid:
            continue
        label = str(row.get("label") or model_uid).strip() or model_uid
        inp = row.get("input_cost_per_million_usd")
        out = row.get("output_cost_per_million_usd")
        cw = row.get("cache_write_cost_per_million_usd")
        cr = row.get("cache_read_cost_per_million_usd")

        promo_family = None
        if model_uid.startswith("swe-2-flash-"):
            promo_family = "swe-2-flash"
        elif (model_uid == "swe-2-1" or model_uid.startswith("swe-2-1-")) and not model_uid.endswith("-lightning"):
            promo_family = "swe-2-1"
        elif model_uid in DEVIN_MODELS or model_uid.startswith("swe-2-"):
            if not model_uid.startswith("swe-2-1") and not model_uid.startswith("swe-2-flash"):
                promo_family = "swe-2"

        if promo_family is not None and inp == 0 and out == 0:
            if promo_family not in promo:
                raise ValueError(f"devin: missing regular list price for promotional {promo_family}")
            costs = dict(promo[promo_family])
        else:
            if not (valid_rate(inp) and inp > 0 and valid_rate(out) and out > 0):
                continue
            costs = {"input": float(inp), "output": float(out)}
            if valid_rate(cr) and cr > 0:
                costs["cache_read"] = float(cr)
            if valid_rate(cw) and cw > 0:
                costs["cache_write"] = float(cw)

        models[model_uid] = {"name": label, "cost": costs, "variant": devin_variant(model_uid)}

    if not all(model_uid in models for model_uid in DEVIN_MODELS):
        raise ValueError("devin: missing required SWE-2 list-price models")
    return {"models": models}


def add_devin_records(result, devin):
    replaced = 0
    for model_id, model in sorted(devin["models"].items()):
        key = f"devin/{model_id}"
        replaced += key in result
        record = {"litellm_provider": "devin", "mode": "chat", "name": model["name"],
                  "_price_provenance": {"source": "devin", "source_key": model_id,
                                        "source_name": model["name"], "url": SOURCES["devin"],
                                        "model_id_catalog_url": DEVIN_MODEL_CATALOG,
                                        "source_unit": "USD per million tokens"},
                  "_source_cost": copy.deepcopy(model["cost"]),
                  "_devin_pricing": {"basis": "public_list_price", "variant": model["variant"],
                                     "excludes": ["subscription allowance", "promotions",
                                                  "enterprise discounts", "account-specific billing"]},
                  "_price_status": "computable"}
        for field, value in model["cost"].items():
            record[RATE_FIELDS[field]] = value / 1_000_000
        result[key] = record
    return len(devin["models"]) - replaced, replaced


# Exact ID/name mapping manually verified in Grok Build CLI's advertised catalog.
# The public pricing section supplies rates, not a public xAI API model ID.
def parse_grok(raw):
    text = raw.decode("utf-8")
    sections = re.findall(
        r"^## Grok 4\.7 Fast pricing \((?:Cursor and )?Grok Build only\)\s*\n(.*?)(?=^## |\Z)",
        text, re.M | re.S)
    if len(sections) != 1:
        raise ValueError("grok: unique official Fast pricing section not found")
    section = sections[0]
    if not re.search(r"not available on the public (?:xAI|Grok) API", section):
        raise ValueError("grok: Fast product availability changed")
    rows = [[cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in section.splitlines() if line.strip().startswith("|")]
    if (len(rows) != 4 or any(len(row) != 4 for row in rows)
            or rows[0] != ["Prompt tokens", "Input", "Cached input", "Output"]
            or not all(re.fullmatch(r":?-{3,}:?", c) for c in rows[1])):
        raise ValueError("grok: unrecognized Fast pricing table")
    labels = tuple(row[0].removeprefix("\\") for row in rows[2:])
    boundaries = {
        ("Below 200k", "Above 200k"): ("greater_than", "prompt exceeds 200k tokens"),
        ("< 200k", "≥ 200k"): ("greater_than_or_equal", "prompt reaches 200k tokens"),
    }
    boundary = boundaries.get(labels)
    if boundary is None or boundary[1] not in section:
        raise ValueError("grok: missing or ambiguous context pricing boundary")
    comparison, _ = boundary
    costs = {}
    for row, suffix in zip(rows[2:], ("", "_above_200k_tokens")):
        for field, cell in zip(("input", "cache_read", "output"), row[1:]):
            match = re.fullmatch(r"\$([0-9]+(?:\.[0-9]+)?) / 1M", cell)
            if match is None or not valid_rate(float(match.group(1))):
                raise ValueError(f"grok: invalid USD/million price {cell!r}")
            costs[field + suffix] = float(match.group(1))
    return {"models": {"grok-4.7-build-fast": {"name": "Grok 4.7 Build Fast", "cost": costs,
                                             "long_context_comparison": comparison}}}


def add_grok_records(result, grok):
    replaced = 0
    for model_id, model in sorted(grok["models"].items()):
        key = f"grok/{model_id}"
        replaced += key in result
        record = {"litellm_provider": "grok", "mode": "chat", "name": model["name"],
                  "_price_provenance": {"source": "grok", "source_key": model_id,
                                        "source_name": "Grok 4.7 Fast",
                                        "model_id_source": "Grok Build CLI advertised model catalog",
                                        "url": SOURCES["grok"],
                                        "source_unit": "USD per million tokens"},
                  "_source_cost": copy.deepcopy(model["cost"]),
                  "_grok_pricing": {"basis": "Grok Build public token list price",
                                    "public_xai_api_available": False,
                                    "variant": "fast",
                                    "long_context_threshold_input_tokens": 200000,
                                    "long_context_comparison": model["long_context_comparison"],
                                    "long_context_applies_to": "all request tokens",
                                    "excludes": ["subscription allowance", "free tier",
                                                 "account-specific billing"]},
                  "_price_status": "computable"}
        for field in ("input", "cache_read", "output"):
            for suffix in ("", "_above_200k_tokens"):
                record[RATE_FIELDS[field] + suffix] = model["cost"][field + suffix] / 1_000_000
        result[key] = record
    return len(grok["models"]) - replaced, replaced


def fetch(name, url):
    last_error = None
    for attempt in range(3):
        try:
            request = Request(url, headers={
                "User-Agent": "model-prices-sync/1.0 (+https://github.com/jiayuqi7813/model-prices)",
                # xAI's explicit .md endpoint returns 404 for Accept: text/markdown.
                "Accept": ("text/html" if name == "cursor" else "text/markdown"
                           if name == "devin" else "*/*" if name == "grok" else "application/json"),
            })
            with urlopen(request, timeout=60) as response:
                raw = response.read()
            if name == "devin":
                catalog_req = Request(DEVIN_MODEL_CATALOG, headers={
                    "User-Agent": "model-prices-sync/1.0 (+https://github.com/jiayuqi7813/model-prices)",
                    "Accept": "text/html",
                })
                with urlopen(catalog_req, timeout=60) as catalog_resp:
                    catalog_raw = catalog_resp.read()
                data = parse_devin(raw, catalog_raw)
            else:
                data = (parse_cursor(raw) if name == "cursor"
                        else parse_grok(raw) if name == "grok" else decode(raw))
            validate_source(name, data)
            return data, {"url": url, "fetched_at": timestamp(),
                          "sha256": hashlib.sha256(raw).hexdigest(),
                          "count": (len(data["models"]) if name in ("cursor", "devin", "grok") else len(data)
                                    if name == "litellm" else sum(
                                        len(provider["models"]) for provider in data.values())),
                          "status": "ok"}
        except Exception as error:
            last_error = error
            if attempt < 2:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"Required source {name} failed: {last_error}") from last_error


def validate_source(name, data):
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{name}: expected a nonempty object")
    if name == "litellm":
        if not all(isinstance(key, str) and isinstance(value, dict)
                   for key, value in data.items()):
            raise ValueError("litellm: expected model objects")
        if not any(computable(value) for key, value in data.items() if key != "sample_spec"):
            raise ValueError("litellm: no usable token prices")
    elif name in ("cursor", "devin", "grok"):
        if not data.get("models") or not all(
                valid_rate(row["cost"].get("input")) and valid_rate(row["cost"].get("output"))
                for row in data["models"].values()):
            raise ValueError(f"{name}: no usable official token prices")
        if name == "grok":
            if set(data["models"]) != {"grok-4.7-build-fast"} or not all(
                    valid_rate(row["cost"].get(field + suffix))
                    for row in data["models"].values()
                    for field in ("input", "cache_read", "output")
                    for suffix in ("", "_above_200k_tokens")):
                raise ValueError("grok: missing model or context prices")
    else:
        for provider_id, provider in data.items():
            if (not isinstance(provider_id, str) or not isinstance(provider, dict)
                    or not isinstance(provider.get("models"), dict)):
                raise ValueError("models.dev: expected provider objects with model maps")
            for model_id, model in provider["models"].items():
                if (not isinstance(model_id, str) or not isinstance(model, dict)
                        or not isinstance(model.get("cost", {}), dict)):
                    raise ValueError("models.dev: malformed model or cost object")
        if not any(p["models"] for p in data.values()):
            raise ValueError("models.dev: empty model catalog")


def build(litellm, modelsdev, source_meta, cursor, devin, grok):
    # LiteLLM keys and every upstream dimension remain intact. sample_spec is a
    # documentation example containing fake zero prices, never a real model.
    result = {}
    for key, original in litellm.items():
        if key in ("sample_spec", "_meta"):
            continue
        record = copy.deepcopy(original)
        record["_price_provenance"] = {"source": "litellm", "source_key": key}
        record["_price_status"] = "computable" if computable(record) else "unknown"
        result[key] = record
    added = 0
    skipped = 0
    for provider_id, provider in sorted(modelsdev.items()):
        for model_id, model in sorted(provider["models"].items()):
            # Always prepend the provider, even if the model ID contains '/'.
            # Example: openrouter/openai/gpt-5 is not openai/gpt-5.
            key = f"{provider_id}/{model_id}"
            if key in result:
                skipped += 1
                continue
            costs = model.get("cost", {})
            record = {"litellm_provider": provider_id,
                      "_price_provenance": {"source": "models.dev", "provider_id": provider_id,
                                            "source_key": model_id,
                                            "source_unit": "USD per million tokens"},
                      "_source_cost": copy.deepcopy(costs)}
            for source_field, target_field in RATE_FIELDS.items():
                # Missing/invalid prices stay absent, including partial records.
                if valid_rate(costs.get(source_field)):
                    record[target_field] = costs[source_field] / 1_000_000
            limits = model.get("limit", {})
            if isinstance(limits, dict):
                for field, target in (("context", "max_tokens"), ("input", "max_input_tokens"),
                                      ("output", "max_output_tokens")):
                    if type(limits.get(field)) is int and limits[field] >= 0:
                        record[target] = limits[field]
            record["_price_status"] = "computable" if computable(record) else "unknown"
            result[key] = record
            added += 1
    cursor_replaced = 0
    for model_id, model in sorted(cursor["models"].items()):
        key = f"cursor/{model_id}"
        if key in result:
            cursor_replaced += 1
        record = {"litellm_provider": "cursor", "mode": "chat", "name": model["name"],
                  "_price_provenance": {"source": "cursor", "source_key": model_id,
                                        "source_name": model["name"], "url": SOURCES["cursor"],
                                        "model_id_catalog_url": CURSOR_ID_CATALOG,
                                        "source_unit": "USD per million tokens"},
                  "_source_cost": copy.deepcopy(model["cost"]),
                  "_cursor_pricing": {"variant": model["variant"],
                                      "basis": "base list / additional usage estimate",
                                      "excludes": ["monthly subscription", "plan token surcharges",
                                                   "regional pricing", "conditional Max/Auto routing"]}}
        if model_id.startswith("composer-2.5"):
            record["_cursor_pricing"]["product_default_variant"] = "fast"
        fast_id = model_id + "-fast"
        if model_id == "grok-4.7-long":
            fast_id = "grok-4.7-fast-long"
        if fast_id in cursor["models"]:
            record["_cursor_pricing"]["fast_model_id"] = fast_id
        if model_id.startswith("grok-4.7"):
            record["_cursor_pricing"]["long_context_threshold_input_tokens"] = 256000
            record["_cursor_pricing"]["long_context_model_id"] = (
                "grok-4.7-fast-long" if "fast" in model_id else "grok-4.7-long")
            record["_cursor_pricing"]["applies_above_threshold"] = "long" in model_id
            if "long" in model_id:
                record["_cursor_pricing"]["short_context_model_id"] = (
                    "grok-4.7-fast" if "fast" in model_id else "grok-4.7")
        for field, value in model["cost"].items():
            record[RATE_FIELDS[field]] = value / 1_000_000
        record["_price_status"] = "computable"
        result[key] = record
    devin_added, devin_replaced = add_devin_records(result, devin)
    grok_added, grok_replaced = add_grok_records(result, grok)
    result["_meta"] = {"schema_version": 1, "generated_at": timestamp(),
                       "currency": "USD", "token_rate_unit": "USD per token",
                       "sources": source_meta,
                       "record_count": len(result), "modelsdev_added": added,
                       "modelsdev_existing_keys_skipped": skipped,
                       "devin_added": devin_added, "devin_replaced_aggregate_keys": devin_replaced,
                       "grok_added": grok_added, "grok_replaced_aggregate_keys": grok_replaced,
                       "cursor_added": len(cursor["models"]) - cursor_replaced,
                       "cursor_replaced_aggregate_keys": cursor_replaced,
                       "cursor_pricing_rows": cursor["pricing_rows"],
                       "cursor_unmapped_names": cursor["unmapped_names"]}
    validate_feed(result)
    return result


def validate_feed(data):
    if not isinstance(data, dict) or data.get("_meta", {}).get("schema_version") != 1:
        raise ValueError("Expected schema_version 1 feed")
    meta = data["_meta"]
    if type(meta["schema_version"]) is not int:
        raise ValueError("schema_version must be an integer")
    try:
        generated = datetime.fromisoformat(meta["generated_at"].replace("Z", "+00:00"))
        if generated.utcoffset() != timezone.utc.utcoffset(generated):
            raise ValueError("generated_at must be UTC")
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError("Invalid generated_at UTC timestamp") from error
    if set(meta.get("sources", {})) != set(SOURCES):
        raise ValueError("All required source metadata entries must be present")
    for name, details in meta["sources"].items():
        if (details.get("status") != "ok" or details.get("url") != SOURCES[name]
                or not isinstance(details.get("count"), int) or details["count"] <= 0
                or len(details.get("sha256", "")) != 64):
            raise ValueError(f"Invalid metadata for {name}")
    records = [(key, value) for key, value in data.items() if key != "_meta"]
    if not records or meta.get("record_count") != len(records):
        raise ValueError("Empty feed or record count mismatch")
    if data.get("grok/grok-4.7-build-fast", {}).get("_price_provenance", {}).get("source") != "grok":
        raise ValueError("Missing official Grok Build Fast record")
    usable = 0
    for key, record in records:
        if not isinstance(record, dict) or not record.get("_price_provenance"):
            raise ValueError(f"Missing record/provenance: {key}")
        expected = "computable" if computable(record) else "unknown"
        if record.get("_price_status") != expected:
            raise ValueError(f"Incorrect price status: {key}")
        if record["_price_provenance"].get("source") == "grok":
            for field in ("input_cost_per_token", "cache_read_input_token_cost", "output_cost_per_token"):
                if not all(valid_rate(record.get(field + suffix))
                           for suffix in ("", "_above_200k_tokens")):
                    raise ValueError(f"Missing Grok context price: {key}")
        usable += expected == "computable"
    if not usable:
        raise ValueError("Feed has no computable records")
    return usable


def atomic_write(path, data):
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--check", action="store_true", help="validate existing output without network or writes")
    args = parser.parse_args()
    try:
        if args.check:
            data = decode(args.output.read_bytes())
        else:
            data_by_source, meta = {}, {}
            # Nothing is written until all required sources fetch and validate.
            for name, url in SOURCES.items():
                data_by_source[name], meta[name] = fetch(name, url)
                print(f"Fetched {name}: {meta[name]['count']} source entries", flush=True)
            data = build(data_by_source["litellm"], data_by_source["models.dev"], meta,
                         data_by_source["cursor"], data_by_source["devin"], data_by_source["grok"])
            atomic_write(args.output, data)
        usable = validate_feed(data)
        print(f"Validated {len(data) - 1} records ({usable} computable): {args.output}")
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
