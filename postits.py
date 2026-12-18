# postits.py — Post-it agence affichés dans le planning Ximi (extension Chrome)
#
# L'extension « Post-it Ximi AID'Aux » ajoute un encadré sous le bloc
# « Contrats » du planning Ximi. Le texte est rattaché à l'intervenant
# sélectionné et stocké ici, dans la même base Neon que le reste de l'appli,
# pour que tout le bureau voie les mêmes post-it.
#
# Sécurité : l'extension ne partage pas la session du navigateur. Chaque
# utilisatrice récupère un jeton personnel sur /postits/jeton (page protégée
# par la connexion habituelle) et le colle une fois dans les options de
# l'extension. Le jeton est signé (POSTITS_SECRET, sinon SECRET_KEY) et
# n'est accepté que tant que l'email figure dans la liste d'accès d'auth.py.

import os
import re
import unicodedata

from flask import Blueprint, current_app, jsonify, render_template_string, request, session
from itsdangerous import BadSignature, URLSafeSerializer

import auth

bp = Blueprint("postits", __name__)

LONGUEUR_MAX = 4000
_SECRET_PAR_DEFAUT = "change-moi-en-prod"


# ───────────────────────── Base de données ─────────────────────────

def init_postits_db():
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ximi_postits (
                    cle        TEXT PRIMARY KEY,
                    nom        TEXT NOT NULL,
                    texte      TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_by TEXT
                )
                """
            )
            # Collègues qui ont un jeton « post-it uniquement » (sans accès à l'appli)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ximi_postits_acces (
                    email      TEXT PRIMARY KEY,
                    ajoute_par TEXT,
                    ajoute_le  TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


def cle_intervenant(nom):
    """« DUPONT  Hélène » -> « dupont helene » (insensible aux accents, casse, espaces)."""
    t = unicodedata.normalize("NFD", str(nom or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", t))


# ───────────────────────── Jetons ─────────────────────────

def _serializer():
    secret = os.environ.get("POSTITS_SECRET") or current_app.secret_key
    if not secret or secret == _SECRET_PAR_DEFAUT:
        raise RuntimeError("Définir POSTITS_SECRET (ou SECRET_KEY) dans Vercel pour activer les post-it.")
    return URLSafeSerializer(secret, salt="postits-ximi")


def _email_du_jeton():
    entete = request.headers.get("Authorization", "")
    if not entete.startswith("Bearer "):
        return None
    try:
        data = _serializer().loads(entete[7:].strip())
    except BadSignature:
        return None
    data = data or {}
    email = (data.get("email") or "").strip().lower()
    if not email:
        return None
    if data.get("postit"):
        # Jeton « post-it uniquement » : valable tant que l'adresse est dans la liste des post-it
        return email if _acces_postit(email) else None
    return email if auth.email_autorise(email) else None


def _acces_postit(email):
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM ximi_postits_acces WHERE email = %s", (email,))
            return cur.fetchone() is not None
    finally:
        conn.close()


def _est_admin():
    return (session.get("user_email") or "").lower() in auth.ADMINS


def _refus():
    return jsonify({"ok": False, "erreur": "Jeton invalide ou accès retiré"}), 401


# ───────────────────────── API utilisée par l'extension ─────────────────────────

@bp.route("/api/postits", methods=["GET"])
def api_lire():
    if not _email_du_jeton():
        return _refus()
    cle = cle_intervenant(request.args.get("intervenant"))
    if not cle:
        return jsonify({"ok": False, "erreur": "Intervenant manquant"}), 400
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT texte, updated_at, updated_by FROM ximi_postits WHERE cle = %s", (cle,)
            )
            row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"ok": True, "texte": "", "maj": None, "par": None})
    return jsonify({"ok": True, "texte": row[0], "maj": row[1].isoformat(), "par": row[2]})


@bp.route("/api/postits", methods=["PUT"])
def api_ecrire():
    email = _email_du_jeton()
    if not email:
        return _refus()
    data = request.get_json(silent=True) or {}
    nom = str(data.get("intervenant") or "").strip()
    cle = cle_intervenant(nom)
    texte = str(data.get("texte") or "")
    if not cle:
        return jsonify({"ok": False, "erreur": "Intervenant manquant"}), 400
    if len(texte) > LONGUEUR_MAX:
        return jsonify({"ok": False, "erreur": f"Post-it limité à {LONGUEUR_MAX} caractères"}), 400
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            if texte.strip():
                cur.execute(
                    """
                    INSERT INTO ximi_postits (cle, nom, texte, updated_at, updated_by)
                    VALUES (%s, %s, %s, now(), %s)
                    ON CONFLICT (cle) DO UPDATE
                       SET nom = EXCLUDED.nom, texte = EXCLUDED.texte,
                           updated_at = now(), updated_by = EXCLUDED.updated_by
                    RETURNING updated_at
                    """,
                    (cle, nom, texte, email),
                )
                maj = cur.fetchone()[0].isoformat()
            else:
                # Post-it vidé = supprimé
                cur.execute("DELETE FROM ximi_postits WHERE cle = %s", (cle,))
                maj = None
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "maj": maj, "par": email if maj else None})


# ───────────────────────── Page « mon jeton » (connexion requise) ─────────────────────────

_PAGE_JETON = """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<title>Post-it Ximi — mon jeton</title>
<style>
 body{font-family:system-ui,sans-serif;background:#f4f6fb;color:#27347f;margin:0;padding:32px}
 .carte{max-width:640px;margin:auto;background:#fff;border-radius:10px;padding:24px;box-shadow:0 2px 10px #0001}
 h1{font-size:20px;margin:0 0 6px} p{line-height:1.5;color:#333}
 textarea{width:100%;height:90px;font-family:monospace;font-size:13px;border:1px solid #00a8a9;border-radius:6px;padding:8px;box-sizing:border-box}
 button{background:#e94b26;color:#fff;border:0;border-radius:6px;padding:10px 16px;font-size:14px;cursor:pointer;margin-top:8px}
 ol{color:#333;line-height:1.6} a{color:#00a8a9}
</style></head><body><div class="carte">
<h1>Post-it Ximi — mon jeton personnel</h1>
<p>Connectée en tant que <b>{{ email }}</b>. Ce jeton permet au post-it du planning Ximi
de lire et d'écrire les notes en votre nom. Ne le partagez pas.</p>
<textarea id="j" readonly>{{ jeton }}</textarea>
<button onclick="navigator.clipboard.writeText(document.getElementById('j').value);this.textContent='Copié ✓'">Copier le jeton</button>
<ol>
 <li>Ouvrez le planning Ximi et choisissez un intervenant.</li>
 <li>Dans l'encadré orange <b>POST-IT AGENCE</b>, cliquez sur <b>Régler mon jeton</b>.</li>
 <li>Collez le jeton (Ctrl+V), puis <b>OK</b>.</li>
</ol>
{% if admin %}<p><a href="/postits/jetons">Créer un jeton pour une collègue sans compte →</a></p>{% endif %}
<p><a href="/">← Retour à Aid'Aux Dossiers</a></p>
</div></body></html>"""


@bp.route("/postits/jeton")
def page_jeton():
    email = session.get("user_email")
    jeton = _serializer().dumps({"email": email})
    return render_template_string(
        _PAGE_JETON, email=email, jeton=jeton, racine=request.url_root.rstrip("/"), admin=_est_admin()
    )


# ───────────────────────── Jetons « post-it uniquement » (administratrices) ─────────────────────────

_PAGE_JETONS = """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<title>Post-it Ximi — jetons des collègues</title>
<style>
 body{font-family:system-ui,sans-serif;background:#f4f6fb;color:#27347f;margin:0;padding:32px}
 .carte{max-width:680px;margin:auto;background:#fff;border-radius:10px;padding:24px;box-shadow:0 2px 10px #0001}
 h1{font-size:20px;margin:0 0 6px} h2{font-size:16px;margin:24px 0 8px} p{line-height:1.5;color:#333}
 input[type=email]{flex:1;border:1px solid #00a8a9;border-radius:6px;padding:9px;font-size:14px}
 textarea{width:100%;height:80px;font-family:monospace;font-size:13px;border:1px solid #00a8a9;border-radius:6px;padding:8px;box-sizing:border-box}
 button{background:#e94b26;color:#fff;border:0;border-radius:6px;padding:9px 14px;font-size:14px;cursor:pointer}
 button.gris{background:#fff;color:#27347f;border:1px solid #c9cfe0}
 .ligne{display:flex;gap:8px;align-items:center;margin:8px 0}
 .ok{background:#e6f7f7;border:1px solid #00a8a9;border-radius:8px;padding:12px;margin:14px 0}
 .err{background:#fdecea;border:1px solid #e94b26;border-radius:8px;padding:10px;margin:14px 0;color:#a33}
 table{width:100%;border-collapse:collapse;font-size:14px} td{padding:8px 4px;border-top:1px solid #eee;color:#333}
 a{color:#00a8a9}
</style></head><body><div class="carte">
<h1>Post-it Ximi — jetons des collègues</h1>
<p>Pour une collègue qui n'a pas de compte Aid'Aux Dossiers. Son jeton lui permet <b>seulement</b>
de lire et d'écrire les post-it dans Ximi : aucun accès à l'appli ni aux dossiers salariés.</p>

{% if erreur %}<div class="err">{{ erreur }}</div>{% endif %}
{% if jeton %}
<div class="ok">
 <b>Jeton de {{ cible }}</b>
 <textarea id="j" readonly>{{ jeton }}</textarea>
 <div class="ligne"><button onclick="navigator.clipboard.writeText(document.getElementById('j').value);this.textContent='Copié ✓'">Copier le jeton</button></div>
 Sur son poste : planning Ximi → <b>Régler mon jeton</b> dans le post-it → Ctrl+V → OK.
</div>
{% endif %}

<form method="POST" class="ligne">
 <input type="hidden" name="action" value="creer">
 <input type="email" name="email" placeholder="prenom.nom@aidaux.fr" required>
 <button type="submit">Générer le jeton</button>
</form>

<h2>Collègues avec un jeton post-it</h2>
{% if acces %}
<table>
{% for a in acces %}
 <tr><td><b>{{ a[0] }}</b><br><small>ajoutée par {{ a[1] or "?" }} le {{ a[2].strftime("%d/%m/%Y") }}</small></td>
 <td style="text-align:right;white-space:nowrap">
  <form method="POST" style="display:inline"><input type="hidden" name="action" value="creer"><input type="hidden" name="email" value="{{ a[0] }}"><button class="gris">Revoir le jeton</button></form>
  <form method="POST" style="display:inline" onsubmit="return confirm('Retirer l\'accès aux post-it de {{ a[0] }} ? Son jeton ne fonctionnera plus.')"><input type="hidden" name="action" value="retirer"><input type="hidden" name="email" value="{{ a[0] }}"><button class="gris">Retirer</button></form>
 </td></tr>
{% endfor %}
</table>
{% else %}<p>Aucune pour l'instant.</p>{% endif %}

<p><a href="/postits/jeton">← Mon propre jeton</a> · <a href="/">Aid'Aux Dossiers</a></p>
</div></body></html>"""


@bp.route("/postits/jetons", methods=["GET", "POST"])
def page_jetons():
    if not _est_admin():
        return render_template_string("<p style='font-family:sans-serif;padding:30px'>Page réservée aux administratrices. <a href='/'>Retour</a></p>"), 403
    jeton = cible = erreur = None
    if request.method == "POST":
        action = request.form.get("action")
        email = (request.form.get("email") or "").strip().lower()
        conn = auth._conn()
        try:
            with conn.cursor() as cur:
                if action == "retirer":
                    cur.execute("DELETE FROM ximi_postits_acces WHERE email = %s", (email,))
                elif not re.fullmatch(r"[a-z0-9._%+-]+@aidaux\.fr", email):
                    erreur = "Indiquez une adresse @aidaux.fr."
                else:
                    cur.execute(
                        """INSERT INTO ximi_postits_acces (email, ajoute_par) VALUES (%s, %s)
                           ON CONFLICT (email) DO NOTHING""",
                        (email, session.get("user_email")),
                    )
                    jeton = _serializer().dumps({"email": email, "postit": True})
                    cible = email
            conn.commit()
        finally:
            conn.close()
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT email, ajoute_par, ajoute_le FROM ximi_postits_acces ORDER BY email")
            acces = cur.fetchall()
    finally:
        conn.close()
    return render_template_string(_PAGE_JETONS, jeton=jeton, cible=cible, erreur=erreur, acces=acces)
