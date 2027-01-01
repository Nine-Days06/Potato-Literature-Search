"""xml_parser 回归测试：PubMed XML 中 doi/pmc 只应取自 ArticleIdList，
不得被 ReferenceList（参考文献）里的 ArticleId 覆盖。"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from parser.xml_parser import parse_article
from lxml import etree

XML_WITH_REFS = """<PubmedArticle>
  <MedlineCitation>
    <PMID>42401621</PMID>
    <Article>
      <ArticleTitle>Multi-omics profiling of high-carotenoid hybrid potato lines</ArticleTitle>
      <Abstract>
        <AbstractText>Potato multi-omics study.</AbstractText>
      </Abstract>
    </Article>
  </MedlineCitation>
  <PubmedData>
    <ArticleIdList>
      <ArticleId IdType="pubmed">42401621</ArticleId>
      <ArticleId IdType="doi">10.1038/s41538-026-00842-3</ArticleId>
      <ArticleId IdType="pmc">PMC13338389</ArticleId>
    </ArticleIdList>
    <ReferenceList>
      <Reference>
        <ArticleIdList>
          <ArticleId IdType="pubmed">36090468</ArticleId>
          <ArticleId IdType="doi">10.1016/j.tifs.2022.06.011</ArticleId>
          <ArticleId IdType="pmc">PMC9449372</ArticleId>
        </ArticleIdList>
      </Reference>
    </ReferenceList>
  </PubmedData>
</PubmedArticle>"""


class TestParseArticleIdType(unittest.TestCase):
    def test_should_not_take_article_id_from_reference_list(self):
        root = etree.fromstring(XML_WITH_REFS)
        rec = parse_article(root, "batch_test.xml")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["pmid"], "42401621")
        self.assertEqual(rec["doi"], "10.1038/s41538-026-00842-3")
        self.assertEqual(rec["pmc_id"], "PMC13338389")

    def test_should_leave_fields_empty_when_no_article_id_list(self):
        xml_no_refs = "<PubmedArticle><MedlineCitation><PMID>999</PMID><Article><ArticleTitle>T</ArticleTitle></Article></MedlineCitation></PubmedArticle>"
        root = etree.fromstring(xml_no_refs)
        rec = parse_article(root, "batch_test.xml")
        self.assertEqual(rec["doi"], "")
        self.assertEqual(rec["pmc_id"], "")


class TestRunParseFileSelection(unittest.TestCase):
    def test_book_chapter_is_parsed_without_reference_ids(self):
        from parser.xml_parser import _parse_xml_content
        xml = '''<PubmedArticleSet><PubmedBookArticle><BookDocument>
        <PMID>123</PMID><ArticleTitle>Potato <i>chapter</i></ArticleTitle>
        <Book><BookTitle>Plant book</BookTitle><PubDate><Year>2000</Year></PubDate></Book>
        <ContributionDate><Year>2020</Year><Month>2</Month></ContributionDate>
        <Abstract><AbstractText>Chapter abstract.</AbstractText></Abstract>
        <ArticleIdList><ArticleId IdType="doi">10.1234/chapter</ArticleId></ArticleIdList>
        <AuthorList><Author><LastName>Smith</LastName><ForeName>Jane</ForeName></Author></AuthorList>
        <Language>eng</Language><PublicationType>Review</PublicationType>
        <ReferenceList><Reference><ArticleIdList>
        <ArticleId IdType="doi">10.9999/reference</ArticleId>
        </ArticleIdList></Reference></ReferenceList>
        </BookDocument><PubmedBookData><ArticleIdList>
        <ArticleId IdType="pubmed">123</ArticleId></ArticleIdList></PubmedBookData>
        </PubmedBookArticle></PubmedArticleSet>'''
        rec = parse_article(etree.fromstring(xml)[0], "book.xml")
        self.assertEqual((rec["pmid"], rec["title"], rec["abstract"]),
                         ("123", "Potato chapter", "Chapter abstract."))
        self.assertEqual((rec["pub_year"], rec["journal"], rec["doi"]),
                         (2020, "Plant book", "10.1234/chapter"))
        self.assertEqual((rec["authors"], rec["language"], rec["article_types"]),
                         ("Smith Jane", "eng", "Review"))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "book.xml"
            mixed = xml.replace("</PubmedArticleSet>", XML_WITH_REFS + "</PubmedArticleSet>")
            path.write_text(mixed, encoding="utf8")
            rows, skipped = _parse_xml_content(path, path.name)
            self.assertEqual((len(rows), skipped), (2, 0))
            self.assertEqual({r[0] for r in rows}, {"123", "42401621"})

    def test_explicit_files_skip_other_batches_in_directory(self):
        from parser.xml_parser import run_parse

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = root / "batch_00001.xml"
            new = root / "batch_00002.xml"
            old.write_text("<old/>", encoding="utf-8")
            new.write_text("<new/>", encoding="utf-8")
            seen = []

            def fake_parse(path, db_path, conn=None):
                seen.append(Path(path))
                return 1, 0

            with patch("parser.xml_parser.parse_xml_file",
                       side_effect=fake_parse):
                run_parse(
                    xml_dir=root,
                    db_path=root / "test.db",
                    xml_files=[new],
                )

        self.assertEqual(seen, [new])


if __name__ == "__main__":
    unittest.main()
