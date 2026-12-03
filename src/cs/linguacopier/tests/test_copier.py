"""Tests for the content copier."""

from cs.linguacopier.browser.copier import CopyContentToLanguage
from cs.linguacopier.browser.copier import ICopyContentToLanguage
from cs.linguacopier.browser.copier import report_counts
from cs.linguacopier.browser.copier import report_rows
from cs.linguacopier.browser.copier import translation_counts
from cs.linguacopier.copier import ContentCopier
from cs.linguacopier.copier import CopyError
from cs.linguacopier.copier import CopyReport
from cs.linguacopier.copier import CopyResult
from cs.linguacopier.copier import derive_id_from_title
from cs.linguacopier.copier import NOT_TRANSLATED
from cs.linguacopier.copier import PARTIAL
from cs.linguacopier.copier import TRANSLATED
from cs.linguacopier.fields import is_translatable_field
from cs.linguacopier.fields import is_url
from cs.linguacopier.interfaces import ICopyJobQueue
from cs.linguacopier.interfaces import ITranslateThings
from cs.linguacopier.testing import CS_LINGUACOPIER_FUNCTIONAL_TESTING
from cs.linguacopier.testing import CS_LINGUACOPIER_INTEGRATION_TESTING
from cs.linguacopier.testing import FakeTranslationService
from cs.linguacopier.tests.behaviors import ITestCategorized
from plone.app.dexterity.behaviors.metadata import IBasic
from plone.app.multilingual.dx.interfaces import ILanguageIndependentField
from plone.app.multilingual.interfaces import ITranslationManager

try:
    from plone.app.multilingual.interfaces import IExternalTranslationService
except ImportError:
    IExternalTranslationService = None

from plone.app.relationfield.behavior import IRelatedItems
from plone.app.testing import setRoles
from plone.app.testing import TEST_USER_ID
from plone.app.textfield.value import RichTextValue
from plone.dexterity.interfaces import IDexterityContent
from plone.dexterity.utils import createContentInContainer
from plone.registry.interfaces import IRegistry
from plone.uuid.interfaces import IUUID
from Products.statusmessages.interfaces import IStatusMessage
from unittest import mock
from z3c.form.interfaces import WidgetActionExecutionError
from z3c.relationfield import RelationValue
from z3c.relationfield.schema import RelationChoice
from zope.component import getGlobalSiteManager
from zope.component import getUtility
from zope.interface import alsoProvides
from zope.interface import noLongerProvides
from zope.intid.interfaces import IIntIds
from zope.schema.interfaces import IVocabularyFactory

import transaction
import unittest


class DummyContent:
    def __init__(self, path):
        self._path = path

    def getPhysicalPath(self):
        return self._path


class TestHelpers(unittest.TestCase):
    def test_interface_defaults(self):
        self.assertTrue(ICopyContentToLanguage["include_context"].default)
        self.assertTrue(ICopyContentToLanguage["include_children"].default)
        self.assertTrue(ICopyContentToLanguage["target_languages"].required)
        self.assertEqual(ICopyContentToLanguage["mode"].default, "auto")


class TestTranslatableFieldPredicate(unittest.TestCase):
    """Only free-text fields are sent to the translation service."""

    def test_free_text_fields_are_translatable(self):
        from plone.app.contenttypes.behaviors.richtext import IRichTextBehavior

        self.assertTrue(is_translatable_field(IBasic["title"]))
        self.assertTrue(is_translatable_field(IBasic["description"]))
        self.assertTrue(is_translatable_field(IRichTextBehavior["text"]))

    def test_none_is_not_translatable(self):
        self.assertFalse(is_translatable_field(None))

    def test_non_text_fields_are_not_translatable(self):
        from plone.namedfile.field import NamedBlobFile
        from plone.namedfile.field import NamedBlobImage
        from plone.schema import Email
        from plone.schema import JSONField
        from z3c.relationfield.schema import RelationChoice
        from z3c.relationfield.schema import RelationList
        from zope.schema import Bool
        from zope.schema import Date
        from zope.schema import Datetime
        from zope.schema import Decimal
        from zope.schema import Float
        from zope.schema import Int
        from zope.schema import Password
        from zope.schema import Time
        from zope.schema import URI

        not_translatable = {
            "choice": ITestCategorized["test_category"],
            "choice list": ITestCategorized["test_topics"],
            "bool": Bool(),
            "int": Int(),
            "float": Float(),
            "decimal": Decimal(),
            "date": Date(),
            "datetime": Datetime(),
            "time": Time(),
            "email": Email(),
            "uri": URI(),
            "password": Password(),
            "json": JSONField(),
            "relation choice": RelationChoice(
                vocabulary="plone.app.vocabularies.Catalog"
            ),
            "relation list": RelationList(
                value_type=RelationChoice(vocabulary="plone.app.vocabularies.Catalog")
            ),
            "blob image": NamedBlobImage(),
            "blob file": NamedBlobFile(),
        }
        for label, field in not_translatable.items():
            with self.subTest(field=label):
                self.assertFalse(is_translatable_field(field))

    def test_metadata_fields_are_not_translatable(self):
        from plone.app.dexterity.behaviors.metadata import IOwnership

        # the ownership fieldset: metadata, not content
        self.assertFalse(is_translatable_field(IOwnership["creators"]))
        self.assertFalse(is_translatable_field(IOwnership["contributors"]))
        self.assertFalse(is_translatable_field(IOwnership["rights"]))


class TestUrlPredicate(unittest.TestCase):
    """URL-like values are copied verbatim, never sent to translation."""

    def test_urls_are_detected(self):
        for value in (
            "https://example.com/path",
            "http://example.com",
            "mailto:user@example.com",
            "tel:+34123456789",
            "//example.com/path",
            "/ca/news",
            "${portal_url}/resolveuid/abc",
            "${navigation_root_url}/path",
            "www.example.com",
        ):
            with self.subTest(value=value):
                self.assertTrue(is_url(value))

    def test_text_is_not_a_url(self):
        for value in ("Hello world", "", "example.com", "Hola: que tal", None):
            with self.subTest(value=value):
                self.assertFalse(is_url(value))


