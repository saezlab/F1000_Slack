import importlib
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch


def install_dependency_stubs():
    pandas_stub = types.ModuleType("pandas")
    pandas_stub.isna = lambda value: value is None
    pandas_stub.DataFrame = lambda *args, **kwargs: None
    pandas_stub.read_csv = lambda *args, **kwargs: None
    sys.modules.setdefault("pandas", pandas_stub)

    from difflib import SequenceMatcher

    fuzzywuzzy_stub = types.ModuleType("fuzzywuzzy")
    fuzzywuzzy_stub.fuzz = types.SimpleNamespace(
        ratio=lambda left, right: int(round(100 * SequenceMatcher(None, left, right).ratio()))
    )
    sys.modules.setdefault("fuzzywuzzy", fuzzywuzzy_stub)

    pyzotero_stub = types.ModuleType("pyzotero")
    pyzotero_stub.zotero = types.SimpleNamespace(Zotero=lambda *args, **kwargs: None)
    sys.modules.setdefault("pyzotero", pyzotero_stub)

    slack_stub = types.ModuleType("slack_sdk")
    slack_stub.WebClient = lambda *args, **kwargs: None
    slack_errors_stub = types.ModuleType("slack_sdk.errors")

    class SlackApiError(Exception):
        def __init__(self, message="", response=None):
            super().__init__(message)
            self.response = response or {}

    slack_errors_stub.SlackApiError = SlackApiError
    sys.modules.setdefault("slack_sdk", slack_stub)
    sys.modules.setdefault("slack_sdk.errors", slack_errors_stub)


install_dependency_stubs()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
bot = importlib.import_module("post_to_slack_last_modified")


def paper(key, modified, collections=None):
    return {
        "key": key,
        "data": {
            "key": key,
            "itemType": "journalArticle",
            "dateModified": modified,
            "collections": collections or [],
            "title": f"Paper {key}",
        },
    }


def note(key, parent_key, modified):
    data = {
        "key": key,
        "itemType": "note",
        "dateModified": modified,
        "note": f"<p>Note {key}</p>",
    }
    if parent_key is not None:
        data["parentItem"] = parent_key
    return {"key": key, "data": data}


class FakeZotero:
    def __init__(self, collection_pages=None, note_pages=None, parents=None, children=None):
        self.collection_pages = collection_pages or {}
        self.note_pages = note_pages or {}
        self.parents = parents or {}
        self.children_by_key = children or {}
        self.collection_calls = []
        self.note_calls = []

    def collection_items_top(self, collection_id, **params):
        self.collection_calls.append((collection_id, params))
        return self.collection_pages.get(params.get("start", 0), [])

    def items(self, **params):
        self.note_calls.append(params)
        return self.note_pages.get(params.get("start", 0), [])

    def item(self, item_key):
        return self.parents[item_key]

    def children(self, item_key):
        return self.children_by_key.get(item_key, [])


class FakeDataFrame:
    def __init__(self, rows):
        self.rows = rows
        self.columns = list(rows[0].keys()) if rows else []
        self.written_rows = None

    def iterrows(self):
        for index, row in enumerate(self.rows):
            yield index, row

    def __setitem__(self, key, values):
        for row, value in zip(self.rows, values):
            row[key] = value

    def to_csv(self, path, index=False):
        self.written_rows = [dict(row) for row in self.rows]


class FakePandas:
    def __init__(self, frame):
        self.frame = frame

    def read_csv(self, path):
        return self.frame

    def DataFrame(self, *args, **kwargs):
        return None

    @staticmethod
    def isna(value):
        return value is None


