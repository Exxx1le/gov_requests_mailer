import json
import os
import smtplib
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import main
import mailing_history
from analysis.profile_loader import ProfileError
from constants import AUTHORITY_ID
from test_html_report import decision, document


class ReportMailingTests(unittest.TestCase):
    args = ["--start-date", "2027-01-04", "--end-date", "2027-01-10"]

    def patched(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.history = self.root / "history.json"
        self.file = self.root / "Подборка за неделю.docx"
        self.file.write_bytes(b"original DOCX")
        self.source = self.root / "decisions.json"
        self.snapshot = {
            "documents": [document(11), document(12)], "document_count": 2, "complete": True,
            "start_date": self.args[1], "end_date": self.args[3],
            "document_indexes_by_authority": {AUTHORITY_ID[0]: [0, 1]},
        }
        self.source.write_text(json.dumps({
            "week_start": self.args[1], "documents": [decision(12), decision(11)],
        }), encoding="utf-8")
        self.patched(patch.dict(os.environ, {
            "EMAIL_USER": "sender@example.com", "EMAIL_PASSWORD": "test-only",
            "NPA_HTML_ENABLED": "1", "NPA_REPLAY_FILE": str(self.source),
        }, clear=True))
        self.patched(patch.object(mailing_history, "HISTORY_FILE", self.history))
        self.patched(patch("main.load_dotenv"))
        self.patched(patch("email_sender.load_dotenv"))
        self.patched(patch("email_sender.ssl.create_default_context"))
        self.patched(patch("email_sender.load_recipients", return_value=["test@example.com"]))
        self.recipients = self.patched(patch("main.load_recipients", return_value=["test@example.com"]))
        self.patched(patch("main.cleanup_old_files"))
        self.cleanup = self.patched(patch("main.cleanup_generated_file"))
        self.collect = self.patched(patch("main.collect_documents", return_value=self.snapshot))
        self.word = self.patched(patch("main.save_collection_to_doc", return_value=self.file))
        self.legacy = self.patched(patch("main.process_documents", return_value=self.file))
        self.smtp = self.patched(patch("email_sender.smtplib.SMTP_SSL"))
        self.submit = self.smtp.return_value.__enter__.return_value.send_message
        self.submit.return_value = {}

    def statuses(self):
        return [a["status"] for a in mailing_history.load_history()]

    def message(self):
        message, = self.submit.call_args.args
        return BytesParser(policy=policy.default).parsebytes(message.as_bytes(policy=policy.SMTP))

    def test_one_snapshot_two_attachments_pending_before_sent_before_cleanup(self):
        def submit(message):
            self.assertEqual(self.statuses(), ["pending"])
            return {}

        self.submit.side_effect = submit
        self.cleanup.side_effect = lambda path: self.assertEqual(self.statuses(), ["sent"])
        with self.assertLogs(level="INFO"):
            self.assertEqual(main.main(self.args), 0)
            self.assertEqual(main.main(self.args), 0)
        self.collect.assert_called_once()
        self.word.assert_called_once_with(self.snapshot)
        self.legacy.assert_not_called()
        self.cleanup.assert_called_once_with(self.file)
        self.submit.assert_called_once()
        message = self.message()
        self.assertEqual(message.get_content_type(), "multipart/mixed")
        docx, html = message.iter_attachments()
        self.assertEqual(docx.get_filename(), self.file.name)
        self.assertEqual(docx.get_payload(decode=True), b"original DOCX")
        self.assertEqual(docx.get_content_subtype(), "vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertEqual(html.get_filename(), "npa_2027-01-04_2027-01-10.html")
        self.assertEqual(html.get_content_type(), "text/html")
        self.assertEqual(html.get_content_charset(), "utf-8")
        self.assertEqual(html.get_content_disposition(), "attachment")
        self.assertEqual(html.get_content().count("О сетях"), 2)
        self.assertEqual(list(self.root.glob("*.html")), [])
        body = message.get_body().get_content()
        for text in ("04.01.2027", "10.01.2027", "Всего актов — 2", "Релевантных — 0",
                     "спорных — 2", "исключённых — 0", "Предварительный", "браузере"):
            self.assertIn(text, body)

    def test_disabled_by_default_never_loads_profile(self):
        del os.environ["NPA_HTML_ENABLED"]
        with patch("analysis.replay.load_profile") as profile, self.assertLogs(level="INFO"):
            self.assertEqual(main.main(self.args), 0)
            profile.assert_not_called()
        self.legacy.assert_called_once()
        self.collect.assert_not_called()
        self.assertEqual(len(list(self.message().iter_attachments())), 1)
        self.assertNotIn("HTML", self.message().get_body().get_content())

    def test_recipients_collection_and_docx_failures_never_reach_smtp(self):
        with self.assertLogs(level="ERROR"):
            self.recipients.return_value = []
            self.assertEqual(main.main(self.args), 1)
            self.collect.assert_not_called()
            self.recipients.return_value = ["test@example.com"]
            self.collect.side_effect = TimeoutError
            self.assertEqual(main.main(self.args), 1)
            self.collect.side_effect = None
            self.snapshot["complete"] = False
            self.assertEqual(main.main(self.args), 1)
            self.word.assert_not_called()
            self.snapshot["complete"] = True
            self.word.side_effect = OSError
            self.assertEqual(main.main(self.args), 1)
        self.assertEqual(self.statuses(), ["failed"] * 4)
        self.smtp.assert_not_called()
        self.cleanup.assert_not_called()

    def assert_fallback(self):
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(main.main(self.args), 0)
            self.assertEqual(main.main(self.args), 0)
        self.assertNotIn("private-response", "\n".join(logs.output))
        self.submit.assert_called_once()
        docx, = self.message().iter_attachments()
        self.assertEqual(docx.get_payload(decode=True), b"original DOCX")
        body = self.message().get_body().get_content()
        self.assertIn("HTML-отчёт недоступен", body)
        self.assertNotIn("браузере", body)
        self.assertEqual(self.statuses(), ["sent"])
        self.history.unlink()
        self.submit.reset_mock()

    def test_client_profile_render_and_mime_failures_only_send_original_docx(self):
        for target, error in (
            ("analysis.replay.ReplayClient.classify", ConnectionError),
            ("analysis.replay.load_profile", ProfileError),
            ("analysis.report.render_html", RuntimeError),
            ("email_sender._attach_html", ValueError),
        ):
            with self.subTest(target=target), patch(target, side_effect=error("private-response")):
                self.assert_fallback()

    def test_missing_malformed_partial_or_duplicate_answers_warn(self):
        for content in ("{", '{"documents":[]}', json.dumps({"week_start": self.args[1],
                        "documents": [decision(11)]}), json.dumps({"week_start": self.args[1],
                        "documents": [decision(11), decision(11)]})):
            self.source.write_text(content, encoding="utf-8")
            self.assert_fallback()
        del os.environ["NPA_REPLAY_FILE"]
        self.assert_fallback()

    def test_uncertain_smtp_and_partial_delivery_block_retry_even_with_html(self):
        for error in (TimeoutError(), smtplib.SMTPServerDisconnected(), None):
            self.submit.side_effect = error
            self.submit.return_value = {"test@example.com": (550, b"refused")}
            with self.subTest(error=error), self.assertLogs(level="WARNING"):
                self.assertEqual(main.main(self.args), 1)
                self.assertEqual(main.main(self.args), 1)
                self.submit.assert_called_once()
                self.assertEqual(len(list(self.message().iter_attachments())), 2)
                self.assertEqual(self.statuses(), ["uncertain"])
                self.cleanup.assert_not_called()
                self.history.unlink()
                self.submit.reset_mock()

    def test_interrupt_leaves_pending_until_explicit_force(self):
        self.submit.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            main.main(self.args)
        self.assertEqual(self.statuses(), ["pending"])
        with self.assertLogs(level="WARNING"):
            self.assertEqual(main.main(self.args), 1)
            self.submit.assert_called_once()
            self.submit.side_effect = None
            self.assertEqual(main.main([*self.args, "--force"]), 0)
        self.assertEqual(self.statuses(), ["pending", "sent"])
        self.assertEqual(self.submit.call_count, 2)

    def test_empty_collection_needs_no_decision_file(self):
        self.source.unlink()
        self.snapshot.update(documents=[], document_count=0, document_indexes_by_authority={})
        with self.assertLogs(level="INFO"):
            self.assertEqual(main.main(self.args), 0)
        docx, html = self.message().iter_attachments()
        self.assertIn("За этот период публикаций нет", html.get_content())
