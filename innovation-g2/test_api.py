"""API and prediction tests (run combined_model.py first, then pytest)."""

import base64
import hashlib
import io
import json
import re
import time
import zipfile

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient

# Importing main puts the model folder on sys.path before the rest of the
# project modules are imported.
from main import app
import agent
import attachments
import extract
import predict
from malware_engine.features import apk_features

# Every chat call needs a configured model server. The tests point at a mock transport and
# set placeholder values in the environment, so they never use the real .env (which may hold
# a real key) and never reach a real server.
LLM_NAMES = {"BASE_URL": "LLM_BASE_URL", "MODEL": "LLM_MODEL",
             "API_KEY": "LLM_API_KEY", "TIMEOUT": "LLM_TIMEOUT"}


@pytest.fixture(autouse=True)
def llm(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.delenv("LLM_TIMEOUT", raising=False)


@pytest.fixture
def set_llm(monkeypatch):
    """Change LLM settings for the current test: set_llm(API_KEY="") unsets (empty means unset)."""
    def change(**values):
        for name, value in values.items():
            if value in ("", None):
                monkeypatch.delenv(LLM_NAMES[name], raising=False)
            else:
                monkeypatch.setenv(LLM_NAMES[name], str(value))
    return change


# pictures


def make_png(text="WIN a FREE prize now click the link"):
    """Small PNG with the text drawn on it, built without Pillow."""
    doc = pymupdf.open()
    page = doc.new_page(width=520, height=140)
    page.insert_text((20, 70), text, fontsize=18)
    return page.get_pixmap().tobytes("png")


def test_detect_kind_recognises_a_picture():
    assert attachments.detect_kind(make_png(), "shot.png") == "image"
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 40
    assert attachments.detect_kind(jpeg, "photo.jpg") == "image"


def test_inspect_image_builds_a_data_url_without_reading_the_text():
    attachment = attachments.inspect(make_png(), "shot.png")
    assert attachment.kind == "image"
    assert attachment.image["data_url"].startswith("data:image/")
    assert "base64," in attachment.image["data_url"]
    # The vision model is the only reader; the server does no OCR.
    assert attachment.text == ""
    assert any("vision model" in note for note in attachment.notes)


def test_image_content_is_sent_as_an_image_part():
    attachment = attachments.inspect(make_png(), "shot.png")
    attachment.image["question"] = "what is this?"
    content = attachment.user_content()
    assert content[0]["type"] == "text"
    assert content[0]["text"] == "what is this?"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/")


def test_a_text_attachment_has_no_image_part():
    attachment = attachments.inspect(b"hello there", "a.txt")
    assert attachment.user_content() is None


def test_scan_image_needs_a_transcription_from_the_assistant():
    """An unread picture has nothing to score until the model supplies text."""
    attachment = attachments.inspect(make_png(), "shot.png")
    with pytest.raises(ValueError) as error:
        attachments.scan(attachment)
    assert "scan_attachment" in str(error.value)


def test_spam_file_reply_uses_one_shape_for_every_reader():
    attachment = attachments.inspect(make_png(), "shot.png")
    reading = "WIN a FREE prize now, click the link to claim your reward"
    reply = predict.spam_file_reply(reading, attachment, "model transcription")
    assert reply["kind"] == "spam"
    assert reply["verdict"] == "SPAM"
    assert reply["filename"] == "shot.png"
    assert reply["size"] == attachment.size
    assert reply["sha256"] == attachment.sha256
    assert reply["scored_on"] == "model transcription"


def test_large_picture_is_downscaled():
    doc = pymupdf.open()
    page = doc.new_page(width=4000, height=1000)
    page.insert_text((40, 500), "wide picture", fontsize=90)
    png = page.get_pixmap().tobytes("png")
    attachment = attachments.inspect(png, "wide.png")
    payload = attachment.image["data_url"].split("base64,", 1)[1]
    shrunk = base64.b64decode(payload)
    assert len(shrunk) < len(png)
    pix = pymupdf.Pixmap(shrunk)
    assert max(pix.width, pix.height) <= attachments.MAX_IMAGE_SIDE


def test_chat_sends_a_picture_as_an_image_part(monkeypatch):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=text_reply("a screenshot of a prize email"))

    attachment = attachments.inspect(make_png(), "shot.png")
    reply = agent.chat("what is in this?", client=fake_client(handler),
                       attachment=attachment)

    user = sent[-1]["messages"][-1]
    assert isinstance(user["content"], list)
    assert user["content"][1]["type"] == "image_url"
    assert "what is in this?" in user["content"][0]["text"]
    assert reply["reply"] == "a screenshot of a prize email"


def test_chat_offers_the_picture_rules_only_for_an_image(monkeypatch):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=text_reply("ok"))

    agent.chat("hi", client=fake_client(handler),
               attachment=attachments.inspect(b"hello", "a.txt"))
    assert "you can see it directly" not in sent[-1]["messages"][0]["content"]

    agent.chat("hi", client=fake_client(handler),
               attachment=attachments.inspect(make_png(), "shot.png"))
    assert "you can see it directly" in sent[-1]["messages"][0]["content"]


def test_the_picture_rules_ask_for_text_then_the_spam_model(monkeypatch):
    """Assistant's job on an image: read the text, then score it."""
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=text_reply("ok"))

    agent.chat("what is this?", client=fake_client(handler),
               attachment=attachments.inspect(make_png(), "shot.png"))
    system = sent[-1]["messages"][0]["content"]
    assert "turn the picture into a message" in system
    assert "call `scan_attachment`" in system
    assert "not evidence of malware" in system


def test_scan_upload_sends_a_picture_to_the_assistant_tab():
    """Reading a screenshot is the Assistant's job; the scan route doesn't do it."""
    doc = pymupdf.open()
    page = doc.new_page(width=520, height=140)
    page.insert_text((20, 70), "WIN a FREE prize now click the link", fontsize=18)
    png = page.get_pixmap().tobytes("png")
    result = upload(png, "shot.png")
    assert "error" in result
    assert "Assistant tab" in result["error"]


def pdf_with_text(text="WIN a FREE prize now, click http://evil.example/claim",
                  links=True):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    if links:
        page.insert_link({"kind": pymupdf.LINK_URI,
                          "from": pymupdf.Rect(72, 100, 200, 120),
                          "uri": "http://evil.example/claim"})
    return doc.tobytes()


def minimal_pe():
    """DOS header with the PE signature where pefile looks for it."""
    header = bytearray(0x40 + 4 + 20)
    header[0:2] = b"MZ"
    header[0x3C:0x40] = (0x40).to_bytes(4, "little")
    header[0x40:0x44] = b"PE\x00\x00"
    return bytes(header)


