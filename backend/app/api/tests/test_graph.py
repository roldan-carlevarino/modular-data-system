import os
import unittest
from unittest.mock import patch

import psycopg2

from routers import graph


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to an isolated Postgres database")
class GraphTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg2.connect(os.environ["TEST_DATABASE_URL"])
        cur = self.db.cursor()
        cur.execute("""
            DROP TABLE IF EXISTS knowledge_block_projects, knowledge_concept_projects,
              knowledge_blocks, knowledge_concepts, project_attachment, lib_item_collection,
              lib_item, lib_collection, projects CASCADE;
            CREATE TABLE projects (id INT PRIMARY KEY, name TEXT, parent_id INT, type TEXT, status TEXT);
            CREATE TABLE lib_collection (id INT PRIMARY KEY, name TEXT, project_id INT, parent_id INT);
            CREATE TABLE lib_item (id INT PRIMARY KEY, title TEXT, type TEXT, status TEXT);
            CREATE TABLE lib_item_collection (item_id INT, collection_id INT);
            CREATE TABLE project_attachment (id INT PRIMARY KEY, name TEXT, project_id INT, kind TEXT);
            CREATE TABLE knowledge_concepts (id INT PRIMARY KEY, name TEXT, parent_concept_id INT);
            CREATE TABLE knowledge_concept_projects (concept_id INT, project_id INT);
            CREATE TABLE knowledge_blocks (id INT PRIMARY KEY, name TEXT, content TEXT, concept_id INT,
                                           depends_on_block_id INT, block_type TEXT);
            CREATE TABLE knowledge_block_projects (block_id INT, project_id INT);
            INSERT INTO projects VALUES (1, 'Project', NULL, 'project', 'active');
            INSERT INTO lib_collection VALUES (1, 'Parent', 1, NULL), (2, 'Child', NULL, 1);
            INSERT INTO lib_item VALUES (1, 'Linked', 'book', 'reading'), (2, 'Unsorted', 'paper', 'to_read');
            INSERT INTO lib_item_collection VALUES (1, 2), (1, 2);
            INSERT INTO knowledge_concepts VALUES (1, 'Parent', NULL), (2, 'Child', 1);
            INSERT INTO knowledge_concept_projects VALUES (1, 1);
            INSERT INTO knowledge_blocks VALUES (1, 'First', '', 1, NULL, 'note'),
                                                (2, 'Second', '', 2, 1, 'note');
            INSERT INTO knowledge_block_projects VALUES (2, 1);
        """)
        self.db.commit()
        self.connect = patch.object(graph, "_conn", side_effect=lambda: psycopg2.connect(os.environ["TEST_DATABASE_URL"]))
        self.connect.start()

    def tearDown(self):
        self.connect.stop()
        self.db.close()

    def test_graph_includes_hierarchies_dependencies_and_uncollected_items(self):
        result = graph.get_graph()
        ids = {node["id"] for node in result["nodes"]}
        self.assertIn("item:2", ids)
        self.assertIn("block:2", ids)
        edges = [(e["source"], e["target"], e["kind"]) for e in result["edges"]]
        self.assertIn(("concept:1", "concept:2", "subconcept"), edges)
        self.assertIn(("collection:1", "collection:2", "subcollection"), edges)
        self.assertIn(("block:2", "block:1", "depends_on"), edges)
        self.assertEqual(edges.count(("collection:2", "item:1", "contains")), 1)
        self.assertEqual(result["warnings"], [])

    def test_missing_optional_table_is_reported_without_losing_other_sections(self):
        cur = self.db.cursor()
        cur.execute("DROP TABLE lib_item_collection")
        self.db.commit()
        with self.assertLogs("routers.graph", level="WARNING"):
            result = graph.get_graph()
        self.assertIn("Item connections unavailable", result["warnings"])
        self.assertIn("item:2", {node["id"] for node in result["nodes"]})
        self.assertIn("subconcept", {edge["kind"] for edge in result["edges"]})

    def test_other_database_errors_are_not_silently_ignored(self):
        cur = self.db.cursor()
        cur.execute("ALTER TABLE knowledge_blocks DROP COLUMN depends_on_block_id")
        self.db.commit()
        with self.assertLogs("routers.graph", level="ERROR"), self.assertRaises(graph.HTTPException) as error:
            graph.get_graph()
        self.assertEqual(error.exception.status_code, 500)