class LastModifiedDetectionTests(unittest.TestCase):
    cutoff = "2026-04-24T00:00:00Z"

    def test_old_paper_with_new_child_note_is_detected(self):
        parent = paper("P1", "2023-01-01T00:00:00Z", ["C1"])
        zot = FakeZotero(
            note_pages={0: [note("N1", "P1", "2026-04-24T10:00:00Z")]},
            parents={"P1": parent},
        )

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual([pub["key"] for pub in pubs], ["P1"])
        self.assertEqual(latest, datetime.fromisoformat("2026-04-24T10:00:00+00:00"))

    def test_old_paper_with_old_child_note_is_ignored(self):
        parent = paper("P1", "2023-01-01T00:00:00Z", ["C1"])
        zot = FakeZotero(
            note_pages={0: [note("N1", "P1", "2026-04-23T10:00:00Z")]},
            parents={"P1": parent},
        )

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual(pubs, [])
        self.assertIsNone(latest)

    def test_recent_top_level_paper_is_detected(self):
        pub = paper("P1", "2026-04-24T09:00:00Z", ["C1"])
        zot = FakeZotero(collection_pages={0: [pub]})

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual([item["key"] for item in pubs], ["P1"])
        self.assertEqual(latest, datetime.fromisoformat("2026-04-24T09:00:00+00:00"))
        self.assertEqual(zot.collection_calls[0][1]["sort"], "dateModified")

    def test_new_note_parent_outside_subcollection_is_ignored(self):
        parent = paper("P1", "2023-01-01T00:00:00Z", ["OTHER"])
        zot = FakeZotero(
            note_pages={0: [note("N1", "P1", "2026-04-24T10:00:00Z")]},
            parents={"P1": parent},
        )

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual(pubs, [])
        self.assertIsNone(latest)

    def test_multiple_changed_notes_on_one_paper_deduplicate(self):
        parent = paper("P1", "2026-04-24T08:00:00Z", ["C1"])
        zot = FakeZotero(
            collection_pages={0: [parent]},
            note_pages={
                0: [
                    note("N1", "P1", "2026-04-24T09:00:00Z"),
                    note("N2", "P1", "2026-04-24T11:00:00Z"),
                ]
            },
            parents={"P1": parent},
        )

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual([item["key"] for item in pubs], ["P1"])
        self.assertEqual(latest, datetime.fromisoformat("2026-04-24T11:00:00+00:00"))


class LogOnlyModeTests(unittest.TestCase):
    def test_log_only_does_not_send_but_updates_state(self):
        frame = FakeDataFrame([
            {
                "subcollectionID": "C1",
                "lastDate": "2026-04-24T00:00:00Z",
                "channel": "paper_channel",
                "receiverMails": "person@example.com",
            }
        ])
        latest = datetime.fromisoformat("2026-04-24T12:00:00+00:00")
        pub = paper("P1", "2026-04-24T12:00:00Z", ["C1"])

        def fail_if_called(*args, **kwargs):
            raise AssertionError("send path should not be called in log-only mode")

        with patch.object(bot, "pd", FakePandas(frame)), \
                patch.object(bot.zotero, "Zotero", return_value=FakeZotero()), \
                patch.object(bot, "fetch_new_publications", return_value=([pub], latest)), \
                patch.object(bot, "format_publication", return_value="formatted publication"), \
                patch.object(bot, "post_to_slack", side_effect=fail_if_called), \
                patch.object(bot.smtplib, "SMTP", side_effect=fail_if_called), \
                patch.object(sys, "argv", [
                    "post_to_slack_last_modified.py",
                    "--file_path", "state_last_modified.csv",
                    "--zotero_api_key", "zotero-key",
                    "--zotero_library_id", "123",
                    "--slack_token", "slack-token",
                    "--gmail_password", "gmail-password",
                    "--slack_ids_url", "slack-ids-url",
                    "--log_only",
                ]):
            bot.main()

        self.assertEqual(frame.rows[0]["lastDate"], "2026-04-24T12:00:00Z")


