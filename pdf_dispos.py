"""Export PDF des disponibilités (récapitulatif + une fiche par salarié avec sa signature)."""
import base64
import datetime
import io
import re

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (Flowable, Image, KeepTogether, NextPageTemplate, PageBreak, PageTemplate, Paragraph,
                                Spacer, Table, TableStyle, BaseDocTemplate, Frame)

NAVY = colors.HexColor("#1B2A6B")
TEAL = colors.HexColor("#13B3B3")
TEAL_SOFT = colors.HexColor("#ECFBFB")
GRIS = colors.HexColor("#6B7280")
LIGNE = colors.HexColor("#E5E7EB")
FOND = colors.HexColor("#F5F7FC")

S = {
    "t": ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=18, textColor=NAVY, leading=22),
    "st": ParagraphStyle("st", fontName="Helvetica", fontSize=10, textColor=GRIS, leading=13),
    "h": ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=14, textColor=NAVY, leading=18),
    "k": ParagraphStyle("k", fontName="Helvetica-Bold", fontSize=9.5, textColor=colors.HexColor("#111827"), leading=12),
    "v": ParagraphStyle("v", fontName="Helvetica", fontSize=9.5, textColor=colors.HexColor("#111827"), leading=12),
    "c": ParagraphStyle("c", fontName="Helvetica", fontSize=8, textColor=colors.HexColor("#111827"), leading=10),
    "ch": ParagraphStyle("ch", fontName="Helvetica-Bold", fontSize=8, textColor=colors.white, leading=10),
    "kpi": ParagraphStyle("kpi", fontName="Helvetica-Bold", fontSize=20, textColor=NAVY, alignment=TA_CENTER, leading=24),
    "kpil": ParagraphStyle("kpil", fontName="Helvetica", fontSize=8.5, textColor=GRIS, alignment=TA_CENTER, leading=11),
}


def _e(x):
    return (str(x or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _decor(c, doc):
    w, h = c._pagesize
    c.saveState()
    c.setFillColor(NAVY)
    c.rect(0, h - 16 * mm, w, 16 * mm, stroke=0, fill=1)
    c.setFillColor(TEAL)
    c.rect(0, h - 17.2 * mm, w, 1.2 * mm, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 12)
    c.drawString(14 * mm, h - 10 * mm, "AID'AUX")
    c.setFont("Helvetica", 9.5)
    c.drawString(36 * mm, h - 10 * mm, "Mise à jour des disponibilités des salariés – 2027")
    c.setFillColor(GRIS)
    c.setFont("Helvetica", 7.5)
    c.drawString(14 * mm, 8 * mm, "Document confidentiel – usage interne AID'AUX")
    c.drawRightString(w - 14 * mm, 8 * mm, f"Édité le {datetime.datetime.now().strftime('%d/%m/%Y')} · page {doc.page}")
    c.restoreState()


def _fiche(r, jours, we_txt):
    p = r["reponse"] or {}
    els = [Paragraph(_e(f"{p.get('nom', '')} {p.get('prenom', '')}".strip() or r["salarie"]), S["h"]),
           Paragraph(_e(f"Agence {r['agence']} · répondu le {r['repondu_le']}"
                        + (f" · modifié le {r['modifie_le']}" if r["modifie_le"] != r["repondu_le"] else "")), S["st"]),
           Spacer(1, 5 * mm)]
    data = [[Paragraph(j.capitalize(), S["k"]), Paragraph(_e(p.get(j, "")), S["v"])] for j in jours]
    data += [[Paragraph("Week-ends", S["k"]), Paragraph(_e(we_txt(p)), S["v"])],
             [Paragraph("Jours fériés", S["k"]), Paragraph(_e(p.get("feries", "")), S["v"])],
             [Paragraph("Identiques chaque semaine", S["k"]),
              Paragraph("Oui" if p.get("identiques") == "oui" else "Non", S["v"])]]
    if p.get("organisation"):
        data.append([Paragraph("Organisation si variable", S["k"]), Paragraph(_e(p["organisation"]), S["v"])])
    data.append([Paragraph("Validation", S["k"]),
                 Paragraph("Certifié exact par le salarié" if p.get("certifie") else "—", S["v"])])
    if p.get("papier"):
        data.append([Paragraph("Signature", S["k"]),
                     Paragraph(_e(f"Signé sur papier le {p.get('signe_le', '')} (original conservé par AID'AUX)"), S["v"])])
    t = Table(data, colWidths=[55 * mm, 127 * mm], hAlign="LEFT")
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (0, -1), FOND),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, LIGNE),
        ("BOX", (0, 0), (-1, -1), 0.6, LIGNE),
        ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
    ]))
    els.append(t)
    sig = p.get("signature", "")
    if sig.startswith("data:image/png;base64,"):
        try:
            img = Image(io.BytesIO(base64.b64decode(sig.split(",", 1)[1])))
            ratio = img.imageHeight / float(img.imageWidth or 1)
            img.drawWidth, img.drawHeight = 70 * mm, 70 * mm * ratio
            box = Table([[Paragraph("<b>Signature du salarié</b>", S["v"])], [img],
                         [Paragraph(_e(f"Signé électroniquement le {p.get('signe_le', '')}"), S["st"])]],
                        colWidths=[80 * mm])
            box.hAlign = "LEFT"
            box.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.6, LIGNE), ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                                     ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 5)]))
            els += [Spacer(1, 6 * mm), KeepTogether(box)]
        except Exception:
            pass
    return els


