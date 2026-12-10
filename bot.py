# Bot de surveillance de stock -> notification iPhone via ntfy
# Il ne fait AUCUN achat : il t'envoie juste une alerte avec le lien.
#
# Deux types de surveillance (réglés dans config.json) :
#  - PRODUIT : alerte quand le produit passe en stock
#      options : "vendeur" (ex. "fnac", vide = n'importe lequel)
#                "prix_max" (ex. 229.99, absent = n'importe quel prix)
#  - MOT-CLÉ : alerte quand un mot apparaît sur une page (ex. "tirage au sort")
#      option : "mot_cle"

import html as html_lib
import json
import os
import random
import re
import sys

import requests

FICHIER_CONFIG = "config.json"
FICHIER_ETAT = "state.json"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
MODE_TEST = os.environ.get("MODE_TEST") == "1"
SEUIL_BLOCAGES = 3  # nombre d'échecs d'affilée avant de te prévenir

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
]

MOTS_EN_STOCK = ("InStock", "LimitedAvailability", "PreOrder", "OnlineOnly")
# Signes d'une VRAIE page de blocage (pas les scripts normaux présents partout)
SIGNES_BLOCAGE = ("captcha-delivery", "geo.captcha", "<title>just a moment", "cf-chl-",
                  "attention required! | cloudflare", "px-captcha")
DOSSIER_DEBUG = "debug"


def sauver_debug(nom, page):
    """En mode test, enregistre la page reçue dans le dépôt pour pouvoir l'analyser."""
    import subprocess
    os.makedirs(DOSSIER_DEBUG, exist_ok=True)
    fichier = os.path.join(DOSSIER_DEBUG, re.sub(r"[^a-z0-9]+", "-", nom.lower()).strip("-") + ".html")
    with open(fichier, "w", encoding="utf-8") as f:
        f.write(page)
    subprocess.run(["git", "add", fichier], check=False)


def notifier(titre, message, url=None, priorite=5, tags=None):
    """Envoie une notification push sur l'iPhone via ntfy."""
    if not NTFY_TOPIC:
        print("ERREUR : le secret NTFY_TOPIC n'est pas configuré.")
        sys.exit(1)
    donnees = {
        "topic": NTFY_TOPIC,
        "title": titre,
        "message": message,
        "priority": priorite,  # 5 = urgent (ça sonne fort)
        "tags": tags or [],
    }
    if url:
        donnees["click"] = url  # toucher la notif ouvre la page
        donnees["actions"] = [{"action": "view", "label": "Ouvrir", "url": url}]
    try:
        requests.post("https://ntfy.sh/", json=donnees, timeout=15)
        print(f"Notification envoyée : {titre}")
    except requests.RequestException as e:
        print(f"Impossible d'envoyer la notification : {e}")