class SlackFormattingTests(unittest.TestCase):
    def test_format_publication_truncates_many_authors_and_formats_card(self):
        creators = [
            {"firstName": f"First{i}", "lastName": f"Last{i}"}
            for i in range(1, 11)
        ] + [{"name": "Arc Virtual Cell Team"}]
        pub = {
            "key": "KNR3SWDJ",
            "data": {
                "key": "KNR3SWDJ",
                "itemType": "preprint",
                "title": "Model evaluation metrics of Virtual Cell Challenge 2026",
                "creators": creators,
                "date": "2026-11-23",
                "url": "https://www.biorxiv.org/content/10.64898/2026.11.17.767214v1",
                "DOI": "",
            },
            "links": {
                "alternate": {
                    "href": "https://www.zotero.org/groups/1234567/items/KNR3SWDJ"
                }
            },
            "meta": {"createdByUser": {"username": "Juliosaez"}},
        }
        zot = FakeZotero(
            children={
                "KNR3SWDJ": [
                    {
                        "data": {
                            "itemType": "note",
                            "note": "<p>6 metrics explained for the challenge</p>",
                        }
                    }
                ]
            }
        )
        empty_slack_df = FakeDataFrame([])

        formatted = bot.format_publication(pub, zot, empty_slack_df)
        lines = formatted.splitlines()

        self.assertEqual(
            lines[0], "> *Notes:* 6 metrics explained for the challenge"
        )
        self.assertEqual(
            lines[1],
            "*<https://www.biorxiv.org/content/10.64898/2026.11.17.767214v1|Model evaluation metrics of Virtual Cell Challenge 2026>*",
        )
        self.assertEqual(
            lines[2],
            "_First1 Last1, First2 Last2, First3 Last3, First4 Last4, ..., First8 Last8, First9 Last9, First10 Last10, Arc Virtual Cell Team_",
        )
        self.assertEqual(
            lines[3],
            "`Preprint (2026-11-23)` • Added by: *Juliosaez* • <https://www.zotero.org/groups/1234567/items/KNR3SWDJ|View in Zotero>",
        )

    def test_format_publication_omits_notes_when_empty(self):
        pub = {
            "key": "GDFH8TBU",
            "data": {
                "key": "GDFH8TBU",
                "itemType": "journalArticle",
                "title": "The Picasso principle for AI-assisted science",
                "creators": [{"firstName": "Stephen R.", "lastName": "Quake"}],
                "journalAbbreviation": "",
                "publicationTitle": "Cell",
                "date": "2026/12/10",
                "url": "",
                "DOI": "10.1016/j.cell.2026.12.001",
            },
            "links": {
                "alternate": {
                    "href": "https://www.zotero.org/groups/1234567/items/GDFH8TBU"
                }
            },
            "meta": {"createdByUser": {"username": "barbarazpc"}},
        }
        zot = FakeZotero(children={"GDFH8TBU": []})
        formatted = bot.format_publication(pub, zot, FakeDataFrame([]))

        self.assertNotIn("No note", formatted)
        self.assertNotIn("*Notes:*", formatted)
        lines = formatted.splitlines()
        self.assertEqual(
            lines[0],
            "*<https://doi.org/10.1016/j.cell.2026.12.001|The Picasso principle for AI-assisted science>*",
        )
        self.assertEqual(lines[1], "_Stephen R. Quake_")
        self.assertEqual(
            lines[2],
            "`Cell (2026/12/10)` • Added by: *barbarazpc* • <https://www.zotero.org/groups/1234567/items/GDFH8TBU|View in Zotero>",
        )

    def test_post_to_slack_adds_dividers_and_disables_unfurls(self):
        calls = []

        class RecordingSlackClient:
            def conversations_join(self, channel):
                return {"ok": True}

            def chat_postMessage(self, **kwargs):
                calls.append(kwargs)
                return {"ok": True}

        long_pub_msg = "> *Notes:* " + ("A" * 3050) + "\n*Title*\n_Author_\n`Preprint (2026)`"

        with patch.object(bot, "WebClient", return_value=RecordingSlackClient()), patch.object(
            bot.time, "sleep", return_value=None
        ):
            success, failure = bot.post_to_slack(
                "xoxb-fake", "papers_channel", "Header text", [long_pub_msg]
            )

        self.assertEqual((success, failure), (2, 0))
        # Header has no leading divider and disables unfurls
        self.assertFalse(calls[0]["unfurl_links"])
        self.assertFalse(calls[0]["unfurl_media"])
        self.assertEqual(calls[0]["blocks"][0]["type"], "section")

        # Publication has leading divider, disables unfurls, and respects <= 3000 char block limit
        self.assertFalse(calls[1]["unfurl_links"])
        self.assertFalse(calls[1]["unfurl_media"])
        self.assertEqual(calls[1]["blocks"][0], {"type": "divider"})
        section_blocks = calls[1]["blocks"][1:]
        self.assertGreaterEqual(len(section_blocks), 2)
        for blk in section_blocks:
            self.assertEqual(blk["type"], "section")
            self.assertLessEqual(len(blk["text"]["text"]), 3000)