def test_inspect_pdf_reads_text_links_and_metadata():
    attachment = attachments.inspect(pdf_with_text(), "mail.pdf")
    assert attachment.kind == "pdf"
    assert attachment.pages == 1
    assert "WIN a FREE prize" in attachment.text
    assert attachment.links == ["http://evil.example/claim"]
    summary = attachment.summary()
    assert summary["sha256"] == hashlib.sha256(attachment.data).hexdigest()
    assert summary["size"] == len(attachment.data)
    # Only a description of the bytes goes in.
    assert "data" not in summary and "text" not in summary


def test_inspect_pdf_notes_embedded_files():
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "hi")
    doc.embfile_add("evil.js", b"app.alert(1)")
    attachment = attachments.inspect(doc.tobytes(), "e.pdf")
    assert any("embedded file" in note for note in attachment.notes)
    assert any("active content" in note for note in attachment.notes)


def test_inspect_text_email_and_html():
    plain = attachments.inspect(b"WIN a FREE prize", "m.txt")
    assert plain.kind == "text" and plain.text == "WIN a FREE prize"

    eml = (b"From: a@b.com\nSubject: Prize\nContent-Type: text/plain\n\n"
           b"WIN a FREE prize, click http://evil.example\n")
    email = attachments.inspect(eml, "m.eml")
    assert email.kind == "email"
    assert "Subject: Prize" in email.text
    assert "http://evil.example" in email.links

    markup = attachments.inspect(
        b"<html><body><p>WIN</p><script>x()</script>"
        b"<a href=\"http://e.example\">c</a></body></html>", "p.html")
    assert markup.kind == "html"
    assert "WIN" in markup.text
    assert "http://e.example" in markup.links
    assert any("script" in note for note in markup.notes)


def test_inspect_rejects_empty_unsupported_and_encrypted():
    with pytest.raises(attachments.UnsupportedFile):
        attachments.inspect(b"", "x.bin")
    # Binary files now become attachments so the assistant can route them
    # through scan_uploaded_file instead of being rejected at upload time.
    assert attachments.inspect(b"\x00\x01 binary", "x.bin").kind == "binary"

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "secret")
    encrypted = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256,
                            owner_pw="o", user_pw="u")
    with pytest.raises(ValueError):
        attachments.inspect(encrypted, "enc.pdf")


def test_inspect_never_writes_to_disk(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("inspect wrote a file")

    monkeypatch.setattr(io, "open", refuse, raising=False)
    attachment = attachments.inspect(pdf_with_text(), "mail.pdf")
    assert attachment.text


def test_file_tools_refuse_without_an_attachment():
    for name in agent.ATTACHMENT_TOOL_NAMES:
        assert "no file is attached" in agent.run_tool(name, {})["error"]


def test_read_attachment_text_paginates():
    attachment = attachments.inspect(b"abcdefghij", "a.txt")
    first = agent.run_tool("read_attachment_text",
                           {"offset": 0, "limit": 4}, attachment)
    assert first["text"] == "abcd" and first["next_offset"] == 4
    second = agent.run_tool("read_attachment_text",
                            {"offset": 4, "limit": 4}, attachment)
    assert second["text"] == "efgh" and second["next_offset"] == 8
    last = agent.run_tool("read_attachment_text",
                          {"offset": 8, "limit": 4}, attachment)
    assert last["text"] == "ij" and last["next_offset"] is None
    assert last["total_chars"] == 10


def test_read_attachment_text_caps_the_limit():
    attachment = attachments.inspect(b"x" * 20000, "a.txt")
    reply = agent.run_tool("read_attachment_text",
                           {"offset": 0, "limit": 999999}, attachment)
    assert reply["returned"] == agent.ATTACHMENT_TEXT_CHUNK


def test_scan_attachment_uses_the_spam_model_for_text():
    attachment = attachments.inspect(
        b"WIN a FREE prize now, click the link to claim your reward", "m.txt")
    reply = agent.run_tool("scan_attachment", {}, attachment)
    assert reply["verdict"] == "SPAM"
    assert reply["filename"] == "m.txt"


def test_scan_attachment_scores_the_text_the_model_read():
    """A picture is scored from the transcription the model passes in."""
    attachment = attachments.inspect(make_png("hello there friend"), "shot.png")
    reading = "WIN a FREE prize now, click the link to claim your reward"
    reply = agent.run_tool("scan_attachment", {"text": reading}, attachment)
    assert reply["verdict"] == "SPAM"
    assert reply["kind"] == "spam"
    assert "model read from the picture" in reply["scored_on"]


def test_scan_attachment_refuses_an_empty_reading():
    attachment = attachments.inspect(make_png("hello there friend"), "shot.png")
    reply = agent.run_tool("scan_attachment", {"text": ""}, attachment)
    assert "error" in reply


def test_scan_attachment_text_is_optional_for_other_files():
    """The schema must not force a text argument on non-image attachments."""
    spec = next(s for s in agent.ATTACHMENT_TOOL_SPECS
                if s["function"]["name"] == "scan_attachment")
    assert spec["function"]["parameters"]["required"] == []


def test_the_picture_prompt_asks_for_the_text_argument():
    assert "pass that text in the" in agent.IMAGE_PROMPT
    assert "`text` argument" in agent.IMAGE_PROMPT
    assert "only reader" in agent.IMAGE_PROMPT
    attachment = attachments.inspect(
        b"WIN a FREE prize now, click the link to claim your reward", "m.txt")
    reply = agent.run_tool("scan_attachment", {}, attachment)
    assert reply["verdict"] == "SPAM"
    assert reply["filename"] == "m.txt"


def test_get_attachment_returns_the_summary():
    attachment = attachments.inspect(pdf_with_text(), "mail.pdf")
    reply = agent.run_tool("get_attachment", {}, attachment)
    assert reply["filename"] == "mail.pdf"
    assert reply["kind"] == "pdf"
    assert reply["links"] == ["http://evil.example/claim"]


def test_chat_offers_file_tools_only_when_a_file_is_attached(monkeypatch):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=text_reply("done"))

    agent.chat("hello", client=fake_client(handler))
    names = [t["function"]["name"] for t in sent[-1]["tools"]]
    assert names == agent.TOOL_NAMES
    assert "A file is attached" not in sent[-1]["messages"][0]["content"]

    attachment = attachments.inspect(pdf_with_text(), "mail.pdf")
    agent.chat("check this", client=fake_client(handler), attachment=attachment)
    names = [t["function"]["name"] for t in sent[-1]["tools"]]
    assert names == agent.TOOL_NAMES + agent.ATTACHMENT_TOOL_NAMES
    assert "A file is attached" in sent[-1]["messages"][0]["content"]
    # The prompt names the file but doesn't carry its bytes.
    assert "mail.pdf" in sent[-1]["messages"][-1]["content"]
    assert "JVBERi" not in json.dumps(sent[-1])


