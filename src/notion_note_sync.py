"""Append-only, chapter-aware note reconciliation; never rewrite user blocks."""

import copy
import json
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
    result, cursor, seen, ids = [], None, set(), set()
    while True:
        args = {"block_id": parent_id, "page_size": 100}
        if cursor:
            args["start_cursor"] = cursor
        response = notion.blocks.children.list(**args)
        if not isinstance(response.get("results"), list) or type(response.get("has_more")) is not bool:
            raise RuntimeError("Notion block response missing pagination data")
        for block in response["results"]:
            if not block.get("id") or block["id"] in ids:
                raise RuntimeError("Notion block response contains a repeated or missing ID")
            ids.add(block["id"])
            result.append(block)
        if not response.get("has_more"):
            return result
        cursor = response.get("next_cursor")
        if not cursor or cursor in seen:
            raise RuntimeError("Notion block pagination did not advance")
        seen.add(cursor)


def note_prefix(block):
    """Candidate match without fetching nested quotes."""
    kind = block.get("type")
    data = block.get(kind, {})
    role = data.get("icon", {}).get("emoji", "") if kind == "callout" else ""
    # Highlight style/color changes do not create a second copy of the same text.
    role = "thought" if role == "✍️" else "highlight" if kind == "callout" else role
    return kind, role, matching_text(block)


def note_key(block, children=()):
    """Include role and full quote structure, not just short comment text."""
    return (*note_prefix(block), tuple(note_key(child, child.get(child.get("type"), {}).get("children", ()))
                                       for child in children))


def _read_inserted_blocks(notion, page_id, before_ids, offset, batch):
    """Prove exactly one contiguous insertion without counting pre-existing notes."""
    current = list_blocks(notion, page_id)
    end = offset + len(batch)
    ids = [block["id"] for block in current]
    if len(ids) != len(before_ids) + len(batch) or ids[:offset] + ids[end:] != before_ids:
        return None
    inserted = current[offset:end]
    for actual, expected in zip(inserted, batch):
        quotes = expected[expected["type"]].get("children", [])
        if actual.get("has_children") != bool(quotes):
            return None
        children = list_blocks(notion, actual["id"]) if quotes else []
        if any(child.get("has_children") for child in children):
            return None
        if note_key(actual, children) != note_key(expected, quotes):
            return None
    return inserted


def _matches_append(rows, batch, before_ids):
    """Notion returns top-level blocks. Check the metadata available without extra reads."""
    if not isinstance(rows, list) or len(rows) != len(batch):
        return False
    seen = set(before_ids)
    for row, expected in zip(rows, batch):
        block_id = row.get("id") if isinstance(row, dict) else None
        if not isinstance(block_id, str) or not block_id or block_id in seen:
            return False
        seen.add(block_id)
        if (row.get("has_children") != bool(expected[expected["type"]].get("children"))
                or note_prefix(row) != note_prefix(expected)):
            return False
    return True


def confirm_append(notion, page_id, before_ids, offset, batch, response):
    """Use the normal acknowledgement when possible. Never replay a doubtful write."""
    rows = response.get("results") if isinstance(response, dict) else None
    if _matches_append(rows, batch, before_ids) and not response.get("has_more"):
        return rows

    # An insert before a later chapter can return extra rows. Only a complete
    # read can identify the new IDs and the anchor for the next batch.
    count = len(rows) if isinstance(rows, list) else "unknown"
    try:
        inserted = _read_inserted_blocks(notion, page_id, before_ids, offset, batch)
    except Exception as exc:
        # Exception messages and response bodies may contain private note text.
        raise RuntimeError(f"Notion append readback failed ({type(exc).__name__})") from None
    if inserted is None:
        raise RuntimeError(f"Notion append unverified ({count}/{len(batch)} results), stopping without resending")
    print(f"[NOTION] Verified {len(inserted)} inserted blocks by readback ({count}/{len(batch)} results)")
    return inserted


def api_payload(block):
    """Source IDs are planning metadata, not unsupported Notion API fields."""
    if isinstance(block, list):
        return [api_payload(item) for item in block]
    if isinstance(block, dict):
        return {key: api_payload(value) for key, value in block.items()
                if not key.startswith("_weread_")}
    return block


def append_batches(blocks):
    """Honor both Notion's child-array and request-body limits."""
    batch, size, total = [], 0, 0
    for block in blocks:
        length = len(json.dumps(block, ensure_ascii=True, separators=(",", ":"))) + 1
        children = block.get(block["type"], {}).get("children", [])
        count = 1 + len(children)
        if length > 450_000 or len(children) > 100:
            raise ValueError("One Notion note exceeds the safe request limit; existing notes retained")
        if len(batch) == 100 or size + length > 450_000 or total + count > 950:
            yield batch
            batch, size, total = [], 0, 0
        batch.append(block)
        size += length
        total += count
    if batch:
        yield batch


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
    """Return (anchor ID, blocks) batches and the ordered IDs before any writes.

    Legacy blocks have no source IDs. Match their complete content one-for-one
    across legacy sections, preserving multiplicity of distinct source records. Never
    attach another quote to a matching short phrase, or delete/edit old blocks.
    """
    existing = list_blocks(notion, page_id)
    wanted = {note_prefix(b) for b in incoming if b.get("type") == "callout"}
    wanted_nested = {note_prefix(b) for b in incoming if b.get("callout", {}).get("children")}
    counts, by_chapter = Counter(), Counter()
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
        if kind == "callout":
            prefix = note_prefix(block)
            nested = block.get("has_children")
            if prefix in wanted and (not nested or prefix in wanted_nested):
                children = list_blocks(notion, block["id"]) if nested else []
                key = note_key(block, children)
                counts[key] += 1
                by_chapter[(context, key)] += 1
                region["keys"].add(key)
        if kind != "table_of_contents":
            region["notes"] += 1

    # Group source notes by chapter. Empty headings are never written.
    groups, current = [], {"title": "", "heading": None, "notes": [], "keys": set()}
    groups.append(current)
    toc = None
    seen_source, source_counts = set(), Counter()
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
        source_counts[key] += 1
        current["notes"].append((key, block))

    # Assign all chapter matches before using the legacy cross-chapter fallback.
    # The fallback is only safe for one unambiguous occurrence of a source note.
    for group in groups:
        unmatched = []
        for key, block in group["notes"]:
            chapter_key = group["title"], key
            if by_chapter[chapter_key]:
                by_chapter[chapter_key] -= 1
                counts[key] -= 1
            else:
                unmatched.append((key, block))
        group["notes"] = unmatched
    for group in groups:
        additions = []
        for key, block in group["notes"]:
            if source_counts[key] == counts[key] == 1:
                counts[key] -= 1
            else:
                additions.append(block)
        group["notes"] = additions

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
    return batches, [block["id"] for block in existing]
