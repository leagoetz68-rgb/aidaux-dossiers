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
    email = (data or {}).get("email", "")
    return email if auth.email_autorise(email) else None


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
<p>Connectée en tant que <b>{{ email }}</b>. Ce jeton permet à l'extension Chrome
de lire et d'écrire les post-it en votre nom. Ne le partagez pas.</p>
<textarea id="j" readonly>{{ jeton }}</textarea>
<button onclick="navigator.clipboard.writeText(document.getElementById('j').value);this.textContent='Copié ✓'">Copier le jeton</button>
<ol>
 <li>Dans Chrome, clic droit sur l'icône de l'extension « Post-it Ximi AID'Aux » → <b>Options</b>.</li>
 <li>Adresse de l'appli : <b>{{ racine }}</b></li>
 <li>Collez le jeton, puis <b>Enregistrer</b>.</li>
</ol>
<p><a href="/">← Retour à Aid'Aux Dossiers</a></p>
</div></body></html>"""


@bp.route("/postits/jeton")
def page_jeton():
    email = session.get("user_email")
    jeton = _serializer().dumps({"email": email})
    return render_template_string(
        _PAGE_JETON, email=email, jeton=jeton, racine=request.url_root.rstrip("/")
    )