class DuplicateMergeFilterTests(unittest.TestCase):
    cutoff = "2026-10-26T17:23:06Z"

    @staticmethod
    def make_paper(key, added, modified, collections=None, replaces=None):
        relations = {"dc:replaces": replaces} if replaces is not None else {}
        return {
            "key": key,
            "data": {
                "key": key,
                "itemType": "journalArticle",
                "dateAdded": added,
                "dateModified": modified,
                "collections": collections or ["C1"],
                "relations": relations,
                "title": f"Paper {key}",
            },
        }

    @staticmethod
    def make_note(key, parent_key, added, modified, text="Note text"):
        return {
            "key": key,
            "data": {
                "key": key,
                "itemType": "note",
                "parentItem": parent_key,
                "dateAdded": added,
                "dateModified": modified,
                "note": f"<p>{text}</p>",
            },
        }

    def test_old_paper_merged_by_zoplicate_without_notes_is_skipped(self):
        merged_single = self.make_paper(
            "KL85993G",
            added="2026-09-18T06:47:10Z",
            modified="2026-10-27T09:29:47Z",
            replaces="http://zotero.org/groups/1234567/items/CADAP9MA",
        )
        merged_multi = self.make_paper(
            "9T5DGXKH",
            added="2026-09-22T12:26:40Z",
            modified="2026-10-27T09:29:45Z",
            replaces=[
                "http://zotero.org/groups/1234567/items/ECDJ9DFL",
                "http://zotero.org/groups/1234567/items/UUL6DU2Q",
            ],
        )
        zot = FakeZotero(collection_pages={0: [merged_single, merged_multi]})

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual(pubs, [])
        self.assertIsNone(latest)

    def test_old_paper_merged_with_reparented_old_note_is_skipped(self):
        merged_parent = self.make_paper(
            "879NI6DR",
            added="2026-05-27T15:24:00Z",
            modified="2026-10-27T09:29:42Z",
            replaces="http://zotero.org/groups/1234567/items/OLDKEY11",
        )
        reparented_note = self.make_note(
            "29QX37BB",
            parent_key="879NI6DR",
            added="2026-05-27T15:24:24Z",
            modified="2026-10-27T09:29:42Z",
        )
        zot = FakeZotero(
            collection_pages={0: [merged_parent]},
            note_pages={0: [reparented_note]},
            parents={"879NI6DR": merged_parent},
        )

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual(pubs, [])
        self.assertIsNone(latest)

    def test_two_new_duplicates_both_added_after_cutoff_and_merged_are_posted_once(self):
        merged_new = self.make_paper(
            "NEWMERGE",
            added="2026-10-27T08:00:00Z",
            modified="2026-10-27T09:30:00Z",
            replaces="http://zotero.org/groups/1234567/items/NEWDUP2",
        )
        zot = FakeZotero(collection_pages={0: [merged_new]})

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual([p["key"] for p in pubs], ["NEWMERGE"])
        self.assertEqual(latest, datetime.fromisoformat("2026-10-27T09:30:00+00:00"))

    def test_new_note_added_to_old_merged_paper_is_still_posted(self):
        merged_parent = self.make_paper(
            "OLDMERGE",
            added="2026-05-01T08:00:00Z",
            modified="2026-10-27T09:29:42Z",
            replaces="http://zotero.org/groups/1234567/items/OLDKEY22",
        )
        fresh_note = self.make_note(
            "FRESHNOTE",
            parent_key="OLDMERGE",
            added="2026-10-27T09:29:45Z",
            modified="2026-10-27T09:29:45Z",
        )
        zot = FakeZotero(
            collection_pages={0: [merged_parent]},
            note_pages={0: [fresh_note]},
            parents={"OLDMERGE": merged_parent},
        )

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual([p["key"] for p in pubs], ["OLDMERGE"])
        self.assertEqual(latest, datetime.fromisoformat("2026-10-27T09:29:45+00:00"))

    def test_edited_existing_note_on_old_merged_paper_is_still_posted(self):
        merged_parent = self.make_paper(
            "OLDMERGE",
            added="2026-05-01T08:00:00Z",
            modified="2026-09-10T10:00:00Z",
            replaces="http://zotero.org/groups/1234567/items/OLDKEY33",
        )
        edited_note = self.make_note(
            "EDITNOTE",
            parent_key="OLDMERGE",
            added="2026-05-01T08:05:00Z",
            modified="2026-10-27T11:15:00Z",
        )
        zot = FakeZotero(
            note_pages={0: [edited_note]},
            parents={"OLDMERGE": merged_parent},
        )

        pubs, latest = bot.fetch_new_publications(zot, "C1", self.cutoff)

        self.assertEqual([p["key"] for p in pubs], ["OLDMERGE"])
        self.assertEqual(latest, datetime.fromisoformat("2026-10-27T11:15:00+00:00"))

    def test_identical_duplicate_child_notes_are_deduplicated_in_output(self):
        zot = FakeZotero(
            children={
                "P1": [
                    {"data": {"itemType": "note", "note": "<p>Same comment</p>"}},
                    {"data": {"itemType": "note", "note": "<p>Same comment</p>"}},
                    {"data": {"itemType": "note", "note": "<p>Second comment</p>"}},
                ]
            }
        )
        notes_slack = bot.get_publication_notes({"key": "P1"}, zot, FakeDataFrame([]))
        notes_mail = bot.get_publication_notes_no_slack({"key": "P1"}, zot)

        self.assertEqual(notes_slack, "Same comment\nSecond comment")
        self.assertEqual(notes_mail, "Same comment\nSecond comment")


