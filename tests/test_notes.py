import os
import tempfile
import unittest

from app import notes


class Notes(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        os.environ["NOTES_DIR"] = self.dir.name

    def tearDown(self):
        self.dir.cleanup()
        del os.environ["NOTES_DIR"]

    def test_add_and_load(self):
        self.assertEqual(notes.add("ada", "one"), 1)
        self.assertEqual(notes.add("ada", "two"), 2)
        self.assertEqual(notes.load("ada"), ["one", "two"])
        self.assertEqual(notes.load("other"), [])

    def test_user_names_cannot_leave_the_directory(self):
        with self.assertRaises(ValueError):
            notes.path_for("../x")
