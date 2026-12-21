"""Mise à jour des disponibilités des intervenants (campagne 2027).

Remplace le Google Form : chaque salarié reçoit par mail un lien personnel
vers un formulaire hébergé dans Aid'Aux Dossiers (mêmes textes que le Google
Form). Il peut rouvrir le lien pour modifier / corriger ses réponses.

- Côté appli (connecté) : liste des salariés, envoi du lien, relance, réponses,
  export CSV.
- Côté salarié (public, via le jeton du lien) : /disponibilites/<jeton>
- Formulaire blocable salarié par salarié dès l'envoi du lien (bouton « Bloquer ») : le lien affiche
  alors un message invitant à contacter Magalie. L'équipe connectée peut toujours corriger.
- Formulaire papier à imprimer (nom pré-rempli) pour les salariés peu à l'aise avec l'informatique ;
  l'équipe recopie ensuite les réponses via « Remplir » en cochant « signé sur papier ».
- Pas de relance automatique : Magalie relance elle-même depuis la section.
- Mails envoyés uniquement depuis la boîte de Magalie Fux ; section et réponses
  réservées à Magalie Fux, Magali Metz, Marie Mischel et Léa Goetz (variable DISPOS_ACCES).
"""
import csv
import datetime
import io
import os
import re
import secrets
from html import escape

from flask import Blueprint, Response, jsonify, request, session
from psycopg2.extras import Json, RealDictCursor

import auth
import pdf_dispos  # noqa: F401  (export PDF)
import relances

bp = Blueprint("dispos", __name__)

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
# Expéditeur unique des mails de la campagne
EXPEDITEUR = os.environ.get("DISPOS_EXPEDITEUR", "magalie.fux@aidaux.fr").strip().lower()
EXPEDITEUR_NOM = os.environ.get("DISPOS_EXPEDITEUR_NOM", "Magalie Fux")
# Copie cachée de chaque mail envoyé aux salariés (pour que Ximi le voie dans une boîte @aidaux.fr)
COPIE = os.environ.get("DISPOS_COPIE", "lea.goetz@aidaux.fr").strip().lower()
# Reçoivent un mail avec les réponses dès qu'un salarié envoie (ou modifie) son formulaire
NOTIF = [e.strip().lower() for e in os.environ.get(
    "DISPOS_NOTIF", "magalie.fux@aidaux.fr,marie.mischel@aidaux.fr").split(",") if e.strip()]
# Seules ces personnes voient la section et les réponses des salariés
ACCES = {e.strip().lower() for e in os.environ.get(
    "DISPOS_ACCES",
    "magalie.fux@aidaux.fr,magali.metz@aidaux.fr,marie.mischel@aidaux.fr,lea.goetz@aidaux.fr").split(",") if e.strip()}
SUJET = "AID'AUX - Mise à jour des disponibilités des salariés – 2027"


