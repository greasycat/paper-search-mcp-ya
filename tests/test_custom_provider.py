# tests/test_custom_provider.py
import base64 as b64
import os
import shutil
import tempfile
import unittest

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from paper_search_mcp.academic_platforms.custom_provider import (
    CustomProviderFetcher,
    load_custom_provider_list,
    ordered_mirrors,
)

TEST_MIRRORS = [
    "https://mirror-a.example",
    "https://mirror-b.example",
    "https://mirror-c.example",
]

TEST_PASSWORD = "test-password"
_ENV_PASSWORD = "PAPER_SEARCH_MCP_CUSTOM_PROVIDER_PASSWORD"
_ENV_LIST = "PAPER_SEARCH_MCP_CUSTOM_PROVIDER_LIST"


def _write_encrypted_list(mirrors, password=TEST_PASSWORD):
    salt = os.urandom(16)
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000)
    key = b64.urlsafe_b64encode(kdf.derive(password.encode()))
    cipher = Fernet(key)
    fd, path = tempfile.mkstemp(prefix="custom_provider_test_", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("salt=" + b64.b64encode(salt).decode() + "\n")
        for mirror in mirrors:
            handle.write(cipher.encrypt(mirror.encode()).decode() + "\n")
    return path


def _restore_env(saved):
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


class TestCustomProviderFetcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved_env = {
            _ENV_PASSWORD: os.environ.get(_ENV_PASSWORD),
            _ENV_LIST: os.environ.get(_ENV_LIST),
        }
        path = _write_encrypted_list(TEST_MIRRORS)
        cls._tmp_list = path
        os.environ[_ENV_PASSWORD] = TEST_PASSWORD
        os.environ[_ENV_LIST] = path

    @classmethod
    def tearDownClass(cls):
        _restore_env(cls._saved_env)
        try:
            os.unlink(cls._tmp_list)
        except OSError:
            pass

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="custom_provider_test_")
        self.fetcher = CustomProviderFetcher(output_dir=self.test_dir)

    def tearDown(self):
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir)

    def test_init(self):
        """Test initialization of CustomProviderFetcher."""
        self.assertEqual(self.fetcher.base_url, TEST_MIRRORS[0])
        self.assertTrue(os.path.exists(self.test_dir))
        self.assertIsNotNone(self.fetcher.session)

    def test_init_custom_url(self):
        """Test initialization with custom URL."""
        custom_fetcher = CustomProviderFetcher(base_url="https://example-mirror.example/", output_dir=self.test_dir)
        self.assertEqual(custom_fetcher.base_url, "https://example-mirror.example")

    def test_download_pdf_empty_query(self):
        """Test download with empty query."""
        result = self.fetcher.download_pdf("")
        self.assertIsNone(result)

        result = self.fetcher.download_pdf("   ")
        self.assertIsNone(result)

    @unittest.skip("requires a live custom provider mirror (run manually)")
    def test_download_pdf_known_doi(self):
        """Test download with well-known DOIs."""
        test_dois = [
            "10.1038/nature12373",
            "10.1126/science.1232033",
            "10.1073/pnas.1320040111",
            "10.1016/j.cell.2013.06.044",
            "10.1038/35057062",
        ]

        success_count = 0
        for doi in test_dois:
            result = self.fetcher.download_pdf(doi)
            if result:
                self.assertIsInstance(result, str)
                self.assertTrue(os.path.exists(result))
                self.assertTrue(result.endswith(".pdf"))
                self.assertGreater(os.path.getsize(result), 0)
                success_count += 1
                break

        if success_count == 0:
            self.skipTest("All custom provider downloads failed (possibly blocked or CAPTCHA)")

    @unittest.skip("requires a live custom provider mirror (run manually)")
    def test_download_pdf_invalid_doi(self):
        """Test download with invalid DOI."""
        result = self.fetcher.download_pdf("10.1234/invalid.doi.123456789")
        self.assertIsNone(result)

    def test_generate_filename(self):
        """Test filename generation."""
        class MockResponse:
            def __init__(self, url, content):
                self.url = url
                self.content = content.encode()

        response = MockResponse("https://example.com/paper.pdf", "fake pdf content")
        filename = self.fetcher._generate_filename(response, "10.1234/test")
        self.assertTrue(filename.endswith(".pdf"))
        self.assertIn("_", filename)

        response = MockResponse("https://example.com/page", "fake content")
        filename = self.fetcher._generate_filename(response, "test-paper")
        self.assertTrue(filename.endswith(".pdf"))
        self.assertIn("test-paper", filename)

    def test_get_direct_url_pdf_url(self):
        """Test _get_direct_url with a direct PDF URL."""
        pdf_url = "https://example.com/paper.pdf"
        self.assertEqual(self.fetcher._get_direct_url(pdf_url), pdf_url)

    @unittest.skip("requires a live custom provider mirror (run manually)")
    def test_get_direct_url_doi(self):
        """Test _get_direct_url with DOIs."""
        test_dois = [
            "10.1038/nature12373",
            "10.1126/science.1232033",
            "10.1073/pnas.1320040111",
        ]
        for doi in test_dois:
            result = self.fetcher._get_direct_url(doi)
            if result:
                self.assertTrue(result.startswith("http"))
                break

    def test_session_headers(self):
        """Test that session has proper headers."""
        self.assertIn("User-Agent", self.fetcher.session.headers)
        self.assertIn("Mozilla", self.fetcher.session.headers["User-Agent"])

    def test_output_directory_creation(self):
        """Test that output directory is created."""
        new_dir = os.path.join(self.test_dir, "subdir", "nested")
        fetcher = CustomProviderFetcher(output_dir=new_dir)
        self.assertTrue(os.path.exists(new_dir))

    @unittest.skip("requires a live custom provider mirror (run manually)")
    def test_error_handling(self):
        """Test error handling for various scenarios."""
        result = self.fetcher.download_pdf("this-is-definitely-not-a-valid-doi-or-identifier-12345")
        self.assertIsInstance(result, (str, type(None)))

        result = self.fetcher.download_pdf("")
        self.assertIsNone(result)