def generer(rows, jours, we_txt, seul=False):
    """rows : dicts {salarie, agence, reponse, repondu_le, modifie_le}. seul=True : une seule fiche."""
    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=A4, title="Disponibilités 2027 – AID'AUX", author="AID'AUX",
                          leftMargin=14 * mm, rightMargin=14 * mm, topMargin=26 * mm, bottomMargin=16 * mm)
    fp = Frame(14 * mm, 16 * mm, A4[0] - 28 * mm, A4[1] - 42 * mm, id="p")
    lw, lh = landscape(A4)
    fl = Frame(14 * mm, 16 * mm, lw - 28 * mm, lh - 42 * mm, id="l")
    tp = [PageTemplate("portrait", [fp], onPage=_decor, pagesize=A4),
          PageTemplate("paysage", [fl], onPage=_decor, pagesize=landscape(A4))]
    doc.addPageTemplates(tp if seul else tp[::-1])  # le 1er modèle sert à la 1re page
    st = []
    if seul:
        for r in rows:
            st += _fiche(r, jours, we_txt)
        doc.build(st)
        return buf.getvalue()
    # Page 1 : récapitulatif (paysage)
    st += [Paragraph("Récapitulatif des disponibilités", S["t"]),
           Paragraph(f"{len(rows)} réponse{'s' if len(rows) > 1 else ''} reçue{'s' if len(rows) > 1 else ''} · "
                     f"situation au {datetime.datetime.now().strftime('%d/%m/%Y à %H:%M')}", S["st"]),
           Spacer(1, 6 * mm)]
    ab = {"lundi": "Lun", "mardi": "Mar", "mercredi": "Mer", "jeudi": "Jeu", "vendredi": "Ven",
          "samedi": "Sam", "dimanche": "Dim"}
    head = ["Salarié", "Agence", *[ab[j] for j in jours], "Week-ends", "Fériés", "Signé le"]
    data = [[Paragraph(h, S["ch"]) for h in head]]
    for r in rows:
        p = r["reponse"] or {}
        data.append([Paragraph(f"<b>{_e(p.get('nom', ''))}</b> {_e(p.get('prenom', ''))}", S["c"]),
                     Paragraph(_e(r["agence"]), S["c"]),
                     *[Paragraph(_e(p.get(j, "")), S["c"]) for j in jours],
                     Paragraph(_e(we_txt(p)), S["c"]), Paragraph(_e(p.get("feries", "")), S["c"]),
                     Paragraph(_e((p.get("signe_le") or "").split(" à ")[0]), S["c"])])
    largeur = lw - 28 * mm
    fixes = [38 * mm, 22 * mm]
    reste = largeur - sum(fixes) - 30 * mm - 24 * mm - 18 * mm
    cols = fixes + [reste / len(jours)] * len(jours) + [30 * mm, 24 * mm, 18 * mm]
    t = Table(data, colWidths=cols, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), NAVY),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, FOND]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, LIGNE),
        ("BOX", (0, 0), (-1, -1), 0.6, LIGNE),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]))
    st.append(t)
    # Puis une fiche par salarié (portrait)
    st.append(NextPageTemplate("portrait"))
    for r in rows:
        st.append(PageBreak())
        st += _fiche(r, jours, we_txt)
    doc.build(st)
    return buf.getvalue()


# ---------------------------------------------------------------- formulaire papier (vierge)
NOIR = colors.HexColor("#111827")
TRAIT = colors.HexColor("#6B7280")
F = {
    "p": ParagraphStyle("fp", fontName="Helvetica", fontSize=12, textColor=NOIR, leading=14.6, spaceAfter=4),
    "li": ParagraphStyle("fli", fontName="Helvetica", fontSize=12, textColor=NOIR, leading=14.6, spaceAfter=2,
                         leftIndent=12, bulletIndent=2),
    "h": ParagraphStyle("fh", fontName="Helvetica-Bold", fontSize=15, textColor=NAVY, leading=18, spaceBefore=6,
                        spaceAfter=4),
    "q": ParagraphStyle("fq", fontName="Helvetica-Bold", fontSize=13.5, textColor=NOIR, leading=17, spaceBefore=11,
                        spaceAfter=4),
    "r": ParagraphStyle("fr", fontName="Helvetica", fontSize=13, textColor=NOIR, leading=16.5),
}


def _paragraphes(html):
    """Textes du formulaire en ligne (<p>, <li>) -> paragraphes PDF : le papier dit la même chose que l'écran."""
    return [Paragraph(t.replace("« ", "«\u00a0").replace(" »", "\u00a0»").replace("« <b>", "«\u00a0<b>"), F[b], bulletText="•" if b == "li" else None)
            for b, t in re.findall(r"<(p|li)>(.*?)</\1>", html, re.S)]