def init_db():
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS dossiers_dispos (
                    salarie_id   INTEGER PRIMARY KEY REFERENCES dossiers_salaries(id) ON DELETE CASCADE,
                    jeton        TEXT UNIQUE NOT NULL,
                    base_url     TEXT,
                    envoye_le    TIMESTAMPTZ,
                    envoye_a     TEXT,
                    nb_relances  INTEGER NOT NULL DEFAULT 0,
                    relance_le   TIMESTAMPTZ,
                    reponse      JSONB,
                    repondu_le   TIMESTAMPTZ,
                    modifie_le   TIMESTAMPTZ
                )
                """
            )
            cur.execute("ALTER TABLE dossiers_dispos ADD COLUMN IF NOT EXISTS bloque_le TIMESTAMPTZ")
            cur.execute("ALTER TABLE dossiers_dispos ADD COLUMN IF NOT EXISTS bloque_par TEXT")
            # Salariés marqués « OK » (traités) : ils sortent de la liste à traiter
            cur.execute("""CREATE TABLE IF NOT EXISTS dossiers_dispos_ok (
                salarie_id INTEGER PRIMARY KEY REFERENCES dossiers_salaries(id) ON DELETE CASCADE,
                traite_le  TIMESTAMPTZ NOT NULL DEFAULT now(),
                traite_par TEXT)""")
            # Plages préparées par l'équipe pour l'avenant / Ximi (jours de repos, corrections)
            cur.execute("ALTER TABLE dossiers_dispos ADD COLUMN IF NOT EXISTS plages JSONB")
            cur.execute("ALTER TABLE dossiers_dispos ADD COLUMN IF NOT EXISTS plages_le TIMESTAMPTZ")
        conn.commit()
    finally:
        conn.close()


def _fmt_dt(d):
    return d.astimezone().strftime("%Y-%m-%d %H:%M") if d else ""


def _prenom(nom):
    mots = [m for m in str(nom or "").split() if m != m.upper() or len(m) == 1]
    p = " ".join(mots) if mots else (str(nom or "").split() or [""])[-1]
    return p[:1].upper() + p[1:]


def _nom_famille(nom):
    mots = [m for m in str(nom or "").split() if m == m.upper() and len(m) > 1]
    return " ".join(mots)


def _lien(base, jeton):
    return base.rstrip("/") + "/disponibilites/" + jeton


def _signature(base):
    """Signature simple, sans logo ni tableau (comme les relances « documents manquants »,
    que l'anti-spam laisse passer)."""
    return '<p style="margin:0">L’équipe AID’AUX</p>'


def _mail(s, lien, relance=0, base=""):
    """Mail envoyé avec le lien personnel : sobre, comme un mail Outlook."""
    sujet = SUJET if not relance else ("Rappel : " if relance == 1 else "2e rappel : ") + SUJET
    P = 'style="margin:0 0 12px"'
    rappel = (f"<p {P}>Sauf erreur de notre part, nous n'avons pas encore reçu votre formulaire. "
              "Merci de le compléter dès que possible.</p>") if relance else ""
    html = f"""<div style="font-family:'Segoe UI',Arial,sans-serif;font-size:14px;line-height:1.45;color:#000">
<p {P}>Bonjour à toutes et à tous,</p>
{rappel}<p {P}>Dans le cadre de la mise à jour de nos contrats de travail et afin de répondre aux dispositions de notre convention collective, nous devons procéder à un recensement complet des disponibilités de l'ensemble de nos salariés.</p>
<p {P}>Nous vous invitons donc à compléter le formulaire ci-dessous en indiquant précisément vos disponibilités habituelles pour chaque jour de la semaine.</p>
<p {P}><b>Ces informations serviront de base à l'établissement d'un avenant à votre contrat de travail</b>, précisant les plages horaires durant lesquelles vous pourrez être amenés à intervenir.</p>
<p {P}>Notre objectif est de pouvoir mettre à jour l'ensemble des contrats avec une prise d'effet, dans la mesure du possible, au 1er février 2027.</p>
<p {P}>Nous vous demandons d'être particulièrement attentifs à vos réponses et de renseigner des disponibilités réalistes, correspondant à vos possibilités habituelles de travail.</p>
<p {P}>Merci de compléter ce formulaire avant le 31/01/2027.</p>
<p {P}><a href="{lien}" style="color:#0000EE;text-decoration:underline;font-size:15px">Pour accéder au formulaire, cliquez ici !</a></p>
<p {P}>Nous vous remercions par avance pour votre participation et votre collaboration.</p>
<p {P}>Bien cordialement,</p>
{_signature(base)}
</div>"""
    texte = ("Bonjour à toutes et à tous,\n\n"
             + ("Sauf erreur de notre part, nous n'avons pas encore reçu votre formulaire.\n\n" if relance else "")
             + "Dans le cadre de la mise à jour de nos contrats de travail et afin de répondre aux dispositions de "
               "notre convention collective, nous devons procéder à un recensement complet des disponibilités de "
               "l'ensemble de nos salariés.\n\nMerci de compléter ce formulaire avant le 31/01/2027 :\n" + lien
             + "\n\nNous vous remercions par avance pour votre participation et votre collaboration.\n\n"
               "Bien cordialement,\nL'équipe AID'AUX")
    return sujet, texte, html


def _envoyer(dest, sujet, texte, html):
    """Envoi au nom de Magalie Fux, copie cachée à COPIE (Léa). Renvoie le chemin utilisé (pour le diagnostic)."""
    if relances._outlook_actif():
        try:
            relances._envoyer_outlook(dest, sujet, texte, bcc=COPIE or None, html=html, expediteur=EXPEDITEUR)
            return "Outlook (boîte de Magalie)"
        except Exception as e:
            print(f"Outlook en échec ({e}), repli sur Brevo")
    if relances._expediteur_valide_brevo(EXPEDITEUR) is False:
        raise RuntimeError(f"l'adresse {EXPEDITEUR} n'est pas validée comme expéditeur dans Brevo")
    relances._envoyer_brevo(dest, sujet, texte, bcc=COPIE or None, html=html, reply_to=EXPEDITEUR,
                            expediteur=(EXPEDITEUR_NOM, EXPEDITEUR))
    return "Brevo"


def week_end_txt(v):
    """Résumé lisible du choix week-end."""
    if v.get("we") == "non":
        return "Ne souhaite pas travailler le week-end"
    if v.get("we") != "oui":
        return ""
    if v.get("we_freq") == "tous":
        return "Tous les week-ends"
    if v.get("we_freq") == "un_sur_deux":
        par = {"paire": "semaines paires", "impaire": "semaines impaires"}.get(v.get("we_parite"), "")
        return "Un week-end sur deux" + (f" ({par})" if par else "")
    return "Oui"


def signature_txt(v):
    """« Signé électroniquement le … » ou « Signé sur papier le … » (vide si pas signé)."""
    if v.get("papier"):
        return f"Signé sur papier le {v.get('signe_le', '')}"
    return f"Signé électroniquement le {v.get('signe_le', '')}" if v.get("signature") else ""


def _notifier(nom_salarie, v, premiere, sig_url=""):
    """Mail à Magalie et Marie avec toutes les réponses du salarié (un mail par personne, sans copie)."""
    qui = f"{v.get('nom', '')} {v.get('prenom', '')}".strip() or nom_salarie
    sujet = f"Disponibilités {'reçues' if premiere else 'modifiées'} – {qui}"
    lignes = [("NOM", v.get("nom", "")), ("PRENOM", v.get("prenom", ""))]
    lignes += [(j.capitalize(), v.get(j, "")) for j in JOURS]
    lignes += [("Week-ends", week_end_txt(v)), ("Jours fériés", v.get("feries", "")),
               ("Identiques chaque semaine", "Oui" if v.get("identiques") == "oui" else "Non")]
    if v.get("organisation"):
        lignes.append(("Organisation si variable", v["organisation"]))
    lignes.append(("Validation", "Certifié par le salarié" if v.get("certifie") else ""))
    lignes.append(("Signature", signature_txt(v)))
    sig_html = (f'<p style="margin:14px 0 4px;font-weight:bold">Signature du salarié :</p>'
                f'<img src="{sig_url}" alt="Signature" width="300" style="border:1px solid #E5E7EB;border-radius:6px">'
                if sig_url and v.get("signature") else "")
    tr = "".join(
        f'<tr><td style="padding:7px 12px;border-bottom:1px solid #E5E7EB;font-weight:bold;width:40%;vertical-align:top">{escape(k)}</td>'
        f'<td style="padding:7px 12px;border-bottom:1px solid #E5E7EB">{escape(str(x))}</td></tr>' for k, x in lignes)
    html = (f"""<div style="font-family:'Segoe UI',Arial,sans-serif;font-size:14px;line-height:1.45;color:#000">
<p style="margin:0 0 12px">Bonjour,</p>
<p style="margin:0 0 14px"><b>{escape(qui)}</b> vient {'de compléter' if premiere else 'de modifier'} son formulaire
« Mise à jour des disponibilités des salariés – 2027 ». Voici ses réponses :</p>
<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;border:1px solid #E5E7EB;min-width:420px">{tr}</table>
{sig_html}
<p style="margin:16px 0 0;color:#555;font-size:12.5px">Toutes les réponses sont aussi dans Aid'Aux Dossiers, bouton « Disponibilités ».</p></div>""")
    texte = f"{qui} a {'complété' if premiere else 'modifié'} son formulaire de disponibilités :\n\n" + \
        "\n".join(f"{k} : {x}" for k, x in lignes)
    for dest in NOTIF:
        try:
            if relances._outlook_actif():
                try:
                    relances._envoyer_outlook(dest, sujet, texte, html=html, expediteur=EXPEDITEUR)
                    continue
                except Exception as e:
                    print(f"Outlook en échec ({e}), repli sur Brevo")
            relances._envoyer_brevo(dest, sujet, texte, html=html)
        except Exception as e:
            print(f"Notification disponibilités non envoyée à {dest} : {e}")


def _noter_ximi(nom, texte, email=None):
    """Note dans le Journal Ximi du salarié ; ne bloque jamais (renvoie (ok, message))."""
    try:
        import ximi_emails
        return ximi_emails.noter_dans_ximi(nom, texte, email)
    except Exception as e:
        return False, str(e)[:300]


def _acces_ok():
    return (session.get("user_email") or "").strip().lower() in ACCES


@bp.before_request
def _reserve():
    """Section à part : réservée aux personnes de ACCES (sauf le formulaire public des salariés)."""
    if request.endpoint in ("dispos.formulaire", "dispos.signature"):
        return None
    if not _acces_ok():
        return jsonify({"ok": False, "erreur": "Section réservée à Magalie Fux, Magali Metz, Marie et Léa"}), 403
    return None


def _feed(*_args, **_kw):
    """Section à part : rien n'est publié dans le fil d'actualité commun."""
    return None


# ---------------------------------------------------------------- côté appli
@bp.route("/api/dispos")
def api_liste():
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """SELECT s.id, s.nom, s.agence, s.email, COALESCE(s.categorie,'terrain') AS categorie,
                          d.jeton, d.envoye_le, d.envoye_a, d.nb_relances, d.relance_le,
                          d.reponse, d.repondu_le, d.modifie_le, d.bloque_le, d.bloque_par, o.traite_le, o.traite_par
                   FROM dossiers_salaries s LEFT JOIN dossiers_dispos d ON d.salarie_id = s.id
                   LEFT JOIN dossiers_dispos_ok o ON o.salarie_id = s.id
                   WHERE s.actif ORDER BY s.nom"""
            )
            lignes = []
            for r in cur.fetchall():
                r = dict(r)
                for k in ("envoye_le", "relance_le", "repondu_le", "modifie_le", "bloque_le", "traite_le"):
                    r[k] = _fmt_dt(r[k])
                r["lien"] = _lien(request.url_root, r["jeton"]) if r.get("jeton") else ""
                r.pop("jeton", None)
                lignes.append(r)
    finally:
        conn.close()
    return jsonify({"ok": True, "lignes": lignes, "jours": JOURS})