class TestDeriveIdFromTitle(unittest.TestCase):
    """Id derivation uses the target language's URL normalizer."""

    layer = CS_LINGUACOPIER_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer["portal"]
        setRoles(self.portal, TEST_USER_ID, ["Manager"])

    def _doc(self, title):
        return createContentInContainer(self.portal["ca"], "Document", title=title)

    def test_uses_the_target_language_normalizer(self):
        # the German normalizer maps "Ä" to "ae"; the generic one does not
        doc = self._doc("Ärger")

        derive_id_from_title(doc, "de")

        self.assertEqual(doc.getId(), "aerger")

    def test_keeps_the_id_when_the_title_normalizes_to_nothing(self):
        doc = self._doc("Hello")
        original = doc.getId()
        doc.title = "!!!"

        derive_id_from_title(doc, "es")

        self.assertEqual(doc.getId(), original)


class TestReportViewModel(unittest.TestCase):
    def _report(self):
        target = DummyContent(("plone", "es", "good"))
        source = DummyContent(("plone", "ca", "bad"))
        return CopyReport(
            successes=[
                CopyResult(
                    target=target,
                    language="es",
                    status="created",
                    translation=TRANSLATED,
                ),
                CopyResult(
                    target=target,
                    language="ca",
                    status="updated",
                    translation=PARTIAL,
                ),
                CopyResult(
                    target=target,
                    language="es",
                    status="skipped",
                    translation=NOT_TRANSLATED,
                ),
            ],
            errors=[CopyError(source=source, language="es", message="boom")],
        )

    def test_report_counts(self):
        self.assertEqual(
            report_counts(self._report()),
            {"created": 1, "updated": 1, "skipped": 1, "failed": 1},
        )

    def test_report_rows(self):
        report = self._report()
        rows = report_rows(report)

        self.assertEqual(len(rows), 4)
        self.assertEqual(
            {row["status"] for row in rows},
            {"created", "updated", "skipped", "failed"},
        )
        failure = [row for row in rows if row["status"] == "failed"][0]
        self.assertEqual(failure["object"], report.errors[0].source)
        self.assertEqual(failure["language"], "es")
        self.assertEqual(failure["message"], "boom")
        self.assertIsNone(failure["translation"])

    def test_translation_counts(self):
        self.assertEqual(
            translation_counts(self._report()),
            {"translated": 1, "partial": 1, "not_translated": 1},
        )

    def test_translation_counts_of_none(self):
        self.assertEqual(
            translation_counts(None),
            {"translated": 0, "partial": 0, "not_translated": 0},
        )

    def test_none_report_is_tolerated(self):
        # the form template evaluates the counts before its condition guard,
        # i.e. on the initial GET too, when no copy has run yet
        self.assertEqual(
            report_counts(None),
            {"created": 0, "updated": 0, "skipped": 0, "failed": 0},
        )
        self.assertEqual(report_rows(None), [])


