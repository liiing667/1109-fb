from core.models import Book
from django.test import TestCase

from import_export import resources
from import_export.exceptions import (
    ExportIntegrityError,
    ExportSequenceError,
    IncompleteExportError,
)

class BookExportResource(resources.ModelResource):
    class Meta:
        model = Book
        fields = ("id", "name")
        export_page_size = 2


class PagedExportTest(TestCase):
    def setUp(self):
        self.resource = BookExportResource()
        self.books = [Book.objects.create(name=f"book-{i}") for i in range(5)]

    def test_pages_match_the_complete_export(self):
        snapshot = self.resource.export_snapshot(Book.objects.all())
        rows = []
        for page in snapshot.pages():
            rows.extend(page.rows)
        snapshot.finish()

        self.assertEqual(5, snapshot.manifest.total_rows)
        self.assertEqual(3, snapshot.page_count)
        self.assertEqual(
            [list(row) for row in self.resource.export(Book.objects.all())],
            rows,
        )

    def test_pages_must_be_requested_in_order(self):
        snapshot = self.resource.export_snapshot(Book.objects.all())
        with self.assertRaises(ExportSequenceError):
            snapshot.get_page(2)
        snapshot.abort()

    def test_prefix_is_not_complete(self):
        snapshot = self.resource.export_snapshot(Book.objects.all())
        snapshot.get_page(1)
        self.assertEqual("partial", snapshot.close())
        self.assertIsNone(snapshot.receipt)

        snapshot = self.resource.export_snapshot(Book.objects.all())
        artifact = snapshot.new_artifact()
        artifact.add_page(snapshot.get_page(1))
        with self.assertRaises(IncompleteExportError):
            artifact.finalize()
        self.assertFalse(artifact.is_complete)

    def test_complete_artifact_requires_every_page(self):
        snapshot = self.resource.export_snapshot(Book.objects.all())
        artifact = snapshot.new_artifact()
        for page in snapshot.pages():
            artifact.add_page(page)

        receipt = artifact.finalize()
        self.assertTrue(artifact.is_complete)
        self.assertEqual(5, receipt.total_rows)
        self.assertEqual(3, receipt.page_count)

    def test_page_contents_are_verified(self):
        snapshot = self.resource.export_snapshot(Book.objects.all())
        page = snapshot.get_page(1)
        page.rows[0][1] = "tampered"
        artifact = snapshot.new_artifact()
        with self.assertRaises(ExportIntegrityError):
            artifact.add_page(page)
        snapshot.abort()

    def test_rows_are_frozen_at_snapshot_creation(self):
        snapshot = self.resource.export_snapshot(Book.objects.all())
        snapshot.get_page(1)
        # This row is on a later page.  It must not appear merely because the
        # database changed after the export started.
        Book.objects.create(name="late-book")
        remaining = []
        for page in snapshot.pages(start=2):
            remaining.extend(page.rows)
        snapshot.finish()

        self.assertEqual(5, snapshot.manifest.total_rows)
        self.assertNotIn(["6", "late-book"], remaining)

    def test_generator_early_close_leaves_no_complete_artifact(self):
        pages = self.resource.export_pages(Book.objects.all())
        self.assertEqual(1, next(pages).index)
        pages.close()
