# Bot de surveillance de stock Fnac -> notification iPhone via ntfy
# Il ne fait AUCUN achat : il t'envoie juste une alerte avec le lien.
# Alerte UNIQUEMENT si l'offre est vendue par Fnac ET au prix max indiqué.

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
        donnees["click"] = url  # toucher la notif ouvre la page Fnac
        donnees["actions"] = [{"action": "view", "label": "Acheter", "url": url}]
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


def verifier_stock(url, vendeur_voulu, prix_max):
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

    # Protection anti-bot de la Fnac (captcha / blocage)
    if r.status_code in (403, 429) or "captcha-delivery" in bas or "geo.captcha" in bas:
        return "bloque", f"bloqué par la Fnac (HTTP {r.status_code})"
    if r.status_code != 200:
        return "erreur", f"HTTP {r.status_code}"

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
            bon_vendeur = vendeur_voulu in o["vendeur"].lower()
            bon_prix = o["prix"] is not None and o["prix"] <= prix_max + 0.001
            en_stock = any(m in o["dispo"] for m in MOTS_EN_STOCK)
            if bon_vendeur and bon_prix and en_stock:
                return "dispo", f"OK : {o['vendeur']} à {o['prix']}€"
        # Si aucune offre n'indique de vendeur, on passe à la méthode texte
        if any(o["vendeur"] for o in offres):
            return "indispo", resume

    # 2) Méthode de secours : le texte visible de la page
    texte = re.sub(r"<[^>]+>", " ", page)
    texte = html_lib.unescape(texte).replace(" ", " ")
    texte = re.sub(r"\s+", " ", texte).lower()
    vendu_par_fnac = re.search(r"vendu (et expédié )?par " + re.escape(vendeur_voulu), texte)
    prix_txt = f"{prix_max:.2f}".replace(".", ",")  # ex. 229,99
    prix_ok = prix_txt in texte or prix_txt.replace(",", " €").replace(" ", "") in texte.replace(" ", "")
    panier = "ajouter au panier" in texte
    if vendu_par_fnac and prix_ok and panier:
        return "dispo", f"OK (texte) : vendu par {vendeur_voulu} à {prix_txt}€"
    return "indispo", (
        f"texte : vendu par {vendeur_voulu}={'oui' if vendu_par_fnac else 'non'}, "
        f"prix {prix_txt}={'oui' if prix_ok else 'non'}, panier={'oui' if panier else 'non'}"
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
    produits = [p for p in config.get("produits", []) if p.get("url", "").startswith("http")]

    if not produits:
        print("Aucun lien Fnac valide dans config.json.")
        if MODE_TEST:
            notifier("Bot UPC : config à compléter", "Ajoute le lien Fnac dans config.json.", priorite=3)
        return

    resume_test = []

    for p in produits:
        nom, url = p.get("nom", "Produit"), p["url"]
        vendeur = str(p.get("vendeur", "fnac")).lower()
        prix_max = float(p.get("prix_max", 229.99))
        print(f"Vérification : {nom} (vendeur '{vendeur}', max {prix_max}€)")
        statut, detail = verifier_stock(url, vendeur, prix_max)
        print(f"  -> {statut} | {detail}")

        precedent = etat.get(url, {"statut": "inconnu", "blocages": 0, "alerte_blocage": False})

        if statut in ("bloque", "erreur"):
            precedent["blocages"] = precedent.get("blocages", 0) + 1
            if precedent["blocages"] >= SEUIL_BLOCAGES and not precedent.get("alerte_blocage"):
                notifier(
                    "Bot UPC bloqué",
                    f"Problème depuis {precedent['blocages']} vérifications pour {nom} ({detail}). "
                    "Les alertes risquent de ne pas marcher.",
                    priorite=3,
                    tags=["warning"],
                )
                precedent["alerte_blocage"] = True
        else:
            # Alerte uniquement quand on passe de "pas dispo" à "dispo"
            if statut == "dispo" and precedent.get("statut") != "dispo":
                notifier(
                    f"EN STOCK : {nom}",
                    f"Vendu par Fnac à {prix_max:.2f}€ ! Touche la notif pour acheter.".replace(".", ",", 1),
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
