import os
import unittest
from unittest.mock import patch

from paper_search_mcp import institutional, pmc_browser
from paper_search_mcp.academic_platforms.pmc import PMCSearcher
from paper_search_mcp.academic_platforms.pubmed import PubMedSearcher


class TestResolvePmcid(unittest.TestCase):
    def test_pmcid_forms_need_no_lookup(self):
        with patch.object(pmc_browser, "_idconv", side_effect=AssertionError("no lookup expected")):
            for value in ("PMC7102627", "pmc7102627", "https://pmc.ncbi.nlm.nih.gov/articles/PMC7102627/",
                          "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC7102627/pdf/"):
                self.assertEqual(pmc_browser.resolve_pmcid(value), "PMC7102627")

    def test_pmid_doi_and_pubmed_url_use_idconv(self):
        with patch.object(pmc_browser, "_idconv", return_value="PMC7102627") as idconv:
            self.assertEqual(pmc_browser.resolve_pmcid("32142651"), "PMC7102627")
            idconv.assert_called_with("32142651")
            self.assertEqual(pmc_browser.resolve_pmcid("https://pubmed.ncbi.nlm.nih.gov/32142651/"), "PMC7102627")
            idconv.assert_called_with("32142651")
            self.assertEqual(pmc_browser.resolve_pmcid("doi:10.1016/j.cell.2020.02.052"), "PMC7102627")
            idconv.assert_called_with("10.1016/j.cell.2020.02.052")

    def test_garbage(self):
        self.assertIsNone(pmc_browser.resolve_pmcid("not an id"))
        self.assertIsNone(pmc_browser.resolve_pmcid(""))


class TestArticleUrlFilter(unittest.TestCase):
    def test_only_this_article(self):
        ok = pmc_browser._is_article_url
        self.assertTrue(ok("https://pmc.ncbi.nlm.nih.gov/articles/PMC7102627/pdf/main.pdf", "PMC7102627"))
        self.assertTrue(ok("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC7102627/pdf/x.pdf", "PMC7102627"))
        self.assertFalse(ok("https://pmc.ncbi.nlm.nih.gov/articles/PMC1111111/pdf/main.pdf", "PMC7102627"))
        self.assertFalse(ok("https://www.who.int/docs/report.pdf", "PMC7102627"))

    def test_site(self):
        self.assertEqual(institutional._site("https://www.cell.com/x"), "cell.com")
        self.assertEqual(institutional._site("https://pmc.ncbi.nlm.nih.gov/a"), "nih.gov")
        self.assertEqual(institutional._site("https://journals.example.co.uk/a"), "example.co.uk")


class TestSearcherFallback(unittest.TestCase):
    def test_pmc_uses_browser_when_direct_fails(self):
        searcher = PMCSearcher()
        with patch.object(searcher, "_download_direct", side_effect=Exception("403")), \
             patch.object(pmc_browser, "playwright_available", return_value=True), \
             patch.object(pmc_browser, "download_pmc_sync",
                          return_value={"status": "ok", "path": "/tmp/PMC1.pdf"}) as browser:
            self.assertEqual(searcher.download_pdf("PMC1", "/tmp"), "/tmp/PMC1.pdf")
            browser.assert_called_once_with("PMC1", "/tmp")

    def test_pmc_error_without_playwright(self):
        searcher = PMCSearcher()
        with patch.object(searcher, "_download_direct", side_effect=Exception("403")), \
             patch.object(pmc_browser, "playwright_available", return_value=False):
            with self.assertRaisesRegex(Exception, "institutional"):
                searcher.download_pdf("PMC1", "/tmp")

    def test_pubmed_without_pmc_copy(self):
        with patch.object(pmc_browser, "resolve_pmcid", return_value=None):
            with self.assertRaises(NotImplementedError):
                PubMedSearcher().download_pdf("12345678", "/tmp")

    def test_pubmed_with_pmc_copy(self):
        with patch.object(pmc_browser, "resolve_pmcid", return_value="PMC7102627"), \
             patch.object(PMCSearcher, "download_pdf", return_value="/tmp/PMC7102627.pdf") as dl:
            self.assertEqual(PubMedSearcher().download_pdf("32142651", "/tmp"), "/tmp/PMC7102627.pdf")
            dl.assert_called_once_with("PMC7102627", "/tmp")


if __name__ == "__main__":
    unittest.main()
