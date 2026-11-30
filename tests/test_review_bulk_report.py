import unittest

import mcp_tgit_review as review


class ReviewToolCleanupTests(unittest.TestCase):
    def test_removed_review_tools_and_retained_import_and_capture(self):
        for name in ("export_patch_series", "get_review_replies", "get_reviews", "get_unmatched_reviews", "wait_for_mail", "acknowledge_reviews"):
            self.assertFalse(hasattr(review, name), name)
        self.assertTrue(callable(review.import_patch_series))
        self.assertTrue(callable(review.capture_mail))


if __name__ == "__main__":
    unittest.main()