@bp.route("/dispos/plages/<int:sid>")
def page_plages(sid):
    """Outil « Plages de disponibilité » pré-rempli avec les réponses du salarié (copie vers Ximi)."""
    from flask import render_template
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""SELECT s.id, s.nom, s.agence, d.reponse, d.repondu_le, d.plages, d.plages_le
                           FROM dossiers_salaries s LEFT JOIN dossiers_dispos d ON d.salarie_id = s.id
                           WHERE s.id=%s""", (sid,))
            r = cur.fetchone()
    finally:
        conn.close()
    if not r:
        return Response("Salarié introuvable", status=404)
    data = {"id": r["id"], "nom": r["nom"], "agence": r["agence"] or "", "reponse": r["reponse"] or {},
            "repondu_le": _fmt_dt(r["repondu_le"]), "plages": r["plages"], "plages_le": _fmt_dt(r["plages_le"])}
    data["reponse"].pop("signature", None)  # inutile ici (image lourde)
    return render_template("plages.html", data=data)


@bp.route("/api/dispos/plages/<int:sid>", methods=["POST"])
def api_plages(sid):
    """Enregistre les plages préparées (jours de repos, corrections). null = repartir des réponses."""
    corps = request.get_json(silent=True) or {}
    plages = corps.get("plages")
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO dossiers_dispos (salarie_id, jeton, plages, plages_le)
                           VALUES (%s, %s, %s, CASE WHEN %s THEN now() END)
                           ON CONFLICT (salarie_id) DO UPDATE SET plages=EXCLUDED.plages, plages_le=EXCLUDED.plages_le""",
                        (sid, secrets.token_urlsafe(24), Json(plages) if plages is not None else None,
                         plages is not None))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@bp.route("/api/dispos/envoyer", methods=["POST"])
def api_envoyer():
    body = request.get_json(silent=True) or {}
    ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()][:500]
    if not ids:
        return jsonify({"ok": False, "erreur": "Aucun salarié sélectionné"}), 400
    base = request.url_root
    envoyes, erreurs, traces = [], [], []
    canal = ""
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, nom, email FROM dossiers_salaries WHERE actif AND id = ANY(%s)", (ids,))
            for s in cur.fetchall():
                if not s["email"]:
                    erreurs.append(f"{s['nom']} : pas d'adresse mail")
                    continue
                cur.execute("SELECT jeton, envoye_le, repondu_le, bloque_le FROM dossiers_dispos WHERE salarie_id=%s", (s["id"],))
                d = cur.fetchone()
                if d and d["bloque_le"]:  # ne pas demander de remplir un formulaire fermé
                    erreurs.append(f"{s['nom']} : formulaire bloqué (débloquez-le d'abord)")
                    continue
                jeton = d["jeton"] if d else secrets.token_urlsafe(24)
                relance = 1 if d and d["envoye_le"] and not d["repondu_le"] else 0
                sujet, texte, html = _mail(s, _lien(base, jeton), relance, base)
                try:
                    canal = _envoyer(s["email"], sujet, texte, html)
                except Exception as e:
                    erreurs.append(f"{s['nom']} : {e}")
                    continue
                if d and d["envoye_le"]:
                    cur.execute("""UPDATE dossiers_dispos SET base_url=%s, envoye_a=%s,
                                   nb_relances = nb_relances + 1, relance_le=now() WHERE salarie_id=%s""",
                                (base, s["email"], s["id"]))
                else:
                    cur.execute("""INSERT INTO dossiers_dispos (salarie_id, jeton, base_url, envoye_le, envoye_a)
                                   VALUES (%s,%s,%s,now(),%s)
                                   ON CONFLICT (salarie_id) DO UPDATE SET base_url=EXCLUDED.base_url,
                                   envoye_le=now(), envoye_a=EXCLUDED.envoye_a""",
                                (s["id"], jeton, base, s["email"]))
                envoyes.append(s["nom"])
                traces.append((s["nom"], s["email"], sujet))
            if envoyes:
                _feed(cur, f"Lien « Mise à jour des disponibilités » envoyé à {len(envoyes)} salarié(s)",
                      "teal", session.get("user_email"))
        conn.commit()
    finally:
        conn.close()
    # Trace dans le Journal Ximi de chaque salarié (comme les autres mails de l'appli)
    jour = datetime.date.today().strftime("%d/%m/%Y")
    ximi_ok, ximi_ko = 0, []
    for nom, email, sujet in traces:
        ok, msg = _noter_ximi(nom, f"Mail envoyé le {jour} de la part de {EXPEDITEUR_NOM} à {email} – « {sujet} » "
                                   "avec le lien du formulaire de mise à jour des disponibilités (Aid'Aux Dossiers).", email)
        if ok:
            ximi_ok += 1
        else:
            ximi_ko.append(f"{nom} : {msg}")
    return jsonify({"ok": True, "envoyes": envoyes, "erreurs": erreurs, "ximi": ximi_ok, "ximi_ko": ximi_ko,
                    "canal": canal, "copie": COPIE})


