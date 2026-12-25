import http.client
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from analysis import cloud_api, cloud_titles
from analysis.report import render_html, summary
from analysis.title_index import hints
from test_html_report import document

MODEL = "DeepSeek/DeepSeek-V4.1-Flash-1214"


def answer(n, kind="direct", topics=None):
    return dict(n=n, reason_type=kind, topic_candidates=topics or [])


class CloudTests(unittest.TestCase):
    def setUp(self):
        self.enterContextCompat(patch.dict(os.environ, {"CLOUDRU_API_KEY": "test-key"}, clear=True))
        self.select = self.enterContextCompat(patch("analysis.cloud_titles.select_model", return_value=MODEL))
        self.generate = self.enterContextCompat(patch("analysis.cloud_titles.generate"))
        self.docs = [document(11), document(12)]
        self.collection = dict(start_date="2026-11-23", end_date="2026-11-29",
                               complete=True, documents=self.docs)

    def enterContextCompat(self, patcher):
        target = patcher.start()
        self.addCleanup(patcher.stop)
        return target

    def classify(self, *rows):
        self.generate.return_value = json.dumps(dict(results=rows))
        return cloud_titles.cloud_report(self.collection)

    def test_title_fields_only_and_no_untrusted_prose(self):
        self.docs[0].update(metadata={"text": "never-send"}, recipients=["private@invalid.zz"])
        report = self.classify(answer(2, "outside"), dict(answer(1), reason="never-display", short_title="lie"))
        messages = self.generate.call_args.args[2]
        for value in ("never-send", "private@", "test-key"):
            self.assertNotIn(value, str(messages))
        self.assertEqual([d.label for d in report.decisions], ["relevant", "irrelevant"])
        html = render_html(report).decode()
        self.assertNotIn("never-display", html)
        self.assertNotIn("Использованы сохранённые", html)
        self.assertEqual(html.count("<article "), 2)

    def test_concise_report_labels_and_topics(self):
        report = self.classify(answer(1, "direct", ["personal_data"]), answer(2, "scope"))
        page = render_html(report).decode()
        self.assertIn("<h1>Юридический мониторинг", page)
        self.assertIn("<th>Релевантные</th>", page)
        self.assertIn('<option value="scope">Уточнить</option>', page)
        self.assertIn('<div class="k scope">Уточнить</div>', page)
        self.assertIn('<div class="tags">Персональные данные</div>', page)
        for old in ("Какие акты передать на чтение", "Прямые", "Уточнить охват",
                    "Заголовок относится к выбранному направлению", "<p></p>"):
            self.assertNotIn(old, page)

    def test_scope_and_omnibus_share_filter_without_explanations(self):
        report = self.classify(answer(1, "scope", ["licensing"]), answer(2, "omnibus"))
        self.assertEqual([d.reason_type for d in report.decisions], ["scope", "omnibus"])
        page = render_html(report).decode()
        self.assertEqual(page.count('data-k="scope"'), 2)
        self.assertEqual(page.count('<div class="k scope">Уточнить</div>'), 2)
        self.assertEqual(page.count('>Уточнить</option>'), 1)
        self.assertIn('data-t="licensing"', page)
        for text in ("Пакет поправок", "Вопрос для проверки", "уточнить применимость",
                     "состав поправок", "Справочно", "Предварительная разбивка", "не проверялись"):
            self.assertNotIn(text, page)
        for item in report.decisions:
            self.assertNotIn(item.reason, page)
            self.assertNotIn(item.question, page)

    def test_no_explanatory_text_in_excluded_cards(self):
        report = self.classify(answer(1, "outside"), answer(2, "outside"))
        page = render_html(report).decode()
        self.assertEqual(page.count('data-s="irrelevant"'), 2)
        self.assertEqual(page.count('>Вне профиля</div>'), 2)
        self.assertNotIn("По названию акт вне профиля проектной команды", page)
        self.assertNotIn(report.decisions[0].reason, page)

    def test_unreliable_labels_are_never_excluded(self):
        for rows in ([answer(2)], [answer(1), answer(1)], [answer(1, "outside", ["bad"])],
                     [answer(1, "other")], [answer(3)]):
            report = self.classify(*rows)
            self.assertEqual(report.decisions[0].reason_type, "unresolved")
            self.assertIn("без решения", summary(report))

    def test_content_filter_and_invalid_json(self):
        os.environ["NPA_BATCH_SIZE"] = "1"
        self.generate.side_effect = [cloud_api.CloudError("content_filter"), "broken"]
        report = self.classify()
        self.assertEqual([d.reason_type for d in report.decisions], ["unresolved"] * 2)
        self.assertEqual(self.generate.call_count, 2)

    def test_stop_after_transport_error(self):
        os.environ["NPA_BATCH_SIZE"] = "1"
        self.generate.side_effect = ConnectionError
        self.assertIn("без решения модели — 2", summary(self.classify()))
        self.generate.assert_called_once()

    def test_disconnect_preserves_first_batch_and_stops_future_generations(self):
        os.environ["NPA_BATCH_SIZE"] = "1"
        self.docs.append(document(13))
        good = json.dumps({"results": [answer(1)]})
        self.generate.side_effect = [good, cloud_api.ServiceUnavailable("private-response")]
        with self.assertLogs("analysis.cloud_titles", level="WARNING") as logs:
            report = self.classify()
        self.assertNotIn("private-response", str(logs.output))
        self.assertEqual(self.generate.call_count, 2)
        self.assertEqual([d.reason_type for d in report.decisions], ["direct", "unresolved", "unresolved"])

    def test_truncated_http_response_is_an_unavailable_service(self):
        with patch("analysis.cloud_api.http.client.HTTPSConnection") as constructor:
            connection = constructor.return_value
            connection.getresponse.side_effect = http.client.IncompleteRead(b"private-response")
            with self.assertRaises(cloud_api.ServiceUnavailable) as caught:
                cloud_api.select_model("test-key")
            self.assertNotIn("private-response", str(caught.exception))
            connection.close.assert_called_once()

    def test_budget_includes_catalog_and_lookup(self):
        os.environ["NPA_TIME_BUDGET"] = "3"
        with patch("analysis.cloud_titles.monotonic", side_effect=[100, 101]), \
                patch("analysis.classifier.monotonic", return_value=104), self.assertRaises(TimeoutError):
            self.classify()
        self.select.assert_called_once_with("test-key", 2)
        self.generate.assert_not_called()
        self.select.reset_mock()
        with patch("analysis.cloud_titles.monotonic", side_effect=[100, 104]), self.assertRaises(TimeoutError):
            self.classify()
        self.select.assert_not_called()

    def test_missing_title_never_sent_and_answer_maps_to_original_record(self):
        self.docs[0]["complexName"] = None
        report = self.classify(answer(1))
        self.assertEqual([d.reason_type for d in report.decisions], ["unresolved", "direct"])
        records = json.loads(self.generate.call_args.args[2][1]["content"])
        self.assertEqual([r["title"] for r in records], [self.docs[1]["complexName"]])
        self.assertTrue(records[0]["strategy_description"])

    def test_duplicate_or_excessive_topics_only_invalidate_one_answer(self):
        for topics in (["licensing"] * 2, ["licensing", "software", "civil_law", "personal_data"]):
            with self.subTest(topics=topics):
                report = self.classify(answer(1, "outside", topics), answer(2))
                self.assertEqual([d.reason_type for d in report.decisions], ["unresolved", "direct"])

    def test_direct_result_with_four_valid_topics_keeps_priority(self):
        topics = ["network_infrastructure", "communications_secrecy",
                  "information_security", "government_interaction"]
        report = self.classify(answer(1, "direct", topics), answer(2, "outside"))
        first, second = report.decisions
        self.assertEqual((first.label, first.reason_type), ("relevant", "direct"))
        self.assertEqual(first.topics, tuple(topics[:3]))
        self.assertEqual(second.label, "irrelevant")
        self.generate.assert_called_once()

    def test_direct_topics_are_validated_before_truncation(self):
        topics = ["network_infrastructure", "communications_secrecy", "information_security"]
        for extra in ("unknown", topics[0], None):
            with self.subTest(extra=extra):
                report = self.classify(answer(1, "direct", topics + [extra]), answer(2))
                self.assertEqual([d.reason_type for d in report.decisions], ["unresolved", "direct"])

    def test_duplicate_source_ids_do_not_update_index_or_contact_cloud(self):
        self.docs[1]["id"] = self.docs[0]["id"]
        with patch("analysis.cloud_titles.hints") as lookup, self.assertRaises(ValueError):
            self.classify()
        lookup.assert_not_called()
        self.select.assert_not_called()
        self.generate.assert_not_called()

    def test_lookup_reads_only_historical_titles_and_keeps_corpus_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "справочник.sqlite"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE acts(kind,issuer,signed,number,title,text)")
                db.execute("INSERT INTO acts VALUES(?,?,?,?,?,?)", (
                    "Постановление", "Правительство Российской Федерации", "2024-12-30", "5",
                    "Правила оказания услуг телефонной связи", "private-body",
                ))
                db.commit()
            prior = path.read_bytes()
            os.environ["NPA_TITLE_DB"] = str(path)
            self.docs[0]["complexName"] = (
                "О внесении изменений в постановление Правительства Российской Федерации "
                "от 30 декабря 2024 г. № 5"
            )
            report = self.classify(answer(1, "scope"), answer(2, "outside"))
            self.assertEqual(report.decisions[0].reason_type, "direct")
            messages = self.generate.call_args.args[2]
            self.assertIn("Правила оказания услуг телефонной связи", messages[1]["content"])
            self.assertNotIn("private-body", str(messages))
            self.assertEqual(path.read_bytes(), prior)

    def test_unknown_reference_without_index_cannot_be_excluded(self):
        self.docs[0]["complexName"] = "О внесении изменений в ряд приказов ФСБ России от 1 мая 2024 г. № 2"
        report = self.classify(answer(1, "outside"), answer(2))
        self.assertEqual(report.decisions[0].reason_type, "reference")

    def test_wrong_schema_blocks_cloud_even_without_citations(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "invalid.sqlite"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE acts(title)")
            os.environ["NPA_TITLE_DB"] = str(path)
            with self.assertRaises(sqlite3.DatabaseError):
                self.classify()
            self.select.assert_not_called()
            self.generate.assert_not_called()

    def test_scope_priority_and_fully_explicit_exclusion(self):
        self.docs[0]["complexName"] = "О передаче оператором связи сведений"
        self.docs[1]["complexName"] = "О базе идентификаторов пользовательского оборудования"
        report = self.classify(answer(1,"scope"), answer(2,"outside"))
        first, second = report.decisions
        self.assertEqual((first.label, first.question), ("relevant", ""))
        self.assertIn("Приоритет повышен", first.reason)
        self.assertNotIn("Приоритет повышен", render_html(report).decode())
        self.assertEqual(second.label, "irrelevant")
        self.assertEqual(report.flagged, (2,))
        self.assertIn("позиции 002", summary(report))
        self.assertIn("позиции 002", render_html(report).decode())
        self.generate.assert_called_once()

    def test_historical_title_used_only_for_classification(self):
        title = self.docs[0]["complexName"] = "О внесении изменений в постановление Правительства Российской Федерации от 30 декабря 2024 г. № 1994"
        hint = "2024-12-30 № 1994 — Правила оказания услуг телефонной связи <script>bad()</script>"
        with patch("analysis.cloud_titles.hints", return_value={title: [hint]}):
            report = self.classify(answer(1, "scope"), answer(2, "outside"))
        self.assertEqual(report.decisions[0].label, "relevant")
        self.assertIn("историческом", report.decisions[0].reason)
        page = render_html(report).decode()
        self.assertNotIn("Правила оказания услуг телефонной связи", page)
        self.assertNotIn("<script>bad()", page)
        self.assertNotIn("Названия могли измениться", page)
        self.assertNotIn("историческ", page.lower())
        self.assertNotIn("ruslawod", page.lower())
        self.assertNotIn("creativecommons.org", page)
        self.assertNotIn("<footer", page)
        self.assertNotIn("спорн", page.lower())

    def test_no_priority_for_unresolved_or_missing_references(self):
        first = self.docs[0]["complexName"] = "О представлении информации оператором связи"
        self.docs[1]["complexName"] = "О правилах оказания услуг телефонной связи"
        with patch("analysis.cloud_titles.hints",return_value={first: []}):
            report = self.classify(answer(1, "scope"))
        self.assertEqual([d.reason_type for d in report.decisions], ["reference","unresolved"])
        self.assertFalse(report.flagged)
        report = self.classify(answer(1, "reference"), answer(2, "omnibus"))
        self.assertEqual([d.reason_type for d in report.decisions], ["reference","omnibus"])

    def test_no_priority_for_near_matches(self):
        self.docs[0]["complexName"] = "О деятельности оператора почтовой связи"
        self.docs[1]["complexName"] = "О земельных участках для сооружений связи"
        report = self.classify(answer(1, "scope"), answer(2,"outside"))
        self.assertEqual([d.reason_type for d in report.decisions], ["scope", "outside"])
        self.assertFalse(report.flagged)

    def test_guards(self):
        self.docs[0]["complexName"] = "Федеральный закон от 01.01.2026\nО внесении изменений в Уголовный кодекс Российской Федерации"
        self.docs[1]["complexName"] = "О внесении изменений в отдельные законодательные акты Российской Федерации"
        result = self.classify(answer(1, "outside"), answer(2, "outside"))
        self.assertEqual(["scope", "omnibus"], [d.reason_type for d in result.decisions])

    def test_empty_and_misconfigured(self):
        self.docs.clear()
        self.assertEqual(self.classify().decisions, [])
        self.docs.append(document(4))
        os.environ["NPA_BATCH_SIZE"] = "13"
        with self.assertRaises(cloud_api.CloudError):
            self.classify()
        self.select.assert_not_called()
        self.generate.assert_not_called()

    def test_id_must_be_unique_and_pinned(self):
        with patch("analysis.cloud_api._request") as fetch:
            fetch.return_value = {"data": [{"id": MODEL}, {"id": "vendor/latest"}]}
            self.assertEqual(cloud_api.select_model("key"), MODEL)
            for ids in ([], ["vendor/latest"], [MODEL, "x/DeepSeek-V4.1-Flash-1214"]):
                fetch.return_value = {"data": [{"id": i} for i in ids]}
                with self.assertRaises(cloud_api.CloudError):
                    cloud_api.select_model("key")

    def test_no_redirect_or_credential_in_error(self):
        with patch("analysis.cloud_api.http.client.HTTPSConnection") as ctor:
            conn = ctor.return_value
            conn.getresponse.return_value.status = 302
            with self.assertRaises(cloud_api.CloudError) as err:
                cloud_api.select_model("test-key")
            self.assertNotIn("test-key", str(err.exception))
            conn.request.assert_called_once()
            conn.close.assert_called_once()

    def test_registry_overlay_idempotent_and_conservative(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "base.sqlite"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE acts(kind,issuer,signed,number,title)")
            prior = path.read_bytes()
            title = "О внесении изменений в постановление Правительства Российской Федерации от 2 мая 2026 г. № 7"
            source = dict(documentDate="2026-05-02", number="7",
                          complexName="Постановление Правительства Российской Федерации от 02.05.2026 № 7\nО связи")
            row = dict(complexName=title)
            self.assertEqual(hints([row], path)[title], [])
            for _ in range(2):
                self.assertEqual(hints([row, source], path)[title], ["2026-05-02 № 7 — О связи"])
            with closing(sqlite3.connect(str(path)+".weekly.sqlite")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM weekly").fetchone()[0], 1)
            other = dict(source, metadata={"name": "Иная тема"})
            self.assertEqual(hints([row, other], path)[title], [])
            self.assertEqual(path.read_bytes(), prior)

    def test_joint_order_without_signatory(self):
        from analysis.title_index import _records
        doc = dict(documentDate="2026-05-02", number="1/2", signatoryAuthorityName=None,
                   complexName="Приказ двух ведомств от 02.05.2026 № 1/2\nО порядке учёта")
        self.assertEqual(list(_records([doc])), [
            ("Приказ", "двух ведомств", "2026-05-02", "1/2", "О порядке учёта")])

    def test_output_budget_spent_stops_further_billing(self):
        self.docs.extend(document(n) for n in range(13, 23))
        os.environ["NPA_BATCH_SIZE"] = "12"
        good = json.dumps(dict(results=[answer(n) for n in range(1, 5)]))
        self.generate.side_effect = [good, cloud_api.OutputLimit("length")]
        report = self.classify()
        self.assertEqual(self.generate.call_count, 2)
        for call in self.generate.call_args_list:
            self.assertEqual(len(json.loads(call.args[2][1]["content"])), 4)
        self.assertEqual([d.reason_type for d in report.decisions],
                         ["direct"] * 4 + ["unresolved"] * 8)

    def test_limited_reply_keeps_only_usage(self):
        data = {"usage": {"prompt_tokens": 4250, "completion_tokens": 8192,
                          "completion_tokens_details": {"reasoning_tokens": 8131}},
                "choices": [{"finish_reason": "length", "message": {"content": "incomplete"}}]}
        with patch("analysis.cloud_api._request", return_value=data) as send:
            usage = {}
            with self.assertRaises(cloud_api.OutputLimit):
                cloud_api.generate("test-key", MODEL, [], 10, usage)
            self.assertEqual(usage, dict(prompt_tokens=4250, completion_tokens=8192,
                                         reasoning_tokens=8131))
            self.assertEqual(send.call_args.args[3]["reasoning_effort"], "none")
            self.assertEqual(send.call_args.args[3]["max_tokens"], 8192)