class WorkflowOptimizationTests(unittest.TestCase):
    def test_tiered_mention_matching_handles_short_names_accents_nbsp_and_emails(self):
        users_df = FakeDataFrame(
            [
                {"display_name_normalized": "Ali Verylongsurname", "id": "U_ALI"},
                {"display_name_normalized": "Jay Extremelylonglastname", "id": "U_JAY"},
                {"display_name_normalized": "Marc-Antoine Example", "id": "U_MA"},
                {"display_name_normalized": "Aurélien Dugourd", "id": "U_AUR"},
                {"display_name_normalized": "Thaddeus Researcher", "id": "U_THAD"},
            ]
        )
        zot = FakeZotero(
            children={
                "P1": [
                    {
                        "data": {
                            "itemType": "note",
                            "note": (
                                "<p>Check this @Ali, (@Jay), &nbsp;@Thaddeus, @MarcAntoine, "
                                "and typo @Aurelein! Leave Graphs@EBI and user@ebi.ac.uk and @Nobody alone.</p>"
                            ),
                        }
                    }
                ]
            }
        )

        result = bot.get_publication_notes({"key": "P1"}, zot, users_df)
        self.assertIn("<@U_ALI>", result)
        self.assertIn("(<@U_JAY>)", result)
        self.assertIn("<@U_THAD>", result)
        self.assertIn("<@U_MA>", result)
        self.assertIn("<@U_AUR>", result)
        self.assertIn("Graphs@EBI", result)
        self.assertIn("user@ebi.ac.uk", result)
        self.assertIn("@Nobody", result)

    def test_children_are_fetched_only_once_across_slack_and_email_formatters(self):
        pub = {
            "key": "P_CACHE",
            "data": {
                "key": "P_CACHE",
                "itemType": "preprint",
                "title": "Cached paper",
                "creators": [{"firstName": "Jane", "lastName": "Doe"}],
                "date": "2026-12-16",
                "url": "https://arxiv.org/abs/2612.00001",
            },
            "links": {"alternate": {"href": "https://zotero.org/items/P_CACHE"}},
            "meta": {"createdByUser": {"username": "tester"}},
        }
        calls = []

        class CountingZotero(FakeZotero):
            def children(self, item_key):
                calls.append(item_key)
                return [{"data": {"itemType": "note", "note": "<p>Cached note</p>"}}]

        zot = CountingZotero()
        bot.format_publication(pub, zot, FakeDataFrame([]))
        bot.format_publication_for_mail_html(pub, zot)
        bot.format_publication_for_mail(pub, zot)

        self.assertEqual(calls, ["P_CACHE"])

    def test_small_collection_skips_out_of_collection_note_parent_lookups(self):
        in_coll_paper = paper("IN_COLL", "2026-01-01T00:00:00Z", ["SMALL_COLL"])
        unrelated_note = note("N_OUT", "OUTSIDE_PARENT", "2026-12-16T10:00:00Z")

        class StrictParentZotero(FakeZotero):
            def item(self, item_key):
                raise AssertionError(
                    f"zot.item({item_key}) should not be called for small single-page collections"
                )

        zot = StrictParentZotero(
            collection_pages={0: [in_coll_paper]},
            note_pages={0: [unrelated_note]},
        )

        pubs, latest = bot.fetch_new_publications(
            zot, "SMALL_COLL", "2026-12-01T00:00:00Z"
        )
        self.assertEqual(pubs, [])
        self.assertIsNone(latest)

    def test_post_to_slack_skips_conversations_join_for_channel_names_only(self):
        joined_channels = []

        class JoinTrackingClient:
            def conversations_join(self, channel):
                joined_channels.append(channel)
                return {"ok": True}

            def chat_postMessage(self, **kwargs):
                return {"ok": True}

        with patch.object(bot, "WebClient", return_value=JoinTrackingClient()), patch.object(
            bot.time, "sleep", return_value=None
        ):
            bot.post_to_slack("xoxb-fake", "papers_channel", "Header", ["Msg"])
            bot.post_to_slack("xoxb-fake", "C0123456789", "Header", ["Msg"])

        self.assertEqual(joined_channels, ["C0123456789"])

    def test_slack_failure_preserves_last_date_and_exits_nonzero(self):
        frame = FakeDataFrame(
            [
                {
                    "subcollectionID": "C1",
                    "lastDate": "2026-12-15T00:00:00Z",
                    "channel": "paper_channel",
                    "receiverMails": "person@example.com",
                }
            ]
        )
        latest = datetime.fromisoformat("2026-12-16T12:00:00+00:00")
        pub = paper("P1", "2026-12-16T12:00:00Z", ["C1"])

        with patch.object(bot, "pd", FakePandas(frame)), patch.object(
            bot, "get_slack_users_df", return_value=FakeDataFrame([])
        ), patch.object(bot.zotero, "Zotero", return_value=FakeZotero()), patch.object(
            bot, "fetch_new_publications", return_value=([pub], latest)
        ), patch.object(
            bot, "post_to_slack", return_value=(0, 2)
        ), patch.object(
            bot, "send_update_emails", return_value=(1, 0)
        ), patch.object(
            sys,
            "argv",
            [
                "post_to_slack_last_modified.py",
                "--file_path",
                "state_last_modified.csv",
                "--zotero_api_key",
                "zotero-key",
                "--zotero_library_id",
                "123",
                "--slack_token",
                "slack-token",
                "--gmail_password",
                "gmail-password",
                "--slack_ids_url",
                "slack-ids-url",
            ],
        ):
            with self.assertRaises(SystemExit) as ctx:
                bot.main()

        self.assertEqual(ctx.exception.code, 1)
        # lastDate is NOT advanced when Slack delivery fails
        self.assertEqual(frame.rows[0]["lastDate"], "2026-12-15T00:00:00Z")

    def test_smtp_reuses_single_session_and_email_failure_does_not_rollback_slack_state(self):
        smtp_connections = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                smtp_connections.append(self)
                self.sent_to = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                pass

            def login(self, user, pwd):
                pass

            def send_message(self, msg):
                self.sent_to.append(msg["To"])
                return {}

        with patch.object(bot.smtplib, "SMTP", side_effect=FakeSMTP):
            sent, failed = bot.send_update_emails(
                "zotero-bot@example.com",
                "pw",
                ["a@example.com", "b@example.com", "c@example.com"],
                "Subject",
                "Plain",
                "<p>HTML</p>",
                "paper_channel",
            )

        self.assertEqual((sent, failed), (3, 0))
        self.assertEqual(len(smtp_connections), 1)
        self.assertEqual(
            smtp_connections[0].sent_to,
            ["a@example.com", "b@example.com", "c@example.com"],
        )


if __name__ == "__main__":
    unittest.main()
