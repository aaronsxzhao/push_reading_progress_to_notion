"""Stable WeRead identifiers and supporting evidence for unlinked store books."""

import re
import unicodedata
from urllib.parse import urlsplit

BOOK_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
# Only a leading country label. Keep pen names, editors and translator credits.
COUNTRY_LABEL = re.compile(
    r"^[\[【(]\s*(?:中|美|英|德|法|日|俄|意|加|澳|韩|西班牙|中国|美国|英国|德国|法国|日本|加拿大|澳大利亚)\s*[\]】)]"
)


def book_id_string(value):
    return str(value) if type(value) in (int, str) and BOOK_ID.fullmatch(str(value)) and str(value) != "0" else ""


def is_store_book(book_id):
    return isinstance(book_id, str) and book_id.isascii() and book_id.isdecimal()


def author_key(value):
    """Comparison only. Never rewrite a user's author field with this value."""
    value = unicodedata.normalize("NFKC", value or "").strip()
    value = re.sub(r"\s*[・•·]\s*", "·", COUNTRY_LABEL.sub("", value))
    return " ".join(value.casefold().split())


def publisher_cover_key(value):
    """An opaque publisher asset can corroborate a match, never supply a book ID."""
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    if (parsed.scheme == "https" and parsed.netloc.lower() == "cdn.weread.qq.com"
            and re.fullmatch(r"/(?:weread/)?cover/(?:\d+/)?cpplatform_[\w-]+/[\w.-]+\.jpg", parsed.path)):
        return parsed.path
    return ""


def public_cover_book_id(value):
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or parsed.netloc.lower() != parsed.hostname:
            return ""
        if parsed.hostname == "cdn.weread.qq.com":
            match = re.search(r"/yuewen_(\d+)/", parsed.path, re.IGNORECASE)
            if not match:
                # The CDN also serves numeric covers. Require the same ID twice.
                match = re.fullmatch(r"/weread/cover/\d+/(\d+)/t\d+_\1\.jpg", parsed.path)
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
