"""Mise à jour des disponibilités des intervenants (campagne 2027).

Remplace le Google Form : chaque salarié reçoit par mail un lien personnel
vers un formulaire hébergé dans Aid'Aux Dossiers (mêmes textes que le Google
Form). Il peut rouvrir le lien pour modifier / corriger ses réponses.

- Côté appli (connecté) : liste des salariés, envoi du lien, relance, réponses,
  export CSV.
- Côté salarié (public, via le jeton du lien) : /disponibilites/<jeton>
- Relances automatiques (Cron du matin) : 3 jours puis 7 jours après l'envoi
  si le salarié n'a pas répondu (2 relances au maximum).
"""
import csv
import datetime
import io
import re
import secrets
from html import escape

from flask import Blueprint, Response, jsonify, request, session
from psycopg2.extras import Json, RealDictCursor

import auth
import relances

bp = Blueprint("dispos", __name__)

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
RELANCES_JOURS = [3, 7]  # jours après le 1er envoi
SUJET = "AID'AUX - Mise à jour de vos disponibilités – 2027"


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


def _mail(s, lien, relance=0):
    prenom = escape(_prenom(s["nom"]))
    intro = ""
    sujet = SUJET
    if relance:
        sujet = ("Rappel : " if relance == 1 else "2e rappel : ") + SUJET
        intro = "<p>Sauf erreur de notre part, nous n'avons pas encore reçu vos disponibilités.</p>"
    html = f"""<div style="font-family:Verdana,Arial,sans-serif;font-size:14px;color:#222">
<p>Bonjour {prenom},</p>{intro}
<p>Dans le cadre de la mise en conformité de nos contrats de travail avec les dispositions de la convention collective applicable, nous procédons à une actualisation des disponibilités de l'ensemble de nos salariés.</p>
<p>Merci de bien vouloir compléter le formulaire ci-dessous. Les disponibilités communiquées serviront de base à l'établissement d'un avenant à votre contrat de travail, que nous souhaitons faire prendre effet au plus tard le <b>1er février 2027</b>.</p>
<p style="margin:22px 0"><a href="{lien}" style="background:#1B2A6B;color:#fff;padding:12px 22px;border-radius:8px;text-decoration:none;font-weight:bold">Renseigner mes disponibilités</a></p>
<p>Ce lien vous est personnel. Vous pourrez le rouvrir pour modifier ou corriger vos réponses.<br>
<small>Si le bouton ne fonctionne pas, copiez ce lien dans votre navigateur : {lien}</small></p>
<p>Bien cordialement,<br>Le service administratif AID'Aux</p></div>"""
    texte = (f"Bonjour {_prenom(s['nom'])},\n\n"
             + ("Sauf erreur de notre part, nous n'avons pas encore reçu vos disponibilités.\n\n" if relance else "")
             + "Merci de renseigner vos disponibilités 2027 via ce lien personnel :\n" + lien
             + "\n\nBien cordialement,\nLe service administratif AID'Aux")
    return sujet, texte, html


def _envoyer(dest, sujet, texte, html):
    if relances._outlook_actif():
        relances._envoyer_outlook(dest, sujet, texte, bcc=relances.COPIE_RH, html=html)
    else:
        relances._envoyer_brevo(dest, sujet, texte, bcc=relances.COPIE_RH, html=html)


def _feed(cur, texte, couleur="teal", auteur=None):
    cur.execute("INSERT INTO dossiers_feed (texte, couleur, auteur) VALUES (%s, %s, %s)",
                (texte[:300], couleur, auteur))


