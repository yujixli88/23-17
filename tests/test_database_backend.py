import unittest
from unittest.mock import patch

import database


class PostgresBackendTests(unittest.TestCase):
    def test_postgres_connection_translates_placeholders(self):
        class RecordingConnection:
            query = ""
            parameters = ()

            def execute(self, query, parameters):
                self.query = query
                self.parameters = parameters
                return self

        raw_connection = RecordingConnection()
        connection = database.PostgresConnection(raw_connection)

        result = connection.execute(
            "SELECT id FROM users WHERE email = ? AND username = ?",
            ("detective@example.com", "detective"),
        )

        self.assertIs(result, raw_connection)
        self.assertEqual(
            raw_connection.query,
            "SELECT id FROM users WHERE email = %s AND username = %s",
        )
        self.assertEqual(
            raw_connection.parameters,
            ("detective@example.com", "detective"),
        )

    def test_postgres_url_accepts_postgres_scheme(self):
        with patch.object(
            database, "DATABASE_URL", "postgres://user:pass@db.example/app"
        ):
            self.assertEqual(
                database._postgres_url(),
                "postgresql://user:pass@db.example/app",
            )

    def test_render_requires_an_independent_database_url(self):
        with patch.object(database, "DATABASE_URL", None), patch.object(
            database, "IS_RENDER", True
        ):
            with self.assertRaisesRegex(RuntimeError, "independent PostgreSQL"):
                with database.connect():
                    pass
