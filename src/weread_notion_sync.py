#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
WeRead (Obsidian markdown) -> Notion Books & Media auto-sync
- Watches an Obsidian folder for changes (no daily manual run)
- Upserts books into a Notion database
- Updates reading progress + timestamps + status

Secrets/config are loaded from environment variables (recommend using .env + launchd env).

Required env vars:
  NOTION_TOKEN
  NOTION_DATABASE_ID
  WEREAD_ROOT

Optional env vars (property names):
  NOTION_TITLE_PROP (default: Name)
  PROP_AUTHOR, PROP_STATUS, PROP_CURRENT_PAGE, PROP_TOTAL_PAGE, PROP_DATE_FINISHED
  PROP_SOURCE, PROP_STARTED_AT, PROP_LAST_READ_AT

Optional env vars (status values):
  STATUS_TBR, STATUS_READING, STATUS_READ

Optional env vars:
  SOURCE_WEREAD (default: WeRead)
"""

import os
import re
import time
from pathlib import Path
from datetime import datetime
from typing import Optional, Dict, Any, Tuple, List

import yaml
from weread_identity import (
    author_key, book_id_string, is_store_book, public_cover_book_id, publisher_cover_key,
)
from notion_client import Client
from dateutil import parser as dtparser
from dateutil.tz import gettz
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# -------------------------
# Config - imported from shared module
# -------------------------

from config import (
    env,
    PROP_TITLE,
    PROP_AUTHOR,
    PROP_STATUS,
    PROP_CURRENT_PAGE,
    PROP_TOTAL_PAGE,
    PROP_DATE_FINISHED,
    PROP_SOURCE,
    PROP_STARTED_AT,
    PROP_LAST_READ_AT,
    PROP_COVER_IMAGE,
    PROP_GENRE,
    PROP_YEAR_STARTED,
    PROP_RATING,
    PROP_REVIEW,
    STATUS_TBR,
    STATUS_READING,
    STATUS_READ,
    SOURCE_WEREAD,
    OFFICIAL_START,
    OBSERVED_START,
)

NOTION_TOKEN = env("NOTION_TOKEN")
NOTION_DATABASE_ID = env("NOTION_DATABASE_ID")
WEREAD_ROOT = Path(env("WEREAD_ROOT", os.path.expanduser("~/Obsidian/WeRead"))).expanduser()

DEBOUNCE_SECONDS = 1.0

CANDIDATE_FILES = ["metadata.md", "highlights.md", "notes.md", "README.md"]

DATE_PATTERNS = [
    r"\b(\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)\b",
    r"\b(\d{4}\.\d{1,2}\.\d{1,2})\b",
]

PROGRESS_PATTERNS = [
    r"\b(\d{1,5})\s*/\s*(\d{1,5})\b",  # 172/318
    r"(?:当前进度|进度|阅读进度)[:：]?\s*(\d{1,5})\s*/\s*(\d{1,5})",
    r"\b(\d{1,3}(?:\.\d+)?)\s*%\b",   # 54.1%
]

FINISHED_HINT_PATTERNS = [
    r"(?:已读完|读完了|完成阅读|阅读完成|Finished)\b",
]


# -------------------------
# Markdown parsing
# -------------------------

def _read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return p.read_text(encoding="utf-8", errors="ignore")

def _parse_frontmatter(text: str) -> Dict[str, Any]:
    """
    Extract YAML frontmatter between --- blocks if present.
    """
    if not text.startswith("---"):
        return {}
    try:
        parts = text.split("---", 2)
        if len(parts) < 3:
            return {}
        fm = parts[1]
        data = yaml.safe_load(fm) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _extract_title_author(text: str) -> Tuple[Optional[str], Optional[str]]:
    fm = _parse_frontmatter(text)
    title = None
    author = None

    if fm:
        title = fm.get("title") or fm.get("name")
        author = fm.get("author")

    if not title:
        m = re.search(r"(?m)^\s*#\s+(.+?)\s*$", text)
        title = m.group(1).strip() if m else None

    if not author:
        m = re.search(r"(?im)^\s*author\s*[:：]\s*(.+?)\s*$", text)
        author = m.group(1).strip() if m else None

    if not author:
        m = re.search(r"(?im)^\s*作者\s*[:：]\s*(.+?)\s*$", text)
        author = m.group(1).strip() if m else None

    return title, author

def _extract_progress(text: str) -> Tuple[Optional[int], Optional[int], Optional[float]]:
    # fraction current/total
    for pat in PROGRESS_PATTERNS:
        for m in re.finditer(pat, text, flags=re.IGNORECASE):
            if m.lastindex == 2:
                try:
                    c = int(m.group(1))
                    t = int(m.group(2))
                    if 0 <= c <= 200000 and 1 <= t <= 200000:
                        return c, t, None
                except Exception:
                    pass

    # percent only
    m = re.search(PROGRESS_PATTERNS[-1], text)
    if m:
        try:
            p = float(m.group(1))
            if 0.0 <= p <= 100.0:
                return None, None, p
        except Exception:
            pass

    return None, None, None

def _extract_dates(text: str) -> List[datetime]:
    out: List[datetime] = []
    for pat in DATE_PATTERNS:
        for m in re.finditer(pat, text):
            try:
                out.append(dtparser.parse(m.group(1)))
            except Exception:
                pass
    return out

def _looks_finished(text: str) -> bool:
    return any(re.search(p, text, flags=re.IGNORECASE) for p in FINISHED_HINT_PATTERNS)


# -------------------------
# Notion helpers
# -------------------------

def get_db_properties(notion: Client, database_id: str) -> Dict[str, Any]:
    db = notion.databases.retrieve(database_id=database_id)
    return db["properties"]

def prop_exists(db_props: Dict[str, Any], name: str) -> bool:
    return name in db_props

def preserve_completion(db_props: Dict[str, Any], fields: Dict[str, Any], existing_props=None) -> Dict[str, Any]:
    """Completion is permanent even when a later reading position moves back."""
    existing_props = existing_props or {}
    old_status_prop = existing_props.get(PROP_STATUS, {})
    old_status = old_status_prop.get("status") or old_status_prop.get("select") or {}
    old_finished = existing_props.get(PROP_DATE_FINISHED, {}).get("date") or {}
    progress_name = env("PROP_PROGRESS", "Reading Progress")
    old_percent = existing_props.get(progress_name, {}).get("number")
    full_progress = 1 if db_props.get(progress_name, {}).get("number", {}).get("format") == "percent" else 100
    completed = (
        str(fields.get("status", "")).casefold() == STATUS_READ.casefold()
        or bool(fields.get("date_finished")) or fields.get("percent") == 100
        or str(old_status.get("name", "")).casefold() == STATUS_READ.casefold()
        or bool(old_finished.get("start"))
        or (type(old_percent) in (int, float) and old_percent == full_progress)
    )
    if not completed:
        return fields
    result = {**fields, "status": STATUS_READ, "percent": 100}
    total = fields.get("total_page")
    if total is None:
        total = existing_props.get(PROP_TOTAL_PAGE, {}).get("number")
    result["current_page"] = total if type(total) in (int, float) and total > 0 else None
    # Official dates are authoritative; missing source dates never erase history.
    if old_finished.get("start") and fields.get("data_source") != "weread_official_gateway":
        result["date_finished"] = None
    return result

def build_reading_detail_props(db_props: Dict[str, Any], fields: Dict[str, Any]) -> Dict[str, Any]:
    props = {}
    if fields.get("current_chapter") is not None and db_props.get("Current Chapter", {}).get("type") == "rich_text":
        # Notion rich-text items have a 2,000-character limit.
        title = fields["current_chapter"]
        props["Current Chapter"] = {"rich_text": [{"text": {"content": title[i:i + 2000]}}
                                                     for i in range(0, min(len(title), 10000), 2000)]}
    if fields.get("total_words") is not None and db_props.get("Total Words", {}).get("type") == "number":
        props["Total Words"] = {"number": fields["total_words"]}
    return props

def build_props(db_props: Dict[str, Any], fields: Dict[str, Any]) -> Dict[str, Any]:
    fields = preserve_completion(db_props, fields)
    props: Dict[str, Any] = build_reading_detail_props(db_props, fields)

    if fields.get("title"):
        # Find the title property (there's exactly one in every Notion database)
        title_prop_name = get_title_property_name(db_props)
        if title_prop_name in db_props:
            props[title_prop_name] = {"title": [{"text": {"content": fields["title"]}}]}
        else:
            available_props = ", ".join(list(db_props.keys())[:10])
            raise ValueError(f"No title property found. Available: {available_props}...")

    if fields.get("author") is not None and fields.get("author") != "" and prop_exists(db_props, PROP_AUTHOR):
        props[PROP_AUTHOR] = {"rich_text": [{"text": {"content": fields["author"]}}]}

    if fields.get("status") and prop_exists(db_props, PROP_STATUS):
        status_prop = db_props[PROP_STATUS]
        prop_type = status_prop.get("type")
        
        # Handle both "select" and "status" property types
        if prop_type in ["select", "status"]:
            # Get available options (same structure for both types)
            options_key = "select" if prop_type == "select" else "status"
            options = status_prop.get(options_key, {}).get("options", [])
            option_names = [opt.get("name") for opt in options]
            
            # Check if the status value matches an option
            status_value = fields["status"]
            if status_value not in option_names:
                # Try case-insensitive match
                status_lower = status_value.lower()
                matched = None
                for opt_name in option_names:
                    if opt_name.lower() == status_lower:
                        matched = opt_name
                        break
                
                if matched:
                    # Use the correct property type format
                    if prop_type == "status":
                        props[PROP_STATUS] = {"status": {"name": matched}}
                    else:
                        props[PROP_STATUS] = {"select": {"name": matched}}
                else:
                    print(f"[WARNING] Status '{status_value}' not found in Notion options.")
                    print(f"[WARNING] Available options: {', '.join(option_names)}")
                    print(f"[WARNING] Skipping status update for this book.")
                    # Don't set status if it doesn't match
            else:
                # Use the correct property type format
                if prop_type == "status":
                    props[PROP_STATUS] = {"status": {"name": status_value}}
                else:
                    props[PROP_STATUS] = {"select": {"name": status_value}}

    progress_name = env("PROP_PROGRESS", "Reading Progress")
    progress_prop = db_props.get(progress_name, {})
    if fields.get("percent") is not None and progress_prop.get("type") == "number":
        percent = float(fields["percent"])
        if progress_prop.get("number", {}).get("format") == "percent":
            percent /= 100
        props[progress_name] = {"number": percent}

    if fields.get("current_page") is not None and prop_exists(db_props, PROP_CURRENT_PAGE):
        props[PROP_CURRENT_PAGE] = {"number": int(fields["current_page"])}

    if fields.get("total_page") is not None and prop_exists(db_props, PROP_TOTAL_PAGE):
        props[PROP_TOTAL_PAGE] = {"number": int(fields["total_page"])}

    if fields.get("started_at") and prop_exists(db_props, PROP_STARTED_AT):
        # Handle both datetime and date objects - use same format as date_finished
        started_at = fields["started_at"]
        if hasattr(started_at, 'date'):
            date_str = started_at.date().isoformat()
        elif hasattr(started_at, 'isoformat'):
            date_str = started_at.isoformat()
        else:
            date_str = str(started_at)
        props[PROP_STARTED_AT] = {"date": {"start": date_str}}
        if fields.get("start_date_source") and db_props.get("Start Date Source", {}).get("type") == "rich_text":
            props["Start Date Source"] = {"rich_text": [{"text": {"content": fields["start_date_source"]}}]}

    if fields.get("last_read_at") and prop_exists(db_props, PROP_LAST_READ_AT):
        # Convert to local timezone if needed, then format as date (same as date_finished)
        last_read_at = fields["last_read_at"]
        if hasattr(last_read_at, 'astimezone'):
            # Convert to local timezone if it has timezone info
            import dateutil.tz
            if last_read_at.tzinfo is not None:
                last_read_at = last_read_at.astimezone(dateutil.tz.gettz("Asia/Shanghai"))
        if hasattr(last_read_at, 'date'):
            date_str = last_read_at.date().isoformat()
        elif hasattr(last_read_at, 'isoformat'):
            date_str = last_read_at.isoformat()
        else:
            date_str = str(last_read_at)
        props[PROP_LAST_READ_AT] = {"date": {"start": date_str}}

    if fields.get("date_finished") and prop_exists(db_props, PROP_DATE_FINISHED):
        # Handle both datetime and date objects
        date_finished = fields["date_finished"]
        if hasattr(date_finished, 'date'):
            date_str = date_finished.date().isoformat()
        elif hasattr(date_finished, 'isoformat'):
            date_str = date_finished.isoformat()
        else:
            date_str = str(date_finished)
        props[PROP_DATE_FINISHED] = {"date": {"start": date_str}}

    if fields.get("source") and prop_exists(db_props, PROP_SOURCE):
        props[PROP_SOURCE] = {"multi_select": [{"name": fields["source"]}]}

    if fields.get("cover_image") and prop_exists(db_props, PROP_COVER_IMAGE):
        # Cover image as URL (files property) or rich_text
        prop_type = db_props[PROP_COVER_IMAGE].get("type")
        if prop_type == "files":
            props[PROP_COVER_IMAGE] = {"files": [{"type": "external", "name": "Cover", "external": {"url": fields["cover_image"]}}]}
        elif prop_type == "url":
            props[PROP_COVER_IMAGE] = {"url": fields["cover_image"]}
        elif prop_type == "rich_text":
            props[PROP_COVER_IMAGE] = {"rich_text": [{"text": {"content": fields["cover_image"]}}]}

    if fields.get("genre") and prop_exists(db_props, PROP_GENRE):
        prop_type = db_props[PROP_GENRE].get("type")
        genres = fields["genre"] if isinstance(fields["genre"], list) else [fields["genre"]]
        if prop_type == "select":
            props[PROP_GENRE] = {"select": {"name": genres[0]}}
        elif prop_type == "multi_select":
            props[PROP_GENRE] = {"multi_select": [{"name": g} for g in genres]}
        elif prop_type == "rich_text":
            props[PROP_GENRE] = {"rich_text": [{"text": {"content": ", ".join(genres)}}]}

    if fields.get("year_started") is not None and prop_exists(db_props, PROP_YEAR_STARTED):
        prop_type = db_props[PROP_YEAR_STARTED].get("type")
        year_value = str(int(fields["year_started"]))  # Convert to string for multi-select
        
        if prop_type == "multi_select":
            # Multi-select expects a list of objects with "name" field
            props[PROP_YEAR_STARTED] = {"multi_select": [{"name": year_value}]}
        elif prop_type == "select":
            # Single select
            props[PROP_YEAR_STARTED] = {"select": {"name": year_value}}
        elif prop_type == "number":
            props[PROP_YEAR_STARTED] = {"number": int(fields["year_started"])}
        elif prop_type == "rich_text":
            props[PROP_YEAR_STARTED] = {"rich_text": [{"text": {"content": year_value}}]}
        else:
            print(f"[WARNING] Property '{PROP_YEAR_STARTED}' is of type '{prop_type}', which is not supported. Skipping.")

    if fields.get("rating") is not None and prop_exists(db_props, PROP_RATING):
        prop_type = db_props[PROP_RATING].get("type")
        if prop_type == "number":
            props[PROP_RATING] = {"number": float(fields["rating"])}
        elif prop_type == "select":
            # Convert rating to select option (e.g., "5", "4.5", etc.)
            rating_str = str(round(float(fields["rating"]) * 2) / 2)  # Round to 0.5
            props[PROP_RATING] = {"select": {"name": rating_str}}
        elif prop_type == "rich_text":
            props[PROP_RATING] = {"rich_text": [{"text": {"content": str(fields["rating"])}}]}

    return props

def start_date_changes(db_props, fields, page):
    """Resolve the saved day, year and provenance together, without touching page content."""
    date_prop = page.get("properties", {}).get(PROP_STARTED_AT, {}).get("date") or {}
    old_source = _page_text(page, "Start Date Source")
    raw = date_prop.get("start")
    if (old_source not in ("", OFFICIAL_START, OBSERVED_START)
            or date_prop.get("end") or (raw and "T" in raw)):
        # Custom provenance, ranges and timestamps may contain manual data.
        return {}
    existing = dtparser.parse(raw).date() if raw else None
    incoming = fields["started_at"]
    day = incoming.date() if hasattr(incoming, "date") else dtparser.parse(str(incoming)).date()
    source = fields.get("start_date_source")
    if existing and source != OFFICIAL_START:
        if old_source == OFFICIAL_START or (source == OBSERVED_START and not old_source):
            day = existing
        else:
            day = min(existing, day)

    props = build_props(db_props, {"year_started": day.year})
    if existing != day:
        props[PROP_STARTED_AT] = {"date": {"start": day.isoformat()}}
    if (source and (existing != day or (source == OFFICIAL_START and old_source != source))
            and db_props.get("Start Date Source", {}).get("type") == "rich_text"):
        props["Start Date Source"] = {"rich_text": [{"text": {"content": source}}]}
    return props


def build_update_props(notion: Client, page_id: str, db_props: Dict[str, Any], fields: Dict[str, Any], *, existing_page=None) -> Dict[str, Any]:
    """Update reading fields, preferring explicit official dates over local history."""
    # Read before constructing any update; failure must never downgrade a book.
    if fields.get("source") == SOURCE_WEREAD or PROP_STATUS in db_props or PROP_DATE_FINISHED in db_props:
        if existing_page is None:
            existing_page = notion.pages.retrieve(page_id=page_id)
        if fields.get("source") == SOURCE_WEREAD and (
                not is_weread_page(existing_page) or existing_page.get("archived") or existing_page.get("in_trash")):
            raise ValueError(f"Refusing WeRead update to page {page_id}: Source is not exclusively WeRead")
        if fields.get("source") == SOURCE_WEREAD and fields.get("book_id"):
            known_id = weread_cover_book_id(existing_page)
            if known_id and known_id != str(fields["book_id"]):
                raise ValueError("WeRead Book ID changed before write; refusing update")
        fields = preserve_completion(db_props, fields, existing_page.get("properties", {}))
    else:
        fields = preserve_completion(db_props, fields)
    props: Dict[str, Any] = build_reading_detail_props(db_props, fields)

    if fields.get("status") and prop_exists(db_props, PROP_STATUS):
        status_prop = db_props[PROP_STATUS]
        prop_type = status_prop.get("type")
        
        # Handle both "select" and "status" property types
        if prop_type in ["select", "status"]:
            options_key = "select" if prop_type == "select" else "status"
            options = status_prop.get(options_key, {}).get("options", [])
            option_names = [opt.get("name") for opt in options]
            
            status_value = fields["status"]
            if status_value not in option_names:
                # Try case-insensitive match
                status_lower = status_value.lower()
                matched = None
                for opt_name in option_names:
                    if opt_name.lower() == status_lower:
                        matched = opt_name
                        break
                
                if matched:
                    if prop_type == "status":
                        props[PROP_STATUS] = {"status": {"name": matched}}
                    else:
                        props[PROP_STATUS] = {"select": {"name": matched}}
            else:
                if prop_type == "status":
                    props[PROP_STATUS] = {"status": {"name": status_value}}
                else:
                    props[PROP_STATUS] = {"select": {"name": status_value}}

    progress_name = env("PROP_PROGRESS", "Reading Progress")
    progress_prop = db_props.get(progress_name, {})
    if fields.get("percent") is not None and progress_prop.get("type") == "number":
        percent = float(fields["percent"])
        if progress_prop.get("number", {}).get("format") == "percent":
            percent /= 100
        props[progress_name] = {"number": percent}

    if fields.get("current_page") is not None and prop_exists(db_props, PROP_CURRENT_PAGE):
        props[PROP_CURRENT_PAGE] = {"number": int(fields["current_page"])}

    if fields.get("last_read_at") and prop_exists(db_props, PROP_LAST_READ_AT):
        # Convert to local timezone if needed, then format as date (same as date_finished)
        last_read_at = fields["last_read_at"]
        if hasattr(last_read_at, 'astimezone'):
            # Convert to local timezone if it has timezone info
            import dateutil.tz
            if last_read_at.tzinfo is not None:
                last_read_at = last_read_at.astimezone(dateutil.tz.gettz("Asia/Shanghai"))
        if hasattr(last_read_at, 'date'):
            date_str = last_read_at.date().isoformat()
        elif hasattr(last_read_at, 'isoformat'):
            date_str = last_read_at.isoformat()
        else:
            date_str = str(last_read_at)
        props[PROP_LAST_READ_AT] = {"date": {"start": date_str}}

    if fields.get("date_finished") and prop_exists(db_props, PROP_DATE_FINISHED):
        # Handle both datetime and date objects
        date_finished = fields["date_finished"]
        if hasattr(date_finished, 'astimezone'):
            # Convert to local timezone if it has timezone info
            import dateutil.tz
            if date_finished.tzinfo is not None:
                date_finished = date_finished.astimezone(dateutil.tz.gettz("Asia/Shanghai"))
        if hasattr(date_finished, 'date'):
            date_str = date_finished.date().isoformat()
        elif hasattr(date_finished, 'isoformat'):
            date_str = date_finished.isoformat()
        else:
            date_str = str(date_finished)
        props[PROP_DATE_FINISHED] = {"date": {"start": date_str}}

    # Explicit official dates win; estimates retain the earliest observed date.
    if fields.get("started_at") and prop_exists(db_props, PROP_STARTED_AT):
        # A failed read must stop the update, not overwrite an unknown existing date.
        if existing_page is None:
            existing_page = notion.pages.retrieve(page_id=page_id)
        props.update(start_date_changes(db_props, fields, existing_page))

    # Update total_page if available
    if fields.get("total_page") is not None and prop_exists(db_props, PROP_TOTAL_PAGE):
        props[PROP_TOTAL_PAGE] = {"number": int(fields["total_page"])}

    # Fill in cover if missing
    if fields.get("cover_image") and prop_exists(db_props, PROP_COVER_IMAGE):
        try:
            existing_page = notion.pages.retrieve(page_id=page_id) if existing_page is None else existing_page
            existing_cover = existing_page.get("properties", {}).get(PROP_COVER_IMAGE, {})
            has_cover = bool(existing_cover.get("files"))
            if not has_cover:
                prop_type = db_props[PROP_COVER_IMAGE].get("type")
                if prop_type == "files":
                    props[PROP_COVER_IMAGE] = {"files": [{"type": "external", "name": "Cover", "external": {"url": fields["cover_image"]}}]}
                elif prop_type == "url":
                    props[PROP_COVER_IMAGE] = {"url": fields["cover_image"]}
        except Exception:
            pass

    # Repair missing source metadata, preserving the user's existing choices.
    for name, field in ((PROP_AUTHOR, "author"), (PROP_GENRE, "genre")):
        kind = db_props.get(name, {}).get("type")
        if fields.get(field) and kind in ("rich_text", "multi_select", "select"):
            if existing_page is None:
                existing_page = notion.pages.retrieve(page_id=page_id)
            existing_value = existing_page.get("properties", {}).get(name, {}).get(kind)
            if not existing_value:
                props.update(build_props(db_props, {field: fields[field]}))

    return props

def append_review(notion: Client, page_id: str, db_props: Dict[str, Any], review_text: str) -> None:
    """Append review text to the Review property"""
    if not review_text or not prop_exists(db_props, PROP_REVIEW):
        return
    
    try:
        # Get current page to read existing review
        page = notion.pages.retrieve(page_id=page_id)
        existing_review = ""
        
        prop_type = db_props[PROP_REVIEW].get("type")
        if prop_type == "rich_text":
            # Get existing rich_text content
            if PROP_REVIEW in page.get("properties", {}):
                rich_text_array = page["properties"][PROP_REVIEW].get("rich_text", [])
                existing_review = "".join([rt.get("plain_text", "") for rt in rich_text_array])
        
        # Append new review (add separator if existing review exists)
        if existing_review:
            new_review = f"{existing_review}\n\n{review_text}"
        else:
            new_review = review_text
        
        # Update the review property
        notion.pages.update(
            page_id=page_id,
            properties={
                PROP_REVIEW: {"rich_text": [{"text": {"content": new_review}}]}
            }
        )
        print(f"[INFO] Appended review to page {page_id}")
    except Exception as e:
        print(f"[WARNING] Failed to append review: {e}")

def get_title_property_name(db_props: Dict[str, Any]) -> str:
    """Find the title property name in the database (the one with type 'title')"""
    # First try the configured PROP_TITLE
    if PROP_TITLE in db_props and db_props[PROP_TITLE].get("type") == "title":
        return PROP_TITLE
    
    # Search for the title property (there's always exactly one with type 'title')
    for prop_name, prop_config in db_props.items():
        if prop_config.get("type") == "title":
            if prop_name != PROP_TITLE:
                print(f"[INFO] Found title property: '{prop_name}' (configured: '{PROP_TITLE}')")
            return prop_name
    
    # Fallback to configured value
    return PROP_TITLE

def find_page_by_title(notion: Client, database_id: str, title: str, db_props: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    # Get the correct title property name
    title_prop = get_title_property_name(db_props) if db_props else PROP_TITLE
    
    res = notion.databases.query(
        database_id=database_id,
        filter={"property": title_prop, "title": {"equals": title}},
        page_size=10
    )
    results = res.get("results", [])
    return results[0] if results else None

def find_page_by_title_and_author(notion: Client, database_id: str, db_props: Dict[str, Any], title: str, author: str) -> Optional[Dict[str, Any]]:
    """Find a page by matching both title AND author"""
    if not title:
        return None
    
    # Get the correct title property name
    title_prop = get_title_property_name(db_props)
    
    # Build filter: title matches AND author matches
    filters = {
        "and": [
            {"property": title_prop, "title": {"equals": title}}
        ]
    }
    
    # Add author filter if author exists and property exists
    if author and prop_exists(db_props, PROP_AUTHOR):
        author_filter = {"property": PROP_AUTHOR, "rich_text": {"equals": author}}
        filters["and"].append(author_filter)
    
    try:
        res = notion.databases.query(
            database_id=database_id,
            filter=filters,
            page_size=10
        )
        results = res.get("results", [])
        return results[0] if results else None
    except Exception as e:
        print(f"[WARNING] Error finding page by title and author: {e}")
        # Fallback to title-only search
        return find_page_by_title(notion, database_id, title, db_props)

def is_weread_page(page):
    """Ambiguous, unlabelled, and other-source records are never WeRead targets."""
    sources = page.get("properties", {}).get(PROP_SOURCE, {}).get("multi_select", [])
    return {item.get("name") for item in sources} == {SOURCE_WEREAD}


def _page_text(page, name, kind="rich_text"):
    return "".join(item.get("plain_text", item.get("text", {}).get("content", ""))
                   for item in page.get("properties", {}).get(name, {}).get(kind, []))


def verified_start_date(pages):
    """Only trust a single indexed WeRead page with a dated official source."""
    if len(pages) != 1 or _page_text(pages[0], "Start Date Source") != OFFICIAL_START:
        return None
    value = pages[0]["properties"].get(PROP_STARTED_AT, {}).get("date") or {}
    if value.get("end") or "T" in str(value.get("start")):
        return None
    try:
        day = datetime.fromisoformat(value.get("start", "")).date()
    except (TypeError, ValueError):
        return None
    if day.year >= 2000 and day <= datetime.now(gettz("Asia/Shanghai")).date():
        return day
    return None


def weread_cover_book_id(page):
    explicit = _page_text(page, "WeRead Book ID")
    if explicit:
        if not book_id_string(explicit):
            raise ValueError("Invalid WeRead Book ID; refusing title-based fallback")
        return explicit
    cover = page.get("cover") or {}
    return public_cover_book_id(cover.get("external", {}).get("url")) or None


def _legacy_covers(page):
    """Historical syncs stored the image in different Notion properties."""
    cover = page.get("cover") or {}
    yield cover.get("external", {}).get("url")
    prop = page.get("properties", {}).get(PROP_COVER_IMAGE, {})
    yield prop.get("url")
    yield _page_text(page, PROP_COVER_IMAGE)
    for item in prop.get("files", []):
        yield item.get("external", {}).get("url")


def _legacy_match(page, fields, title_name):
    """Only infer a missing ID for a unique, compatible catalog edition."""
    if _page_text(page, title_name, "title") != fields["title"]:
        return False
    old_author = _page_text(page, PROP_AUTHOR)
    author = fields.get("author") or ""
    book_id = str(fields.get("book_id") or "")
    if not book_id:  # Local Markdown watcher has no catalog identity to bind.
        return not author or old_author == author
    if not is_store_book(book_id):  # Each private upload has its own ID.
        return False
    old_key, incoming_key = author_key(old_author), author_key(author)
    if old_key and incoming_key and old_key != incoming_key:
        return False

    covers = [url for url in _legacy_covers(page) if isinstance(url, str) and url]
    if any(url.startswith("https://res.weread.qq.com/wrepub/CB_") for url in covers):
        return False
    cover_ids = {public_cover_book_id(url) for url in covers} - {""}
    if cover_ids and cover_ids != {book_id}:
        return False
    incoming_cover = fields.get("cover_image")
    if public_cover_book_id(incoming_cover) not in ("", book_id):
        raise ValueError("WeRead cover belongs to another book; refusing to link the page")
    old_assets = {key for url in covers if (key := publisher_cover_key(url))}
    incoming_asset = publisher_cover_key(incoming_cover)
    old_words = page.get("properties", {}).get("Total Words", {}).get("number")
    words = fields.get("total_words")
    have_words = all(type(n) in (int, float) and n > 0 for n in (old_words, words))
    if (have_words and old_words != words) or (
            old_assets and incoming_asset and old_assets != {incoming_asset}):
        raise ValueError("Unlinked WeRead edition has conflicting word count or cover; refusing to guess")
    # Preserve exact author matches. Relaxing the author comparison requires
    # independent evidence from both the publisher cover and the word count.
    same_cover = bool(cover_ids) or (incoming_asset and old_assets == {incoming_asset})
    if not old_key or not incoming_key or (old_author != author and not (have_words and same_cover)):
        raise ValueError("Insufficient evidence to link a WeRead page; refusing to update or duplicate it")
    return True


def find_weread_page(notion, database_id, db_props, fields, matching_pages):
    """Prefer stable IDs, then search title/author strictly within WeRead."""
    if db_props.get(PROP_SOURCE, {}).get("type") != "multi_select":
        raise ValueError("WeRead sync requires a multi-select Source property")
    title_name = get_title_property_name(db_props)
    title = fields.get("title", "")
    book_id = str(fields.get("book_id") or "")
    if book_id and matching_pages is None:
        matching_pages = index_weread_pages(notion, database_id, db_props).get(book_id, [])
    candidates = [page for page in matching_pages or [] if is_weread_page(page)
                  and not page.get("archived") and not page.get("in_trash")
                  and weread_cover_book_id(page) == book_id]
    if candidates:
        # Once assigned, an explicit ID pins the destination across future renames.
        def rank(page):
            props = page.get("properties", {})
            name = _page_text(page, title_name, "title")
            return (not bool(props.get("WeRead Book ID", {}).get("rich_text")),
                    name != title, page.get("created_time", ""), page["id"])
        return min(candidates, key=rank), candidates
    if not title:
        raise ValueError("WeRead book is missing its title")
    filters = [{"property": title_name, "title": {"equals": title}},
               {"property": PROP_SOURCE, "multi_select": {"contains": SOURCE_WEREAD}}]
    # Author punctuation and country prefixes can change between catalog feeds.
    # Filter by author locally so the old page isn't hidden by an exact API filter.
    # A failed query must stop this book; never fall back to an unscoped search.
    response = notion.databases.query(database_id=database_id, filter={"and": filters}, page_size=100)
    if response.get("has_more"):
        raise ValueError("Ambiguous WeRead title match: too many results")
    exact, legacy = [], []
    for page in response["results"]:
        if not is_weread_page(page) or page.get("archived") or page.get("in_trash"):
            continue
        known_id = weread_cover_book_id(page)
        if known_id:
            if known_id == book_id:
                exact.append(page)
        else:
            legacy.append(page)
    if exact:
        return min(exact, key=lambda page: (page.get("created_time", ""), page["id"])), exact
    legacy = [page for page in legacy if _legacy_match(page, fields, title_name)]
    if len(legacy) > 1:
        raise ValueError("Multiple unlinked WeRead pages match title/author; refusing to guess the edition")
    return (legacy[0] if legacy else None), []


def index_weread_pages(notion, database_id, db_props):
    """Recognize legacy aliases only from explicit IDs in official cover URLs."""
    if db_props.get(PROP_SOURCE, {}).get("type") != "multi_select":
        return {}
    index = {}
    cursor = None
    seen_cursors = set()
    while True:
        args = {"database_id": database_id, "page_size": 100,
                "filter": {"property": PROP_SOURCE, "multi_select": {"contains": SOURCE_WEREAD}}}
        if cursor:
            args["start_cursor"] = cursor
        response = notion.databases.query(**args)
        for page in response["results"]:
            book_id = weread_cover_book_id(page)
            if book_id and is_weread_page(page) and not page.get("archived") and not page.get("in_trash"):
                index.setdefault(book_id, []).append(page)
        if not response.get("has_more"):
            return index
        cursor = response.get("next_cursor")
        if not cursor or cursor in seen_cursors:
            raise RuntimeError("Notion page pagination did not advance")
        seen_cursors.add(cursor)


def weread_identity_props(db_props, fields):
    props = {}
    book_id = str(fields.get("book_id") or "")
    if not book_id:
        return props
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", book_id):
        raise ValueError("Invalid WeRead book ID")
    if db_props.get("WeRead Book ID", {}).get("type") == "rich_text":
        props["WeRead Book ID"] = {"rich_text": [{"text": {"content": book_id}}]}
    if fields.get("title"):
        props[get_title_property_name(db_props)] = {"title": [{"text": {"content": fields["title"]}}]}
    return props


def archive_empty_weread_alias(notion, primary_id, alias_id, book_id):
    """Conservative, retry-safe cleanup: never trash distinct text or user fields."""
    primary = notion.pages.retrieve(page_id=primary_id)
    alias = notion.pages.retrieve(page_id=alias_id)
    if alias.get("archived") or alias.get("in_trash"):
        return False
    if primary_id == alias_id or not book_id or any(
        not is_weread_page(p) or weread_cover_book_id(p) != book_id
        for p in (primary, alias)
    ) or primary.get("archived") or primary.get("in_trash"):
        raise ValueError("Refusing cleanup: WeRead identity/source mismatch")
    children = notion.blocks.children.list(block_id=alias_id, page_size=1)
    if not isinstance(children.get("results"), list) or "has_more" not in children:
        raise ValueError("Incomplete alias content response")
    if children["results"] or children["has_more"]:
        print(f"[DEDUPE] Retained {alias_id}: contains content; canonical {primary_id}")
        return False
    # Official reading fields may differ in old snapshots. Personal fields must
    # already be present on the retained page, including rich-text formatting.
    automatic = {PROP_TITLE, get_title_property_name({k: {'type': v.get('type')} for k, v in alias.get('properties', {}).items()}),
                 "WeRead Book ID", PROP_CURRENT_PAGE, PROP_TOTAL_PAGE,
                 PROP_STARTED_AT, PROP_LAST_READ_AT, PROP_DATE_FINISHED, PROP_YEAR_STARTED,
                 PROP_COVER_IMAGE, "Reading Progress", "Current Chapter", "Total Words", "Start Date Source"}
    def normalized(value):
        if isinstance(value, dict):
            return {k: normalized(v) for k, v in value.items() if k not in {"plain_text", "href"}}
        if isinstance(value, list):
            return [normalized(v) for v in value]
        return value
    for name, prop in alias.get("properties", {}).items():
        kind = prop.get("type")
        if name in automatic or kind in {"formula", "rollup", "created_time", "last_edited_time", "created_by", "last_edited_by", "unique_id"}:
            continue
        value = prop.get(kind)
        empty = value is None or value == [] or value == "" or (kind == "checkbox" and value is False)
        if not empty and normalized(value) != normalized(primary.get("properties", {}).get(name, {}).get(kind)):
            print(f"[DEDUPE] Retained {alias_id}: distinct property {name}; canonical {primary_id}")
            return False
    # Re-read both pages immediately before the recoverable trash operation.
    # API envelopes include per-request metadata (e.g. request_id), which must
    # not be mistaken for a content edit. Compare persisted page state only.
    def page_state(page):
        return {k: page.get(k) for k in ("id", "last_edited_time", "archived", "in_trash", "properties", "parent")}
    for snapshot in (primary, alias):
        fresh = notion.pages.retrieve(page_id=snapshot["id"])
        if page_state(fresh) != page_state(snapshot):
            raise ValueError("Page changed during duplicate cleanup; retry later")
    notion.pages.update(page_id=alias_id, archived=True)
    print(f"[DEDUPE] Trashed empty duplicate {alias_id}; retained {primary_id}")
    return True


def changed_properties(current, proposed):
    """Drop equivalent writes so unchanged books keep their Notion edit time.

    Compare writable values, not response IDs/colors/plain_text. Unknown value
    shapes are deliberately kept rather than risking a missed real update.
    """
    def value(kind, raw):
        if kind in {"title", "rich_text"}:
            defaults = {"bold": False, "italic": False, "strikethrough": False,
                        "underline": False, "code": False, "color": "default"}
            result = []
            for item in raw:
                if item.get("type", "text") != "text":
                    raise ValueError("Unsupported rich text")
                result.append((item["text"]["content"], item["text"].get("link"),
                               {**defaults, **item.get("annotations", {})}))
            return result
        if kind in {"select", "status"}:
            return raw.get("name") if raw else None
        if kind == "multi_select":
            return sorted(item["name"] for item in raw)
        if kind == "date":
            return {key: raw.get(key) for key in ("start", "end", "time_zone")} if raw else None
        if kind in {"number", "url", "checkbox", "email", "phone_number"}:
            return raw
        raise ValueError("Unsupported property")

    changed = {}
    for name, patch in proposed.items():
        try:
            if len(patch) != 1:
                raise ValueError("Ambiguous property")
            kind = next(iter(patch))
            old = current[name]
            if old.get("type", kind) != kind or value(kind, old[kind]) != value(kind, patch[kind]):
                changed[name] = patch
        except (KeyError, TypeError, ValueError):
            changed[name] = patch
    return changed


def upsert_page(notion: Client, database_id: str, db_props: Dict[str, Any], fields: Dict[str, Any], matching_pages=None) -> Tuple[str, bool]:
    """
    Upsert a page in Notion database.
    
    Returns:
        Tuple of (page_id, is_new) where is_new is True if page was created, False if it already existed
    """
    title = fields.get("title", "")
    author = fields.get("author", "")
    
    if fields.get("source") == SOURCE_WEREAD:
        existing, matching_pages = find_weread_page(notion, database_id, db_props, fields, matching_pages)
    else:
        existing = find_page_by_title_and_author(notion, database_id, db_props, title, author)
        if not existing and matching_pages:
            existing = matching_pages[0]
    
    cover_url = fields.get("cover_image", "")
    page_cover = {"type": "external", "external": {"url": cover_url}} if cover_url else None
    page_icon = page_cover  # use same image as icon (matches weread2notion)

    if existing:
        # Duplicate found - only update: status, last_read_at, date_finished, current_page
        print(f"[INFO] Existing book found (title: '{title}', author: '{author}') - updating its reading fields and verified identity")
        
        # Build and compare against the same fresh snapshot. Two reads could
        # mix completion dates or source identity from different revisions.
        if fields.get("source") == SOURCE_WEREAD:
            fresh = notion.pages.retrieve(page_id=existing["id"])
            old_id = weread_cover_book_id(existing)
            fresh_id = weread_cover_book_id(fresh)
            if old_id and old_id != fresh_id:
                raise ValueError("WeRead Book ID changed before write; refusing update")
            if not fresh_id:
                identity_props = (get_title_property_name(db_props), PROP_AUTHOR, PROP_COVER_IMAGE, "Total Words")
                if existing.get("cover") != fresh.get("cover") or any(
                        existing.get("properties", {}).get(name) != fresh.get("properties", {}).get(name)
                        for name in identity_props):
                    raise ValueError("Unlinked WeRead page changed before write; refusing update")
            update_props = build_update_props(notion, existing["id"], db_props, fields, existing_page=fresh)
            update_props.update(weread_identity_props(db_props, fields))
            update_props = changed_properties(fresh.get("properties", {}), update_props)
        else:
            fresh = existing
            update_props = build_update_props(notion, existing["id"], db_props, fields)

        # Set page cover/icon if missing
        update_kwargs: Dict[str, Any] = {}
        if update_props:
            update_kwargs["properties"] = update_props
        if page_cover and not fresh.get("cover"):
            update_kwargs["cover"] = page_cover
            update_kwargs["icon"] = page_icon

        if update_kwargs:
            notion.pages.update(page_id=existing["id"], **update_kwargs)
            print(f"[INFO] Updated page {existing['id']} with: {list(update_props.keys())}")

        # Only the canonical page is updated. Empty redundant rows can be safely
        # trashed; aliases with distinct content/metadata are retained for review.
        for alias in matching_pages or []:
            if alias["id"] != existing["id"]:
                if fields.get("source") == SOURCE_WEREAD:
                    archive_empty_weread_alias(notion, existing["id"], alias["id"], str(fields.get("book_id") or ""))
                else:
                    alias_props = build_update_props(notion, alias["id"], db_props, fields)
                    if alias_props:
                        notion.pages.update(page_id=alias["id"], properties=alias_props)
        
        # Append review if it exists
        if fields.get("review"):
            append_review(notion, existing["id"], db_props, fields["review"])
        
        return existing["id"], False  # Return page_id and False (not new)
    
    # No duplicate - create new page with all fields
    print(f"[INFO] Creating new page (title: '{title}', author: '{author}')")
    props = build_props(db_props, fields)
    if fields.get("source") == SOURCE_WEREAD:
        props.update(weread_identity_props(db_props, fields))
    create_kwargs: Dict[str, Any] = {
        "parent": {"database_id": database_id},
        "properties": props,
    }
    if page_cover:
        create_kwargs["cover"] = page_cover
        create_kwargs["icon"] = page_icon
    created = notion.pages.create(**create_kwargs)
    return created["id"], True  # Return page_id and True (is new)


# -------------------------
# Folder parsing → fields
# -------------------------

def parse_book_folder(book_dir: Path) -> Optional[Dict[str, Any]]:
    if not book_dir.is_dir():
        return None

    md_files: List[Path] = []
    for name in CANDIDATE_FILES:
        p = book_dir / name
        if p.exists():
            md_files.append(p)

    # include any other md files
    for p in book_dir.glob("*.md"):
        if p not in md_files:
            md_files.append(p)

    if not md_files:
        return None

    title = None
    author = None
    current_page = None
    total_page = None
    percent = None
    all_dates: List[datetime] = []
    finished_hint = False

    for p in md_files:
        text = _read_text(p)

        t, a = _extract_title_author(text)
        if t and not title:
            title = t
        if a and not author:
            author = a

        c, tot, pct = _extract_progress(text)
        if c is not None and tot is not None:
            current_page, total_page = c, tot
        if pct is not None and percent is None:
            percent = pct

        all_dates.extend(_extract_dates(text))
        finished_hint = finished_hint or _looks_finished(text)

    if not title:
        title = book_dir.name.strip()
    if not author:
        author = ""

    # If only percent is found but we know total, estimate current
    if percent is not None and total_page and current_page is None:
        current_page = int(round((percent / 100.0) * total_page))

    started_at = min(all_dates) if all_dates else None
    last_read_at = max(all_dates) if all_dates else None

    has_activity = (last_read_at is not None) or (current_page is not None and current_page > 0)
    is_finished = finished_hint or (current_page is not None and total_page is not None and current_page >= total_page)

    if is_finished:
        status = STATUS_READ
    elif has_activity:
        status = STATUS_READING
    else:
        status = STATUS_TBR

    date_finished = (last_read_at or datetime.now()) if status == STATUS_READ else None

    return {
        "title": title,
        "author": author,
        "current_page": current_page,
        "total_page": total_page,
        "status": status,
        "started_at": started_at,
        "last_read_at": last_read_at,
        "date_finished": date_finished,
        "source": SOURCE_WEREAD,
    }


# -------------------------
# Watcher
# -------------------------

class DebouncedHandler(FileSystemEventHandler):
    def __init__(self, sync_one_fn):
        self.sync_one_fn = sync_one_fn
        self._last_run = 0.0

    def on_any_event(self, event):
        if event.is_directory:
            return
        if not str(event.src_path).lower().endswith(".md"):
            return
        now = time.time()
        if now - self._last_run < DEBOUNCE_SECONDS:
            return
        self._last_run = now
        self.sync_one_fn(Path(event.src_path))

def sync_folder(notion: Client, database_id: str, db_props: Dict[str, Any], book_dir: Path):
    fields = parse_book_folder(book_dir)
    if not fields:
        return
    page_id, is_new = upsert_page(notion, database_id, db_props, fields)
    print(f"[SYNC] {fields['title']} | {fields['status']} | p={fields.get('current_page')}/{fields.get('total_page')}")

def main():
    if not NOTION_TOKEN or not NOTION_DATABASE_ID:
        raise SystemExit("Missing NOTION_TOKEN or NOTION_DATABASE_ID env vars.")
    if not WEREAD_ROOT.exists():
        raise SystemExit(f"WEREAD_ROOT does not exist: {WEREAD_ROOT}")

    notion = Client(auth=NOTION_TOKEN)
    db_props = get_db_properties(notion, NOTION_DATABASE_ID)

    # initial full sync (all book dirs)
    for d in sorted([x for x in WEREAD_ROOT.iterdir() if x.is_dir()]):
        try:
            sync_folder(notion, NOTION_DATABASE_ID, db_props, d)
        except Exception as e:
            print(f"[ERROR] {d.name}: {e}")

    print(f"[WATCH] Watching: {WEREAD_ROOT}")

    def sync_one(changed_file: Path):
        book_dir = changed_file.parent
        try:
            sync_folder(notion, NOTION_DATABASE_ID, db_props, book_dir)
        except Exception as e:
            print(f"[ERROR] {book_dir.name}: {e}")

    handler = DebouncedHandler(sync_one)
    observer = Observer()
    observer.schedule(handler, str(WEREAD_ROOT), recursive=True)
    observer.start()

    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()

if __name__ == "__main__":
    main()
