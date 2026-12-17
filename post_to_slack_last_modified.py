#!/usr/bin/env python3
import argparse
import pandas as pd
import time
import logging
import re
import sys  # Needed to exit on error
import unicodedata
from fuzzywuzzy import fuzz # match slack names and zotero mentiones
from datetime import datetime, timezone
from pyzotero import zotero
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

# ------------------------------------------------------------------------------
# Setup a simple logfile (overwriting any previous log on each run)
logging.basicConfig(
    filename='bot.log',
    level=logging.INFO,
    filemode='w',  # Overwrites previous log on each run
    format='%(asctime)s - %(levelname)s - %(message)s'
)

# ------------------------------------------------------------------------------
def validate_inputs(file_path, zotero_api_key, zotero_library_id, slack_token):
    """Validate required inputs."""
    if not file_path:
        raise ValueError("State file path is required.")
    if not zotero_api_key:
        raise ValueError("Zotero API key is required.")
    if not zotero_library_id:
        raise ValueError("Zotero library ID is required.")
    if not slack_token:
        raise ValueError("Slack Bot API token is required.")

# ------------------------------------------------------------------------------
def parse_receiver_email_list(receiver_mails, subcollection_id):
    """Parse a semicolon-separated list of recipient emails for one subcollection."""
    if pd.isna(receiver_mails):
        raise ValueError(
            f"State file row for subcollection '{subcollection_id}' is missing receiverMails."
        )

    receiver_email_list = [
        email.strip() for email in str(receiver_mails).split(";") if email.strip()
    ]
    if not receiver_email_list:
        raise ValueError(
            f"State file row for subcollection '{subcollection_id}' has no valid receiverMails."
        )

    return receiver_email_list

# ------------------------------------------------------------------------------
def mask_email_for_logging(email):
    """Mask most of an email address while keeping it recognizable in logs."""
    email = str(email).strip()
    if "@" not in email:
        visible_chars = min(3, len(email))
        return email[:visible_chars] + "*" * max(0, len(email) - visible_chars)

    local_part, _, domain = email.partition("@")
    visible_local_chars = min(3, len(local_part))
    masked_local = local_part[:visible_local_chars] + "*" * max(0, len(local_part) - visible_local_chars)

    domain_name, dot, tld = domain.rpartition(".")
    if dot:
        visible_domain_chars = min(3, len(domain_name))
        masked_domain_name = domain_name[:visible_domain_chars] + "*" * max(0, len(domain_name) - visible_domain_chars)
        masked_domain = f"{masked_domain_name}.{tld}"
    else:
        visible_domain_chars = min(3, len(domain))
        masked_domain = domain[:visible_domain_chars] + "*" * max(0, len(domain) - visible_domain_chars)

    return f"{masked_local}@{masked_domain}"

# ------------------------------------------------------------------------------
def parse_last_date(last_date):
    """
    Parse an ISO‑formatted last_date string.
    Expected format: "YYYY-MM-DDTHH:MM:SSZ" (or with an offset)
    """
    try:
        if last_date.endswith("Z"):
            last_date = last_date.replace("Z", "+00:00")
        return datetime.fromisoformat(last_date)
    except Exception as e:
        logging.error(f"Error parsing state file date '{last_date}': {e}")
        raise ValueError(f"Invalid ISO date format for lastDate: {last_date}")

# ------------------------------------------------------------------------------
def parse_zotero_date(date_str, context):
    """Parse a Zotero ISO date string and log context on failure."""
    if not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except Exception as e:
        logging.error(f"Error parsing {context} date '{date_str}': {e}")
        return None


MERGE_TIMESTAMP_WINDOW_SECONDS = 10


def get_item_modified_date(item):
    """Return the best modified timestamp for a Zotero item."""
    data = item.get('data', {})
    date_str = data.get('dateModified') or data.get('dateAdded')
    item_key = item.get('key') or data.get('key', 'unknown')
    return parse_zotero_date(date_str, f"item {item_key}")


def get_item_added_date(item):
    """Return the parsed dateAdded timestamp for a Zotero item, or None."""
    data = item.get('data', {})
    date_str = data.get('dateAdded')
    item_key = item.get('key') or data.get('key', 'unknown')
    return parse_zotero_date(date_str, f"item {item_key} dateAdded")


def has_replaces_relation(item):
    """Return True if the Zotero item carries a dc:replaces merge relation."""
    relations = item.get('data', {}).get('relations', {})
    if not isinstance(relations, dict):
        return False
    replaces = (
        relations.get('dc:replaces')
        or relations.get('http://purl.org/dc/terms/replaces')
    )
    if isinstance(replaces, str):
        return bool(replaces.strip())
    if isinstance(replaces, (list, tuple, set)):
        return any(str(entry).strip() for entry in replaces)
    return bool(replaces)


def is_merged_existing_item(item, last_date_dt):
    """
    Return True when a modified top-level item is a pre-existing item
    (dateAdded <= last_date_dt) carrying a dc:replaces duplicate-merge relation.
    """
    if not has_replaces_relation(item):
        return False
    added_dt = get_item_added_date(item)
    return bool(added_dt and added_dt <= last_date_dt)


def is_reparented_merge_note(
    note, parent_item, last_date_dt, window_seconds=MERGE_TIMESTAMP_WINDOW_SECONDS
):
    """
    Return True when a modified child note is a pre-existing note
    (note.dateAdded <= last_date_dt) whose modification timestamp coincides
    with a post-cutoff duplicate merge on its parent item.
    """
    note_added_dt = get_item_added_date(note)
    if not note_added_dt or note_added_dt > last_date_dt:
        return False

    if not is_merged_existing_item(parent_item, last_date_dt):
        return False

    parent_mod_dt = get_item_modified_date(parent_item)
    note_mod_dt = get_item_modified_date(note)
    if not parent_mod_dt or not note_mod_dt or parent_mod_dt <= last_date_dt:
        return False

    return abs((parent_mod_dt - note_mod_dt).total_seconds()) <= window_seconds