@bp.route("/api/dispos/lien/<int:sid>", methods=["POST"])
def api_lien(sid):
    """Crée (si besoin) le lien personnel sans envoyer de mail : pour le copier
    ou remplir le formulaire à la place du salarié."""
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO dossiers_dispos (salarie_id, jeton, base_url) VALUES (%s,%s,%s)
                           ON CONFLICT (salarie_id) DO NOTHING""",
                        (sid, secrets.token_urlsafe(24), request.url_root))
            cur.execute("SELECT jeton FROM dossiers_dispos WHERE salarie_id=%s", (sid,))
            jeton = cur.fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "lien": _lien(request.url_root, jeton)})


@bp.route("/api/dispos/traite/<int:sid>", methods=["POST"])
def api_traite(sid):
    """Marque le salarié comme traité (OK) ou le remet dans la liste."""
    ok = (request.get_json(silent=True) or {}).get("ok")
    if not isinstance(ok, bool):
        return jsonify({"ok": False, "erreur": "Demande incomplète"}), 400
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            if ok:
                cur.execute("""INSERT INTO dossiers_dispos_ok (salarie_id, traite_par) VALUES (%s, %s)
                               ON CONFLICT (salarie_id) DO UPDATE SET traite_le=now(), traite_par=EXCLUDED.traite_par""",
                            (sid, session.get("user_email")))
            else:
                cur.execute("DELETE FROM dossiers_dispos_ok WHERE salarie_id=%s", (sid,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@bp.route("/api/dispos/blocage/<int:sid>", methods=["POST"])
def api_blocage(sid):
    """Bloque ou débloque le formulaire du salarié (dès que le lien a été envoyé)."""
    bloquer = (request.get_json(silent=True) or {}).get("bloquer")
    if not isinstance(bloquer, bool):
        return jsonify({"ok": False, "erreur": "Demande incomplète"}), 400
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            if bloquer:
                cur.execute("""UPDATE dossiers_dispos SET bloque_le=now(), bloque_par=%s
                               WHERE salarie_id=%s AND (envoye_le IS NOT NULL OR repondu_le IS NOT NULL)""",
                            (session.get("user_email"), sid))
            else:
                cur.execute("UPDATE dossiers_dispos SET bloque_le=NULL, bloque_par=NULL WHERE salarie_id=%s", (sid,))
            trouve = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    if not trouve:
        return jsonify({"ok": False, "erreur": "Le lien n'a pas encore été envoyé à ce salarié"}), 404
    return jsonify({"ok": True, "bloque": bloquer})


@bp.route("/api/dispos/vierge.pdf")
def api_vierge_pdf():
    """Formulaire papier vierge, nom pré-rempli : un recto verso par salarié (?ids=1,2,3)."""
    ids = [int(x) for x in request.args.get("ids", "").split(",") if x.isdigit()][:500]
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT nom FROM dossiers_salaries WHERE actif AND id = ANY(%s) ORDER BY nom", (ids,))
            noms = [r["nom"] for r in cur.fetchall()]
    finally:
        conn.close()
    if not noms:
        return jsonify({"ok": False, "erreur": "Aucun salarié sélectionné"}), 404
    contenu = pdf_dispos.generer_vierges([(_nom_famille(n), _prenom(n)) for n in noms], JOURS, INTRO, SECTION, CERTIF)
    suffixe = "_" + re.sub(r"[^A-Za-z0-9]+", "_", noms[0]).strip("_") if len(noms) == 1 else "s"
    return Response(contenu, mimetype="application/pdf",
                    headers={"Content-Disposition": f"inline; filename=formulaire{suffixe}_disponibilites_2027.pdf"})


@bp.route("/api/dispos/export.pdf")
def api_export_pdf():
    """PDF : récapitulatif + une fiche par salarié (ou une seule fiche avec ?sid=)."""

    sid = request.args.get("sid", type=int)
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""SELECT s.nom AS salarie, s.agence, d.reponse, d.repondu_le, d.modifie_le
                           FROM dossiers_dispos d JOIN dossiers_salaries s ON s.id=d.salarie_id
                           WHERE d.reponse IS NOT NULL""" + (" AND s.id=%s" if sid else "") + " ORDER BY s.nom",
                        (sid,) if sid else None)
            rows = []
            for r in cur.fetchall():
                r = dict(r)
                for k in ("repondu_le", "modifie_le"):
                    r[k] = r[k].astimezone().strftime("%d/%m/%Y") if r[k] else ""
                rows.append(r)
    finally:
        conn.close()
    if not rows:
        return jsonify({"ok": False, "erreur": "Aucune réponse à exporter"}), 404
    contenu = pdf_dispos.generer(rows, JOURS, week_end_txt, seul=bool(sid))
    nom = ("disponibilites_2027_" + re.sub(r"[^A-Za-z0-9]+", "_", rows[0]["salarie"]).strip("_") if sid
           else "disponibilites_2027") + ".pdf"
    return Response(contenu, mimetype="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename={nom}"})


# ---------------------------------------------------------------- formulaire public
INTRO = """<p>Dans le cadre de la mise en conformité de nos contrats de travail avec les dispositions de la convention collective applicable, nous procédons à une actualisation des disponibilités de l'ensemble de nos salariés.</p>
<p>Cette démarche a pour objectif de recenser précisément les jours et plages horaires durant lesquels vous êtes disponibles pour effectuer vos interventions auprès de nos bénéficiaires.</p>
<p>Nous vous demandons donc de renseigner vos disponibilités habituelles, de manière précise et exhaustive, en tenant compte de vos contraintes personnelles et professionnelles.</p>
<p><b>Important :</b></p>
<ul>
<li>Les disponibilités communiquées serviront de base à l'établissement d'un avenant à votre contrat de travail.</li>
<li>Nous souhaitons, dans la mesure du possible, que ces avenants prennent effet au plus tard le <b>1er février 2027</b>.</li>
<li>Les disponibilités indiquées devront être réalistes et correspondre à vos possibilités habituelles de travail.</li>
<li>Toute modification ultérieure des disponibilités devra être communiquée à la direction et faire l'objet des formalités nécessaires.</li>
</ul>
<p>Nous vous remercions de compléter ce formulaire avec attention. Les informations recueillies sont essentielles pour organiser les plannings et assurer la continuité des interventions auprès de nos bénéficiaires.</p>"""

SECTION = """<p>Nous vous demandons d'indiquer, pour chaque jour de la semaine, les plages horaires durant lesquelles vous êtes habituellement disponible pour effectuer des interventions auprès de nos bénéficiaires.</p>
<p>Merci d'indiquer des horaires précis et de renseigner toutes les plages de disponibilité possibles dans une même journée.</p>
<p>Si vous n'êtes pas disponible un jour donné, merci de l'indiquer expressément en mentionnant « <b>Indisponible</b> ».</p>
<p><b><u>Important</u> :</b> les disponibilités indiquées ne doivent pas tenir compte des temps de déplacement entre votre domicile et celui du bénéficiaire.</p>
<p>Exemple : lundi 8h - 12h et 14h - 16h ou 8h - 20h</p>"""

CERTIF = ("Je certifie que les informations communiquées dans ce formulaire sont exactes et correspondent à mes "
          "disponibilités habituelles. Je comprends que ces informations serviront de base à l'établissement "
          "d'un avenant à mon contrat de travail, qui me sera soumis pour signature.")