# ---------------------------------------------------------------- côté appli
@bp.route("/api/dispos")
def api_liste():
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """SELECT s.id, s.nom, s.agence, s.email, COALESCE(s.categorie,'terrain') AS categorie,
                          d.jeton, d.envoye_le, d.envoye_a, d.nb_relances, d.relance_le,
                          d.reponse, d.repondu_le, d.modifie_le
                   FROM dossiers_salaries s LEFT JOIN dossiers_dispos d ON d.salarie_id = s.id
                   WHERE s.actif ORDER BY s.nom"""
            )
            lignes = []
            for r in cur.fetchall():
                r = dict(r)
                for k in ("envoye_le", "relance_le", "repondu_le", "modifie_le"):
                    r[k] = _fmt_dt(r[k])
                r["lien"] = _lien(request.url_root, r["jeton"]) if r.get("jeton") else ""
                r.pop("jeton", None)
                lignes.append(r)
    finally:
        conn.close()
    return jsonify({"ok": True, "lignes": lignes, "jours": JOURS})


@bp.route("/api/dispos/envoyer", methods=["POST"])
def api_envoyer():
    body = request.get_json(silent=True) or {}
    ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()][:500]
    if not ids:
        return jsonify({"ok": False, "erreur": "Aucun salarié sélectionné"}), 400
    base = request.url_root
    envoyes, erreurs = [], []
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, nom, email FROM dossiers_salaries WHERE actif AND id = ANY(%s)", (ids,))
            for s in cur.fetchall():
                if not s["email"]:
                    erreurs.append(f"{s['nom']} : pas d'adresse mail")
                    continue
                cur.execute("SELECT jeton, envoye_le, repondu_le FROM dossiers_dispos WHERE salarie_id=%s", (s["id"],))
                d = cur.fetchone()
                jeton = d["jeton"] if d else secrets.token_urlsafe(24)
                relance = 1 if d and d["envoye_le"] and not d["repondu_le"] else 0
                sujet, texte, html = _mail(s, _lien(base, jeton), relance)
                try:
                    _envoyer(s["email"], sujet, texte, html)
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
            if envoyes:
                _feed(cur, f"Lien « Mise à jour des disponibilités » envoyé à {len(envoyes)} salarié(s)",
                      "teal", session.get("user_email"))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "envoyes": envoyes, "erreurs": erreurs})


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


@bp.route("/api/dispos/export.csv")
def api_export():
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""SELECT s.nom AS salarie, s.agence, d.reponse, d.repondu_le, d.modifie_le
                           FROM dossiers_dispos d JOIN dossiers_salaries s ON s.id=d.salarie_id
                           WHERE d.reponse IS NOT NULL ORDER BY s.nom""")
            rows = cur.fetchall()
    finally:
        conn.close()
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["NOM", "PRENOM", "Agence", *[j.capitalize() for j in JOURS], "Jours fériés",
                "Identiques chaque semaine", "Organisation si variable", "Certifié", "Répondu le", "Modifié le"])
    for r in rows:
        p = r["reponse"] or {}
        w.writerow([p.get("nom", ""), p.get("prenom", ""), r["agence"], *[p.get(j, "") for j in JOURS],
                    p.get("feries", ""), "Oui" if p.get("identiques") == "oui" else "Non",
                    p.get("organisation", ""), "Oui" if p.get("certifie") else "",
                    _fmt_dt(r["repondu_le"]), _fmt_dt(r["modifie_le"])])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=disponibilites_2027.csv"})


# ---------------------------------------------------------------- relances auto
def lancer_relances_dispos():
    rapport = []
    conn = auth._conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""SELECT d.*, s.nom, s.email FROM dossiers_dispos d
                           JOIN dossiers_salaries s ON s.id=d.salarie_id
                           WHERE s.actif AND d.envoye_le IS NOT NULL AND d.repondu_le IS NULL
                             AND d.nb_relances < %s""", (len(RELANCES_JOURS),))
            for d in cur.fetchall():
                jours = (datetime.datetime.now(datetime.timezone.utc) - d["envoye_le"]).days
                if jours < RELANCES_JOURS[d["nb_relances"]] or not d["email"] or not d["base_url"]:
                    continue
                n = d["nb_relances"] + 1
                sujet, texte, html = _mail(d, _lien(d["base_url"], d["jeton"]), n)
                try:
                    _envoyer(d["email"], sujet, texte, html)
                except Exception as e:
                    rapport.append(f"{d['nom']} : erreur {e}")
                    continue
                cur.execute("UPDATE dossiers_dispos SET nb_relances=%s, relance_le=now() WHERE salarie_id=%s",
                            (n, d["salarie_id"]))
                _feed(cur, f"{'1re' if n == 1 else '2e'} relance disponibilités envoyée à {d['nom']}", "coral")
                rapport.append(f"{d['nom']} : relance {n}")
        conn.commit()
    finally:
        conn.close()
    return rapport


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

