import unittest
from unittest.mock import patch

import github_report as report
import serve


class ReportImport(unittest.TestCase):
    def test_only_public_pdf_file_routes(self):
        blob = "https://github.com/acme/docs/blob/main/papers/Report%202.PDF?raw=1#p1"
        raw = "https://raw.githubusercontent.com/acme/docs/main/papers/Report%202.PDF"
        self.assertEqual(report.raw_url(blob), raw)
        self.assertEqual(report.raw_url(raw), raw)
        for bad in (blob.replace("github.com", "github.com.example"), blob.replace("/blob/", "/tree/"),
                    blob.replace("Report%202.PDF", "%2e%2e%2fother.pdf"), blob.replace("https:", "file:"),
                    blob.replace("github.com", "viewer@github.com"), blob.replace(".PDF", ".md")):
            self.assertFalse(report.raw_url(bad))
        with patch.object(report, "resolve", return_value={"abstract":"Extracted text"}) as pdf:
            self.assertEqual(serve.resolve(blob)["abstract"],"Extracted text")
            pdf.assert_called_once_with(blob,raw)

    def test_abstract_stops_before_body(self):
        text = "We introduce a new approach to tracking regressions across software releases."
        self.assertEqual(report.guide_text(["Title\nAbstract\n"+text+"\n1 Introduction\nMore text."]),
                         ("abstract",text))

    def test_unlabeled_text_not_misrepresented_as_an_abstract(self):
        text = "This technical report describes three changes to the build process and evaluates each change separately."
        self.assertEqual(report.guide_text(["Title\nAuthor\n"+text+"\n(a) Diagnostic plot\n123 456"]),
                         ("excerpt",text))
        self.assertEqual(report.guide_text(["Cover\n \n","Contents\n1.1 Evaluation . . . . . . . . . 8"]),("",""))