def test_chat_with_a_pdf_runs_the_file_tools(monkeypatch):
    attachment = attachments.inspect(pdf_with_text(), "mail.pdf")
    rounds = [
        tool_call_reply("call_1", "get_attachment", {}),
        tool_call_reply("call_2", "scan_attachment", {}),
        text_reply("SPAM, 0.95"),
    ]

    def handler(request):
        return httpx.Response(200, json=rounds.pop(0))

    reply = agent.chat("is this spam?", client=fake_client(handler),
                       attachment=attachment)
    assert [c["tool"] for c in reply["tool_calls"]] == ["get_attachment", "scan_attachment"]
    assert reply["tool_calls"][0]["result"]["kind"] == "pdf"
    assert reply["tool_calls"][1]["result"]["verdict"] == "SPAM"
    assert reply["reply"] == "SPAM, 0.95"


def _system_prompt_sent_for(attachment):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=text_reply("ok"))

    agent.chat("check this", client=fake_client(handler), attachment=attachment)
    return sent[-1]["messages"][0]["content"]


def test_the_pdf_rules_are_sent_only_when_the_attachment_is_a_pdf():
    marker = "The attached file is a PDF"
    assert marker in _system_prompt_sent_for(attachments.inspect(pdf_with_text(), "mail.pdf"))
    assert marker not in _system_prompt_sent_for(attachments.inspect(b"hello there", "a.txt"))
    assert marker not in _system_prompt_sent_for(attachments.inspect(make_png(), "shot.png"))
    assert marker not in _system_prompt_sent_for(None)


def test_a_pdf_keeps_the_general_file_rules_and_does_not_get_the_picture_rules():
    prompt = _system_prompt_sent_for(attachments.inspect(pdf_with_text(), "mail.pdf"))
    assert "A file is attached" in prompt                    # the general file rules still apply
    assert "you can see it directly" not in prompt           # picture rules are for pictures only


def test_a_picture_does_not_get_the_pdf_rules_even_though_it_is_also_a_file():
    prompt = _system_prompt_sent_for(attachments.inspect(make_png(), "shot.png"))
    assert "you can see it directly" in prompt and "The attached file is a PDF" not in prompt


def test_the_pdf_rules_cover_each_way_a_spam_pdf_goes_wrong():
    rules = agent.PDF_PROMPT
    # Whole-document dilution: a spam passage buried in a long PDF can score HAM.
    assert "diluted" in rules and "check_spam" in rules and "next_offset" in rules
    # A PDF with no text layer must not be given invented text to score.
    assert "no text" in rules and "made up" in rules
    # Links are invisible to the spam model, so the assistant must report them.
    assert "get_attachment" in rules and "links" in rules
    # The spam answer and the file answer are separate; HAM does not mean safe.
    assert "scan_uploaded_file" in rules and "does not make the PDF safe" in rules


def test_the_pdf_rules_describe_what_the_tools_really_do():
    """Each claim the rules make about the tools is checked against the real tools."""
    spam = "WIN a FREE prize now! Click the link to claim your reward before midnight."
    ordinary = "Quarterly report: revenue grew four percent and the team met all milestones. " * 8

    def pdf_of(*pages, link=None):
        doc = pymupdf.open()
        for text in pages:
            page = doc.new_page()
            if text:
                page.insert_text((40, 80), text, fontsize=10)
        if link:
            doc[0].insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(40, 60, 300, 100),
                                "uri": link})
        return doc.tobytes()

    # "For a PDF that has text, a `text` argument is ignored."
    legit = attachments.inspect(pdf_of(ordinary), "legit.pdf")
    plain = agent.run_tool("scan_attachment", {}, legit)
    forced = agent.run_tool("scan_attachment", {"text": spam}, legit)
    assert plain["probability"] == forced["probability"]

    # "A short spam message inside a long ordinary PDF is diluted."
    buried = attachments.inspect(pdf_of(*([ordinary] * 30 + [spam] + [ordinary] * 30)), "long.pdf")
    assert predict.predict_spam(spam)["verdict"] == "SPAM"
    assert agent.run_tool("scan_attachment", {}, buried)["verdict"] == "HAM"

    # "If read_attachment_text says the PDF has no text ... suggest a picture."
    blank = attachments.inspect(pdf_of("", ""), "scan.pdf")
    assert "no text" in agent.run_tool("read_attachment_text", {"offset": 0, "limit": 100}, blank)["error"]
    assert "no text" in agent.run_tool("scan_attachment", {}, blank)["error"]

    # "The spam model sees only the visible words, never where a link goes."
    linked = attachments.inspect(pdf_of("Please review the attached invoice.",
                                        link="http://pay-secure.example.net/login"), "invoice.pdf")
    assert agent.run_tool("get_attachment", {}, linked)["links"] == ["http://pay-secure.example.net/login"]
    assert "pay-secure" not in linked.text

    # "The file answer is separate": a clean-looking PDF still gets a file-level result.
    file_level = agent.run_tool("scan_uploaded_file", {}, legit)
    assert file_level["format"] == "pdf" and file_level["verdict"] in (
        "MALWARE", "SUSPICIOUS", "BENIGN", "CANNOT_ASSESS")


def test_the_instruction_loader_requires_the_pdf_section(tmp_path):
    text = agent.INSTRUCTIONS_FILE.read_text(encoding="utf-8")
    broken = tmp_path / "AGENT_INSTRUCTIONS.md"
    broken.write_text(text.replace("<!-- key: pdf -->", "<!-- key: other -->"), encoding="utf-8")
    with pytest.raises(RuntimeError, match="pdf"):
        agent._load_instructions(broken)


def test_the_four_prompt_sections_are_loaded_without_their_headings():
    for prompt in (agent.SYSTEM_PROMPT, agent.ATTACHMENT_PROMPT, agent.IMAGE_PROMPT, agent.PDF_PROMPT):
        assert prompt.strip() and not prompt.lstrip().startswith("#")
    assert agent.PDF_PROMPT.lstrip().startswith("The attached file is a PDF")