CSS = """*{box-sizing:border-box}body{margin:0;background:#EDEBF8;font-family:Roboto,Arial,sans-serif;color:#202124}
.w{max-width:680px;margin:0 auto;padding:12px 12px 40px}.c{background:#fff;border:1px solid #dadce0;border-radius:8px;padding:22px 24px;margin-top:12px}
.c.t{border-top:10px solid #1B2A6B}.c.err{border-color:#d93025}h1{font-size:28px;font-weight:400;margin:0 0 14px;line-height:1.35}h1 b{font-weight:700}
.c p,.c li{font-size:14.5px;line-height:1.45}.q{font-size:16px;margin:0 0 14px}.req{color:#d93025}
input[type=text],textarea{width:100%;border:none;border-bottom:1px solid #dadce0;font:inherit;font-size:14.5px;padding:8px 0;outline:none;background:none}
input[type=text]:focus,textarea:focus{border-bottom:2px solid #1B2A6B}textarea{resize:vertical;min-height:36px}
label.r{display:flex;gap:12px;align-items:flex-start;margin:10px 0;font-size:14.5px;cursor:pointer}label.r input{flex:none;margin-top:3px;width:18px;height:18px;accent-color:#1B2A6B}
.msg{color:#d93025;font-size:12.5px;margin-top:8px}.st{font-size:20px;margin:0 0 8px}
.bar{display:flex;align-items:center;gap:16px;margin-top:16px}button{background:#1B2A6B;color:#fff;border:none;border-radius:4px;padding:10px 24px;font:inherit;font-weight:500;cursor:pointer}
.ok{border-left:6px solid #13B3B3}.note{font-size:13px;color:#5f6368;margin-top:10px}.small{font-size:12px;color:#5f6368;text-align:center;margin-top:18px}"""


def _page(corps):
    return f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AID'AUX - Mise à jour des disponibilités – 2027</title>
