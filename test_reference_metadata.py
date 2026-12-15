import unittest
from unittest.mock import patch

import serve


DOI = "10.1145/3326937.3341261"
TITLE = "Behavior Sequence Transformer for E-commerce Recommendation in Alibaba"
PAPER = {"title": TITLE, "abstract": "Abstract from the preprint.", "doi": "", "figureUrl": "/fig",
         "figureCaption": "Figure 1. Architecture", "figures": [{"url": "/fig"}], "links": [],
         "pdfUrl": "https://arxiv.org/pdf/1905.06874"}
CROSSREF = {"message": {"title": [TITLE.lower() + "."], "author": [{"family": "Chen"}]}}
OPENALEX = {"doi": "https://doi.org/" + DOI, "title": TITLE,
            "ids": {"arxiv": "https://arxiv.org/abs/1905.06874"}, "abstract_inverted_index": {"two": [1], "One": [0]}}


class CitedPaper(unittest.TestCase):
    def test_exact_doi_without_crossref_or_publisher_abstract(self):
        for crossref in (CROSSREF, {}):
            with patch.object(serve, "json_record", side_effect=[crossref, OPENALEX]), \
                 patch.object(serve, "resolve_arxiv", return_value=PAPER) as lookup:
                record = serve.resolve_doi(DOI)
                lookup.assert_called_once_with("1905.06874")
                self.assertEqual((record["abstract"], record["figureUrl"], record["partial"]), ("One two", "/fig", False))
                self.assertEqual(record["pdfUrl"], "https://dl.acm.org/doi/epdf/" + DOI)

    def test_similar_titles_are_not_the_same_paper(self):
        for record, preprint in (({**OPENALEX, "doi":"10.1234/other"}, PAPER),
                                 (OPENALEX, {**PAPER, "title":TITLE + " II"})):
            with patch.object(serve, "json_record", side_effect=[CROSSREF, record]), \
                 patch.object(serve, "search_preprint", return_value=""), \
                 patch.object(serve, "resolve_arxiv", return_value=preprint):
                result = serve.resolve_doi(DOI)
                self.assertFalse(result["figureUrl"])
                self.assertFalse(result["arxivId"])

    def test_title_search_checks_author_before_using_arxiv(self):
        xml = f"""<feed xmlns="{serve.ATOM}">
          <entry><title>{TITLE}</title><author><name>Other Author</name></author><id>https://arxiv.org/abs/1234.56789</id></entry>
          <entry><title>{TITLE}</title><author><name>Qiwei Chen</name></author><id>https://arxiv.org/abs/1905.06874v2</id></entry>
        </feed>""".encode()
        with patch.object(serve, "fetch", return_value=(xml,"","")), \
             patch.object(serve, "json_record", side_effect=[CROSSREF, {}]), \
             patch.object(serve, "resolve_arxiv", return_value=PAPER) as lookup:
            p = serve.resolve_doi(DOI)
            self.assertEqual((p["abstract"],p["figureUrl"]), (PAPER["abstract"],"/fig"))
            lookup.assert_called_once_with("1905.06874")