CSS = """*{box-sizing:border-box}
body{margin:0;background:#F1F3F9;font-family:'Segoe UI',Roboto,Arial,sans-serif;color:#1F2937;-webkit-font-smoothing:antialiased}
.hd{background:linear-gradient(135deg,#1B2A6B 0%,#2A3F9E 100%);color:#fff;padding:34px 16px 70px;text-align:center}
.logo{display:inline-flex;align-items:center;gap:10px;font-weight:800;letter-spacing:.6px;font-size:15px;color:#BFE9E9;text-transform:uppercase}
.logo i{display:inline-grid;place-items:center;width:34px;height:34px;border-radius:10px;background:#fff;color:#1B2A6B;font-style:normal;font-size:18px}
.hd h1{font-size:30px;line-height:1.25;margin:16px auto 6px;max-width:640px;font-weight:700}
.hd p{margin:0;color:#C7D2FE;font-size:15px}
.w{max-width:720px;margin:-46px auto 0;padding:0 14px 48px}
.c{background:#fff;border-radius:16px;padding:26px 28px;margin-top:16px;box-shadow:0 1px 3px rgba(16,24,40,.06),0 8px 24px rgba(16,24,40,.05);border:1px solid #E5E7EB}
.c p,.c li{font-size:15px;line-height:1.6;margin:0 0 12px}.c ul{padding-left:20px;margin:0}
.imp{background:#ECFBFB;border-left:4px solid #13B3B3;border-radius:10px;padding:14px 18px;margin:6px 0 14px}
.imp b.t{display:block;color:#0B7A7A;margin-bottom:6px}
.req{color:#E8583A}.reqn{font-size:13.5px;color:#E8583A;margin-top:4px}
.sec{display:flex;align-items:center;gap:10px;font-size:13px;font-weight:700;letter-spacing:1.2px;color:#1B2A6B;text-transform:uppercase;margin:34px 4px 0}
.sec:after{content:"";flex:1;height:1px;background:#D7DBE8}
.q{font-size:16px;font-weight:600;color:#111827;margin:0 0 10px;line-height:1.45}
.f{margin-bottom:22px}.f:last-child{margin-bottom:0}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px}
input[type=text],textarea{width:100%;border:1.5px solid #D7DBE8;border-radius:10px;font:inherit;font-size:15px;padding:11px 14px;outline:none;background:#FAFBFD;transition:.15s}
input[type=text]:focus,textarea:focus{border-color:#13B3B3;background:#fff;box-shadow:0 0 0 4px rgba(19,179,179,.15)}
textarea{resize:vertical;min-height:70px}
.day{display:grid;grid-template-columns:120px 1fr;gap:14px;align-items:center;padding:12px 0;border-top:1px solid #EEF0F5}
.day:first-of-type{border-top:none}
.day .q{margin:0;font-size:14px;font-weight:500;color:#4B5563}
.pill{display:inline-block;background:#1B2A6B;color:#fff;border-radius:999px;padding:7px 0;width:110px;text-align:center;font-weight:700;font-size:14px;text-transform:capitalize}
.cp{margin-top:6px;min-height:18px}
.sig{position:relative;user-select:none;-webkit-user-select:none;border:1.5px dashed #9AA3BD;border-radius:12px;background:#FAFBFD;height:190px;touch-action:none}
.err .sig{border-color:#E8583A}
.sig canvas{position:absolute;inset:0;width:100%;height:100%;cursor:crosshair;border-radius:12px}
.sigph{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);color:#B6BDD0;font-size:18px;pointer-events:none}
.sigbar{display:flex;justify-content:flex-end;margin-top:6px}
.cpb{background:none;border:none;box-shadow:none;padding:0;color:#0B7A7A;font-size:13px;font-weight:600;cursor:pointer;border-radius:0;text-decoration:underline}
.cpb:hover{background:none;color:#1B2A6B}
.cpbox{position:fixed;inset:0;background:rgba(17,24,39,.45);display:grid;place-items:center;z-index:9;padding:16px}
.cpbox>div{background:#fff;border-radius:16px;padding:22px 24px;max-width:380px;width:100%;box-shadow:0 20px 50px rgba(0,0,0,.25)}
.cpbox h3{margin:0 0 4px;color:#1B2A6B;font-size:17px}.cpbox .src{color:#4B5563;font-size:14px;margin:0 0 14px}
.cpbox label{display:flex;gap:10px;align-items:center;padding:7px 0;font-size:15px;text-transform:capitalize;cursor:pointer}
.cpbox label input{width:18px;height:18px;accent-color:#13B3B3}
.cpbox .tous{font-size:13px;color:#0B7A7A;font-weight:600;background:none;border:none;box-shadow:none;padding:0;text-decoration:underline;cursor:pointer;margin-bottom:6px}
.cpbox .act{display:flex;gap:10px;justify-content:flex-end;margin-top:16px}
.cpbox .act button{padding:10px 18px;font-size:14px;box-shadow:none}.cpbox .act .ann{background:#EEF1F6;color:#374151}
.ex{background:#F5F7FC;border-radius:10px;padding:10px 14px;font-size:14px;color:#374151}
label.r{display:flex;gap:12px;align-items:flex-start;margin:10px 0 0;padding:13px 16px;border:1.5px solid #D7DBE8;border-radius:12px;font-size:15px;line-height:1.5;cursor:pointer;transition:.15s}
label.r:hover{border-color:#13B3B3}label.r:has(input:checked){border-color:#13B3B3;background:#ECFBFB}
label.r input{flex:none;margin-top:3px;width:18px;height:18px;accent-color:#13B3B3}
.err input[type=text],.err textarea,.err label.r{border-color:#E8583A}
.msg{color:#E8583A;font-size:13px;margin-top:7px;font-weight:500}
.alert{background:#FDE9E3;color:#9A3412;border-radius:12px;padding:12px 16px;margin-top:16px;font-size:14.5px}
.ok{background:#ECFBFB;color:#0B5F5F;border-radius:12px;padding:14px 18px;margin-top:16px;font-size:14.5px;border:1px solid #BFE9E9}
.bar{display:flex;justify-content:center;margin-top:26px}
button{background:#13B3B3;color:#fff;border:none;border-radius:12px;padding:15px 46px;font:inherit;font-size:16px;font-weight:700;cursor:pointer;box-shadow:0 6px 18px rgba(19,179,179,.35)}
button:hover{background:#0FA0A0}
.done{text-align:center;padding:40px 28px}.done .big{font-size:54px}.done h2{color:#1B2A6B;margin:10px 0 8px}
.done a{color:#1B2A6B;font-weight:600}
.small{font-size:12px;color:#9CA3AF;text-align:center;margin-top:26px}
@media(max-width:600px){.hd h1{font-size:23px}.c{padding:20px 18px}.grid2{grid-template-columns:1fr}.day{grid-template-columns:1fr;gap:8px}.dayq{grid-column:1}}"""


