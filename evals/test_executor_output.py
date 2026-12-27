import unittest

from tools.executor import execute


class ExecutorOutputTests(unittest.TestCase):
    def test_invalid_utf8_from_subprocess_is_preserved_with_replacement(self):
        result = execute(
            "printf '\\377\\n'; printf '\\376\\n' >&2",
            timeout=5,
            force=True,
            approval_required=False,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["data"]["exit_code"], 0)
        self.assertEqual(result["data"]["stdout"], "\ufffd\n")
        self.assertEqual(result["data"]["stderr"], "\ufffd\n")


if __name__ == "__main__":
    unittest.main()