def test_chat_route_rejects_a_bad_attachment():
    body = {"prompt": "check", "attachment": {"filename": "a.pdf",
                                              "content_b64": "not base64!!"}}
    assert post("chat", body).status_code == 400

    body["attachment"]["content_b64"] = base64.b64encode(b"").decode()
    assert post("chat", body).status_code == 422

    big = base64.b64encode(b"\x00" * (10 * 1024 * 1024 + 1)).decode()
    body["attachment"] = {"filename": "big.bin", "content_b64": big}
    assert post("chat", body).status_code == 413

    body["attachment"] = {"filename": "a.bin",
                          "content_b64": base64.b64encode(b"\x00\x01").decode()}
    # Binary uploads are no longer a 415: the layered scanner answers
    # CANNOT_ASSESS for them. The LLM server is unconfigured in this test, so
    # the chat itself reports 503.
    assert post("chat", body).status_code == 503


def test_chat_route_accepts_a_pdf_attachment(monkeypatch):
    seen = {}

    def fake_chat(prompt, history=None, client=None, on_event=None, attachment=None):
        seen["attachment"] = attachment
        return {"reply": "ok", "tool_calls": [], "rounds": 1, "finish_reason": "stop"}

    monkeypatch.setattr(agent, "chat", fake_chat)
    body = {"prompt": "check this",
            "attachment": {"filename": "mail.pdf",
                           "content_b64": base64.b64encode(pdf_with_text()).decode()}}
    reply = post("chat", body)
    assert reply.status_code == 200
    assert seen["attachment"].kind == "pdf"
    assert "WIN a FREE prize" in seen["attachment"].text


def test_chat_stream_sends_the_attachment_event_first(monkeypatch):
    rounds = [
        tool_call_reply("call_1", "scan_attachment", {}),
        text_reply("SPAM"),
    ]

    def handler(request):
        return httpx.Response(200, json=rounds.pop(0))

    monkeypatch.setattr(agent, "default_client", lambda: fake_client(handler))
    body = {"prompt": "check this", "history": [],
            "attachment": {"filename": "mail.pdf",
                           "content_b64": base64.b64encode(pdf_with_text()).decode()}}

    with client.stream("POST", "/api/chat/stream", json=body) as reply:
        text = "".join(reply.iter_text())

    events = [line.split(": ", 1)[1] for line in text.splitlines()
              if line.startswith("event: ")]
    assert events == ["attachment", "tool_start", "tool_end", "done"]
    assert json.loads(text.splitlines()[1][6:])["filename"] == "mail.pdf"


def test_agent_info_lists_the_attachment_tools():
    info = client.get("/api/agent/info").json()
    assert info["attachment_tools"] == agent.ATTACHMENT_TOOL_NAMES
    assert info["attachment_max_bytes"] == 10 * 1024 * 1024

client = TestClient(app)


def post(path, body):
    return client.post("/api/" + path, json=body)


def test_health_reports_models_loaded():
    assert client.get("/api/health").json() == {"status": "ok", "models_loaded": True}


def test_spam_and_ham_get_opposite_verdicts():
    spam = post("spam", {"text": "WIN a FREE prize now, click the link to claim your reward"})
    ham = post("spam", {"text": "Are we still meeting for lunch tomorrow at the office?"})
    assert spam.json()["verdict"] == "SPAM"
    assert ham.json()["verdict"] == "HAM"


@pytest.mark.parametrize("text", ["", "   ", "zzzqq xxkkj", "日本語のメッセージ"])
def test_spam_rejects_text_with_no_known_word(text):
    assert post("spam", {"text": text}).status_code in (400, 422)


def test_malware_partial_sample_reports_what_was_imputed():
    schema = client.get("/api/malware/schema", params={"platform": "pe_windows"}).json()
    columns = list(schema["pe_windows"]["features"])
    reply = post("malware", {"platform": "pe_windows", "features": {columns[0]: 4}}).json()
    assert reply["features_given"] == 1
    assert reply["features_imputed"] == len(columns) - 1


def test_malware_rejects_unknown_platform_and_unknown_columns():
    assert post("malware", {"platform": "nope", "features": {}}).status_code == 400
    assert post("malware", {"platform": "pe_windows", "features": {}}).status_code == 400
    assert post("malware", {"platform": "pe_windows", "features": {"zzz": 1}}).status_code == 400


def test_process_answer_stays_inside_the_training_range():
    reply = post("process", {"features": {"utime": 1e12}}).json()
    low, high = predict.load_bundle()["regression"]["target_range"]
    assert low <= reply["prediction"] <= high
    assert isinstance(reply["clipped"], bool)
    assert client.get("/api/model").json()["regression_target"] == "nvcsw"


def test_process_rejects_unknown_columns():
    assert post("process", {"features": {"zzz": 1}}).status_code == 400
    assert post("process", {"features": {}}).status_code == 400


# file upload

def make_pe(timestamp=1_400_000_000, size_of_code=4096):
    """Header-only 32-bit PE with known values (no sections, no code)."""
    import struct
    dos = b"MZ" + bytes(58) + struct.pack("<I", 0x40)
    coff = struct.pack("<HHIIIHH", 0x14C, 0, timestamp, 0, 0, 224, 0x102)
    optional = struct.pack(
        "<HBB" + "I" * 9 + "HHHHHH" + "IIII" + "HH" + "IIIIII",
        0x10B, 9, 0, size_of_code, 0, 0, 0x1000, 0x1000, 0x2000, 0x400000,
        0x1000, 0x200, 4, 0, 0, 0, 4, 0, 0, 0x3000, 0x200, 0, 3, 0x8140,
        0x100000, 0x1000, 0x100000, 0x1000, 0, 16) + bytes(128)
    return dos + b"PE\0\0" + coff + optional


def upload(data, name="sample.exe", **form):
    reply = client.post("/api/scan/upload", files={"files": (name, data)}, data=form).json()
    return FileReply(reply["files"][0])


class FileReply(dict):
    """One file's entry from /api/scan/upload, with `.json()` like a response."""

    def json(self):
        return dict(self)


def test_pe_header_fields_are_read_into_the_models_columns():
    columns = predict.malware_feature_names("pe_windows")
    features = extract.extract_pe(make_pe(timestamp=1_400_000_000, size_of_code=777), columns)
    assert set(features) == set(columns)           # all 50, nothing left to impute
    assert features["TimeDateStamp"] == 1_400_000_000
    assert features["SizeOfCode"] == 777
    assert features["Machine"] == 0x14C and features["Magic"] == 0x10B
    assert features["e_lfanew"] == 0x40


def test_upload_pe_is_scored_by_the_windows_model():
    reply = upload(make_pe()).json()
    assert reply["format"] == "pe"
    assert reply["verdict"] in ("MALWARE", "SUSPICIOUS", "BENIGN", "CANNOT_ASSESS")
    assert reply["coverage_tier"] in ("specialist", "fallback", "rules-only")
    assert reply["deciding_layer"] in ("specialist", "fallback", "rules", "lookup", "none")
    assert "sha256" in reply and reply["size"] == len(make_pe())
    assert reply["schema_version"] == "1.0" and reply["model_version"]


