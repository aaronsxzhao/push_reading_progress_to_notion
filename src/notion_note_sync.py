"""Append-only, chapter-aware note reconciliation; never rewrite user blocks."""

import copy
from collections import Counter, defaultdict

HEADINGS = {"heading_1", "heading_2", "heading_3"}


def block_text(block):
    data = block.get(block.get("type"), {})
    return "".join(item.get("text", {}).get("content", item.get("plain_text", ""))
                   for item in data.get("rich_text", [])).strip()


def matching_text(block):
    # Notion strips these Unicode separators; do not change the stored source.
    return block_text(block).replace('\u2028', '').replace('\u2029', '').replace('\r\n', '\n')


def list_blocks(notion, parent_id):
    """Complete reads only: a failed/truncated read must not become an empty page."""
    result, cursor, seen = [], None, set()
    while True:
        args = {"block_id": parent_id, "page_size": 100}
        if cursor:
            args["start_cursor"] = cursor
        response = notion.blocks.children.list(**args)
        if not isinstance(response.get("results"), list):
            raise RuntimeError("Notion block response missing results")
        result.extend(response["results"])
        if not response.get("has_more"):
            return result
        cursor = response.get("next_cursor")
        if not cursor or cursor in seen:
            raise RuntimeError("Notion block pagination did not advance")
        seen.add(cursor)


def note_key(block, children=()):
    """Include role and full quote structure, not just short comment text."""
    kind = block.get("type")
    data = block.get(kind, {})
    role = data.get("icon", {}).get("emoji", "") if kind == "callout" else ""
    # Highlight style/color changes do not create a second copy of the same text.
    role = "thought" if role == "✍️" else "highlight" if kind == "callout" else role
    return kind, role, matching_text(block), tuple(note_key(child, child.get(child.get("type"), {}).get("children", ())) for child in children)


def api_payload(block):
    """Source IDs are planning metadata, not unsupported Notion API fields."""
    if isinstance(block, list):
        return [api_payload(item) for item in block]
    if isinstance(block, dict):
        return {key: api_payload(value) for key, value in block.items()
                if not key.startswith("_weread_")}
    return block


def prepare_blocks(blocks, grandchild, quote_factory):
    result = copy.deepcopy(blocks)
    for index, quote in (grandchild or {}).items():
        if index >= len(result) or result[index].get("type") != "callout":
            raise ValueError("Invalid thought/quote association")
        text = block_text(quote)
        result[index]["callout"]["children"] = [quote_factory(text[pos:pos + 2000])
                                                 for pos in range(0, len(text), 2000)]
    return result


def plan_insertions(notion, page_id, incoming):
    """Return (anchor ID, blocks) batches after fully reading relevant content.

    Legacy blocks have no source IDs. Match their complete content one-for-one
    across legacy sections, preserving multiplicity of distinct source records. Never
    attach another quote to a matching short phrase, or delete/edit old blocks.
    """
    existing = list_blocks(notion, page_id)
    wanted_text = {matching_text(b) for b in incoming if b.get("type") == "callout"}
    counts = Counter()
    regions = defaultdict(list)
    context = ""
    region = {"after": None, "notes": 0, "keys": set()}
    regions[context].append(region)
    for block in existing:
        kind = block.get("type")
        if kind in HEADINGS:
            context = block_text(block)
            region = {"after": block["id"], "notes": 0, "keys": set()}
            regions[context].append(region)
            continue
        region["after"] = block["id"]
        if kind == "callout" and matching_text(block) in wanted_text:
            children = list_blocks(notion, block["id"]) if block.get("has_children") else []
            counts[note_key(block, children)] += 1
            region["keys"].add(note_key(block, children))
        if kind != "table_of_contents":
            region["notes"] += 1

    # Group source notes by chapter. Empty headings are never written.
    groups, current = [], {"title": "", "heading": None, "notes": [], "keys": set()}
    groups.append(current)
    toc = None
    seen_source = set()
    for block in incoming:
        kind = block.get("type")
        if kind == "table_of_contents":
            toc = block
            continue
        if kind in HEADINGS:
            current = {"title": block_text(block), "heading": block, "notes": [], "keys": set()}
            groups.append(current)
            continue
        children = block.get(kind, {}).get("children", [])
        key = note_key(block, children)
        current["keys"].add(key)
        source_id = block.get("_weread_source_id")
        if source_id:
            if source_id in seen_source:
                continue
            seen_source.add(source_id)
        if counts[key]:
            counts[key] -= 1
        else:
            current["notes"].append(block)

    batches = []
    toc_exists = any(b.get("type") == "table_of_contents" for b in existing)
    new_sections = []
    anchored = {}
    for group in groups:
        if not group["notes"]:
            continue
        candidates = regions.get(group["title"], [])
        # Repeated chapter titles can be legitimate. Use existing source notes to
        # locate the section; never choose the first of several ambiguous ones.
        scores = [len(r["keys"] & group["keys"]) for r in candidates]
        best = max(scores, default=0)
        matches = [r for r, score in zip(candidates, scores) if score == best] if best else []
        populated = [r for r in candidates if r["notes"]]
        target = matches[0] if len(matches) == 1 else None
        if target is None and len(populated) == 1:
            target = populated[0]
        if target is None and len(candidates) == 1:
            target = candidates[0]
        if target and target["after"]:
            anchored.setdefault(target["after"], []).extend(group["notes"])
        else:
            if toc and not toc_exists:
                new_sections.append(toc)
                toc_exists = True
            if group["heading"]:
                new_sections.append(group["heading"])
            new_sections.extend(group["notes"])
    batches.extend(anchored.items())
    if new_sections:
        batches.append((None, new_sections))
    return batches, len(existing)