def normalize_single_item(item_response):
    """Pyzotero item lookups may return a dict or a one-item list."""
    if isinstance(item_response, list):
        if not item_response:
            return None
        item_response = item_response[0]
    if item_response and 'key' not in item_response and item_response.get('data', {}).get('key'):
        item_response['key'] = item_response['data']['key']
    return item_response


def _scan_collection_top_items(zot, collection_id, last_date_dt, limit=100):
    """
    Fetch top-level collection items sorted by dateModified, stopping once a
    page reaches items that are not newer than the cutoff.

    Returns:
      - modified_items: items with modified date > last_date_dt
      - seen_items_by_key: dict of all fetched top-level items keyed by item key
      - complete_collection_keys: set of all item keys in the collection when the
        entire collection fits on the first page (len(first_page) < limit), else None
    """
    modified_items = []
    seen_items_by_key = {}
    complete_collection_keys = None
    start = 0

    while True:
        items = zot.collection_items_top(
            collection_id,
            limit=limit,
            start=start,
            sort='dateModified',
            direction='desc'
        )
        if not items:
            break

        page_keys = set()
        should_continue = True
        for item in items:
            normalized = normalize_single_item(item)
            item_key = normalized.get('key') or normalized.get('data', {}).get('key')
            if item_key:
                page_keys.add(item_key)
                seen_items_by_key[item_key] = normalized

            item_date = get_item_modified_date(item)
            if not item_date:
                continue
            if item_date > last_date_dt:
                modified_items.append(item)
            else:
                should_continue = False

        if start == 0 and len(items) < limit:
            complete_collection_keys = page_keys

        if len(items) < limit or not should_continue:
            break
        start += limit

    return modified_items, seen_items_by_key, complete_collection_keys


def fetch_modified_collection_top_items(zot, collection_id, last_date_dt, limit=100):
    """
    Fetch top-level collection items sorted by dateModified, stopping once a
    page reaches items that are not newer than the cutoff.
    """
    modified_items, _, _ = _scan_collection_top_items(
        zot, collection_id, last_date_dt, limit=limit
    )
    return modified_items


def fetch_modified_notes(zot, last_date_dt, limit=100):
    """
    Fetch library note items sorted by dateModified, stopping once notes are
    not newer than the cutoff.
    """
    modified_notes = []
    start = 0

    while True:
        notes = zot.items(
            itemType='note',
            limit=limit,
            start=start,
            sort='dateModified',
            direction='desc'
        )
        if not notes:
            break

        should_continue = True
        for note in notes:
            note_date = get_item_modified_date(note)
            if not note_date:
                continue
            if note_date > last_date_dt:
                modified_notes.append(note)
            else:
                should_continue = False

        if len(notes) < limit or not should_continue:
            break
        start += limit

    return modified_notes


def parent_in_collection(parent_item, collection_id):
    """Return whether a parent Zotero item belongs to the target collection."""
    collections = parent_item.get('data', {}).get('collections', [])
    return collection_id in collections


def fetch_new_publications(zot, collection_id, last_date, parent_cache=None):
    """
    Fetch modified publications from a specific Zotero subcollection.
    Returns a tuple of:
    - publications whose own dateModified/dateAdded is later than last_date
    - publications with child notes whose dateModified/dateAdded is later than last_date
    - the latest trigger timestamp seen across those publications and notes
    """
    modified_items_by_key = {}
    latest_change_date = None
    if parent_cache is None:
        parent_cache = {}
    try:
        last_date_dt = parse_last_date(last_date)
    except Exception as e:
        logging.error(f"Error parsing last_date: {e}")
        raise  # abort if last_date cannot be parsed

    try:
        top_items, seen_top_by_key, complete_collection_keys = _scan_collection_top_items(
            zot, collection_id, last_date_dt
        )
    except Exception as e:
        logging.error(f"Error fetching modified top-level items from collection '{collection_id}': {e}")
        raise

    parent_cache.update(seen_top_by_key)
    for item in top_items:
        item_key = item.get('key') or item.get('data', {}).get('key')
        item_date = get_item_modified_date(item)
        if not item_key or not item_date:
            continue
        parent_cache[item_key] = normalize_single_item(item)
        if is_merged_existing_item(item, last_date_dt):
            added_dt = get_item_added_date(item)
            logging.info(
                f"Skipping paper {item_key} modified at {item_date.isoformat()}: "
                f"duplicate merge of pre-existing item (dateAdded {added_dt.isoformat() if added_dt else 'unknown'})"
            )
            continue
        modified_items_by_key[item_key] = item
        latest_change_date = max(latest_change_date, item_date) if latest_change_date else item_date
        logging.info(f"Including paper {item_key} due to modified top-level item from {item_date.isoformat()}")

    try:
        modified_notes = fetch_modified_notes(zot, last_date_dt)
    except Exception as e:
        logging.error(f"Error fetching modified note items: {e}")
        raise

    for note in modified_notes:
        note_data = note.get('data', {})
        if note_data.get('itemType') != 'note':
            continue

        parent_key = note_data.get('parentItem')
        if not parent_key:
            logging.info(f"Skipping modified standalone note {note.get('key', 'unknown')} with no parentItem")
            continue

        note_date = get_item_modified_date(note)
        if not note_date:
            continue

        if complete_collection_keys is not None and parent_key not in complete_collection_keys:
            logging.debug(
                f"Skipping modified note {note.get('key', 'unknown')} because parent {parent_key} "
                f"is not among the {len(complete_collection_keys)} items in collection {collection_id}"
            )
            continue

        if parent_key not in parent_cache:
            try:
                parent_cache[parent_key] = normalize_single_item(zot.item(parent_key))
            except Exception as e:
                logging.error(f"Error fetching parent item {parent_key} for note {note.get('key', 'unknown')}: {e}")
                continue

        parent_item = parent_cache.get(parent_key)
        if not parent_item:
            logging.info(f"Skipping modified note {note.get('key', 'unknown')} because parent {parent_key} was not found")
            continue
        if not parent_in_collection(parent_item, collection_id):
            logging.info(f"Skipping modified note {note.get('key', 'unknown')} because parent {parent_key} is outside collection {collection_id}")
            continue
        if is_reparented_merge_note(note, parent_item, last_date_dt):
            logging.info(
                f"Skipping modified note {note.get('key', 'unknown')} on paper {parent_key} from {note_date.isoformat()}: "
                f"pre-existing note reparented during duplicate merge"
            )
            continue

        modified_items_by_key[parent_key] = parent_item
        latest_change_date = max(latest_change_date, note_date) if latest_change_date else note_date
        logging.info(f"Including paper {parent_key} due to new/modified note from {note_date.isoformat()}")

    return list(modified_items_by_key.values()), latest_change_date