class TestCopier(unittest.TestCase):
    layer = CS_LINGUACOPIER_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer["portal"]
        self.request = self.layer["request"]
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        self.ca = self.portal["ca"]

    def _create_document(self, container=None, title="A document", text=None):
        container = container if container is not None else self.ca
        kwargs = {}
        if text is not None:
            kwargs["text"] = RichTextValue(text, "text/html", "text/x-html-safe")
        return createContentInContainer(container, "Document", title=title, **kwargs)

    def _form_for(self, obj):
        return CopyContentToLanguage(obj, self.request)

    def _copy(self, obj, languages):
        return ContentCopier(obj).copy(languages, include_context=True)

    def _run_handler(self, obj, data, errors=None):
        form = self._form_for(obj)
        form.extractData = lambda: (data, errors or [])
        form.copy_content_to(form, None)
        return form

    # sibling order

    def test_copy_preserves_nested_sibling_order(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        sub = createContentInContainer(folder, "Folder", title="Sub")
        x = createContentInContainer(sub, "Document", title="X")
        y = createContentInContainer(sub, "Document", title="Y")
        # reorder the subfolder: Y before X
        sub.getOrdering().moveObjectToPosition(y.getId(), 0)

        ContentCopier(folder).copy(["es"], include_context=True, include_children=True)

        target_sub = ITranslationManager(sub).get_translation("es")
        target_x = ITranslationManager(x).get_translation("es")
        target_y = ITranslationManager(y).get_translation("es")
        self.assertEqual(
            list(target_sub.objectIds()), [target_y.getId(), target_x.getId()]
        )

    def test_copy_reorders_an_existing_translation(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        a = createContentInContainer(folder, "Document", title="A")
        b = createContentInContainer(folder, "Document", title="B")
        # source order is B, A
        folder.getOrdering().moveObjectToPosition(b.getId(), 0)
        # pre-create the translations in the opposite order (A, B)
        ITranslationManager(folder).add_translation("es")
        target_a = ITranslationManager(a).add_translation("es")
        target_b = ITranslationManager(b).add_translation("es")

        ContentCopier(folder).copy(["es"], include_context=True, include_children=True)

        target = ITranslationManager(folder).get_translation("es")
        self.assertEqual(list(target.objectIds()), [target_b.getId(), target_a.getId()])

    def test_copy_enumerates_each_item_once_in_document_order(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        createContentInContainer(folder, "Document", title="A")
        sub = createContentInContainer(folder, "Folder", title="Sub")
        createContentInContainer(sub, "Document", title="X")
        createContentInContainer(folder, "Document", title="B")

        report = ContentCopier(folder).copy(
            ["es"], include_context=True, include_children=True
        )

        # depth first, in the source's sibling order, and each item once
        self.assertEqual(
            [result.target.getId() for result in report.successes],
            ["folder", "a", "sub", "x", "b"],
        )

    def test_copy_creates_parents_before_their_children(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        sub = createContentInContainer(folder, "Folder", title="Sub")
        subsub = createContentInContainer(sub, "Folder", title="SubSub")

        report = ContentCopier(folder).copy(
            ["es"], include_context=True, include_children=True
        )

        # items are processed (and so created) depth first, parents first
        self.assertEqual(
            [(result.target.getId(), result.language) for result in report.successes],
            [("folder", "es"), ("sub", "es"), ("subsub", "es")],
        )

        # and each translation is nested under its parent's translation
        folder_es = ITranslationManager(folder).get_translation("es")
        sub_es = ITranslationManager(sub).get_translation("es")
        subsub_es = ITranslationManager(subsub).get_translation("es")
        self.assertEqual(sub_es.aq_parent, folder_es)
        self.assertEqual(subsub_es.aq_parent, sub_es)

    def test_copy_orders_contents_when_context_is_not_copied(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        a = createContentInContainer(folder, "Document", title="A")
        b = createContentInContainer(folder, "Document", title="B")
        # source order is B, A
        folder.getOrdering().moveObjectToPosition(b.getId(), 0)
        # pre-create the folder translation and the children's, in A, B order
        target = ITranslationManager(folder).add_translation("es")
        target_a = ITranslationManager(a).add_translation("es")
        target_b = ITranslationManager(b).add_translation("es")

        ContentCopier(folder).copy(["es"], include_context=False, include_children=True)

        self.assertEqual(list(target.objectIds()), [target_b.getId(), target_a.getId()])

    # copy_contents_of / copy pipeline

    def test_copy_creates_translation(self):
        doc = self._create_document(title="Hello", text="<p>World</p>")
        self.assertEqual(doc.Language(), "ca")

        report = self._copy(doc, ["es"])

        manager = ITranslationManager(doc)
        self.assertTrue(manager.has_translation("es"))
        translated = manager.get_translation("es")
        self.assertEqual(translated.Title(), "Hello")
        self.assertEqual(translated.text.raw, "<p>World</p>")
        self.assertEqual(translated.Language(), "es")
        self.assertEqual([r.status for r in report.successes], ["created"])
        self.assertEqual(report.errors, [])

    def test_copy_updates_existing_translation(self):
        doc = self._create_document(title="Hello")
        manager = ITranslationManager(doc)
        translated = manager.add_translation("es")
        translated.title = "Outdated"

        doc.title = "Fresh"
        report = self._copy(doc, ["es"])

        self.assertEqual(manager.get_translation("es").Title(), "Fresh")
        self.assertEqual([r.status for r in report.successes], ["updated"])

    def test_copy_fields_dexterity_skips_language(self):
        doc = self._create_document(title="Hello")
        translated = ITranslationManager(doc).add_translation("es")

        ContentCopier(doc).copy_fields_dexterity(doc, translated)

        self.assertEqual(translated.Language(), "es")
        self.assertEqual(translated.title, "Hello")

    def test_copy_other_properties(self):
        doc = self._create_document()
        translated = ITranslationManager(doc).add_translation("es")
        copier = ContentCopier(doc)

        doc.manage_addProperty("layout", "folder_listing", "string")
        copier.copy_other_properties(doc, translated)
        self.assertTrue(translated.hasProperty("layout"))
        self.assertEqual(translated.getProperty("layout"), "folder_listing")

        doc.manage_changeProperties(layout="summary_view")
        copier.copy_other_properties(doc, translated)
        self.assertEqual(translated.getProperty("layout"), "summary_view")

    def test_copy_other_things_calls_adapters(self):
        class DummyTranslator:
            def __init__(self, source, target):
                self.source = source
                self.target = target

            def translate(self):
                self.target.title = "Handled by adapter"

        gsm = getGlobalSiteManager()
        gsm.registerAdapter(
            DummyTranslator,
            (IDexterityContent, IDexterityContent),
            ITranslateThings,
            name="dummy-translator",
        )
        try:
            doc = self._create_document(title="Hello")
            translated = ITranslationManager(doc).add_translation("es")
            ContentCopier(doc).copy_other_things(doc, translated)
            self.assertEqual(translated.title, "Handled by adapter")
        finally:
            gsm.unregisterAdapter(
                DummyTranslator,
                (IDexterityContent, IDexterityContent),
                ITranslateThings,
                name="dummy-translator",
            )

    def test_change_content_richtext(self):
        doc = self._create_document(text="<p>Hello</p>")
        translated = ITranslationManager(doc).add_translation("es")

        ContentCopier(doc).change_content(doc, translated, "text")

        self.assertEqual(translated.text.raw, "<p>Hello</p>")

    def test_change_content_relationlist(self):
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        ITranslationManager(related).add_translation("es")
        translated = ITranslationManager(doc).add_translation("es")

        intids = getUtility(IIntIds)
        try:
            related_id = intids.getId(related)
        except KeyError:
            related_id = intids.register(related)
        doc.relatedItems = [RelationValue(related_id)]

        ContentCopier(doc).change_content(
            doc, translated, "relatedItems", IRelatedItems["relatedItems"]
        )

        related_es = ITranslationManager(related).get_translation("es")
        self.assertEqual(len(translated.relatedItems), 1)
        self.assertEqual(translated.relatedItems[0].to_object, related_es)

    def test_change_content_relation_choice(self):
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        ITranslationManager(related).add_translation("es")
        translated = ITranslationManager(doc).add_translation("es")

        intids = getUtility(IIntIds)
        try:
            related_id = intids.getId(related)
        except KeyError:
            related_id = intids.register(related)
        doc.test_related = RelationValue(related_id)

        field = RelationChoice(vocabulary="plone.app.vocabularies.Catalog")
        ContentCopier(doc).change_content(doc, translated, "test_related", field)

        related_es = ITranslationManager(related).get_translation("es")
        self.assertEqual(translated.test_related.to_object, related_es)

    def test_behavior_relation_is_remapped(self):
        # The relation lives on a behavior whose adapter is not the content
        # object, so the adapter has no Language(); remapping must still find
        # the target language.
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        ITranslationManager(related).add_translation("es")

        intids = getUtility(IIntIds)
        try:
            related_id = intids.getId(related)
        except KeyError:
            related_id = intids.register(related)
        doc.test_related = [RelationValue(related_id)]

        report = self._copy(doc, ["es"])

        translated = ITranslationManager(doc).get_translation("es")
        related_es = ITranslationManager(related).get_translation("es")
        self.assertEqual([r.status for r in report.successes], ["created"])
        self.assertEqual(report.errors, [])
        self.assertEqual(translated.test_related[0].to_object, related_es)

    def test_custom_relation_list_fields_are_remapped(self):
        # cs_dynamicpages defines its own RelationList subclass with a
        # project-specific marker; another custom field may only provide
        # IRelationList without subclassing RelationList. Both must be
        # recognised as relation lists and remapped.
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        ITranslationManager(related).add_translation("es")

        intids = getUtility(IIntIds)
        try:
            related_id = intids.getId(related)
        except KeyError:
            related_id = intids.register(related)
        doc.test_related_image = [RelationValue(related_id)]
        doc.test_interface_related = [RelationValue(related_id)]

        report = self._copy(doc, ["es"])

        translated = ITranslationManager(doc).get_translation("es")
        related_es = ITranslationManager(related).get_translation("es")
        self.assertEqual([r.status for r in report.successes], ["created"])
        self.assertEqual(report.errors, [])
        self.assertEqual(translated.test_related_image[0].to_object, related_es)
        self.assertEqual(translated.test_interface_related[0].to_object, related_es)

    def test_relation_list_keeps_related_item_without_translation(self):
        translated_item = self._create_document(title="Translated")
        untranslated_item = self._create_document(title="Untranslated")
        doc = self._create_document(title="Main")
        ITranslationManager(translated_item).add_translation("es")

        intids = getUtility(IIntIds)
        ids = {}
        for item in (translated_item, untranslated_item):
            try:
                ids[item] = intids.getId(item)
            except KeyError:
                ids[item] = intids.register(item)
        doc.test_related = [
            RelationValue(ids[translated_item]),
            RelationValue(ids[untranslated_item]),
        ]

        report = self._copy(doc, ["es"])

        translated = ITranslationManager(doc).get_translation("es")
        translated_es = ITranslationManager(translated_item).get_translation("es")
        self.assertEqual(report.errors, [])
        self.assertEqual(
            [relation.to_object for relation in translated.test_related],
            [translated_es, untranslated_item],
        )

    def test_relation_choice_keeps_related_item_without_translation(self):
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        translated = ITranslationManager(doc).add_translation("es")

        intids = getUtility(IIntIds)
        try:
            related_id = intids.getId(related)
        except KeyError:
            related_id = intids.register(related)
        doc.test_related = RelationValue(related_id)

        field = RelationChoice(vocabulary="plone.app.vocabularies.Catalog")
        ContentCopier(doc).change_content(doc, translated, "test_related", field)

        self.assertEqual(translated.test_related.to_object, related)

    def test_internal_link_is_remapped_to_translation(self):
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        translated_related = ITranslationManager(related).add_translation("es")
        doc.test_link = "${portal_url}/resolveuid/" + IUUID(related)

        report = self._copy(doc, ["es"])

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(report.errors, [])
        self.assertEqual(
            translated.test_link,
            "${portal_url}/resolveuid/" + IUUID(translated_related),
        )

    def test_internal_link_without_translation_is_kept(self):
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        doc.test_link = "${portal_url}/resolveuid/" + IUUID(related)

        report = self._copy(doc, ["es"])

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(report.errors, [])
        self.assertEqual(
            translated.test_link, "${portal_url}/resolveuid/" + IUUID(related)
        )

    def test_external_links_are_not_remapped(self):
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        ITranslationManager(related).add_translation("es")
        doc.test_link = "https://example.com/resolveuid/" + IUUID(related)

        self._copy(doc, ["es"])
        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(
            translated.test_link, "https://example.com/resolveuid/" + IUUID(related)
        )

        doc.test_link = "mailto:user@example.com"
        self._copy(doc, ["es"])
        self.assertEqual(translated.test_link, "mailto:user@example.com")

    def test_url_values_are_not_sent_to_translation(self):
        doc = self._create_document(title="Hello")
        doc.description = "https://example.com/path"
        doc.test_link = "${portal_url}/resolveuid/abc"

        with mock.patch(
            "cs.linguacopier.copier.translation.translate",
            side_effect=lambda value, source, target: "[es] " + value,
        ) as translate:
            ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.description, "https://example.com/path")
        self.assertEqual(translated.test_link, "${portal_url}/resolveuid/abc")
        self.assertEqual(translated.title, "[es] Hello")
        values = [call.args[0] for call in translate.call_args_list]
        self.assertNotIn("https://example.com/path", values)
        self.assertNotIn("${portal_url}/resolveuid/abc", values)

    def test_language_independent_relation_is_left_to_pam(self):
        # relatedItems is marked language-independent in the test fixture.
        # The copier skips it; plone.app.multilingual copies it when it creates
        # the translation and remaps the relation to the target-language object.
        related = self._create_document(title="Related")
        doc = self._create_document(title="Main")
        ITranslationManager(related).add_translation("es")

        intids = getUtility(IIntIds)
        try:
            related_id = intids.getId(related)
        except KeyError:
            related_id = intids.register(related)
        doc.relatedItems = [RelationValue(related_id)]

        report = self._copy(doc, ["es"])

        translated = ITranslationManager(doc).get_translation("es")
        related_es = ITranslationManager(related).get_translation("es")
        self.assertEqual([r.status for r in report.successes], ["created"])
        self.assertEqual(len(translated.relatedItems), 1)
        # the relation was remapped to the Spanish translation of the target...
        self.assertEqual(translated.relatedItems[0].to_object, related_es)
        # ...and not left pointing at the source-language object
        self.assertNotEqual(translated.relatedItems[0].to_object, related)

    def test_copy_reports_skipped_lif(self):
        brains = self.portal.portal_catalog(portal_type="LIF")
        self.assertTrue(brains, "No LIF found in the test fixture")
        lif = brains[0].getObject()
        self.assertEqual(lif.portal_type, "LIF")

        report = self._copy(lif, ["es"])

        self.assertEqual([r.status for r in report.successes], ["skipped"])
        self.assertEqual(report.successes[0].target, lif)
        self.assertFalse(ITranslationManager(lif).has_translation("es"))

    def test_copy_is_best_effort_and_rolls_back_the_failed_object(self):
        class ExplodingTranslator:
            def __init__(self, source, target):
                self.source = source

            def translate(self):
                if self.source.title == "Bad":
                    raise ValueError("boom")

        gsm = getGlobalSiteManager()
        gsm.registerAdapter(
            ExplodingTranslator,
            (IDexterityContent, IDexterityContent),
            ITranslateThings,
            name="exploding-translator",
        )
        try:
            folder = createContentInContainer(self.ca, "Folder", title="Folder")
            good = createContentInContainer(folder, "Document", title="Good")
            bad = createContentInContainer(folder, "Document", title="Bad")

            report = ContentCopier(folder).copy(
                ["es"], include_context=True, include_children=True
            )
        finally:
            gsm.unregisterAdapter(
                ExplodingTranslator,
                (IDexterityContent, IDexterityContent),
                ITranslateThings,
                name="exploding-translator",
            )

        # the failing object is recorded with its source, language and message
        self.assertEqual(len(report.errors), 1)
        error = report.errors[0]
        self.assertEqual(error.source, bad)
        self.assertEqual(error.language, "es")
        self.assertIn("boom", error.message)

        # its savepoint rolled back: no half-copied translation is left behind
        self.assertFalse(ITranslationManager(bad).has_translation("es"))

        # the rest of the copy still went through
        self.assertTrue(ITranslationManager(folder).has_translation("es"))
        self.assertTrue(ITranslationManager(good).has_translation("es"))
        statuses = {r.target.getId(): r.status for r in report.successes}
        self.assertEqual(statuses["folder"], "created")
        self.assertEqual(statuses["good"], "created")

    def test_copy_records_a_field_failure_and_rolls_back(self):
        doc = self._create_document(title="Hello")

        def explode(self, source, target, key, field=None, field_schema=None):
            raise ValueError(f"cannot copy {key}")

        with mock.patch.object(ContentCopier, "change_content", explode):
            report = ContentCopier(doc).copy(["es"], include_context=True)

        # a field-copy failure is no longer swallowed: it is reported and the
        # object's savepoint is rolled back, so no half-copied translation stays
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(report.errors[0].source, doc)
        self.assertEqual(report.errors[0].language, "es")
        self.assertIn("cannot copy", report.errors[0].message)
        self.assertFalse(ITranslationManager(doc).has_translation("es"))

    # items_to_copy / copy_item (the seams a background job drives)

    def test_items_to_copy_context_only(self):
        doc = self._create_document(title="Hello")

        items = ContentCopier(doc).items_to_copy(include_context=True)

        self.assertEqual(items, [doc])

    def test_items_to_copy_children_only(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        child = createContentInContainer(folder, "Document", title="Child")

        items = ContentCopier(folder).items_to_copy(include_children=True)

        self.assertEqual(items, [child])

    def test_items_to_copy_context_and_children_in_order(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        child = createContentInContainer(folder, "Folder", title="Child")
        grandchild = createContentInContainer(child, "Document", title="Grandchild")

        items = ContentCopier(folder).items_to_copy(
            include_context=True, include_children=True
        )

        self.assertEqual(items, [folder, child, grandchild])

    def test_items_to_copy_nothing_selected(self):
        doc = self._create_document(title="Hello")

        self.assertEqual(ContentCopier(doc).items_to_copy(), [])

    def test_count_items(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        createContentInContainer(folder, "Document", title="Child")
        copier = ContentCopier(folder)

        self.assertEqual(copier.count_items(), 0)
        self.assertEqual(copier.count_items(include_context=True), 1)
        self.assertEqual(copier.count_items(include_children=True), 1)
        self.assertEqual(
            copier.count_items(include_context=True, include_children=True), 2
        )

    def test_count_items_stops_once_over_the_limit(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        for index in range(3):
            createContentInContainer(folder, "Document", title=f"Child {index}")

        count = ContentCopier(folder).count_items(include_children=True, limit=1)

        # the limit was exceeded: only "more than the limit" is guaranteed
        self.assertGreater(count, 1)

    def test_copy_item_creates_then_updates(self):
        doc = self._create_document(title="Hello")
        copier = ContentCopier(doc)

        created = copier.copy_item(doc, "es")
        self.assertEqual(created.status, "created")
        self.assertEqual(created.language, "es")
        self.assertEqual(created.target, ITranslationManager(doc).get_translation("es"))
        self.assertTrue(ITranslationManager(doc).has_translation("es"))

        updated = copier.copy_item(doc, "es")
        self.assertEqual(updated.status, "updated")

    def test_copy_item_reports_an_unsupported_type_as_skipped(self):
        lif = self.portal.portal_catalog(portal_type="LIF")[0].getObject()

        result = ContentCopier(lif).copy_item(lif, "es")

        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.target, lif)
        self.assertFalse(ITranslationManager(lif).has_translation("es"))

    def test_copy_item_returns_an_error_and_rolls_back(self):
        doc = self._create_document(title="Hello")

        def explode(self, source, target, key, field=None, field_schema=None):
            raise ValueError(f"cannot copy {key}")

        with mock.patch.object(ContentCopier, "change_content", explode):
            result = ContentCopier(doc).copy_item(doc, "es")

        self.assertIsInstance(result, CopyError)
        self.assertEqual(result.source, doc)
        self.assertEqual(result.language, "es")
        self.assertIn("cannot copy", result.message)
        self.assertFalse(ITranslationManager(doc).has_translation("es"))

    # copy_content_to (button handler)

    def test_copy_content_to_include_context(self):
        doc = self._create_document(title="Hello")

        self._run_handler(
            doc,
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": False,
            },
        )

        self.assertTrue(ITranslationManager(doc).has_translation("es"))
        messages = IStatusMessage(self.request).show()
        self.assertTrue(any(message.type == "info" for message in messages))

    def test_copy_content_to_include_children(self):
        folder = createContentInContainer(self.ca, "Folder", title="Folder")
        child = createContentInContainer(folder, "Document", title="Child")

        self._run_handler(
            folder,
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": True,
            },
        )

        folder_manager = ITranslationManager(folder)
        self.assertTrue(folder_manager.has_translation("es"))
        folder_es = folder_manager.get_translation("es")

        child_manager = ITranslationManager(child)
        self.assertTrue(child_manager.has_translation("es"))
        self.assertEqual(folder_es[child.getId()], child_manager.get_translation("es"))

    def test_copy_content_to_validation_error(self):
        doc = self._create_document()
        form = self._form_for(doc)
        form.extractData = lambda: ({}, [object()])

        form.copy_content_to(form, None)

        self.assertFalse(ITranslationManager(doc).has_translation("es"))
        self.assertTrue(form.status)

    def test_copy_content_to_requires_target_languages(self):
        doc = self._create_document()
        form = self._form_for(doc)
        form.extractData = lambda: ({"target_languages": []}, [])

        with self.assertRaises(WidgetActionExecutionError):
            form.copy_content_to(form, None)

        self.assertFalse(ITranslationManager(doc).has_translation("es"))

    def test_copy_content_to_builds_a_report(self):
        doc = self._create_document(title="Hello")

        form = self._run_handler(
            doc,
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": False,
            },
        )

        self.assertIsNotNone(form.report)
        self.assertEqual(form.report_counts["created"], 1)
        self.assertEqual(form.report_rows[0]["status"], "created")

    def test_form_preselects_the_configured_default_mode(self):
        registry = getUtility(IRegistry)
        registry["cs.linguacopier.default_mode"] = "background"
        transaction.commit()
        doc = self._create_document(title="Hello")

        form = self._form_for(doc)
        form.update()

        self.assertEqual(form.widgets["mode"].value, "background")

    def test_background_submission_enqueues_a_job_and_redirects(self):
        doc = self._create_document(title="Hello")
        form = self._form_for(doc)
        form.update()
        form.extractData = lambda: (
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": False,
                "translate": False,
                "mode": "background",
            },
            [],
        )

        form.copy_content_to(form, None)

        jobs = getUtility(ICopyJobQueue).all()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].params["target_languages"], ["es"])
        self.assertFalse(ITranslationManager(doc).has_translation("es"))
        self.assertIn(
            "@@linguacopier-jobs", self.request.response.getHeader("Location")
        )
        messages = IStatusMessage(self.request).show()
        self.assertTrue(any("background" in str(m.message) for m in messages))

    def test_direct_submission_copies_inline(self):
        doc = self._create_document(title="Hello")
        form = self._form_for(doc)
        form.update()
        form.extractData = lambda: (
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": False,
                "translate": False,
                "mode": "direct",
            },
            [],
        )

        form.copy_content_to(form, None)

        self.assertTrue(ITranslationManager(doc).has_translation("es"))
        self.assertIsNotNone(form.report)
        self.assertEqual(getUtility(ICopyJobQueue).all(), [])

    def test_copy_content_to_report_includes_failures(self):
        class ExplodingTranslator:
            def __init__(self, source, target):
                self.source = source

            def translate(self):
                if self.source.title == "Bad":
                    raise ValueError("boom")

        gsm = getGlobalSiteManager()
        gsm.registerAdapter(
            ExplodingTranslator,
            (IDexterityContent, IDexterityContent),
            ITranslateThings,
            name="exploding-translator",
        )
        try:
            folder = createContentInContainer(self.ca, "Folder", title="Folder")
            createContentInContainer(folder, "Document", title="Good")
            createContentInContainer(folder, "Document", title="Bad")
            form = self._run_handler(
                folder,
                {
                    "target_languages": ["es"],
                    "include_context": True,
                    "include_children": True,
                },
            )
        finally:
            gsm.unregisterAdapter(
                ExplodingTranslator,
                (IDexterityContent, IDexterityContent),
                ITranslateThings,
                name="exploding-translator",
            )

        self.assertEqual(form.report_counts["failed"], 1)
        failed = [row for row in form.report_rows if row["status"] == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("boom", failed[0]["message"])

    def test_report_is_rendered_on_the_form(self):
        doc = self._create_document(title="Hello")
        form = self._form_for(doc)
        form.update()
        form.extractData = lambda: (
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": False,
            },
            [],
        )
        form.copy_content_to(form, None)

        html = form.render()

        self.assertIn("linguacopier-report-items", html)
        self.assertIn("Export as CSV", html)
        self.assertIn("cs.linguacopier.export.js", html)

    def test_form_renders_without_a_report(self):
        doc = self._create_document(title="Hello")
        form = self._form_for(doc)
        form.update()

        html = form.render()

        self.assertNotIn("linguacopier-report-items", html)

    def test_report_renders_translation_column_when_translating(self):
        doc = self._create_document(title="Hello")
        form = self._form_for(doc)
        form.update()
        form.extractData = lambda: (
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": False,
                "translate": True,
            },
            [],
        )
        form.copy_content_to(form, None)

        html = form.render()

        self.assertIn("linguacopier-report-translations", html)
        self.assertIn("Translation", html)
        self.assertIn("Not translated", html)

    def test_report_hides_translation_column_when_not_translating(self):
        doc = self._create_document(title="Hello")
        form = self._form_for(doc)
        form.update()
        form.extractData = lambda: (
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": False,
            },
            [],
        )
        form.copy_content_to(form, None)

        html = form.render()

        self.assertNotIn("linguacopier-report-translations", html)
        self.assertNotIn("Not translated", html)

    def test_report_shows_translation_column_when_everything_skipped(self):
        lif = self.portal.portal_catalog(portal_type="LIF")[0].getObject()
        form = self._form_for(lif)
        form.update()
        form.extractData = lambda: (
            {
                "target_languages": ["es"],
                "include_context": True,
                "include_children": False,
                "translate": True,
            },
            [],
        )
        form.copy_content_to(form, None)

        html = form.render()

        self.assertIn("linguacopier-report-translations", html)

    def _target_languages(self, context):
        factory = getUtility(
            IVocabularyFactory, "cs.linguacopier.AvailableTargetLanguages"
        )
        return {term.value for term in factory(context)}

    def test_target_languages_exclude_the_context_language(self):
        doc = self._create_document()
        self.assertEqual(doc.Language(), "ca")

        values = self._target_languages(doc)

        self.assertIn("es", values)
        self.assertNotIn("ca", values)

    def test_language_independent_context_offers_all_languages(self):
        # the portal root has no language, so nothing is excluded
        values = self._target_languages(self.portal)

        self.assertIn("ca", values)
        self.assertIn("es", values)

    def test_form_hides_when_there_is_nothing_to_copy_to(self):
        doc = self._create_document(title="Hello")
        form = self._form_for(doc)

        with mock.patch(
            "cs.linguacopier.languages.has_target_languages",
            lambda context: False,
        ):
            form.update()
            html = form.render()

        self.assertIn("There are no other languages", html)
        self.assertNotIn("form.widgets.target_languages", html)


