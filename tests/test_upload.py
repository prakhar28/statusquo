"""Reading uploaded transcripts: Google Meet's layout, spoken ticket numbers, Word files. No database."""
from __future__ import annotations

import io
import zipfile

import pytest

from statusquo.access import Viewer
from statusquo.store import IndexStore
from statusquo.tickets import word
from statusquo.tickets.upload import UploadError, fix_ticket_keys, parse, segment
from statusquo.tickets.word import WordError, docx_text

STORE = IndexStore()
WORLD, TF = STORE.world, STORE.manifest["ticket_feature"]
OMAR = Viewer("omar", "Omar Haddad", "em", "mobile", frozenset(WORLD["access"]["omar"]))
PROJECTS = {"PLAT", "BILL", "MOB"}

MEET = """Mobile: daily standup (2026-12-28 09:58 GMT-5) - Transcript
Attendees
Jae Park, Omar Haddad
Transcript
00:00:00
Omar Haddad: Morning. Jae, go ahead.
Jae Park: MOB 103 is still blocked. The key is revoked.
00:05:00
Omar Haddad: Okay. I have a call at
10:15 so let's stop.
Jae Park: Bye.
Meeting ended after 00:05:24 👋
This editable transcript was computer generated and might contain errors. People can also change the text after it was created.
"""


def test_a_google_meet_transcript_reads_as_what_people_said():
    want = [("00:00:00", "Omar Haddad", "Morning. Jae, go ahead."),
            ("", "Jae Park", "MOB 103 is still blocked. The key is revoked."),
            ("00:05:00", "Omar Haddad", "Okay. I have a call at 10:15 so let's stop."),
            ("", "Jae Park", "Bye.")]
    for text in (MEET, "\ufeff" + MEET.replace("\n", "\r\n")):      # as Google Docs downloads it
        assert [(x["t"], x["speaker"], x["text"]) for x in parse(text)] == want


def test_talk_about_the_meeting_ending_is_kept():
    text = "Jae Park: The bug report says:\nMeeting ended after 00:05:24 and then the app crashed.\nThis editable transcript was lost."
    assert parse(text)[0]["text"].endswith("then the app crashed. This editable transcript was lost.")


def test_other_formats_still_read():
    assert parse("[00:01] Jae Park: Hi.\n00:02 Omar Haddad: Hello.") == [
        {"t": "00:01", "speaker": "Jae Park", "text": "Hi."}, {"t": "00:02", "speaker": "Omar Haddad", "text": "Hello."}]
    with pytest.raises(UploadError):
        parse("Notes\nAttendees\nJae Park\nTranscript\n00:00:00")


@pytest.mark.parametrize("said, saved", [
    ("MOB 103 is blocked", "MOB-103 is blocked"), ("mob 103 is blocked", "MOB-103 is blocked"),
    ("MOB103, MOB\u2011104 and Mob-105.", "MOB-103, MOB-104 and MOB-105."), ("MOB-103", "MOB-103"),
    ("MOB 999 is new", "MOB-999 is new"),                    # capitals: the project's key is enough
    ("mob 120 tracks it", "MOB-120 tracks it"),              # a ticket only the real Jira has
    ("we bill 30 customers", "we bill 30 customers"), ("the mob 999", "the mob 999"),
    ("a mobile 103", "a mobile 103"), ("HTTP 500 on iOS 18", "HTTP 500 on iOS 18")])
def test_spoken_ticket_numbers(said, saved):
    assert fix_ticket_keys(said, PROJECTS, set(TF) | {"MOB-120"}) == saved


def test_a_spoken_ticket_number_still_decides_who_may_see_the_line():
    lines = parse("Omar Haddad: MOB 103 is blocked.\nGrace Kim: Our bill 104 slipped to March.")
    s = segment(WORLD, TF, OMAR, "Sync", "2026-12-28T12:00:00+00:00", "mobile", lines)
    assert s.dropped == 1 and "MOB-103" in " ".join(k["text"] for k in s.kept)
    assert not any("March" in k["text"] for k in s.kept)


# ---------------------------------------------------------------- Word files

NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
      'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"')


def docx(body: str, head: str = "") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(word.PART, f'<?xml version="1.0" encoding="UTF-8"?>{head}<w:document {NS}><w:body>{body}</w:body></w:document>')
    return out.getvalue()


def paragraphs(text: str) -> str:
    """The speaker's name in a run of its own, as Google Docs writes bold text."""
    out = []
    for row in text.splitlines():
        a, sep, b = row.partition(": ")
        runs = [a + sep, b] if sep else [row]
        out.append("<w:p><w:pPr><w:tabs><w:tab w:val='left'/></w:tabs></w:pPr>"
                   + "".join(f'<w:r><w:t xml:space="preserve">{r}</w:t></w:r>' for r in runs) + "</w:p>")
    return "".join(out)


def test_a_word_file_reads_the_same_as_plain_text():
    assert parse(docx_text(docx(paragraphs(MEET)))) == parse(MEET)


def test_word_breaks_and_duplicate_copies():
    body = ("<w:p><w:r><w:t>Jae Park:</w:t><w:tab/><w:t>MOB</w:t><w:noBreakHyphen/><w:t>103</w:t><w:br/><w:t>is stuck</w:t></w:r>"
            "<mc:AlternateContent><mc:Fallback><w:r><w:t>again</w:t></w:r></mc:Fallback></mc:AlternateContent></w:p>"
            "<w:p><w:del><w:r><w:delText>deleted</w:delText></w:r></w:del></w:p>")
    assert docx_text(docx(body)) == "Jae Park: MOB-103\nis stuck"


def test_hostile_or_broken_word_files_are_refused(monkeypatch):
    entity = docx("<w:p><w:r><w:t>&x;</w:t></w:r></w:p>", '<!DOCTYPE d [<!ENTITY x "boom">]>')
    other = io.BytesIO()
    with zipfile.ZipFile(other, "w") as z:
        z.writestr("hello.txt", "hi")
    for bad in (b"", b"plain text", b"\xd0\xcf\x11\xe0 old .doc", other.getvalue(), entity, docx("<w:p>"), docx("")):
        with pytest.raises(WordError):
            docx_text(bad)
    assert docx_text(docx("<w:sdt>" * 5000 + paragraphs("Jae Park: Hi.") + "</w:sdt>" * 5000)) == "Jae Park: Hi."
    monkeypatch.setattr(word, "MAX_XML", 10_000)
    with pytest.raises(WordError, match="too long"):
        docx_text(docx(paragraphs("a" * 1_000_000)))          # small as a zip, large once unpacked