# ------------------------------------------------------------------------------
MENTION_PATTERN = re.compile(r"(?<![\w@])@([A-Za-zÀ-ÖØ-öø-ÿ][A-Za-z0-9_À-ÖØ-öø-ÿ]*)")


def fold_name_token(text):
    """Normalize a name token by stripping accents/diacritics and non-alphanumerics."""
    normalized = unicodedata.normalize("NFKD", str(text))
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]", "", ascii_only.lower())


def match_slack_user(mention_token, slack_users_df, pub_key="unknown"):
    """
    Match a Zotero @mention token against slack_users_df using tiered matching:
      1. Exact normalized full name (e.g. @HugoHakem -> "Hugo Hakem")
      2. Exact normalized first/given name (e.g. @Ali -> "Ali Longsurname", @MarcAntoine -> "Marc-Antoine ...")
      3. Exact normalized other name token (e.g. @Dugourd -> "Aurelien Dugourd")
      4. Fuzzy match on first name (>= 80 for >= 4-char tokens) or full name (>= 50)
    Logs warnings in bot.log for unmatched, ambiguous, or low-confidence matches.
    """
    query = fold_name_token(mention_token)
    if not query or slack_users_df is None:
        return None

    candidates = []
    for _, row in slack_users_df.iterrows():
        raw_name = row.get("display_name_normalized") if hasattr(row, "get") else row["display_name_normalized"]
        user_id = row.get("id") if hasattr(row, "get") else row["id"]
        if pd.isna(raw_name) or pd.isna(user_id):
            continue
        raw_name = str(raw_name).strip()
        user_id = str(user_id).strip()
        if not raw_name or not user_id:
            continue

        full_folded = fold_name_token(raw_name)
        if not full_folded:
            continue
        space_parts = [p for p in raw_name.split() if p]
        first_given_folded = fold_name_token(space_parts[0]) if space_parts else ""
        sub_tokens = [
            fold_name_token(part)
            for part in re.split(r"[\s._-]+", raw_name)
            if fold_name_token(part)
        ]
        candidates.append(
            {
                "raw_name": raw_name,
                "id": user_id,
                "full_folded": full_folded,
                "first_given_folded": first_given_folded,
                "first_sub_token": sub_tokens[0] if sub_tokens else "",
                "sub_tokens": sub_tokens,
            }
        )

    if not candidates:
        return None

    # Tier 1: Exact full-name match
    exact_full = [c for c in candidates if c["full_folded"] == query]
    if len(exact_full) == 1:
        return exact_full[0]["id"]
    if len(exact_full) > 1:
        logging.warning(
            f"Ambiguous @mention '@{mention_token}' on paper {pub_key}: multiple identical full names "
            f"{[c['raw_name'] for c in exact_full]}; choosing <@{exact_full[0]['id']}>."
        )
        return exact_full[0]["id"]

    # Tier 2: Exact first/given-name match (handles short names like @Ali or @Jay and @MarcAntoine)
    exact_first = [
        c
        for c in candidates
        if query in (c["first_given_folded"], c["first_sub_token"])
    ]
    if len(exact_first) == 1:
        return exact_first[0]["id"]
    if len(exact_first) > 1:
        exact_first.sort(
            key=lambda c: fuzz.ratio(query, c["full_folded"]), reverse=True
        )
        logging.warning(
            f"Ambiguous @mention '@{mention_token}' on paper {pub_key}: matched multiple first names "
            f"{[c['raw_name'] for c in exact_first]}; choosing '{exact_first[0]['raw_name']}' (<@{exact_first[0]['id']}>)."
        )
        return exact_first[0]["id"]

    # Tier 3: Exact surname / middle token match (for >= 3-char queries)
    if len(query) >= 3:
        exact_token = [c for c in candidates if query in c["sub_tokens"]]
        if len(exact_token) == 1:
            return exact_token[0]["id"]
        if len(exact_token) > 1:
            exact_token.sort(
                key=lambda c: fuzz.ratio(query, c["full_folded"]), reverse=True
            )
            logging.warning(
                f"Ambiguous @mention '@{mention_token}' on paper {pub_key}: matched multiple name tokens "
                f"{[c['raw_name'] for c in exact_token]}; choosing '{exact_token[0]['raw_name']}' (<@{exact_token[0]['id']}>)."
            )
            return exact_token[0]["id"]

    # Tier 4: Fuzzy fallback (typo tolerance on first name >= 80, or full name >= 50)
    scored = []
    for c in candidates:
        full_score = fuzz.ratio(query, c["full_folded"])
        first_score = (
            fuzz.ratio(query, c["first_given_folded"])
            if (len(query) >= 4 and c["first_given_folded"])
            else 0
        )
        first_min_threshold = 75 if len(query) >= 5 else 80
        effective_score = max(
            full_score,
            first_score if first_score >= first_min_threshold else 0,
        )
        scored.append((effective_score, full_score, first_score, c))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    best_score, _, _, best_cand = scored[0]
    runner_up_score = scored[1][0] if len(scored) > 1 else 0

    if best_score >= 50:
        if best_score < 75 or (runner_up_score >= 50 and (best_score - runner_up_score) < 5):
            runner_up_info = (
                f", runner-up '{scored[1][3]['raw_name']}' score={runner_up_score}"
                if len(scored) > 1
                else ""
            )
            logging.warning(
                f"Low-confidence @mention '@{mention_token}' on paper {pub_key}: matched "
                f"'{best_cand['raw_name']}' (<@{best_cand['id']}>, score={best_score}{runner_up_info})."
            )
        return best_cand["id"]

    logging.warning(
        f"Unmatched @mention '@{mention_token}' on paper {pub_key} "
        f"(closest candidate: '{best_cand['raw_name']}' with score={best_score})."
    )
    return None


