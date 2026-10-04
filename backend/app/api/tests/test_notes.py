import re
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from routers import notes
from routers.auth import create_access_token, get_current_user


class FakeDatabase:
    def __init__(self):
        self.rows = {}

    def connect(self):
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, database):
        self.database = database
        self.cursor_instance = FakeCursor(database)

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class FakeCursor:
    def __init__(self, database):
        self.database = database
        self.result = None
        self.results = []

    def execute(self, statement, params=()):
        sql = " ".join(statement.split())
        self.result = None
        self.results = []

        if sql.startswith("INSERT INTO app_note"):
            note_id, owner, profile, title, body, color, created, updated = params
            self.database.rows[note_id] = [
                note_id, owner, profile, title, body, color, created, updated,
            ]
            self.result = self._public_row(self.database.rows[note_id])
            return

        if sql.startswith("SELECT") and "FROM app_note" in sql:
            self.assert_owner_profile_scope(sql)
            owner, profile = params[:2]
            if "AND id = %s" in sql:
                row = self.database.rows.get(params[2])
                if row and row[1] == owner and row[2] == profile:
                    self.result = self._public_row(row)
            else:
                q = params[2].casefold() if "POSITION(" in sql else None
                selected = [
                    row for row in self.database.rows.values()
                    if row[1] == owner and row[2] == profile
                    and (q is None or q in row[3].casefold() or q in row[4].casefold())
                ]
                selected.sort(key=lambda row: (row[6], row[0]), reverse=True)
                self.results = [self._public_row(row) for row in selected]
            return

        if sql.startswith("UPDATE app_note"):
            self.assert_owner_profile_scope(sql)
            set_clause = sql.split("SET ", 1)[1].split(" WHERE ", 1)[0]
            fields = re.findall(r"(title|body|color) = %s", set_clause)
            owner, profile, note_id = params[-3:]
            row = self.database.rows.get(note_id)
            if row and row[1] == owner and row[2] == profile:
                for field, value in zip(fields, params):
                    row[{"title": 3, "body": 4, "color": 5}[field]] = value
                now_ms = params[len(fields)]
                row[7] = max(now_ms, row[7] + 1)
                self.result = self._public_row(row)
            return

        if sql.startswith("DELETE FROM app_note"):
            self.assert_owner_profile_scope(sql)
            owner, profile, note_id = params
            row = self.database.rows.get(note_id)
            if row and row[1] == owner and row[2] == profile:
                del self.database.rows[note_id]
                self.result = (note_id,)
            return

        raise AssertionError(f"Unexpected SQL: {sql}")

    @staticmethod
    def assert_owner_profile_scope(sql):
        if "WHERE owner = %s AND profile = %s" not in sql:
            raise AssertionError("Note query must scope by JWT owner and profile")

    @staticmethod
    def _public_row(row):
        return row[0], row[3], row[4], row[5], row[6], row[7]

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.results

    def close(self):
        pass


class NotesApiTests(unittest.TestCase):
    def setUp(self):
        self.database = FakeDatabase()
        self.connection_patch = patch.object(notes, "_conn", self.database.connect)
        self.connection_patch.start()
        self.addCleanup(self.connection_patch.stop)

    def test_create_defaults_to_empty_yellow_and_server_timestamps(self):
        result = notes.create_note("Keysight", {}, "alice")

        self.assertEqual(result["title"], "")
        self.assertEqual(result["body"], "")
        self.assertEqual(result["color"], "yellow")
        self.assertRegex(result["id"], r"^[0-9a-f-]{36}$")
        self.assertIsInstance(result["created"], int)
        self.assertEqual(result["created"], result["updated"])
        self.assertEqual(self.database.rows[result["id"]][1], "alice")

    def test_search_is_case_insensitive_ordered_and_isolated(self):
        with patch.object(notes.time, "time_ns", side_effect=(
            1_000_000, 2_000_000, 3_000_000, 4_000_000,
        )):
            older = notes.create_note(
                "Study", {"title": "Eigenvalues", "body": "notes"}, "alice"
            )
            newer = notes.create_note(
                "Study", {"title": "Other", "body": "EIGENVALUE example"}, "alice"
            )
            notes.create_note("Keysight", {"title": "Eigenvalues"}, "alice")
            notes.create_note("Study", {"title": "Eigenvalues"}, "bob")

        results = notes.list_notes("Study", "eIgEnVaLuE", "alice")

        self.assertEqual([item["id"] for item in results], [newer["id"], older["id"]])

    def test_other_profile_or_owner_is_indistinguishable_from_missing(self):
        item = notes.create_note("Keysight", {"title": "Private"}, "alice")

        for profile, owner in (("Study", "alice"), ("Keysight", "bob")):
            with self.subTest(profile=profile, owner=owner):
                with self.assertRaises(HTTPException) as raised:
                    notes.get_note(profile, item["id"], owner)
                self.assertEqual(raised.exception.status_code, 404)

    def test_patch_preserves_unmentioned_fields_created_and_other_window_changes(self):
        item = notes.create_note(
            "Personal Projects",
            {"title": "Draft", "body": "First", "color": "pink"},
            "alice",
        )

        title_update = notes.update_note(
            "Personal Projects", item["id"], {"title": "Edited"}, "alice"
        )
        body_update = notes.update_note(
            "Personal Projects", item["id"], {"body": "Second"}, "alice"
        )

        self.assertEqual(body_update["title"], "Edited")
        self.assertEqual(body_update["body"], "Second")
        self.assertEqual(body_update["color"], "pink")
        self.assertEqual(body_update["created"], item["created"])
        self.assertGreater(body_update["updated"], title_update["updated"])

    def test_foreign_profile_or_owner_cannot_patch_or_delete(self):
        item = notes.create_note("Keysight", {"title": "Private"}, "alice")

        for profile, owner in (("Study", "alice"), ("Keysight", "bob")):
            for operation in (
                lambda: notes.update_note(profile, item["id"], {"title": "Changed"}, owner),
                lambda: notes.delete_note(profile, item["id"], owner),
            ):
                with self.subTest(profile=profile, owner=owner):
                    with self.assertRaises(HTTPException) as raised:
                        operation()
                    self.assertEqual(raised.exception.status_code, 404)
        self.assertEqual(notes.get_note("Keysight", item["id"], "alice")["title"], "Private")

    def test_profile_color_payload_and_empty_patch_validation(self):
        invalid_requests = (
            lambda: notes.list_notes("Other", None, "alice"),
            lambda: notes.create_note("Study", {"color": "purple"}, "alice"),
            lambda: notes.create_note("Study", {"owner": "bob"}, "alice"),
            lambda: notes.update_note("Study", "id", {}, "alice"),
        )
        for operation in invalid_requests:
            with self.assertRaises(HTTPException) as raised:
                operation()
            self.assertEqual(raised.exception.status_code, 400)

    def test_authenticated_owner_is_jwt_subject_and_invalid_token_is_rejected(self):
        token = create_access_token("alice")
        self.assertEqual(get_current_user(token), "alice")

        with self.assertRaises(HTTPException) as raised:
            get_current_user("not-a-valid-jwt")
        self.assertEqual(raised.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()