class TestCopyTransaction(unittest.TestCase):
    layer = CS_LINGUACOPIER_INTEGRATION_TESTING

    def test_copy_does_not_commit(self):
        portal = self.layer["portal"]
        setRoles(portal, TEST_USER_ID, ["Manager"])
        doc = createContentInContainer(portal["ca"], "Document", title="Hello")

        report = ContentCopier(doc).copy(["es"], include_context=True)

        # IntegrationTesting replaces transaction.commit with a guard that
        # raises; reaching here proves the pipeline never commits mid-request.
        self.assertEqual([r.status for r in report.successes], ["created"])
        self.assertTrue(ITranslationManager(doc).has_translation("es"))

    def test_copy_item_does_not_commit(self):
        portal = self.layer["portal"]
        setRoles(portal, TEST_USER_ID, ["Manager"])
        doc = createContentInContainer(portal["ca"], "Document", title="Hello")

        result = ContentCopier(doc).copy_item(doc, "es")

        # The caller owns the transaction boundaries: copy_item must not commit.
        # IntegrationTesting replaces transaction.commit with a guard that
        # raises; reaching here proves copy_item leaves the transaction open.
        self.assertEqual(result.status, "created")
        self.assertTrue(ITranslationManager(doc).has_translation("es"))


@unittest.skipUnless(
    IExternalTranslationService, "external translation API not installed"
)
class TestTranslateOnCopy(unittest.TestCase):
    layer = CS_LINGUACOPIER_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer["portal"]
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        self.ca = self.portal["ca"]
        self.service = FakeTranslationService()
        getGlobalSiteManager().registerUtility(
            self.service, IExternalTranslationService, name="test-translator"
        )

    def tearDown(self):
        getGlobalSiteManager().unregisterUtility(
            self.service, IExternalTranslationService, name="test-translator"
        )

    def _document(self, **kwargs):
        return createContentInContainer(self.ca, "Document", **kwargs)

    def test_translates_scalar_text_fields(self):
        doc = self._document(title="Hello", description="World")

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.title, "[es] Hello")
        self.assertEqual(translated.description, "[es] World")

    def test_copy_item_translates_when_configured(self):
        doc = self._document(title="Hello", description="World")
        copier = ContentCopier(doc)
        copier.translate = True

        result = copier.copy_item(doc, "es")

        self.assertEqual(result.translation, TRANSLATED)
        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.title, "[es] Hello")
        self.assertEqual(translated.description, "[es] World")

    def test_translate_off_keeps_values(self):
        doc = self._document(title="Hello", description="World")

        ContentCopier(doc).copy(["es"], include_context=True)

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.title, "Hello")
        self.assertEqual(translated.description, "World")
        self.assertEqual(self.service.calls, [])

    def test_translates_rich_text_and_preserves_markup(self):
        doc = self._document(
            title="Hello",
            text=RichTextValue(
                "<p>Hello <strong>world</strong></p>", "text/html", "text/x-html-safe"
            ),
        )

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(
            translated.text.raw, "[es] <p>Hello <strong>world</strong></p>"
        )
        # the raw HTML is what is fed to the service
        self.assertIn(
            ("<p>Hello <strong>world</strong></p>", "ca", "es"), self.service.calls
        )

    def test_empty_rich_text_is_not_translated(self):
        doc = self._document(
            title="Hello",
            text=RichTextValue("", "text/html", "text/x-html-safe"),
        )

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertNotIn("", [call[0] for call in self.service.calls])

    def test_translate_off_keeps_rich_text(self):
        doc = self._document(
            title="Hello",
            text=RichTextValue("<p>Hello</p>", "text/html", "text/x-html-safe"),
        )

        ContentCopier(doc).copy(["es"], include_context=True)

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.text.raw, "<p>Hello</p>")
        self.assertEqual(self.service.calls, [])

    def test_language_independent_field_is_not_copied(self):
        doc = self._document(title="Hello", description="World")
        field = IBasic["title"]
        alsoProvides(field, ILanguageIndependentField)
        copied_keys = []
        original = ContentCopier.change_content

        def record(self, source, target, key, schema_field=None, **kwargs):
            copied_keys.append(key)
            return original(self, source, target, key, schema_field, **kwargs)

        try:
            with mock.patch.object(ContentCopier, "change_content", record):
                ContentCopier(doc).copy(["es"], include_context=True, translate=True)
        finally:
            noLongerProvides(field, ILanguageIndependentField)

        # the language-independent title is left to plone.app.multilingual
        self.assertNotIn("title", copied_keys)
        # an ordinary field on the same object is copied and translated
        self.assertIn("description", copied_keys)
        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.description, "[es] World")
        self.assertEqual(translated.title, "Hello")

    def test_empty_values_are_not_translated(self):
        doc = self._document(title="Hello", description="")

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertTrue(self.service.calls)
        self.assertNotIn("", [call[0] for call in self.service.calls])

    def test_string_lists_are_not_translated(self):
        doc = self._document(title="Hello")
        doc.subjects = ("one", "two")
        self.assertIn("one", doc.subjects)

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertNotIn("one", [call[0] for call in self.service.calls])

    def test_choice_field_is_not_translated(self):
        doc = self._document(title="Hello")
        doc.test_category = "alpha"

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        translated = ITranslationManager(doc).get_translation("es")
        # a controlled (token) field is copied verbatim...
        self.assertEqual(translated.test_category, "alpha")
        # ...while free text on the same object is still translated
        self.assertEqual(translated.title, "[es] Hello")
        self.assertNotIn("alpha", [call[0] for call in self.service.calls])

    def test_datagrid_text_columns_are_translated(self):
        doc = self._document(title="Hello")
        doc.test_rows = [{"label": "First", "amount": 3}]

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        rows = ITranslationManager(doc).get_translation("es").test_rows
        # only the free-text column is translated; the number is copied as is
        self.assertEqual(rows[0]["label"], "[es] First")
        self.assertEqual(rows[0]["amount"], 3)
        self.assertIn(("First", "ca", "es"), self.service.calls)

    def test_metadata_field_is_not_translated(self):
        doc = self._document(title="Hello")
        doc.rights = "All rights reserved"

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        translated = ITranslationManager(doc).get_translation("es")
        # the ownership metadata is copied verbatim, never sent to the service
        self.assertEqual(translated.rights, "All rights reserved")
        self.assertNotIn(
            "All rights reserved", [call[0] for call in self.service.calls]
        )

    def test_data_grid_is_translated_recursively(self):
        doc = self._document(title="Hello")
        doc.test_rows = [
            {"label": "First", "amount": 3, "sub_rows": [{"note": "Deep"}]}
        ]

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        row = ITranslationManager(doc).get_translation("es").test_rows[0]
        self.assertEqual(row["label"], "[es] First")
        self.assertEqual(row["amount"], 3)
        # a nested data grid is translated by the same rule
        self.assertEqual(row["sub_rows"][0]["note"], "[es] Deep")

    def test_translated_id_is_derived_from_the_translated_title(self):
        doc = self._document(title="Hello")

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.title, "[es] Hello")
        self.assertEqual(translated.getId(), "es-hello")

    def test_translated_id_is_stable_on_a_recopy(self):
        doc = self._document(title="Hello")
        ContentCopier(doc).copy(["es"], include_context=True, translate=True)
        first_id = ITranslationManager(doc).get_translation("es").getId()

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertEqual(
            ITranslationManager(doc).get_translation("es").getId(), first_id
        )

    def test_translated_id_keeps_the_default_when_title_is_empty(self):
        doc = self._document(title="")

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.getId(), doc.getId())

    def test_translated_ids_are_unique(self):
        first = self._document(title="Hello")
        second = self._document(title="Hello")

        ContentCopier(first).copy(["es"], include_context=True, translate=True)
        ContentCopier(second).copy(["es"], include_context=True, translate=True)

        # the colliding second one is uniquified the Plone way, not the default
        # chooser's "-<language>" form
        self.assertEqual(
            ITranslationManager(first).get_translation("es").getId(), "es-hello"
        )
        self.assertEqual(
            ITranslationManager(second).get_translation("es").getId(), "es-hello-1"
        )

    def test_translated_id_is_in_the_report(self):
        doc = self._document(title="Hello")

        report = ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertEqual(report.successes[0].target.getId(), "es-hello")
        self.assertTrue(report.successes[0].target.absolute_url().endswith("/es-hello"))

    def test_reports_fully_translated(self):
        doc = self._document(title="Hello", description="World")

        report = ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertEqual(report.successes[0].translation, TRANSLATED)

    def test_reports_partial_translation(self):
        self.service.skip = {"World"}
        doc = self._document(title="Hello", description="World")

        report = ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertEqual(report.successes[0].translation, PARTIAL)
        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.title, "[es] Hello")
        self.assertEqual(translated.description, "World")

    def test_reports_not_translated_when_nothing_matches(self):
        self.service.skip = {"Hello", "World"}
        doc = self._document(title="Hello", description="World")

        report = ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertEqual(report.successes[0].translation, NOT_TRANSLATED)

    def test_no_translation_outcome_when_option_off(self):
        doc = self._document(title="Hello")

        report = ContentCopier(doc).copy(["es"], include_context=True)

        self.assertIsNone(report.successes[0].translation)

    def test_language_independent_field_alone_counts_as_not_translated(self):
        doc = self._document(title="Hello")
        field = IBasic["title"]
        alsoProvides(field, ILanguageIndependentField)
        try:
            report = ContentCopier(doc).copy(
                ["es"], include_context=True, translate=True
            )
        finally:
            noLongerProvides(field, ILanguageIndependentField)

        self.assertEqual(report.successes[0].translation, NOT_TRANSLATED)
        self.assertEqual(self.service.calls, [])


@unittest.skipUnless(
    IExternalTranslationService, "external translation API not installed"
)
class TestTranslateFallback(unittest.TestCase):
    layer = CS_LINGUACOPIER_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer["portal"]
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        self.ca = self.portal["ca"]

    def test_no_service_keeps_original_values(self):
        doc = createContentInContainer(self.ca, "Document", title="Hello")

        ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        translated = ITranslationManager(doc).get_translation("es")
        self.assertEqual(translated.title, "Hello")

    def test_no_service_reports_not_translated(self):
        doc = createContentInContainer(self.ca, "Document", title="Hello")

        report = ContentCopier(doc).copy(["es"], include_context=True, translate=True)

        self.assertEqual(report.successes[0].translation, NOT_TRANSLATED)