def replace_names_in_notes(notes, slack_users_df, pub_key="unknown"):
    """Replace @mentions in notes with Slack <@USER_ID> tags while ignoring emails/foo@bar."""
    def replacer(match):
        mention_token = match.group(1)
        matched_id = match_slack_user(mention_token, slack_users_df, pub_key=pub_key)
        if matched_id:
            return f"<@{matched_id}>"
        return match.group(0)

    return MENTION_PATTERN.sub(replacer, notes)


# NOTE: kept slack_users_df argument for compatibility
def replace_names_in_notes_testing(notes: str, slack_users_df=None) -> str:
    """
    Lowercase all names in notes that start with '@'.
    The slack_users_df argument is ignored (kept for compatibility).
    """
    return MENTION_PATTERN.sub(lambda m: m.group(0).lower(), notes)


# ------------------------------------------------------------------------------
def fetch_publication_children(pub, zot):
    """Fetch and cache Zotero child items on the publication dict so Slack + email reuse 1 API call."""
    if "_cached_children" in pub:
        return pub["_cached_children"]
    child_items = zot.children(pub["key"])
    pub["_cached_children"] = child_items
    return child_items


def extract_cleaned_notes(pub, zot):
    """Retrieve, HTML-strip, normalize spaces, and deduplicate child notes for a Zotero publication."""
    notes = []
    try:
        child_items = fetch_publication_children(pub, zot)
    except Exception as e:
        logging.error(f"Error fetching child items for publication {pub['key']}: {e}")
        return "No note"

    seen_notes = set()
    for child in child_items:
        if child["data"].get("itemType") == "note":
            raw_note = child["data"].get("note", "")
            clean_note = re.sub(r"<[^>]+>", "", raw_note)
            clean_note = clean_note.replace("&nbsp;", " ").replace("\xa0", " ")
            dedup_key = clean_note.strip()
            if dedup_key and dedup_key in seen_notes:
                continue
            if dedup_key:
                seen_notes.add(dedup_key)
            notes.append(clean_note)

    notes_str = "\n".join(notes)[:3000]
    if not notes_str.strip():
        return "No note"
    return notes_str.rstrip("\n")


def get_publication_notes(pub, zot, slack_users_df):
    """Retrieve cleaned notes for Slack and replace @mentions with Slack <@ID> tags."""
    notes_str = extract_cleaned_notes(pub, zot)
    if notes_str == "No note":
        return notes_str
    return replace_names_in_notes(
        notes_str, slack_users_df, pub_key=pub.get("key", "unknown")
    )


def get_publication_notes_no_slack(pub, zot):
    """Retrieve cleaned notes for email (leaving @mentions as plain text)."""
    return extract_cleaned_notes(pub, zot)


def create_slack_header(last_date_str, new_count):
    """
    Create a header message with:
      - the current UTC date/time,
      - the elapsed time since the last post,
      - and the count of new publications.
    """
    try:
        last_date = datetime.fromisoformat(last_date_str.replace("Z", "+00:00"))
    except Exception as e:
        last_date = None
        logging.error(f"Error parsing last_date '{last_date_str}': {e}")

    # Use an offset-aware current datetime in UTC.
    now = datetime.now(timezone.utc)
    if last_date:
        delta = now - last_date
        hours, remainder = divmod(delta.total_seconds(), 3600)
        minutes, seconds = divmod(remainder, 60)
        elapsed_str = f"{int(hours)}h {int(minutes)}m {int(seconds)}s"
        header = f":calendar: *{now.strftime('%Y-%m-%d %H:%M:%S UTC')}* - Last update {elapsed_str} ago. "
    else:
        header = f":calendar: *{now.strftime('%Y-%m-%d %H:%M:%S UTC')}* - Last update unknown. "

    if new_count > 0:
        header += f"{new_count} new publication{'s' if new_count != 1 else ''} detected."
    else:
        header += "No new publications detected since last post."
    return header