def test_upload_rejects_empty_and_returns_an_honest_unknown():
    assert "empty" in upload(b"")["error"]
    # An unknown binary is no longer a 500 or a confident BENIGN: the scanner
    # answers CANNOT_ASSESS with a rules-only tier.
    reply = upload(b"\x00\x01\x02\x03", "x.bin")
    assert reply.get("verdict") == "CANNOT_ASSESS"
    assert reply.get("coverage_tier") == "rules-only"


def test_upload_rejects_a_zip_that_is_not_an_apk():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("readme.txt", "hello")
    reply = upload(buffer.getvalue(), "x.zip")
    assert reply.get("verdict") == "CANNOT_ASSESS"


def test_upload_rejects_an_apk_whose_manifest_cannot_be_read():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("AndroidManifest.xml", b"this is not a manifest")
    reply = upload(buffer.getvalue(), "broken.apk")
    # The APK token extractor cannot parse it; the scanner refuses confidently.
    assert reply.get("verdict") in ("CANNOT_ASSESS", "SUSPICIOUS")


def test_one_route_scores_a_pdf_and_a_pe_side_by_side():
    """One route: the bytes pick the format, the caller doesn't."""
    reply = client.post("/api/scan/upload", files=[
        ("files", ("mail.pdf", pdf_with_text())),
        ("files", ("app.exe", make_pe())),
    ]).json()["files"]

    assert [f["format"] for f in reply] == ["pdf", "pe"]
    assert all("verdict" in f and "coverage_tier" in f for f in reply)
    assert all(len(f["sha256"]) == 64 for f in reply)


def test_one_bad_file_does_not_fail_the_others():
    reply = client.post("/api/scan/upload", files=[
        ("files", ("good.pdf", pdf_with_text())),
        ("files", ("bad.bin", b"\x00\x01\x02\x03")),
    ]).json()["files"]

    assert len(reply) == 2
    assert reply[0]["format"] == "pdf"             # still scored
    assert reply[1]["verdict"] == "CANNOT_ASSESS"  # comes back as a verdict entry


def test_the_upload_route_caps_the_batch_and_the_platform_hint():
    too_many = [("files", ("f%d.txt" % i, b"hello")) for i in range(21)]
    assert client.post("/api/scan/upload", files=too_many).status_code == 413

    # The platform hint is now ignored by the scan route: the bytes decide.
    reply = client.post("/api/scan/upload",
                        files=[("files", ("mail.pdf", pdf_with_text()))],
                        data={"platform": "pe_windows"}).json()["files"][0]
    assert reply["format"] == "pdf"


def test_spam_upload_keeps_the_original_text_path():
    """PDF text still reaches the spam model at the separate route."""
    reply = client.post("/api/spam/upload", files=[
        ("files", ("mail.pdf", pdf_with_text()))]).json()["files"][0]
    assert reply["kind"] == "spam"
    assert reply["verdict"] in ("SPAM", "HAM")


def test_both_upload_routes_refuse_more_than_twenty_files():
    """The spam route had no cap, so one request could carry any number of files."""
    files = [("files", ("m%d.txt" % i, b"see you at lunch tomorrow")) for i in range(21)]
    for route in ("/api/scan/upload", "/api/spam/upload"):
        assert client.post(route, files=files).status_code == 413, route
    ok = client.post("/api/spam/upload", files=files[:20])
    assert ok.status_code == 200 and len(ok.json()["files"]) == 20


def test_android_tokens_match_each_datasets_column_spelling():
    tokens = set()
    apk_features._add_method(tokens, "Ljava/lang/Runtime;", "exec")
    apk_features._add_method(tokens, "Lorg/apache/http/client/methods/HttpGet;", "<init>")
    tokens.update({"android.permission.SEND_SMS", "SEND_SMS", "android.permission.READ_PHONE_STATE"})
    tokens.add("android.intent.action.BOOT_COMPLETED")

    drebin = extract.android_features(
        tokens, ["Runtime.exec", "HttpGet.init", "SEND_SMS", "READ_SMS",
                 "Ljava.lang.Runtime.exec", "android.intent.action.BOOT_COMPLETED"],
        "android_drebin")
    assert drebin == {"Runtime.exec": 1.0, "HttpGet.init": 1.0, "SEND_SMS": 1.0,
                      "READ_SMS": 0.0, "Ljava.lang.Runtime.exec": 1.0,
                      "android.intent.action.BOOT_COMPLETED": 1.0}

    tuandromd = extract.android_features(
        tokens, ["Ljava/lang/Runtime;->exec", "SEND_SMS", "BIND_goodwareTIFICATION_LISTENER_SERVICE"],
        "android_tuandromd")
    assert tuandromd["Ljava/lang/Runtime;->exec"] == 1.0 and tuandromd["SEND_SMS"] == 1.0
    assert apk_features.lookup_key("BIND_goodwareTIFICATION_LISTENER_SERVICE",
                               "android_tuandromd") == "BIND_NOTIFICATION_LISTENER_SERVICE"
    assert apk_features.lookup_key("Landroid/location/LocationManager;->getLastKgoodwarewnLocation",
                               "android_tuandromd").endswith("getLastKnownLocation")

    permissions = extract.android_features(
        tokens, ["android.permission.SEND_SMS",
                 "android.permission.android.permission.READ_PHONE_STATE"],
        "android_permissions")
    assert permissions == {"android.permission.SEND_SMS": 1.0,
                           "android.permission.android.permission.READ_PHONE_STATE": 1.0}


# chat agent (offline)

REAL_HTTPX_CLIENT = httpx.Client


def fake_client(handler):
    """httpx.Client with a function as transport, so no server is needed."""
    return REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler))


def tool_call_reply(call_id, name, arguments):
    """Server reply where the model asks for one function call."""
    return {
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }],
            },
        }]
    }