<style>{CSS}</style></head><body><div class="w">{corps}<p class="small">AID'AUX · Aid'Aux Dossiers</p></div></body></html>"""


def _salarie_du_jeton(cur, jeton):
    if not re.fullmatch(r"[A-Za-z0-9_\-]{10,80}", jeton or ""):
        return None
    cur.execute("""SELECT d.*, s.nom AS s_nom FROM dossiers_dispos d
                   JOIN dossiers_salaries s ON s.id=d.salarie_id WHERE d.jeton=%s""", (jeton,))
    return cur.fetchone()


def _formulaire(v, erreurs, deja):
    def champ(cle, question, requis=True, multi=False):
        e = cle in erreurs
        val = escape(str(v.get(cle, "")))
        input_ = (f'<textarea name="{cle}" rows="2" placeholder="Votre réponse">{val}</textarea>' if multi
                  else f'<input type="text" name="{cle}" value="{val}" placeholder="Votre réponse">')
        return (f'<div class="c{" err" if e else ""}"><div class="q">{question}'
                f'{" <span class=req>*</span>" if requis else ""}</div>{input_}'
                f'{"<div class=msg>ⓘ Cette question est obligatoire.</div>" if e else ""}</div>')

    ident = v.get("identiques", "")
    html = [f'<div class="c t"><h1>AID\'AUX -  <b>Mise à jour des disponibilités des salariés – 2027</b></h1>{INTRO}'
            '<hr style="border:none;border-top:1px solid #dadce0;margin:16px -24px 12px">'
            '<div class="req" style="font-size:14px">* Indique une question obligatoire</div></div>']
    if deja:
        html.append(f'<div class="c ok">✅ Vous avez déjà envoyé vos disponibilités le {deja}. '
                    'Vous pouvez les modifier ci-dessous puis cliquer de nouveau sur « Envoyer ».</div>')
    html.append('<form method="post" novalidate>')
    html.append(champ("nom", "NOM"))
    html.append(champ("prenom", "PRENOM"))
    html.append(f'<div class="c"><div class="st">VOS DISPONIBILITES</div>{SECTION}</div>')
    for j in JOURS:
        html.append(champ(j, f"Quelles sont vos disponibilités habituelles le {j} ?"))
    html.append(champ("feries", "Acceptez-vous d’effectuer des interventions les jours fériés, qu’ils tombent en "
                                "semaine (du lundi au vendredi) ou durant le week-end ?", multi=True))
    e = "identiques" in erreurs
    html.append(f'<div class="c{" err" if e else ""}"><div class="q">Vos disponibilités sont-elles identiques chaque semaine ? <span class=req>*</span></div>'
                f'<label class="r"><input type="radio" name="identiques" value="oui"{" checked" if ident == "oui" else ""}>Oui, mes disponibilités sont identiques chaque semaine.</label>'
                f'<label class="r"><input type="radio" name="identiques" value="non"{" checked" if ident == "non" else ""}>Non, mes disponibilités varient selon les semaines.</label>'
                f'{"<div class=msg>ⓘ Cette question est obligatoire.</div>" if e else ""}</div>')
    html.append(champ("organisation", "Si elles varient, merci de nous expliquer selon quelle organisation",
                      requis=False, multi=True))
    e = "certifie" in erreurs
    html.append(f'<div class="c{" err" if e else ""}"><div class="q"><b>Validation des informations</b> <span class=req>*</span></div>'
                f'<label class="r"><input type="radio" name="certifie" value="1"{" checked" if v.get("certifie") else ""}>{CERTIF}</label>'
                f'{"<div class=msg>ⓘ Cette question est obligatoire.</div>" if e else ""}</div>')
    html.append('<div class="bar"><button type="submit">Envoyer</button></div></form>')
    return _page("".join(html))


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
            if request.method == "GET":
                v = dict(d["reponse"] or {})
                v.setdefault("nom", _nom_famille(d["s_nom"]))
                v.setdefault("prenom", _prenom(d["s_nom"]))
                return _formulaire(v, set(), deja)
            f = request.form
            v = {k: str(f.get(k, "")).strip()[:1000] for k in ["nom", "prenom", *JOURS, "feries", "organisation"]}
            v["identiques"] = f.get("identiques") if f.get("identiques") in ("oui", "non") else ""
            v["certifie"] = f.get("certifie") == "1"
            erreurs = {k for k in ["nom", "prenom", *JOURS, "feries", "identiques"] if not v[k]}
            if not v["certifie"]:
                erreurs.add("certifie")
            if erreurs:
                return _formulaire(v, erreurs, deja)
            premiere = d["repondu_le"] is None
            cur.execute("""UPDATE dossiers_dispos SET reponse=%s, modifie_le=now(),
                           repondu_le=COALESCE(repondu_le, now()) WHERE salarie_id=%s""",
                        (Json(v), d["salarie_id"]))
            _feed(cur, f"Disponibilités {'reçues' if premiere else 'modifiées'} : {d['s_nom']}", "teal")
        conn.commit()
    finally:
        conn.close()
    return _page(f'<div class="c t"><h1>AID\'AUX -  <b>Mise à jour des disponibilités des salariés – 2027</b></h1>'
                 '<p>✅ Votre réponse a bien été enregistrée. Merci !</p>'
                 f'<p class="note">Besoin de corriger ? <a href="/disponibilites/{escape(jeton)}">Modifier ma réponse</a> '
                 '(le lien reçu par mail reste valable).</p></div>')