JS = r"""<script>
(function(){var c,ctx,dess=false,vide=true,last=null;
function init(){c=document.getElementById("sigc");if(!c)return;var r=window.devicePixelRatio||1;
  c.width=c.offsetWidth*r;c.height=c.offsetHeight*r;ctx=c.getContext("2d");ctx.scale(r,r);
  ctx.lineWidth=2.4;ctx.lineCap="round";ctx.lineJoin="round";ctx.strokeStyle="#0B1640";
  function pt(e){var b=c.getBoundingClientRect();return{x:e.clientX-b.left,y:e.clientY-b.top}}
  c.addEventListener("pointerdown",function(e){dess=true;last=pt(e);c.setPointerCapture(e.pointerId);
    ctx.beginPath();ctx.arc(last.x,last.y,1.1,0,7);ctx.fillStyle="#0B1640";ctx.fill();marque()});
  c.addEventListener("pointermove",function(e){if(!dess)return;var p=pt(e);ctx.beginPath();ctx.moveTo(last.x,last.y);ctx.lineTo(p.x,p.y);ctx.stroke();last=p});
  ["pointerup","pointercancel","pointerleave"].forEach(function(t){c.addEventListener(t,function(){dess=false})});
  document.getElementById("sigclr").addEventListener("click",function(){ctx.clearRect(0,0,c.width,c.height);vide=true;
    document.getElementById("sigph").style.display="";document.getElementById("sigv").value=""});
  c.closest("form").addEventListener("submit",function(){document.getElementById("sigv").value=vide?"":c.toDataURL("image/png")})}
function marque(){vide=false;document.getElementById("sigph").style.display="none"}
document.addEventListener("DOMContentLoaded",init)})();
function majWe(){var we=document.querySelector('input[name="we"]:checked'),fr=document.querySelector('input[name="we_freq"]:checked');
  var a=document.getElementById("b_we_freq"),b=document.getElementById("b_we_parite");if(!a)return;
  a.style.display=we&&we.value==="oui"?"":"none";
  b.style.display=we&&we.value==="oui"&&fr&&fr.value==="un_sur_deux"?"":"none";
  document.getElementById("b_wedays").style.display=we&&we.value==="oui"?"":"none"}
document.addEventListener("change",function(e){if(e.target.name==="we"||e.target.name==="we_freq")majWe()});
document.addEventListener("DOMContentLoaded",majWe);
document.addEventListener("click",function(ev){
  var b=ev.target.closest(".cpb");if(!b)return;
  var j=b.dataset.jour,src=document.querySelector('input[name="'+j+'"]'),v=src.value.trim();
  if(!v){src.focus();alert("Indiquez d'abord vos horaires du "+j+".");return}
  var jours=["lundi","mardi","mercredi","jeudi","vendredi","samedi","dimanche"].filter(function(x){return x!==j&&document.querySelector('input[name="'+x+'"]').offsetParent!==null});
  var box=document.createElement("div");box.className="cpbox";
  box.innerHTML='<div role="dialog" aria-modal="true"><h3>Copier ces horaires</h3><p class="src"></p>'
    +'<button type="button" class="tous">Tout cocher / décocher</button>'
    +jours.map(function(x){return '<label><input type="checkbox" value="'+x+'">'+x+'</label>'}).join("")
    +'<div class="act"><button type="button" class="ann">Annuler</button><button type="button" class="ok2">Copier</button></div></div>';
  box.querySelector(".src").textContent="« "+v+" » du "+j+" vers :";
  document.body.appendChild(box);
  box.addEventListener("click",function(e){
    if(e.target===box||e.target.classList.contains("ann")){box.remove();return}
    if(e.target.classList.contains("tous")){var c=box.querySelectorAll("input"),all=[].every.call(c,function(i){return i.checked});[].forEach.call(c,function(i){i.checked=!all});return}
    if(e.target.classList.contains("ok2")){[].forEach.call(box.querySelectorAll("input:checked"),function(i){document.querySelector('input[name="'+i.value+'"]').value=v});box.remove()}
  });
});
</script>"""


def _page(corps):
    return f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AID'AUX - Mise à jour des disponibilités – 2027</title>
<style>{CSS}</style></head><body>
<div class="hd"><div class="logo"><i>A</i>AID'AUX</div>
<h1>Mise à jour des disponibilités des salariés – 2027</h1></div>
<div class="w">{corps}<p class="small">AID'AUX · formulaire sécurisé et personnel</p></div>{JS}</body></html>"""


def _salarie_du_jeton(cur, jeton):
    if not re.fullmatch(r"[A-Za-z0-9_\-]{10,80}", jeton or ""):
        return None
    cur.execute("""SELECT d.*, s.nom AS s_nom FROM dossiers_dispos d
                   JOIN dossiers_salaries s ON s.id=d.salarie_id WHERE d.jeton=%s""", (jeton,))
    return cur.fetchone()


CADENAS = ('<span style="display:inline-grid;place-items:center;width:76px;height:76px;border-radius:50%;'
           'background:#ECFBFB;color:#1B2A6B">'
           '<svg viewBox="0 0 24 24" width="36" height="36" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block"><rect x="4.5" y="10.5" width="15" height="10.5" rx="3"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/><path d="M12 14.6v2.3"/></svg></span>')


def _page_bloquee(v):
    """Page vue par le salarié quand son formulaire est bloqué : message + ses réponses en lecture seule s'il a répondu."""
    contact = (f'merci de contacter <b>{escape(EXPEDITEUR_NOM)}</b> :<br>'
               f'<a href="mailto:{escape(EXPEDITEUR)}">{escape(EXPEDITEUR)}</a></p></div>')
    if not v:
        return _page('<div class="c done">' + CADENAS + '<h2>Ce formulaire est fermé</h2>'
                     '<p>Il ne peut plus être rempli depuis ce lien.</p>'
                     '<p>Pour communiquer vos disponibilités, ' + contact)
    lignes = [(j.capitalize(), v.get(j, "")) for j in JOURS]
    lignes += [("Week-ends", week_end_txt(v)), ("Jours fériés", v.get("feries", ""))]
    if v.get("organisation"):
        lignes.append(("Organisation", v["organisation"]))
    tr = "".join(f'<tr><td style="padding:8px 10px 8px 0;border-top:1px solid #EEF0F5;font-weight:600;width:35%;'
                 f'vertical-align:top">{escape(k)}</td><td style="padding:8px 0;border-top:1px solid #EEF0F5;'
                 f'overflow-wrap:anywhere">{escape(str(x))}</td></tr>' for k, x in lignes)
    return _page('<div class="c done">' + CADENAS + '<h2>Vos disponibilités sont enregistrées</h2>'
                 '<p>Elles ne peuvent plus être modifiées depuis ce lien.</p>'
                 '<p>Si vous souhaitez modifier une disponibilité, ' + contact +
                 '<div class="c"><div class="q">Vos réponses enregistrées</div>'
                 f'<table style="width:100%;border-collapse:collapse;font-size:15px">{tr}</table></div>')