# ------------------------------------------------------------------------------
def escape_slack_mrkdwn(text):
    """Escape &, <, and > for Slack mrkdwn text fields (do not apply to pre-formatted <@U...> mentions)."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def format_authors_list(creators, max_authors=8, head_count=4, tail_count=4):
    """Format Zotero creators list, truncating long author lists to first 4, ..., last 4."""
    author_names = []
    for author in creators:
        first = str(author.get("firstName", "")).strip()
        last = str(author.get("lastName", "")).strip()
        full = f"{first} {last}".strip()
        if full:
            author_names.append(full)
        elif str(author.get("name", "")).strip():
            author_names.append(str(author.get("name", "")).strip())
    if len(author_names) > max_authors:
        author_names = author_names[:head_count] + ["..."] + author_names[-tail_count:]
    return ", ".join(author_names)


def format_publication(pub, zot, slack_users_df):
    """
    Convert a Zotero publication JSON entry into a multi-line Slack card layout
    mirroring the HTML email summary:
      - Quoted Notes block (omitted when there is no note)
      - Bold clickable title
      - Italicized author list (truncated to first 4, ..., last 4 when > 8 authors)
      - Compact venue/date, added-by, and Zotero link line
    """
    data = pub.get("data", {})

    # Get processed notes (with Slack <@ID> replacements)
    notes_str = get_publication_notes(pub, zot, slack_users_df)
    notes_str = notes_str.replace("&nbsp;", " ").strip()

    # Process authors (truncated when > 8 authors, matching the email format)
    creators = data.get("creators", [])
    authors_str = format_authors_list(creators)

    # Determine publication source based on item type
    item_type = data.get("itemType", "").lower()
    if item_type == "journalarticle":
        published_in = (
            data.get("journalAbbreviation")
            or data.get("publicationTitle")
            or "Unknown"
        )
    elif item_type == "preprint":
        published_in = "Preprint"
    else:
        published_in = data.get("publicationTitle") or "Unknown"

    # Get other details
    pub_date = data.get("date") or "Date missing"
    url = data.get("url", "").strip()
    title = (data.get("title") or "Title missing").strip()
    doi = data.get("DOI", "").strip()
    alt_link = pub.get("links", {}).get("alternate", {}).get("href", "").strip()
    added_by = pub.get("meta", {}).get("createdByUser", {}).get("username") or "Unknown"

    safe_title = escape_slack_mrkdwn(title).replace("|", "-").replace("*", "∗")
    article_url = ""
    if url:
        article_url = url
    elif doi:
        article_url = (
            doi if doi.startswith(("http://", "https://")) else f"https://doi.org/{doi}"
        )

    if article_url:
        title_line = f"*<{article_url}|{safe_title}>*"
    else:
        title_line = f"*{safe_title}*"

    lines = []

    if notes_str and notes_str != "No note":
        note_lines = [line.strip() for line in notes_str.splitlines()]
        quoted_notes = "\n".join(
            f"> *Notes:* {line}" if idx == 0 else (f"> {line}" if line else ">")
            for idx, line in enumerate(note_lines)
        )
        lines.append(quoted_notes)

    lines.append(title_line)

    if authors_str:
        safe_authors = escape_slack_mrkdwn(authors_str).replace("_", " ")
        lines.append(f"_{safe_authors}_")

    safe_venue = escape_slack_mrkdwn(published_in).replace("`", "'")
    safe_date = escape_slack_mrkdwn(pub_date).replace("`", "'")
    safe_added_by = escape_slack_mrkdwn(added_by).replace("*", "")
    meta_parts = [
        f"`{safe_venue} ({safe_date})`",
        f"Added by: *{safe_added_by}*",
    ]
    if alt_link:
        meta_parts.append(f"<{alt_link}|View in Zotero>")
    lines.append(" • ".join(meta_parts))

    return "\n".join(lines)

def format_publication_for_mail(pub, zot):
    """
    Convert a Zotero publication JSON entry into a concise, client-friendly
    formatted summary that includes notes, authors, and publication details.
    The output uses emojis and Slack's link formatting.
    """
    data = pub.get('data', {})

    # Get processed notes (using a helper function that retrieves and cleans notes)
    notes_str = get_publication_notes_no_slack(pub, zot)
    # Remove any &nbsp; occurrences
    notes_str = notes_str.replace('&nbsp;', ' ')
    
    # Process authors:
    creators = data.get('creators', [])
    author_names = []
    for author in creators:
        if 'firstName' in author and 'lastName' in author:
            author_names.append(f"{author['firstName']} {author['lastName']}")
        elif 'name' in author:
            author_names.append(author['name'])
    if len(author_names) > 8:
        author_names = author_names[:4] + ["..."] + author_names[-4:]
    authors_str = ", ".join(author_names)
    
    # Determine publication source based on item type:
    item_type = data.get('itemType', '').lower()
    if item_type == 'journalarticle':
        published_in = data.get('journalAbbreviation', 'Unknown')
    elif item_type == 'preprint':
        published_in = 'Preprint'
    else:
        published_in = data.get('publicationTitle', 'Unknown')
    
    # Get other details:
    pub_date = data.get('date', 'Date missing')
    url = data.get('url', '').strip()  # Remove whitespace
    title = data.get('title', 'Title missing')
    doi = data.get('DOI', '').strip()
    alt_link = pub.get('links', {}).get('alternate', {}).get('href', '')
    added_by = pub.get('meta', {}).get('createdByUser', {}).get('username', 'Unknown')
    
    # Determine how to format the title/link:
    if url:
        # URL is available, use it as the clickable link.
        title_formatted = f"{title}\n{url}"
    else:
        # URL not available; try to use DOI.
        if doi:
            doi_url = f"https://doi.org/{doi}"
            title_formatted = f"{title}\n{doi_url}"
        else:
            # Neither URL nor DOI available, just bold the title.
            title_formatted = f"{title}"
    
    # Construct the final message using Slack formatting.
    detail_str = \
        f"Notes: {notes_str}\n" + \
        f"{authors_str}\n" + \
        f"{title_formatted}\n" + \
        f"{published_in} ({pub_date})\n" + \
        f"added by: {added_by}\n" + \
        f"{alt_link}\n" + \
        "\n"
    
    return detail_str

def format_publication_for_mail_html(pub, zot):
    """
    Convert a Zotero publication JSON entry into HTML-formatted summary
    with proper hyperlinks for email clients.
    """
    data = pub.get('data', {})
    
    # Get processed notes
    notes_str = get_publication_notes_no_slack(pub, zot)
    notes_str = notes_str.replace('&nbsp;', ' ')
    
    # Process authors
    creators = data.get('creators', [])
    author_names = []
    for author in creators:
        if 'firstName' in author and 'lastName' in author:
            author_names.append(f"{author['firstName']} {author['lastName']}")
        elif 'name' in author:
            author_names.append(author['name'])
    if len(author_names) > 8:
        author_names = author_names[:4] + ["..."] + author_names[-4:]
    authors_str = ", ".join(author_names)
    
    # Determine publication source
    item_type = data.get('itemType', '').lower()
    if item_type == 'journalarticle':
        published_in = data.get('journalAbbreviation', 'Unknown')
    elif item_type == 'preprint':
        published_in = 'Preprint'
    else:
        published_in = data.get('publicationTitle', 'Unknown')
    
    # Get other details
    pub_date = data.get('date', 'Date missing')
    url = data.get('url', '').strip()
    title = data.get('title', 'Title missing')
    doi = data.get('DOI', '').strip()
    alt_link = pub.get('links', {}).get('alternate', {}).get('href', '')
    added_by = pub.get('meta', {}).get('createdByUser', {}).get('username', 'Unknown')
    
    # Determine the article URL
    article_url = ""
    if url:
        article_url = url
    elif doi:
        article_url = f"https://doi.org/{doi}"
    
    # Build HTML for this entry
    html = '<div style="margin-bottom: 25px; padding: 15px; border: 1px solid #ddd; border-radius: 5px;">\n'
    
    # Notes
    if notes_str and notes_str != "No note":
        html += f'  <div style="background: #fff3cd; padding: 8px; border-radius: 3px; margin-bottom: 10px;"><strong>Notes:</strong> {notes_str}</div>\n'
    
    # Title (with link if available)
    if article_url:
        html += f'  <div style="font-size: 16px; font-weight: bold; color: #2c5aa0; margin: 10px 0;"><a href="{article_url}" target="_blank" style="color: #2c5aa0; text-decoration: none;">{title}</a></div>\n'
    else:
        html += f'  <div style="font-size: 16px; font-weight: bold; color: #2c5aa0; margin: 10px 0;">{title}</div>\n'
    
    # Authors
    if authors_str:
        html += f'  <div style="color: #666; font-style: italic; margin-bottom: 8px;">{authors_str}</div>\n'
    
    # Journal info
    html += f'  <div style="background: #f5f5f5; padding: 5px 10px; border-radius: 3px; display: inline-block; margin-bottom: 8px;">{published_in} ({pub_date})</div>\n'
    
    # Added by and Zotero link
    html += f'  <div style="color: #666; font-size: 14px; margin-top: 10px;">Added by: <strong>{added_by}</strong>'
    if alt_link:
        html += f' • <a href="{alt_link}" target="_blank" style="color: #1a73e8; text-decoration: none;">View in Zotero</a>'
    html += '</div>\n'
    
    html += '</div>\n'
    
    return html

def create_html_email(publications_html):
    """Create complete HTML email with basic styling"""
    html_email = f"""
