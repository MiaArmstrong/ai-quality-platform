"""Memory bounds of tools/reproduce_claims.py (issue #14): a huge blob is never loaded whole.

The parser's size cap does not help if every blob is buffered first, so these tests measure
the peak of the tool's own allocations while it meets a blob far above the limit.
"""

from __future__ import annotations

import tracemalloc
import unittest
from unittest import mock

from tests.claims_support import run_check
from tests.test_reproduce_claims import RepoTestCase, cats
from tests.test_reproduce_claims_hardening import unsupported_reasons
from tools import claims_evidence as ce
from tools import claims_markdown as cm
from tools import reproduce_claims as rc

HUGE = 20_000_000
PEAK_LIMIT = 5_000_000


class MemoryBoundTests(RepoTestCase):
    def measured(self, repo, check, base, head):
        tracemalloc.start()
        try:
            code, rec = run_check(repo, check, base, head)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, PEAK_LIMIT, f"{check} held {peak} bytes")
        return code, rec

    def test_oversized_markdown_is_reported_without_being_loaded(self):
        repo, base, head = self.make({"README.md": "# Ok\n"}, {
            "big.md": "x" * HUGE, "ok.md": "[a](README.md) [b](big.md#part)\n"})
        code, rec = self.measured(repo, "md-links", base, head)
        self.assertEqual(0, code)
        self.assertIn("file_too_large", unsupported_reasons(rec))
        self.assertIn("anchor_may_use_unsupported_syntax", unsupported_reasons(rec))
        self.assertEqual(1, cats(rec)["file_target"])
        code, rec = self.measured(repo, "md-tables", base, head)
        self.assertEqual((3, ["file_too_large"]), (code, unsupported_reasons(rec)))

    def test_diff_check_classifies_huge_unchecked_files_and_attributes_by_streaming(self):
        repo, base, head = self.make({"README.md": "ok\n"}, {
            ".gitattributes": "text.dat -diff\n",
            "sub/.gitattributes": "# " + "x" * HUGE + "\n*.md whitespace=tab-in-indent\n",
            "text.dat": "x" * HUGE, "binary.dat": "\0" * HUGE, "ok.txt": "fine\n"})
        # git's own diff output is not under test; the attribute files and unchecked files are
        _, rec = self.measured(repo, "diff-check", base, head)
        reasons = {u["file"]: u["reason"] for u in rec["unsupported"]}
        self.assertEqual({"text.dat": "diff_attribute_disables_check", "binary.dat": "binary_file"}, reasons)
        self.assertEqual(["sub/.gitattributes"], rec["check_config"]["head_gitattributes_with_whitespace"])

    def test_markdown_is_read_in_bounded_batches_and_every_file_is_checked(self):
        count = rc.BLOB_BATCH * 2 + 1
        repo, base, head = self.make({"README.md": "# Ok\n"}, {f"d/{i}.md": f"[a{i}](gone{i}.md)\n" for i in range(count)})
        real, requested = ce.Context.read_blobs, []

        def spy(ctx, shas):
            requested.append(len(shas))
            return real(ctx, shas)

        with mock.patch.object(ce.Context, "read_blobs", spy):
            code, rec = run_check(repo, "md-links", base, head)
        self.assertEqual((1, count), (code, rec["defect_count"]))
        self.assertLessEqual(max(requested), rc.BLOB_BATCH)
        self.assertLessEqual(rc.BLOB_BATCH * cm.MAX_FILE_BYTES, 10_000_000)

    def test_text_split_across_stream_chunks_is_found(self):
        class FakeContext:
            def stream_blob(self, sha):
                yield from (b"*.md white", b"sp", b"ace=x")

        self.assertTrue(rc.contains(FakeContext(), "sha", b"whitespace"))
        self.assertFalse(rc.contains(FakeContext(), "sha", b"whitespaces"))


if __name__ == "__main__":
    unittest.main()