def _formulaire(v, erreurs, deja, bloque=False, equipe=False):
    MSG = '<div class="msg">Cette question est obligatoire.</div>'

    def champ(cle, question, requis=True, multi=False):
        e = cle in erreurs
        val = escape(str(v.get(cle, "")))
        input_ = (f'<textarea name="{cle}" rows="2" placeholder="Votre réponse">{val}</textarea>' if multi
                  else f'<input type="text" name="{cle}" value="{val}" placeholder="Votre réponse">')
        return (f'<div class="f{" err" if e else ""}"><div class="q">{question}'
                f'{" <span class=req>*</span>" if requis else ""}</div>{input_}{MSG if e else ""}</div>')

    ident = v.get("identiques", "")
    intro = INTRO.replace("<p><b>Important :</b></p>\n<ul>", '<div class="imp"><b class="t">Important :</b><ul>') \
                 .replace("</ul>\n<p>Nous vous remercions", "</ul></div>\n<p>Nous vous remercions")
    h = [f'<div class="c">{intro}<div class="reqn">* Indique une question obligatoire</div></div>']
    if bloque:  # seule l'équipe connectée arrive ici
        h.append('<div class="alert">Le formulaire est bloqué pour ce salarié. Vous pouvez le remplir ou le corriger '
                 'car vous êtes connecté(e) à Aid\'Aux Dossiers ; le salarié, lui, voit un message l\'invitant à '
                 f'contacter {escape(EXPEDITEUR_NOM)}.</div>')
    elif deja:
        h.append(f'<div class="ok">✅ Vous avez déjà envoyé vos disponibilités le <b>{deja}</b>. '
                 'Vous pouvez les modifier ci-dessous puis cliquer de nouveau sur « Envoyer ».</div>')
    if erreurs:
        h.append('<div class="alert">Certaines questions obligatoires ne sont pas remplies : elles sont signalées en rouge.</div>')
    h.append('<form method="post" novalidate>')
    h.append('<div class="sec">Vos informations</div><div class="c"><div class="grid2">'
             + champ("nom", "NOM") + champ("prenom", "PRENOM") + '</div></div>')
    sec = SECTION.replace("<p>Exemple : lundi 8h - 12h et 14h - 16h ou 8h - 20h</p>",
                          '<div class="ex">Exemple : lundi 8h - 12h et 14h - 16h ou 8h - 20h</div>')
    h.append(f'<div class="sec">Vos disponibilites</div><div class="c">{sec}</div><div class="c">')
    def jour(j):
        e = j in erreurs
        val = escape(str(v.get(j, "")))
        return (f'<div class="day{" err" if e else ""}"><span class="pill">{j}</span>'
                f'<div><div class="q" style="margin-bottom:6px">Quelles sont vos disponibilités habituelles le {j} ? <span class=req>*</span></div>'
                f'<input type="text" name="{j}" value="{val}" placeholder="Votre réponse">'
                f'<div class="cp"><button type="button" class="cpb" data-jour="{j}">Copier ces horaires sur les autres jours</button></div>'
                f'{MSG if e else ""}</div></div>')

    h.extend(jour(j) for j in JOURS[:5])
    h.append('</div>')
    h.append('<div class="sec">Week-ends</div><div class="c">')

    def radios(nom, choix, question):
        e = nom in erreurs
        cur = v.get(nom, "")
        return (f'<div class="f{" err" if e else ""}" id="b_{nom}"><div class="q">{question} <span class=req>*</span></div>'
                + "".join(f'<label class="r"><input type="radio" name="{nom}" value="{val}"{" checked" if cur == val else ""}>{lib}</label>'
                          for val, lib in choix)
                + (MSG if e else "") + '</div>')

    h.append(radios("we", [("oui", "Oui, je souhaite travailler le week-end."),
                           ("non", "Non, je ne souhaite pas travailler le week-end.")],
                    "Souhaitez-vous travailler le week-end ?"))
    h.append(radios("we_freq", [("tous", "Tous les week-ends"), ("un_sur_deux", "Un week-end sur deux")],
                    "Souhaitez-vous travailler tous les week-ends ou un week-end sur deux ?"))
    h.append(radios("we_parite", [("paire", "Les week-ends des semaines paires"),
                                  ("impaire", "Les week-ends des semaines impaires")],
                    "Si vous travaillez un week-end sur deux, lesquels ?"))
    h.append('</div>')
    h.append('<div class="c" id="b_wedays">' + "".join(jour(j) for j in JOURS[5:]) + '</div>')
    h.append('<div class="sec">Organisation</div><div class="c">')
    h.append(champ("feries", "Acceptez-vous d’effectuer des interventions les jours fériés, qu’ils tombent en "
                             "semaine (du lundi au vendredi) ou durant le week-end ?", multi=True))
    e = "identiques" in erreurs
    h.append(f'<div class="f{" err" if e else ""}"><div class="q">Vos disponibilités sont-elles identiques chaque semaine ? <span class=req>*</span></div>'
             f'<label class="r"><input type="radio" name="identiques" value="oui"{" checked" if ident == "oui" else ""}>Oui, mes disponibilités sont identiques chaque semaine.</label>'
             f'<label class="r"><input type="radio" name="identiques" value="non"{" checked" if ident == "non" else ""}>Non, mes disponibilités varient selon les semaines.</label>'
             f'{MSG if e else ""}</div>')
    h.append(champ("organisation", "Si elles varient, merci de nous expliquer selon quelle organisation",
                   requis=False, multi=True))
    h.append('</div>')
    e = "certifie" in erreurs
    h.append(f'<div class="sec">Validation des informations</div><div class="c"><div class="f{" err" if e else ""}">'
             f'<div class="q">Validation des informations <span class=req>*</span></div>'
             f'<label class="r"><input type="radio" name="certifie" value="1"{" checked" if v.get("certifie") else ""}>{CERTIF}</label>'
             f'{MSG if e else ""}</div>')
    e = "signature" in erreurs
    h.append(f'<div class="f{" err" if e else ""}" style="margin-top:22px"><div class="q">Signature <span class=req>*</span></div>'
             '<p style="font-size:14px;color:#4B5563;margin:0 0 10px">Signez dans le cadre ci-dessous avec votre doigt ou votre souris.</p>'
             '<div class="sig"><canvas id="sigc"></canvas><span class="sigph" id="sigph">Signez ici</span></div>'
             '<div class="sigbar"><button type="button" class="cpb" id="sigclr">Effacer la signature</button></div>'
             '<input type="hidden" name="signature" id="sigv">'
             f'{"<div class=msg>Merci de signer pour valider le formulaire.</div>" if e else ""}</div>')
    if equipe:  # visible seulement par l'équipe connectée, qui recopie un formulaire papier
        e = "papier_le" in erreurs
        iso = escape(str(v.get("papier_le", "")))
        h.append(f'<div class="f{" err" if e else ""}"><label class="r"><input type="checkbox" name="papier" value="1"'
                 f'{" checked" if v.get("papier") else ""}><span><b>Le salarié a signé sur papier</b><br>'
                 'Réservé à l\'équipe : à cocher quand vous recopiez un formulaire papier. La signature ci-dessus '
                 'n\'est alors pas nécessaire. Conservez l\'original signé.</span></label>'
                 '<div class="q" style="margin:12px 0 6px;font-size:14px">Date de signature sur le papier</div>'
                 f'<input type="date" name="papier_le" value="{iso}" style="font:inherit;font-size:15px;padding:10px 12px;'
                 'border:1.5px solid #D7DBE8;border-radius:10px;background:#FAFBFD">'
                 f'{"<div class=msg>Indiquez la date de signature écrite sur le papier.</div>" if e else ""}</div>')
    h.append('</div>')
    h.append('<div class="bar"><button type="submit">Envoyer</button></div></form>')
    return _page("".join(h))


