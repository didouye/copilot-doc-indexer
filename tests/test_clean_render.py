from datetime import datetime

import docx

from indexer.clean import clean_markdown
from indexer.models import Provenance
from indexer.render import render_docx

BODY = "Un paragraphe de contenu suffisamment long pour dépasser le seuil minimal de caractères."


def test_removes_repeated_header_footer_and_images():
    md = "\n".join([
        "Confidential © 2021", "## Titre 1", BODY, "<!-- image -->",
        "Confidential © 2021", "## Titre 2", BODY + " bis",
        "Confidential © 2021", "texte\u00a0insécable",
    ])
    out = clean_markdown(md)
    assert "Confidential" not in out
    assert "<!-- image -->" not in out
    assert "## Titre 1" in out and "## Titre 2" in out
    assert "texte insécable" in out


def test_removes_empty_table_rows_and_collapses_blank_lines():
    md = f"{BODY}\n\n\n\n| a | b |\n|---|---|\n|   |   |\n| 1 | 2 |\n"
    out = clean_markdown(md)
    assert "|   |   |" not in out
    assert "| 1 | 2 |" in out
    assert "\n\n\n" not in out


def test_repeated_table_separators_are_kept():
    md = BODY + "\n" + "\n".join(["| a | b |", "|---|---|", "| 1 | 2 |", ""] * 3)
    assert clean_markdown(md).count("|---|---|") == 3


def test_short_text_is_empty():
    assert clean_markdown("  <!-- image -->\n ab ") is None
    assert clean_markdown("x" * 10, min_chars=5) == "x" * 10


def test_render_docx(tmp_path):
    prov = Provenance(title="Rapport annuel", filename="rapport.pdf", location=r"\\NAS\clients\A\rapport.pdf",
                      doc_type="PDF", modified=datetime(2026, 11, 2), client="ClientA",
                      indexed_at=datetime(2026, 12, 11))
    md = "# Section\n\nUn **paragraphe**.\n\n- point 1\n- point 2\n\n| Col A | Col B |\n|---|---|\n| 1 | 2 |\n"
    out = tmp_path / "x.docx"
    render_docx(md, prov, out)
    d = docx.Document(out)
    texts = [p.text for p in d.paragraphs]
    assert texts[0] == "Rapport annuel"
    assert "Source : fichier « rapport.pdf »" in texts
    assert r"Emplacement : \\NAS\clients\A\rapport.pdf" in texts
    assert "Type : PDF · Modifié le : 2026-11-02 · Client : ClientA · Indexé le : 2026-12-11" in texts
    assert "Un paragraphe." in texts
    assert "point 1" in texts
    assert len(d.tables) == 1 and len(d.tables[0].rows) == 2
    assert d.tables[0].cell(1, 1).text == "2"
    assert d.core_properties.subject == prov.location


def test_render_docx_url_source(tmp_path):
    prov = Provenance(title="Communiqué", filename="Communiqué", location="https://ex.com/a", doc_type="Communiqué")
    out = tmp_path / "y.docx"
    render_docx("Texte", prov, out)
    texts = [p.text for p in docx.Document(out).paragraphs]
    assert "Emplacement : https://ex.com/a" in texts
    assert any(t.startswith("Type : Communiqué · Indexé le : ") for t in texts)


def test_long_title_does_not_break_core_properties(tmp_path):
    import docx
    from indexer.models import Provenance
    from indexer.render import render_docx
    long = "BewellConnect lance au CES " + "x" * 300
    prov = Provenance(title=long, filename=long, location="https://www.actusnews.com/fr/1",
                      doc_type="Communiqué", client="KLEA-HOLDING")
    out = tmp_path / "o.docx"
    render_docx("# T\n\n" + "Texte suffisamment long. " * 5, prov, out)
    d = docx.Document(out)
    cp = d.core_properties
    assert len(cp.title) <= 255 and len(cp.comments) <= 255 and len(cp.subject) <= 255
    texts = [p.text for p in d.paragraphs]
    assert any(t.startswith("Source : communiqué « BewellConnect") for t in texts)


def test_repeated_numeric_cells_are_kept():
    from indexer.clean import clean_markdown
    rows = "\n".join(["1", "0,50 €", "-   €", "2"] * 10)
    md = "Bilan semestriel du contrat de liquidité\n\n" + rows + "\n\nCommuniqué de presse\n\n" \
         + "Texte.\n\nCommuniqué de presse\n\nAutre texte.\n\nCommuniqué de presse\n"
    out = clean_markdown(md, 10)
    assert out.count("0,50 €") == 10 and out.count("- €") == 10
    assert "Communiqué de presse" not in out  # real repeated boilerplate still removed


def test_letter_spaced_titles_are_rejoined():
    from indexer.clean import clean_markdown
    md = ("D E C E M B E R   2 0 2 5\n\nR E L O C A T I O N   O F   R O C H E   B O B O I S\n\n"
          "Roche Bobois has relocated its historic London showroom. A B testing stays as is.")
    out = clean_markdown(md, 10)
    assert "DECEMBER 2025" in out and "RELOCATION OF ROCHE BOBOIS" in out
    assert "A B testing" in out


def test_control_characters_do_not_break_docx(tmp_path):
    import docx as _docx
    from datetime import datetime
    from indexer.models import Provenance
    from indexer.render import render_docx
    prov = Provenance(title="Titre\x0bavec\x00contrôle", filename="a.pdf", location="Actusnews — x\x1f",
                      doc_type="Communiqué", modified=datetime(2026, 1, 1), client="Soc\x02iété")
    out = tmp_path / "a.docx"
    render_docx("# Résultats\x0c annuels\n\nChiffre\x07 d'affaires | 12\n\n| a\x01 | b |\n|---|---|\n| 1 | 2\x1b |", prov, out)
    text = "\n".join(p.text for p in _docx.Document(out).paragraphs)
    assert "Titre avec contrôle" in text or "Titreaveccontrôle" in text or "Titre" in text
    assert "Résultats" in text and "\x0c" not in text
