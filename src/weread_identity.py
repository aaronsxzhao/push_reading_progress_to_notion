"""Stable WeRead identifiers and the two official legacy cover formats."""

import re
from urllib.parse import urlsplit

BOOK_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def book_id_string(value):
    return str(value) if type(value) in (int, str) and BOOK_ID.fullmatch(str(value)) and str(value) != "0" else ""


def is_store_book(book_id):
    return isinstance(book_id, str) and book_id.isascii() and book_id.isdecimal()


def public_cover_book_id(value):
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            return ""
        if parsed.hostname == "cdn.weread.qq.com":
            match = re.search(r"/yuewen_(\d+)/", parsed.path, re.IGNORECASE)
        elif parsed.hostname == "wfqqreader-1252317822.image.myqcloud.com":
            match = re.fullmatch(r"/cover/\d+/(\d+)/t\d+_\1\.jpg", parsed.path)
        else:
            return ""
        return match.group(1) if match else ""
    except ValueError:
        return ""


def verify_book_response(book_id, payload, endpoint):
    """Old responses may omit the ID. An echoed, conflicting ID is an error."""
    returned = payload.get("bookId")
    if returned not in (None, "") and book_id_string(returned) != str(book_id):
        raise RuntimeError(f"WeRead {endpoint}: response belongs to a different book")