class TestCustomProviderList(unittest.TestCase):
    def test_mirror_list_decrypts_to_https_urls(self):
        path = _write_encrypted_list(TEST_MIRRORS)
        saved = {_ENV_PASSWORD: os.environ.get(_ENV_PASSWORD), _ENV_LIST: os.environ.get(_ENV_LIST)}
        os.environ[_ENV_PASSWORD] = TEST_PASSWORD
        os.environ[_ENV_LIST] = path
        try:
            self.assertEqual(load_custom_provider_list(), TEST_MIRRORS)
        finally:
            _restore_env(saved)
            os.unlink(path)

    def test_load_without_password_returns_empty(self):
        import paper_search_mcp.academic_platforms.custom_provider as cp

        path = _write_encrypted_list(TEST_MIRRORS)
        saved = {_ENV_LIST: os.environ.get(_ENV_LIST)}
        os.environ[_ENV_LIST] = path
        original = cp._password
        cp._password = lambda: None
        try:
            self.assertEqual(load_custom_provider_list(), [])
        finally:
            cp._password = original
            _restore_env(saved)
            os.unlink(path)

    def test_ordered_mirrors_prepends_override_and_dedupes(self):
        import paper_search_mcp.academic_platforms.custom_provider as cp

        original = cp.load_custom_provider_list
        cp.load_custom_provider_list = lambda: list(TEST_MIRRORS)
        try:
            override = "https://example.com"
            mirrors = ordered_mirrors(override)
            self.assertEqual(mirrors[0], override)
            self.assertEqual(len(mirrors), len(set(mirrors)))
            self.assertTrue(any(m != override for m in mirrors))
        finally:
            cp.load_custom_provider_list = original

    def test_ordered_mirrors_is_empty_when_list_is_missing(self):
        import paper_search_mcp.academic_platforms.custom_provider as cp

        original = cp.load_custom_provider_list
        cp.load_custom_provider_list = lambda: []
        try:
            self.assertEqual(ordered_mirrors(), [])
        finally:
            cp.load_custom_provider_list = original


if __name__ == "__main__":
    unittest.main()