def en_prix(valeur):
    """Convertit '229,99' / '229.99' / 229.99 en nombre, sinon None."""
    if valeur is None:
        return None
    try:
        return float(str(valeur).replace(" ", "").replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def nom_vendeur(offre):
    vendeur = offre.get("seller") or offre.get("offeredBy") or {}
    if isinstance(vendeur, list):
        vendeur = vendeur[0] if vendeur else {}
    if isinstance(vendeur, dict):
        return str(vendeur.get("name", ""))
    return str(vendeur)


def trouver_offres(objet, resultat):
    """Parcourt le JSON-LD et récupère toutes les offres (prix, dispo, vendeur)."""
    if isinstance(objet, list):
        for x in objet:
            trouver_offres(x, resultat)
    elif isinstance(objet, dict):
        types = objet.get("@type", "")
        types = types if isinstance(types, list) else [types]
        if "Offer" in types or ("price" in objet and "availability" in objet):
            resultat.append({
                "prix": en_prix(objet.get("price") or objet.get("lowPrice")),
                "dispo": str(objet.get("availability", "")),
                "vendeur": nom_vendeur(objet),
            })
        for v in objet.values():
            if isinstance(v, (dict, list)):
                trouver_offres(v, resultat)


def texte_visible(page):
    page = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
    texte = re.sub(r"<[^>]+>", " ", page)
    texte = html_lib.unescape(texte).replace(" ", " ")
    return re.sub(r"\s+", " ", texte).lower()


def verifier(url, vendeur_voulu, prix_max, mot_cle, nom="page"):
    """Retourne (statut, detail). statut = 'dispo', 'indispo', 'bloque' ou 'erreur'."""
    entetes = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.5",
        "Cache-Control": "no-cache",
    }
    try:
        r = requests.get(url, headers=entetes, timeout=20)
    except requests.RequestException as e:
        return "erreur", f"erreur réseau : {e}"

    page = r.text
    bas = page.lower()
    if MODE_TEST:
        sauver_debug(nom, page)

    # Protection anti-bot du site (captcha / blocage)
    signe = next((s for s in SIGNES_BLOCAGE if s in bas), None)
    if r.status_code in (403, 429, 503) or signe:
        return "bloque", f"bloqué par le site (HTTP {r.status_code}{', ' + signe if signe else ''})"
    if r.status_code != 200:
        return "erreur", f"HTTP {r.status_code}"

    texte = texte_visible(page)

    # --- Mode MOT-CLÉ ---
    if mot_cle:
        trouve = mot_cle.lower() in texte
        return ("dispo" if trouve else "indispo"), f"mot-clé « {mot_cle} » {'trouvé' if trouve else 'absent'}"

    # --- Mode PRODUIT ---
    # 1) Méthode fiable : les données structurées de la page (JSON-LD)
    offres = []
    for bloc in re.findall(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', page, re.S | re.I
    ):
        try:
            trouver_offres(json.loads(bloc.strip()), offres)
        except json.JSONDecodeError:
            continue

    if offres:
        resume = "; ".join(
            f"{o['vendeur'] or 'vendeur ?'} {o['prix'] if o['prix'] is not None else '?'}€ "
            f"{o['dispo'].split('/')[-1] or '?'}"
            for o in offres
        )
        for o in offres:
            bon_vendeur = (not vendeur_voulu) or vendeur_voulu in o["vendeur"].lower()
            bon_prix = prix_max is None or (o["prix"] is not None and o["prix"] <= prix_max + 0.001)
            en_stock = any(m in o["dispo"] for m in MOTS_EN_STOCK)
            if bon_vendeur and bon_prix and en_stock:
                return "dispo", f"en stock : {o['vendeur'] or 'magasin'} à {o['prix']}€"
        # Si on cherche un vendeur précis mais qu'aucune offre n'indique de vendeur,
        # on passe à la méthode texte. Sinon le JSON-LD fait foi.
        if not vendeur_voulu or any(o["vendeur"] for o in offres):
            return "indispo", resume

    # 2) Méthode de secours : le texte visible de la page
    vendeur_ok = (not vendeur_voulu) or bool(
        re.search(r"vendu (et expédié )?par " + re.escape(vendeur_voulu), texte)
    )
    if prix_max is None:
        prix_ok, prix_txt = True, "tout prix"
    else:
        # On prend le premier prix affiché sur la page (en général celui du produit)
        prix_trouves = [en_prix(x) for x in re.findall(r"(\d{1,4}(?:[.,]\d{2}))\s?€", texte)]
        prix_trouves = [x for x in prix_trouves if x and x > 0]
        premier = prix_trouves[0] if prix_trouves else None
        prix_ok = premier is not None and premier <= prix_max + 0.001
        prix_txt = f"{premier}€" if premier is not None else "prix introuvable"
    panier = "ajouter au panier" in texte
    indispo_txt = any(m in texte for m in ("rupture de stock", "produit indisponible", "épuisé"))
    if vendeur_ok and prix_ok and panier and not indispo_txt:
        return "dispo", f"en stock (texte) : {prix_txt}"
    return "indispo", (
        f"texte : vendeur={'oui' if vendeur_ok else 'non'}, prix={'oui' if prix_ok else 'non'}, "
        f"panier={'oui' if panier else 'non'}, rupture={'oui' if indispo_txt else 'non'}"
    )


def charger(fichier, defaut):
    try:
        with open(fichier, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return defaut


def main():
    config = charger(FICHIER_CONFIG, {"produits": []})
    etat = charger(FICHIER_ETAT, {})
    produits = [p for p in config.get("produits", []) if str(p.get("url", "")).startswith("http")]

    if not produits:
        print("Aucun lien valide dans config.json.")
        if MODE_TEST:
            notifier("Bot UPC : config à compléter", "Ajoute au moins un lien dans config.json.", priorite=3)
        return

    resume_test = []

    for p in produits:
        nom, url = p.get("nom", "Produit"), p["url"]
        vendeur = str(p.get("vendeur") or "").lower().strip()
        prix_max = p.get("prix_max")
        prix_max = float(prix_max) if prix_max not in (None, "") else None
        mot_cle = str(p.get("mot_cle") or "").strip()

        print(f"Vérification : {nom}")
        statut, detail = verifier(url, vendeur, prix_max, mot_cle, nom)
        print(f"  -> {statut} | {detail}")

        precedent = etat.get(url, {"statut": "inconnu", "blocages": 0, "alerte_blocage": False})

        if statut in ("bloque", "erreur"):
            precedent["blocages"] = precedent.get("blocages", 0) + 1
            if precedent["blocages"] >= SEUIL_BLOCAGES and not precedent.get("alerte_blocage"):
                notifier(
                    f"Bot bloqué : {nom}",
                    f"Problème depuis {precedent['blocages']} vérifications ({detail}). "
                    "Les alertes pour ce lien risquent de ne pas marcher.",
                    priorite=3,
                    tags=["warning"],
                )
                precedent["alerte_blocage"] = True
        else:
            # Alerte uniquement au passage "pas dispo" -> "dispo"
            if statut == "dispo" and precedent.get("statut") != "dispo":
                titre = f"ALERTE : {nom}" if mot_cle else f"EN STOCK : {nom}"
                notifier(
                    titre,
                    f"{detail}. Touche la notif pour ouvrir la page.",
                    url=url,
                    priorite=5,
                    tags=["rotating_light", "shopping_cart"],
                )
            precedent["statut"] = statut
            precedent["blocages"] = 0
            precedent["alerte_blocage"] = False

        etat[url] = precedent
        resume_test.append(f"{nom} : {statut} ({detail})")

    with open(FICHIER_ETAT, "w", encoding="utf-8") as f:
        json.dump(etat, f, ensure_ascii=False, indent=2)

    if MODE_TEST:
        notifier(
            "Test du bot UPC",
            "Les notifications marchent.\n" + "\n".join(resume_test),
            priorite=5,
            tags=["white_check_mark"],
        )


if __name__ == "__main__":
    main()