def text_reply(text):
    return {"choices": [{"finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}]}


def test_tool_specs_are_valid_openai_functions():
    assert agent.TOOL_NAMES == ["check_spam", "list_malware_platforms",
                                "check_malware", "predict_process", "get_model_info"]
    assert "scan_uploaded_file" in agent.ATTACHMENT_TOOL_NAMES
    assert "AGENT_INSTRUCTIONS.md" in str(agent.INSTRUCTIONS_FILE)
    for spec in agent.TOOL_SPECS:
        assert spec["type"] == "function"
        function = spec["function"]
        assert function["name"] in agent.TOOL_NAMES
        assert function["description"]
        assert function["parameters"]["type"] == "object"
        assert function["parameters"]["additionalProperties"] is False
        for name in function["parameters"]["required"]:
            assert name in function["parameters"]["properties"]


def test_run_tool_dispatches_to_the_ml_models(monkeypatch):
    seen = {}

    def spy(text):
        seen["text"] = text
        return {"verdict": "SPAM"}

    monkeypatch.setattr(predict, "predict_spam", spy)
    assert agent.run_tool("check_spam", {"text": "win a prize"}) == {"verdict": "SPAM"}
    assert seen["text"] == "win a prize"

    platforms = agent.run_tool("list_malware_platforms", {})
    assert platforms["platforms"] == predict.malware_platforms()
    assert set(platforms["features"]) == set(platforms["platforms"])

    assert agent.run_tool("get_model_info", {})["regression_target"] == "nvcsw"


def test_run_tool_reports_bad_arguments_as_an_error_payload():
    bad_platform = agent.run_tool("check_malware", {"platform": "nope", "features": {}})
    assert "error" in bad_platform and "unknown platform" in bad_platform["error"]

    bad_columns = agent.run_tool("predict_process", {"features": {"zzz": 1}})
    assert "error" in bad_columns

    bad_text = agent.run_tool("check_spam", {"text": "zzzqq xxkkj"})
    assert "error" in bad_text

    assert "error" in agent.run_tool("not_a_tool", {})
    assert "error" in agent.run_tool("check_malware", {"platform": "pe_windows",
                                                       "features": "not a dict"})


def test_chat_runs_the_tool_and_returns_the_explanation(set_llm):
    set_llm(API_KEY="sk-test")
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert request.headers["authorization"] == "Bearer sk-test"
        if len(requests) == 1:
            # Model asks for a tool before answering.
            return httpx.Response(200, json=tool_call_reply(
                "call_1", "check_spam", {"text": "WIN a FREE prize now"}))
        # Tool result must come back next turn under its call id.
        assert body["messages"][-1] == {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": body["messages"][-1]["content"],
        }
        result = json.loads(body["messages"][-1]["content"])
        assert result["verdict"] == "SPAM"
        return httpx.Response(200, json=text_reply("This is spam: 96.8% probability."))

    reply = agent.chat("Is this spam: WIN a FREE prize now?", client=fake_client(handler))

    assert reply["rounds"] == 2
    assert reply["reply"] == "This is spam: 96.8% probability."
    assert len(reply["tool_calls"]) == 1
    assert reply["tool_calls"][0]["tool"] == "check_spam"
    assert reply["tool_calls"][0]["result"]["verdict"] == "SPAM"
    # Tools go out every round so the server can constrain the format.
    assert requests[0]["tools"] and requests[0]["tool_choice"] == "auto"
    assert requests[0]["model"] == agent.config()["model"]


def test_chat_passes_history_and_survives_a_bad_tool_argument(monkeypatch):
    rounds = []

    def handler(request):
        body = json.loads(request.content)
        rounds.append(body["messages"])
        if len(rounds) == 1:
            return httpx.Response(200, json=tool_call_reply(
                "call_1", "check_malware", {"platform": "windows", "features": {}}))
        if len(rounds) == 2:
            # Model reads the error and retries with a real platform.
            result = json.loads(body["messages"][-1]["content"])
            assert "unknown platform" in result["error"]
            return httpx.Response(200, json=tool_call_reply(
                "call_2", "check_malware", {"platform": "pe_windows", "features": {}}))
        return httpx.Response(200, json=text_reply("Benign, from training medians only."))

    reply = agent.chat("Check this file", history=[
        {"role": "user", "content": "what platforms do you support?"},
        {"role": "assistant", "content": "Four: two Android, one permissions, one PE."},
    ], client=fake_client(handler))

    assert [c["tool"] for c in reply["tool_calls"]] == ["check_malware", "check_malware"]
    assert reply["rounds"] == 3
    sent = [m["content"] for m in rounds[0] if m["role"] in ("user", "assistant")]
    assert sent[0] == "what platforms do you support?"
    assert sent[-1] == "Check this file"


def test_chat_stops_after_the_round_limit(monkeypatch):

    def handler(request):
        return httpx.Response(200, json=tool_call_reply(
            "call_x", "list_malware_platforms", {}))

    reply = agent.chat("loop forever", client=fake_client(handler))
    assert reply["rounds"] == agent.MAX_TOOL_ROUNDS
    assert reply["finish_reason"] == "max_rounds"
    assert len(reply["tool_calls"]) == agent.MAX_TOOL_ROUNDS


def test_chat_route_validates_and_reports_an_unreachable_server(monkeypatch):
    assert post("chat", {"prompt": ""}).status_code == 422
    assert post("chat", {}).status_code == 422


    def refuse(request):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(agent, "default_client", lambda: fake_client(refuse))
    reply = post("chat", {"prompt": "Is this spam?"})
    assert reply.status_code == 503
    assert "cannot reach the model server" in reply.json()["detail"]


def test_agent_info_reports_the_server_state(monkeypatch, set_llm):
    set_llm(MODEL="qwen35-2b-spam")
    monkeypatch.setattr(agent.httpx, "Client", lambda **kwargs: fake_client(
        lambda request: httpx.Response(200, json={"data": [{"id": "qwen35-2b-spam"}]})))

    info = client.get("/api/agent/info").json()
    assert info["model"] == "qwen35-2b-spam"
    assert info["base_url"] == "http://llm.test/v1"
    assert info["tools"] == agent.TOOL_NAMES
    assert info["auth_configured"] is True
    assert info["server"] == {"reachable": True, "served_models": ["qwen35-2b-spam"],
                              "model_in_use": "qwen35-2b-spam", "model_is_served": True}


def test_config_turns_the_settings_into_the_values_the_client_uses(set_llm):
    set_llm(BASE_URL="https://llm.example.com/v1/", MODEL="my-model", API_KEY="sk-test", TIMEOUT=42)
    settings = agent.config()
    assert settings["base_url"] == "https://llm.example.com/v1"      # trailing slash removed
    assert settings["model"] == "my-model"
    assert settings["api_key"] == "sk-test"
    assert settings["timeout"] == 42.0


def test_an_empty_key_means_no_authorization(set_llm):
    set_llm(API_KEY="")
    assert agent.config()["api_key"] is None
    assert "Authorization" not in agent._headers(agent.config()["api_key"])


def test_config_has_no_built_in_host_or_key(set_llm):
    set_llm(BASE_URL="", MODEL="", API_KEY="")
    settings = agent.config()
    assert settings["base_url"] == ""
    assert settings["model"] == ""
    assert settings["api_key"] is None


def test_agent_info_without_config_is_still_a_valid_reply(set_llm):
    set_llm(BASE_URL="", MODEL="", API_KEY="")
    reply = client.get("/api/agent/info")
    assert reply.status_code == 200
    info = reply.json()
    assert info["base_url"] == ""
    assert info["model"] == ""
    assert info["auth_configured"] is False
    assert info["server"]["reachable"] is False
    assert "LLM_BASE_URL" in info["server"]["error"]


def test_the_status_endpoint_never_returns_the_api_key(set_llm):
    set_llm(API_KEY="sk-super-secret-value")
    assert "sk-super-secret-value" not in client.get("/api/agent/info").text


def test_chat_reports_a_missing_configuration_and_names_the_variables(set_llm):
    set_llm(BASE_URL="", MODEL="")
    with pytest.raises(agent.LLMUnavailable) as error:
        agent.chat("hi", client=fake_client(lambda request: httpx.Response(200)))
    assert "LLM_BASE_URL" in str(error.value) and "LLM_MODEL" in str(error.value)


def test_an_unset_timeout_uses_the_default_and_a_set_one_is_used(set_llm):
    assert agent.config()["timeout"] == agent.DEFAULT_TIMEOUT
    set_llm(TIMEOUT=42)
    assert agent.config()["timeout"] == 42.0


def test_the_env_file_is_git_ignored_and_its_example_is_not():
    import pathlib
    import subprocess

    root = pathlib.Path(agent.__file__).resolve().parents[1]
    ignored = lambda name: subprocess.run(["git", "check-ignore", "-q", name], cwd=root).returncode == 0
    assert ignored(".env") and not ignored(".env.example")


def test_the_example_env_file_lists_every_variable_the_agent_reads():
    import pathlib
    import re

    root = pathlib.Path(agent.__file__).resolve().parents[1]
    example = (root / ".env.example").read_text()
    for name in LLM_NAMES.values():
        assert re.search(r"^#?\s*%s=" % name, example, re.M), name


def test_agent_info_is_reachable_false_when_the_server_is_down(monkeypatch):

    def refuse(request):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(agent.httpx, "Client", lambda **kwargs: fake_client(refuse))
    info = client.get("/api/agent/info").json()
    assert info["server"]["reachable"] is False


def test_masked_base_url_hides_credentials():
    assert agent.masked_base_url("https://user:pw@llm.example.com/v1") == \
        "https://llm.example.com/v1"
    assert agent.masked_base_url("http://127.0.0.1:8000/v1") == "http://127.0.0.1:8000/v1"
# chat streaming route


def test_clean_reply_drops_the_reasoning_block():
    assert agent.clean_reply("<think>\ncheck spam first\n</think>\n**SPAM** 0.95") == "**SPAM** 0.95"
    # A template that only emits the closing tag still loses the reasoning.
    assert agent.clean_reply("thinking...\n</think>\nSPAM") == "SPAM"
    assert agent.clean_reply("") == ""
    assert agent.clean_reply(None) == ""
    assert agent.clean_reply("plain answer") == "plain answer"


def test_chat_reports_tool_progress(monkeypatch):
    seen = []
    rounds = [
        tool_call_reply("call_1", "check_spam", {"text": "WIN a FREE prize now"}),
        text_reply("<think>done</think>SPAM, 0.95"),
    ]

    def handler(request):
        return httpx.Response(200, json=rounds.pop(0))

    reply = agent.chat("is this spam?", client=fake_client(handler),
                       on_event=lambda name, payload: seen.append((name, payload["tool"])))

    assert seen == [("tool_start", "check_spam"), ("tool_end", "check_spam")]
    assert reply["reply"] == "SPAM, 0.95"


def test_chat_stream_sends_events_in_order(monkeypatch):
    rounds = [
        tool_call_reply("call_1", "list_malware_platforms", {}),
        text_reply("<think>ok</think>Four platforms."),
    ]

    def handler(request):
        return httpx.Response(200, json=rounds.pop(0))

    monkeypatch.setattr(agent, "default_client", lambda: fake_client(handler))

    with client.stream("POST", "/api/chat/stream",
                       json={"prompt": "what platforms?", "history": []}) as reply:
        assert reply.status_code == 200
        assert reply.headers["content-type"].startswith("text/event-stream")
        body = "".join(reply.iter_text())

    events = [line.split(": ", 1)[1] for line in body.splitlines() if line.startswith("event: ")]
    assert events == ["tool_start", "tool_end", "done"]

    payloads = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert payloads[0] == {"tool": "list_malware_platforms", "args": {}}
    assert payloads[-1]["reply"] == "Four platforms."
    assert payloads[-1]["tool_calls"][0]["tool"] == "list_malware_platforms"


def test_chat_stream_reports_an_unreachable_server(monkeypatch):

    def refuse(request):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(agent, "default_client", lambda: fake_client(refuse))

    with client.stream("POST", "/api/chat/stream", json={"prompt": "hi"}) as reply:
        body = "".join(reply.iter_text())

    assert "event: error" in body
    assert "cannot reach the model server" in body


def test_chat_stream_rejects_an_empty_prompt():
    assert post("chat/stream", {"prompt": "   "}).status_code == 400
def test_chat_falls_back_when_the_model_returns_no_text(monkeypatch):
    rounds = [
        tool_call_reply("call_1", "list_malware_platforms", {}),
    ] + [
        # Still empty on every round, so the retry gives up too.
        {"choices": [{"finish_reason": "length",
                      "message": {"role": "assistant", "content": None}}]}
    ] * 3

    def handler(request):
        return httpx.Response(200, json=rounds.pop(0))

    reply = agent.chat("what platforms?", client=fake_client(handler))
    assert reply["finish_reason"] == "length"
    assert "list_malware_platforms" in reply["reply"]
    assert reply["tool_calls"][0]["tool"] == "list_malware_platforms"


def test_a_round_that_spends_its_budget_on_reasoning_is_asked_again(monkeypatch):
    """Reasoning stays on; only the budget grows on the retry."""
    budgets = []
    rounds = [
        tool_call_reply("call_1", "check_spam", {"text": "WIN a FREE prize"}),
        {"choices": [{"finish_reason": "length",
                      "message": {"role": "assistant", "content": None}}]},
        text_reply("SPAM, 0.95"),
    ]

    def handler(request):
        budgets.append(json.loads(request.content)["max_tokens"])
        return httpx.Response(200, json=rounds.pop(0))

    events = []
    reply = agent.chat("is this spam?", client=fake_client(handler),
                       on_event=lambda name, payload: events.append(name))

    assert reply["reply"] == "SPAM, 0.95"
    assert budgets[1] == agent.MAX_REPLY_TOKENS
    assert budgets[2] > budgets[1]
    assert "retry" in events


def test_the_retry_keeps_reasoning_enabled(monkeypatch):
    bodies = []
    rounds = [
        {"choices": [{"finish_reason": "length",
                      "message": {"role": "assistant", "content": None}}]},
        text_reply("done"),
    ]

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=rounds.pop(0))

    agent.chat("hi", client=fake_client(handler))
    for body in bodies:
        assert "reasoning" not in body


def test_the_fallback_reports_the_verdict_from_the_tool(monkeypatch):
    """An exhausted model still tells the user what it decided."""
    rounds = [
        tool_call_reply("call_1", "check_spam", {"text": "WIN a FREE prize"}),
    ] + [
        {"choices": [{"finish_reason": "length",
                      "message": {"role": "assistant", "content": None}}]}
    ] * 3

    def handler(request):
        return httpx.Response(200, json=rounds.pop(0))

    reply = agent.chat("is this spam?", client=fake_client(handler))
    assert reply["reply"].startswith("Verdict: SPAM")
    assert "probability" in reply["reply"]


# ---- agent: markdown instructions and platform-aware tools ------------------
def test_agent_instructions_come_from_a_markdown_file():
    assert agent.INSTRUCTIONS_FILE.name == "AGENT_INSTRUCTIONS.md"
    assert agent.INSTRUCTIONS_FILE.exists()
    assert "scan_uploaded_file" in agent.ATTACHMENT_PROMPT
    assert "coverage_tier" in agent.ATTACHMENT_PROMPT
    assert "list_malware_platforms" in agent.SYSTEM_PROMPT


def test_list_malware_platforms_reports_the_feature_kind():
    reply = agent.run_tool("list_malware_platforms", {})
    kinds = reply["feature_kind"]
    assert len(kinds) == len(reply["platforms"]) == 30
    assert kinds["pe_windows"] == "numeric"
    assert kinds["url_text"] == "text"
    assert reply["sample_features"]["pe_windows"]
    assert reply["sample_features"]["url_text"] == ["text"]


def test_check_malware_accepts_a_text_platform():
    reply = agent.run_tool("check_malware", {
        "platform": "url_text",
        "features": {"text": "http://login.example.com/verify"}})
    assert reply["verdict"] in ("MALWARE", "BENIGN")
    assert reply["platform"] == "url_text"


def test_check_malware_names_the_valid_platform_list_on_a_bad_name():
    reply = agent.run_tool("check_malware", {
        "platform": "not_a_platform", "features": {}})
    assert "list_malware_platforms" in reply["error"]


def test_check_malware_schema_allows_string_feature_values():
    spec = next(s for s in agent.TOOL_SPECS
                if s["function"]["name"] == "check_malware")
    allowed = spec["function"]["parameters"]["properties"]["features"][
        "additionalProperties"]["type"]
    assert "number" in allowed and "string" in allowed


def test_scan_uploaded_file_routes_binary_formats_without_a_platform_hint():
    for data, expected in [
        (b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 200, "elf"),
        (b"\xfe\xed\xfa\xce" + b"\x00" * 200, "macho"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 100, "ole"),
    ]:
        attachment = attachments.inspect(data, "sample.bin")
        reply = agent.run_tool("scan_uploaded_file", {}, attachment)
        assert reply["format"] == expected, expected
        assert reply["verdict"] in ("MALWARE", "SUSPICIOUS", "BENIGN",
                                    "CANNOT_ASSESS")
        assert reply["coverage_tier"] in ("specialist", "fallback", "rules-only")


def test_get_attachment_reports_the_detected_scan_format():
    attachment = attachments.inspect(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 200,
                                     "bot")
    reply = agent.run_tool("get_attachment", {}, attachment)
    assert reply["scan_format"] == "elf"
    assert reply["kind"] == "elf"


def test_binary_attachments_are_no_longer_rejected():
    assert attachments.inspect(b"\x00\x01 binary", "x.bin").kind == "binary"

# --- _html_to_text must stay linear on hostile markup and keep its output -------

def old_html_to_text(markup):
    """The function as it was before the fix; the reference for equality."""
    import html as html_module
    markup = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", markup)
    text = html_module.unescape(re.sub(r"<[^>]+>", " ", markup))
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


HOSTILE_MARKUP = {
    "angle brackets": "<" * 100_000,
    "brackets then tag": "<a>" + "<" * 100_000,
    "open scripts": "<script " * 30_000,
    "closed then open scripts": "<script></script>" + "<script >" * 30_000,
    "open styles": "<style " * 30_000,
}


@pytest.mark.parametrize("name", sorted(HOSTILE_MARKUP))
def test_html_to_text_is_fast_on_hostile_markup(name):
    start = time.time()
    attachments._html_to_text(HOSTILE_MARKUP[name])
    assert time.time() - start < 1.0, name


def test_html_to_text_output_is_unchanged_on_messy_markup():
    import random
    pieces = ["<script>", "</script>", "<style>", "</STYLE >", "<script", "</script", "<SCRIPT x>",
              "<", ">", "<>", "<br>", "<br />", "<p>", "</p>", "text", "&amp;", "\n", " ", "\t",
              '<a href="x">', "</a>", "</div>", "<b", "</style", "<style >", "</script >"]
    rng = random.Random(5)
    for _ in range(4000):
        markup = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 14)))
        assert attachments._html_to_text(markup) == old_html_to_text(markup), repr(markup)


