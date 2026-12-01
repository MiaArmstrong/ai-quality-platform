import unittest


class CIMutationCheck(unittest.TestCase):
    def test_deliberate_failure(self):
        self.fail("deliberate mutation for #15: CI must go red")