def _lignes(libelles, largeur, haut=12 * mm):
    """Libellé à gauche + ligne à compléter à la main."""
    t = Table([[Paragraph(f"<b>{a}</b>", F["r"]), Paragraph(_e(b), F["r"])] for a, b in libelles],
              colWidths=[30 * mm, largeur - 30 * mm], rowHeights=haut, hAlign="LEFT")
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LINEBELOW", (1, 0), (1, -1), 0.7, TRAIT),
                           ("LEFTPADDING", (0, 0), (0, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
    return t


class _Case(Flowable):
    """Case à cocher."""
    def wrap(self, *_):
        return 4.5 * mm, 4.5 * mm

    def draw(self):
        self.canv.setStrokeColor(NOIR)
        self.canv.setLineWidth(1)
        self.canv.rect(0, 0, 4.5 * mm, 4.5 * mm)


def _choix(textes, largeur):
    t = Table([[_Case(), Paragraph(x, F["r"])] for x in textes], colWidths=[8 * mm, largeur - 8 * mm], hAlign="LEFT")
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                           ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5)]))
    return t


def generer_vierges(personnes, jours, intro, section, certif):
    """Formulaire vierge à imprimer : [(nom, prénom)] -> 2 pages (un recto verso) par personne."""
    def decor(c, doc):
        w, h = A4
        c.saveState()
        c.setFillColor(NAVY)
        c.setFont("Helvetica-Bold", 14)
        c.drawString(16 * mm, h - 13 * mm, "AID'AUX")
        c.setFont("Helvetica-Bold", 12)
        c.drawRightString(w - 16 * mm, h - 13 * mm, "Mise à jour des disponibilités des salariés – 2027")
        c.setStrokeColor(TEAL)
        c.setLineWidth(1.5)
        c.line(16 * mm, h - 16 * mm, w - 16 * mm, h - 16 * mm)
        c.setFillColor(NOIR)
        c.setFont("Helvetica", 9)
        c.drawString(16 * mm, 8 * mm, " ".join(personnes[(doc.page - 1) // 2]))
        c.drawRightString(w - 16 * mm, 8 * mm, f"Page {(doc.page - 1) % 2 + 1} / 2"
                          + (" – suite au verso" if doc.page % 2 else ""))
        c.restoreState()

    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=A4, title="Formulaire de disponibilités 2027 – AID'AUX", author="AID'AUX")
    L = A4[0] - 32 * mm
    doc.addPageTemplates([PageTemplate("v", [Frame(16 * mm, 13 * mm, L, A4[1] - 31 * mm, 0, 0, 0, 0)], onPage=decor)])
    st = []
    for i, (nom, prenom) in enumerate(personnes):
        if i:
            st.append(PageBreak())
        st += _paragraphes(intro)
        st += [_lignes([("NOM", nom), ("PRÉNOM", prenom)], L, 8 * mm), Paragraph("Vos disponibilités", F["h"])]
        st += _paragraphes(section)
        st.append(_lignes([(j.capitalize(), "") for j in jours[:5]], L, 10.5 * mm))
        st.append(PageBreak())
        st += [Paragraph("Souhaitez-vous travailler le week-end ?", F["q"]),
               _choix(["Oui, tous les week-ends", "Oui, un week-end sur deux : les semaines <b>paires</b>",
                       "Oui, un week-end sur deux : les semaines <b>impaires</b>",
                       "Non, je ne souhaite pas travailler le week-end"], L),
               Paragraph("Si oui, vos disponibilités le samedi et le dimanche :", F["q"]),
               _lignes([(j.capitalize(), "") for j in jours[5:]], L),
               Paragraph("Acceptez-vous d’effectuer des interventions les jours fériés, qu’ils tombent en semaine "
                         "(du lundi au vendredi) ou durant le week-end ?", F["q"]),
               _lignes([("Réponse", "")], L, 10.5 * mm),
               Paragraph("Vos disponibilités sont-elles identiques chaque semaine ?", F["q"]),
               _choix(["Oui, mes disponibilités sont identiques chaque semaine",
                       "Non, mes disponibilités varient selon les semaines. Expliquez selon quelle organisation :"], L),
               _lignes([("", ""), ("", "")], L, 10.5 * mm),
               Paragraph("Validation des informations", F["q"]), _choix([certif], L), Spacer(1, 3 * mm)]
        sig = Table([[Paragraph("<b>Date :</b>", F["r"]), Paragraph("<b>Signature :</b>", F["r"])]],
                    colWidths=[L * 0.35, L * 0.65], rowHeights=34 * mm)
        sig.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 1, NOIR), ("LINEAFTER", (0, 0), (0, 0), 0.7, TRAIT),
                                 ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        st += [sig, Spacer(1, 4 * mm),
               Paragraph("<b>Merci de remettre ce formulaire complété et signé à AID’AUX avant le 31/01/2027.</b>", F["r"])]
    doc.build(st)
    return buf.getvalue()