# --- the text platforms (URL, script, shellcode) take a string, not a number ----

TEXT_PLATFORMS = ("url_text", "script_javascript", "script_shellcode")


@pytest.mark.parametrize("platform", TEXT_PLATFORMS)
def test_text_platforms_score_the_text_they_are_given(platform):
    reply = post("malware", {"platform": platform,
                             "features": {"text": "http://login.example.com/verify?id=1"}})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["platform"] == platform and body["features_given"] == 1
    assert body["verdict"] in ("MALWARE", "SUSPICIOUS", "BENIGN")


@pytest.mark.parametrize("platform", TEXT_PLATFORMS)
def test_text_platforms_refuse_a_number_instead_of_scoring_it_as_the_text_0(platform):
    # A number used to be accepted and scored as the string "0".
    assert post("malware", {"platform": platform, "features": {"text": 0}}).status_code == 422
    assert post("malware", {"platform": platform, "features": {"text": ""}}).status_code == 400


def test_number_platforms_still_take_numbers_and_numeric_strings_only():
    assert post("malware", {"platform": "pe_windows", "features": {"e_cblp": 5}}).status_code == 200
    assert post("malware", {"platform": "pe_windows", "features": {"e_cblp": "5"}}).status_code == 200
    assert post("malware", {"platform": "pe_windows", "features": {"e_cblp": "abc"}}).status_code == 422