@bp.route("/disponibilites/<jeton>/signature.png")
def signature(jeton):
    """Image de la signature (adresse connue seulement du salarié et des destinataires du mail)."""
    import base64
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            d = _salarie_du_jeton(cur, jeton)
    finally:
        conn.close()
    sig = ((d or {}).get("reponse") or {}).get("signature", "")
    if not sig.startswith("data:image/png;base64,"):
        return Response(status=404)
    return Response(base64.b64decode(sig.split(",", 1)[1]), mimetype="image/png",
                    headers={"Cache-Control": "private, max-age=3600"})


@bp.route("/disponibilites/<jeton>", methods=["GET", "POST"])
def formulaire(jeton):
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            d = _salarie_du_jeton(cur, jeton)
            if not d:
                return _page('<div class="c t"><h1>Lien invalide</h1><p>Ce lien n\'est pas (ou plus) valable. '
                             'Merci de contacter le service administratif AID\'Aux.</p></div>'), 404
            deja = d["repondu_le"].astimezone().strftime("%d/%m/%Y") if d["repondu_le"] else ""
            bloque = d["bloque_le"] is not None
            equipe = auth.est_connecte() and _acces_ok()
            if bloque and not equipe:
                return _page_bloquee(d["reponse"] or {}), 403 if request.method == "POST" else 200
            if request.method == "GET":
                v = dict(d["reponse"] or {})
                v.setdefault("nom", _nom_famille(d["s_nom"]))
                v.setdefault("prenom", _prenom(d["s_nom"]))
                return _formulaire(v, set(), deja, bloque, equipe)
            f = request.form
            v = {k: str(f.get(k, "")).strip()[:1000] for k in ["nom", "prenom", *JOURS, "feries", "organisation"]}
            v["identiques"] = f.get("identiques") if f.get("identiques") in ("oui", "non") else ""
            v["we"] = f.get("we") if f.get("we") in ("oui", "non") else ""
            v["we_freq"] = f.get("we_freq") if v["we"] == "oui" and f.get("we_freq") in ("tous", "un_sur_deux") else ""
            v["we_parite"] = (f.get("we_parite") if v["we_freq"] == "un_sur_deux"
                              and f.get("we_parite") in ("paire", "impaire") else "")
            v["certifie"] = f.get("certifie") == "1"
            if v["we"] == "non":  # pas de week-end : samedi et dimanche ne sont pas demandés
                v["samedi"] = v["dimanche"] = "Indisponible"
            jours_requis = JOURS if v["we"] == "oui" else JOURS[:5]
            erreurs = {k for k in ["nom", "prenom", *jours_requis, "feries", "identiques"] if not v[k]}
            if not v["we"]:
                erreurs.add("we")
            elif v["we"] == "oui" and not v["we_freq"]:
                erreurs.add("we_freq")
            elif v["we_freq"] == "un_sur_deux" and not v["we_parite"]:
                erreurs.add("we_parite")
            if not v["certifie"]:
                erreurs.add("certifie")
            sig = str(f.get("signature", ""))
            if equipe and f.get("papier") == "1":  # formulaire papier recopié par l'équipe
                v["papier"] = True
                v["papier_le"] = str(f.get("papier_le", ""))[:10]
                try:
                    jour_sig = datetime.date.fromisoformat(v["papier_le"])
                    if not datetime.date(2026, 1, 1) <= jour_sig <= datetime.date.today():
                        raise ValueError
                    v["signe_le"] = jour_sig.strftime("%d/%m/%Y")
                except ValueError:
                    erreurs.add("papier_le")
            elif sig.startswith("data:image/png;base64,") and len(sig) < 400000:
                v["signature"] = sig
                v["signe_le"] = datetime.datetime.now().strftime("%d/%m/%Y à %H:%M")
            else:
                erreurs.add("signature")
            if erreurs:
                return _formulaire(v, erreurs, deja, bloque, equipe)
            premiere = d["repondu_le"] is None
            cur.execute("""UPDATE dossiers_dispos SET reponse=%s, modifie_le=now(),
                           repondu_le=COALESCE(repondu_le, now())
                           WHERE salarie_id=%s AND (bloque_le IS NULL OR %s)""",
                        (Json(v), d["salarie_id"], equipe))
            if not cur.rowcount:  # bloqué pendant l'envoi du formulaire
                return _page_bloquee(d["reponse"] or {}), 403
            _feed(cur, f"Disponibilités {'reçues' if premiere else 'modifiées'} : {d['s_nom']}", "teal")
        conn.commit()
    finally:
        conn.close()
    sig_url = _lien(d["base_url"] or request.url_root, jeton) + "/signature.png"
    _notifier(d["s_nom"], v, premiere, sig_url)  # n'empêche jamais l'enregistrement si le mail échoue
    resume = " ; ".join(f"{j.capitalize()} : {v.get(j, '')}" for j in JOURS)
    _noter_ximi(d["s_nom"],
                f"Formulaire « Mise à jour des disponibilités 2027 » {'complété' if premiere else 'modifié'} "
                f"– {signature_txt(v)} (Aid'Aux Dossiers). {resume}. "
                f"Week-ends : {week_end_txt(v)}. Jours fériés : {v.get('feries', '')}. "
                f"Identiques chaque semaine : {'Oui' if v.get('identiques') == 'oui' else 'Non'}."
                + (f" Organisation : {v['organisation']}." if v.get("organisation") else ""), d.get("envoye_a"))
    return _page('<div class="c done"><div class="big">✅</div><h2>Merci, votre réponse a bien été enregistrée !</h2>'
                 '<p>Vos disponibilités ont été transmises au service administratif AID\'AUX.</p>'
                 f'<p style="margin-top:18px">Besoin de corriger ? <a href="/disponibilites/{escape(jeton)}">Modifier ma réponse</a><br>'
                 '<small style="color:#6B7280">Le lien reçu par mail reste valable.</small></p></div>')