<html>
<head>
    <style>
        body {{ 
            font-family: Arial, sans-serif; 
            line-height: 1.5; 
            color: #333; 
            max-width: 800px; 
            margin: 0 auto; 
            padding: 20px; 
        }}
        a {{ color: #1a73e8; }}
        a:hover {{ text-decoration: underline; }}
    </style>
</head>
<body>
    <h2 style="color: #2c5aa0; border-bottom: 2px solid #2c5aa0; padding-bottom: 10px;">Zotero Update</h2>
    {publications_html}
</body>
</html>
"""
    return html_email

# ------------------------------------------------------------------------------
def retry_with_backoff(func, max_retries=5, initial_delay=1):
    """
    Retry a function with exponential backoff.
    
    Args:
        func: Function to retry
        max_retries: Maximum number of retries
        initial_delay: Initial delay in seconds
    """
    for attempt in range(max_retries):
        try:
            return func()
        except SlackApiError as e:
            if e.response.get("error") == "ratelimited":
                if attempt == max_retries - 1:
                    raise  # Last attempt failed
                delay = initial_delay * (2 ** attempt)  # Exponential backoff
                logging.warning(f"Rate limited by Slack API. Retrying in {delay} seconds...")
                time.sleep(delay)
            else:
                raise

def split_mrkdwn_for_blocks(text, max_chars=3000):
    """Split Slack mrkdwn text into <= max_chars chunks so Block Kit sections never overflow."""
    if len(text) <= max_chars:
        return [text]

    chunks = []
    remaining = text
    while remaining:
        if len(remaining) <= max_chars:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_chars)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_chars)
        if split_at <= 0:
            split_at = max_chars
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip("\n")
    return [chunk for chunk in chunks if chunk]


def build_slack_blocks(message_text, include_top_divider=True):
    """Build Slack Block Kit blocks with an optional leading horizontal rule divider."""
    blocks = []
    if include_top_divider:
        blocks.append({"type": "divider"})
    for chunk in split_mrkdwn_for_blocks(message_text):
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": chunk,
                },
            }
        )
    return blocks


SLACK_PUBLIC_CHANNEL_ID_PATTERN = re.compile(r"^C[A-Z0-9]{6,}$")


def post_to_slack(token, channel, header_message, publication_messages):
    """
    Post a message to Slack that includes a header (with current timestamp, elapsed time, and count)
    and then posts each publication message individually with a leading horizontal divider
    and a 0.5 second delay between posts.

    Returns a tuple (success_count, failure_count).
    """
    client = WebClient(token=token)
    success_count = 0
    failure_count = 0

    # conversations.join only accepts public channel IDs (e.g. C0123456789), not channel names.
    if SLACK_PUBLIC_CHANNEL_ID_PATTERN.match(str(channel).strip()):
        def join_channel():
            return client.conversations_join(channel=channel)

        try:
            join_response = retry_with_backoff(join_channel)
            if join_response.get("ok"):
                logging.info(f"Joined channel {channel} successfully.")
        except SlackApiError as e:
            if e.response.get("error") == "already_in_channel":
                logging.info(f"Already a member of channel {channel}.")
            else:
                logging.warning(f"Could not join channel {channel}: {e.response.get('error')}")
    else:
        logging.debug(
            f"Channel '{channel}' is a channel name rather than a C... ID; skipping conversations_join."
        )
    
    # Post the header message first.
    header_blocks = build_slack_blocks(header_message, include_top_divider=False)

    def post_header():
        return client.chat_postMessage(
            channel=channel,
            text=header_message,
            blocks=header_blocks,
            unfurl_links=False,
            unfurl_media=False,
        )

    try:
        response = retry_with_backoff(post_header)
        if response.get("ok"):
            success_count += 1
            logging.info("Posted header message to Slack successfully.")
        else:
            failure_count += 1
            logging.error("Failed to post header message: " + str(response))
    except SlackApiError as e:
        failure_count += 1
        logging.error("Error posting header message: " + e.response.get("error"))

    # Post each publication message individually with a horizontal divider and delay
    for pub_msg in publication_messages:
        time.sleep(0.5)  # Pause for 0.5 seconds between posts
        pub_blocks = build_slack_blocks(pub_msg, include_top_divider=True)

        def post_message():
            return client.chat_postMessage(
                channel=channel,
                text=pub_msg,
                blocks=pub_blocks,
                unfurl_links=False,
                unfurl_media=False,
            )

        try:
            response = retry_with_backoff(post_message)
            if response.get("ok"):
                success_count += 1
                logging.info("Posted publication message to Slack successfully.")
            else:
                failure_count += 1
                logging.error("Failed to post publication message: " + str(response))
        except SlackApiError as e:
            failure_count += 1
            logging.error("Error posting publication message: " + e.response.get("error"))
    
    return success_count, failure_count

def get_slack_users_depr(slack_token):
    """Fetch Slack users and return a DataFrame with display_name_normalized and id."""
    client = WebClient(token=slack_token)
    
    def fetch_users():
        return client.users_list()
    
    response = retry_with_backoff(fetch_users)

    members = []
    for member in response.get('members', []):
        if not member.get('deleted'):
            profile = member.get("profile", {})
            display_name = profile.get("display_name_normalized")
            user_id = member.get("id")
            if display_name and user_id:
                members.append({"display_name_normalized": display_name, "id": user_id})

    # Convert the list of members to a DataFrame
    members_df = pd.DataFrame(members)
    return members_df

def get_slack_users_df(slack_ids_url):
    """Fetch Slack users and return a DataFrame with display_name_normalized and id."""
    slack_users_df = pd.read_csv(slack_ids_url)
    slack_users_df = slack_users_df[["Names", "ID"]].rename(columns={"Names": "display_name_normalized", "ID": "id"})
    logging.info(f"Loaded slack user df with shape: {slack_users_df.shape}")
    return slack_users_df

def send_update_emails(
    sender_email,
    app_password,
    receiver_email_list,
    subject,
    plain_text,
    html_email_content,
    channel,
    max_retries=3,
    initial_delay=2,
):
    """
    Send HTML + plain-text update emails over a single reused SMTP session with
    retry/backoff so transient SMTP glitches do not crash the process mid-run.

    Returns (sent_count, failure_count).
    """
    if not receiver_email_list:
        return 0, 0

    pending = list(receiver_email_list)
    sent_count = 0

    for attempt in range(max_retries):
        failed_this_attempt = []
        try:
            with smtplib.SMTP(host="smtp.gmail.com", port=587, timeout=30) as server:
                server.starttls()
                server.login(sender_email, app_password)

                for idx, receiver_email in enumerate(pending):
                    masked_receiver_email = mask_email_for_logging(receiver_email)
                    msg = MIMEMultipart("alternative")
                    msg["From"] = sender_email
                    msg["To"] = receiver_email
                    msg["Subject"] = subject
                    msg.attach(MIMEText(plain_text, "plain"))
                    msg.attach(MIMEText(html_email_content, "html"))

                    logging.info(
                        f"Sending email for channel '{channel}' to '{masked_receiver_email}' with subject '{subject}'."
                    )
                    try:
                        send_result = server.send_message(msg)
                        if send_result:
                            masked_send_result = {
                                mask_email_for_logging(refused_email): refusal_details
                                for refused_email, refusal_details in send_result.items()
                            }
                            logging.warning(
                                f"Email send returned refused recipients for channel '{channel}': {masked_send_result}"
                            )
                            failed_this_attempt.append(receiver_email)
                        else:
                            sent_count += 1
                            logging.info(
                                f"Email sent successfully for channel '{channel}' to '{masked_receiver_email}'."
                            )
                    except smtplib.SMTPServerDisconnected as e:
                        logging.warning(
                            f"SMTP server disconnected while sending to '{masked_receiver_email}': {e}"
                        )
                        failed_this_attempt.extend(pending[idx:])
                        break
                    except Exception as e:
                        logging.error(
                            f"Error sending email for channel '{channel}' to '{masked_receiver_email}': {e}"
                        )
                        failed_this_attempt.append(receiver_email)
        except Exception as e:
            logging.error(
                f"SMTP connection/login failed on attempt {attempt + 1}/{max_retries} for channel '{channel}': {e}"
            )
            failed_this_attempt = pending

        pending = failed_this_attempt
        if not pending:
            break
        if attempt < max_retries - 1:
            delay = initial_delay * (2 ** attempt)
            logging.warning(
                f"Retrying {len(pending)} failed email recipient(s) for channel '{channel}' in {delay}s..."
            )
            time.sleep(delay)

    return sent_count, len(pending)
# ------------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Shadow bot for Zotero publications modified since the last run")
    parser.add_argument("--file_path", required=True,
                        help="Path to the state CSV file with columns: subcollectionID, lastDate, channel, receiverMails")
    parser.add_argument("--zotero_api_key", required=True, help="Zotero API key.")
    parser.add_argument("--zotero_library_id", required=True, help="Zotero library ID.")
    parser.add_argument("--slack_token", required=True,
                        help="Slack Bot User OAuth token (with scopes: chat:write, channels:join, users:read)")
    parser.add_argument("--gmail_password", required=True,
                        help="App password needed to send update emails via Gmail SMTP")
    parser.add_argument("--gmail_sender", default="zotero-bot@example.com",
                        help="Sender Gmail address used for SMTP authentication")
    parser.add_argument("--slack_ids_url", required=True,
                        help="Link to Google sheets that stores the matching between names and slack user IDs")
    parser.add_argument("--test", action="store_true",
                        help="Run in test mode (log formatted publications instead of posting, and do not update state file)")
    parser.add_argument("--log_only", action="store_true",
                        help="Log would-be Slack/email messages instead of sending them, but still update the state file")
    args = parser.parse_args()

    # Validate inputs
    try:
        validate_inputs(args.file_path, args.zotero_api_key, args.zotero_library_id, args.slack_token)
    except Exception as e:
        logging.error(f"Input validation failed: {e}")
        print(f"Input validation failed: {e}")
        sys.exit(1)
        return

    # Initialize Zotero API (assuming library type 'group'; adjust if needed)
    zot = zotero.Zotero(args.zotero_library_id, 'group', args.zotero_api_key)

    # Read state file
    try:
        state_df = pd.read_csv(args.file_path)
    except Exception as e:
        logging.error(f"Failed to read state file '{args.file_path}': {e}")
        print(f"Failed to read state file: {e}")
        sys.exit(1)
        return

    # Verify state file contains required columns.
    for col in ['subcollectionID', 'lastDate', 'channel', 'receiverMails']:
        if col not in state_df.columns:
            msg = f"State file is missing required column: {col}"
            logging.error(msg)
            print(msg)
            sys.exit(1)

    receiver_email_lists = []
    for _, row in state_df.iterrows():
        subcollection_id = row['subcollectionID']
        try:
            receiver_email_lists.append(
                parse_receiver_email_list(row['receiverMails'], subcollection_id)
            )
        except ValueError as e:
            logging.error(str(e))
            print(str(e))
            sys.exit(1)

    # Fetch Slack users for name replacement in notes (if needed)
    if args.test or args.log_only:
        # In test/log-only mode, create an empty DataFrame to avoid external Slack ID fetching.
        slack_users_df = pd.DataFrame(columns=['display_name_normalized', 'id'])
        logging.info("Test/log-only mode: Skipping Slack user fetching")
    else:
        #slack_users_df = get_slack_users_df(args.slack_token)
        slack_users_df = get_slack_users_df(args.slack_ids_url)

    total_publications_found = 0
    total_success = 0
    total_failure = 0
    total_emails_sent = 0
    total_email_failures = 0
    updated_last_dates = []
    shared_parent_cache = {}

    # Process each subcollection from the state file
    for row_position, (_, row) in enumerate(state_df.iterrows()):
        subcollection_id = row['subcollectionID']
        last_date = row['lastDate']  # ISO-formatted string from the state file
        channel = row['channel']

        logging.info(f"Processing subcollection '{subcollection_id}' for channel '{channel}' with lastDate {last_date}.")
        print(f"Processing subcollection {subcollection_id}...")

        # Fetch modified publications for this subcollection
        try:
            new_pubs, latest_change_date = fetch_new_publications(
                zot, subcollection_id, last_date, parent_cache=shared_parent_cache
            )
        except Exception as e:
            logging.error(f"Aborting due to error in fetching publications: {e}")
            sys.exit(1)
        new_count = len(new_pubs)
        total_publications_found += new_count
        logging.info(f"Found {new_count} new publications in subcollection '{subcollection_id}'.")
        print(f"Found {new_count} new publications.")

        success_count = 0
        failure_count = 0
        email_failure_count = 0

        if new_count > 0:
            header_message = create_slack_header(last_date, new_count)
            formatted_publications = [format_publication(pub, zot, slack_users_df) for pub in new_pubs]

            # Post to Slack (or log without sending)
            if args.test or args.log_only:
                mode_label = "Test Mode" if args.test else "Log-only Mode"
                logging.info(f"{mode_label} - Message that would be posted:")
                logging.info(header_message)
                for pub_msg in formatted_publications:
                    logging.info(pub_msg)
                if args.log_only:
                    receiver_email_list = receiver_email_lists[row_position]
                    masked_receivers = [mask_email_for_logging(receiver_email) for receiver_email in receiver_email_list]
                    logging.info(f"Log-only Mode - Emails that would be sent for channel '{channel}' to {masked_receivers}.")
                success_count = 0
            else:
                success_count, failure_count = post_to_slack(args.slack_token, channel, header_message, formatted_publications)

                # Compose mail (reuses cached child notes from format_publication)
                receiver_email_list = receiver_email_lists[row_position]
                today = datetime.now().date()

                publications_html = "".join([format_publication_for_mail_html(pub, zot=zot) for pub in new_pubs])
                html_email_content = create_html_email(publications_html)
                plain_text = "----------\n".join([format_publication_for_mail(pub, zot=zot) for pub in new_pubs])

                sender_email = args.gmail_sender
                subject = f"{str(today)} Zotero Update - {channel}"
                app_password = args.gmail_password

                sent_count, email_failure_count = send_update_emails(
                    sender_email=sender_email,
                    app_password=app_password,
                    receiver_email_list=receiver_email_list,
                    subject=subject,
                    plain_text=plain_text,
                    html_email_content=html_email_content,
                    channel=channel,
                )
                total_emails_sent += sent_count
                total_email_failures += email_failure_count
        else:
            logging.info(
                f"No new publications for subcollection '{subcollection_id}'; skipping Slack and email."
            )
            print("No new publications; skipping Slack and email.")

        total_success += success_count
        total_failure += failure_count

        # Only advance lastDate if Slack delivery had 0 failures for this subcollection.
        if failure_count > 0:
            new_last_date = last_date
            logging.error(
                f"Slack posting had {failure_count} failure(s) for channel '{channel}'; "
                f"preserving previous lastDate {last_date} so missed publications can retry."
            )
        elif new_pubs and latest_change_date:
            new_last_date = latest_change_date.isoformat()
            if new_last_date.endswith("+00:00"):
                new_last_date = new_last_date.replace("+00:00", "Z")
            logging.info(f"Updated lastDate to {new_last_date} based on most recent modified paper or note")
        else:
            new_last_date = last_date

        updated_last_dates.append(new_last_date)


    summary_messages = [
        f"Total new publications found: {total_publications_found}",
        f"Total Slack messages sent: {total_success}",
        f"Total emails sent: {total_emails_sent}",
        f"Total Slack posting failures: {total_failure}",
        f"Total email sending failures: {total_email_failures}",
    ]
    for summary_message in summary_messages:
        logging.info(summary_message)
        print(summary_message)

    # Update state file only if not running in test mode. Log-only mode still updates state.
    if not args.test:
        state_df["lastDate"] = updated_last_dates
        try:
            state_df.to_csv(args.file_path, index=False)
            logging.info(f"State file '{args.file_path}' updated successfully.")
            print("State file updated successfully.")
        except Exception as e:
            logging.error(f"Failed to update state file: {e}")
            print(f"Failed to update state file: {e}")
            sys.exit(1)
    else:
        logging.info("Test mode enabled; state file not updated.")
        print("Test mode: state file not updated.")

    if total_failure > 0 or total_email_failures > 0:
        logging.error(
            f"Exiting with error status due to delivery failures "
            f"(slack_failures={total_failure}, email_failures={total_email_failures})."
        )
        sys.exit(1)

if __name__ == "__main__":
    main()
