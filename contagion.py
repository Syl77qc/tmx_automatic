"""
TMX v2 — Signaux de contagion inter-FNB  [PRD v3.1 — Section 5bis]

Logique : si un FNB émetteur chute d'au moins 2,5 é.-t. à la clôture du jour J, le système
prend position sur le FNB récepteur à l'ouverture de la séance suivante (J+1).

Signaux déployés :
  S1 — XRE → XIN  : achat XIN              | Niveau 1
  S2 — XEG → XFN  : vente à découvert XFN  | Niveau 2
  S3 — XUT → XIN  : achat XIN              | Niveau 1 | érosion 2021-26 à surveiller
  S4 — XUT → XFN  : achat XFN              | Niveau 1 | érosion 2021-26 à surveiller
En veille (ne pas déployer) :
  S5 — XEG → XIU  : vente à découvert XIU  | Niveau 3 | n=14 seulement

Règles (PRD §5bis) :
  - Filtre VIX à la clôture de J : > 25 → aucun signal; 16-25 → taille ÷ 2
  - Taille : 75 % (niveau 1) ou 50 % (niveau 2) de la position de base (capital disponible ÷ 3)
  - Sortie à la clôture de J+1 si la position est profitable après coûts; sinon elle est
    réévaluée à chaque clôture, pendant 3 séances additionnelles au maximum
  - Indépendant des filtres et des limites de concentration du mean reversion

Les scans GitHub arrivent à des heures irrégulières. Tout est donc calculé à partir des
ouvertures et des clôtures officielles de chaque séance : le résultat est le même peu importe
l'heure du scan, et une séance sans scan est rattrapée au scan suivant.

Limites de la simulation : frais d'emprunt de titres (vente à découvert) et dividendes ignorés.

Fichiers :
  contagion_pending.json  : signaux déclenchés en J, en attente de l'ouverture J+1
  contagion_trades.json   : positions de contagion fermées
  positions.json          : positions ouvertes ("positions_contagion") et dernière séance
                            évaluée par signal ("contagion_evalue")

Appelé par scanner.py : cycle_contagion(data, vix, zscore)
"""

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from calendrier_tsx import (
    EASTERN, OUVERTURE, ajouter_seances, derniere_seance_terminee, heure_fermeture,
    maintenant_et, seances_apres,
)
from simulateur import (
    MAX_POSITIONS_TOTAL, calculer_couts_entree, calculer_couts_sortie,
    charger_positions, sauvegarder_positions,
)

VIX_NEUTRE          = 16.0
VIX_RISK_OFF        = 25.0
FENETRE_Z           = 20
SEANCES_MAX         = 4   # J+1, puis 3 séances additionnelles si non profitable
RATTRAPAGE_MAX      = 5   # au-delà, une séance sans données est abandonnée

# ── Définition des signaux (PRD §5bis) ────────────────────────────────────────
# direction : "long" = achat du récepteur | "short" = vente à découvert
# taille_base : fraction de la position de base (niveau 1 → 0.75 | niveau 2 → 0.50)

SIGNAUX_CONTAGION = {
    "S1": {
        "label":            "XRE → XIN",
        "emetteur":         "XRE.TO",
        "emetteur_source":  "actif",        # XRE est actif, z-score dans tous_fnbs
        "recepteur":        "XIN.TO",
        "direction":        "long",
        "seuil_emetteur":   2.5,            # z20 ≤ -2.5 sur l'émetteur
        "taille_base":      0.75,           # Niveau 1
        "niveau":           1,
        "p_permutation":    0.000,
        "stabilite":        "4/4",
        "mecanisme":        "Décalage horaire — structurel",
        "risque_erosion":   "FAIBLE",
        "deploye":          True,
    },
    "S2": {
        "label":            "XEG → XFN",
        "emetteur":         "XEG.TO",
        "emetteur_source":  "contextuel",
        "recepteur":        "XFN.TO",
        "direction":        "short",
        "seuil_emetteur":   2.5,
        "taille_base":      0.50,           # Niveau 2
        "niveau":           2,
        "p_permutation":    None,           # test de permutation non disponible
        "stabilite":        "3/3",
        "mecanisme":        "Crédit mécanique — co-dépendance énergie-banques CA",
        "risque_erosion":   "FAIBLE",
        "deploye":          True,
    },
    "S3": {
        "label":            "XUT → XIN",
        "emetteur":         "XUT.TO",
        "emetteur_source":  "actif",
        "recepteur":        "XIN.TO",
        "direction":        "long",
        "seuil_emetteur":   2.5,
        "taille_base":      0.75,           # Niveau 1
        "niveau":           1,
        "p_permutation":    0.002,
        "stabilite":        "3/4",
        "mecanisme":        "Décalage horaire — érosion 2021-26 à surveiller",
        "risque_erosion":   "MODÉRÉ",
        "deploye":          True,
    },
    "S4": {
        "label":            "XUT → XFN",
        "emetteur":         "XUT.TO",
        "emetteur_source":  "actif",
        "recepteur":        "XFN.TO",
        "direction":        "long",
        "seuil_emetteur":   2.5,
        "taille_base":      0.75,           # Niveau 1
        "niveau":           1,
        "p_permutation":    0.001,
        "stabilite":        "3/4",
        "mecanisme":        "Rotation défensive — érosion 2021-26 à surveiller",
        "risque_erosion":   "MODÉRÉ",
        "deploye":          True,
    },
    "S5": {
        "label":            "XEG → XIU",
        "emetteur":         "XEG.TO",
        "emetteur_source":  "contextuel",
        "recepteur":        "XIU.TO",
        "direction":        "short",
        "seuil_emetteur":   3.0,            # seuil plus élevé — n=14 seulement
        "taille_base":      0.00,           # Niveau 3 — ne pas déployer
        "niveau":           3,
        "p_permutation":    None,
        "stabilite":        "irrégulière",
        "mecanisme":        "Rebalancement indiciel — n=14, trop limité",
        "risque_erosion":   "MODÉRÉ",
        "deploye":          False,          # EN VEILLE — ne pas déployer
    },
}

# Fichiers de persistance
FICHIER_PENDING = Path("contagion_pending.json")
FICHIER_TRADES  = Path("contagion_trades.json")


# ── Persistance ────────────────────────────────────────────────────────────────

def _charger(chemin: Path) -> list[dict]:
    return json.loads(chemin.read_text(encoding="utf-8")) if chemin.exists() else []


def _sauvegarder(chemin: Path, contenu: list[dict]) -> None:
    chemin.write_text(json.dumps(contenu, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def charger_pending() -> list[dict]:
    return _charger(FICHIER_PENDING)


def charger_trades_contagion() -> list[dict]:
    return _charger(FICHIER_TRADES)


# ── Données ────────────────────────────────────────────────────────────────────

def _serie(data: pd.DataFrame, ticker: str, champ: str) -> pd.Series:
    """Série quotidienne (ouverture ou clôture) indexée par date."""
    try:
        serie = data[ticker][champ].dropna()
    except KeyError:
        return pd.Series(dtype=float)
    serie.index = [d.date() for d in serie.index]
    return serie


def _regime(vix: pd.Series, jour: date) -> tuple[str, float] | None:
    """Régime VIX à la clôture du jour (dernière clôture connue si la Bourse américaine est fermée)."""
    connus = vix[[d.date() <= jour for d in vix.index]]
    if connus.empty or (jour - connus.index[-1].date()).days > 5:
        return None
    valeur = float(connus.iloc[-1])
    regime = "risk_on" if valeur < VIX_NEUTRE else ("neutre" if valeur <= VIX_RISK_OFF else "risk_off")
    return regime, round(valeur, 2)


# ── 1. Déclenchement à la clôture de J ────────────────────────────────────────

def evaluer_signaux(data, vix, zscore, portefeuille, pending, seance_max: date) -> list[dict]:
    """Évalue chaque séance terminée non encore évaluée. Retourne les nouveaux signaux."""
    evalue   = portefeuille.setdefault("contagion_evalue", {})
    nouveaux = []

    for sid, cfg in SIGNAUX_CONTAGION.items():
        if not cfg["deploye"]:
            continue
        # Premier passage : on part de la dernière séance terminée, sans rejouer le passé
        depuis  = date.fromisoformat(evalue[sid]) if sid in evalue else seance_max - timedelta(days=1)
        seances = seances_apres(depuis, seance_max)
        if len(seances) > RATTRAPAGE_MAX:
            print(f"   ⚠️  {sid} — {len(seances) - RATTRAPAGE_MAX} séance(s) trop ancienne(s), non évaluée(s)")
            seances = seances[-RATTRAPAGE_MAX:]

        closes = _serie(data, cfg["emetteur"], "Close")
        for jour in seances:
            contexte = _regime(vix, jour)
            if jour not in closes.index or contexte is None:
                print(f"   ⏳ {sid} ({cfg['label']}) — données du {jour} manquantes, reprise au prochain scan")
                break
            evalue[sid] = jour.isoformat()

            z20 = zscore(closes[closes.index <= jour].pct_change().dropna(), FENETRE_Z)
            if z20 is None or z20 > -cfg["seuil_emetteur"]:
                continue
            regime, valeur_vix = contexte
            if regime == "risk_off":
                print(f"   ⏸  {sid} ({cfg['label']}) — z20={z20:+.2f} le {jour}, bloqué (VIX {valeur_vix} > 25)")
                continue

            signal = {
                "signal_id":            f"{sid}_{jour}",
                "sid":                  sid,
                "label":                cfg["label"],
                "emetteur":             cfg["emetteur"],
                "recepteur":            cfg["recepteur"],
                "direction":            cfg["direction"],
                "niveau":               cfg["niveau"],
                "date_declenchement":   jour.isoformat(),
                "date_execution":       ajouter_seances(jour, 1).isoformat(),
                "z20_emetteur":         round(z20, 4),
                "taille_ajustee":       cfg["taille_base"] / (2 if regime == "neutre" else 1),
                "regime_declenchement": regime,
                "vix_declenchement":    valeur_vix,
            }
            pending.append(signal)
            nouveaux.append(signal)
            print(f"   🎯 {sid} DÉCLENCHÉ ({cfg['label']}) — z20={z20:+.2f} le {jour} "
                  f"| {libelle_direction(signal)} à l'ouverture du {signal['date_execution']}")
    return nouveaux


# ── 2. Exécution à l'ouverture de J+1 ─────────────────────────────────────────

def ouvrir_positions(data, portefeuille, pending, maintenant: datetime) -> list[dict]:
    """Ouvre les positions dont le prix d'ouverture J+1 est connu; les autres restent en attente."""
    positions = portefeuille.setdefault("positions_contagion", {})
    ouvertes, restants = [], []

    for signal in pending:
        jour       = date.fromisoformat(signal["date_execution"])
        ouvertures = _serie(data, signal["recepteur"], "Open")
        if maintenant < datetime.combine(jour, OUVERTURE, tzinfo=EASTERN):
            restants.append(signal)
            continue
        if jour not in ouvertures.index:
            if len(seances_apres(jour, maintenant.date())) >= RATTRAPAGE_MAX:
                print(f"   ⚠️  {signal['signal_id']} abandonné — ouverture du {jour} introuvable")
            else:
                restants.append(signal)
            continue

        ouverture = float(ouvertures[jour])
        capital   = portefeuille["capital_disponible"]
        nb_unites = max(1, int(capital / MAX_POSITIONS_TOTAL * signal["taille_ajustee"] / ouverture))
        # Ouvrir une vente à découvert, c'est vendre : on reçoit le prix de vente, coûts déduits
        couts     = calculer_couts_entree if signal["direction"] == "long" else calculer_couts_sortie
        prix      = couts(ouverture, nb_unites)["prix_execution"]
        investi   = round(prix * nb_unites, 2)  # vente à découvert : même montant gardé en garantie
        if investi > capital:
            print(f"   ⚠️  {signal['signal_id']} abandonné — capital insuffisant")
            continue

        position = {
            **signal,
            "id":              f"contagion_{signal['signal_id']}",
            "ticker":          signal["recepteur"],
            "statut":          "ouvert",
            "date_entree":     datetime.combine(jour, OUVERTURE, tzinfo=EASTERN).isoformat(),
            "date_horizon_max": ajouter_seances(jour, SEANCES_MAX - 1).isoformat(),
            "prix_ouverture":  round(ouverture, 4),
            "prix_entree":     prix,
            "nb_unites":       nb_unites,
            "capital_investi": investi,
            "clotures_evaluees": 0,
            "prix_actuel":     round(ouverture, 4),
            "pnl_net_cad":     0.0,
            "pnl_net_pct":     0.0,
        }
        positions[position["id"]] = position
        portefeuille["capital_disponible"] = round(capital - investi, 2)
        ouvertes.append(position)
        print(f"   📥 {signal['sid']} OUVERT — {libelle_direction(signal)} × {nb_unites} @ {prix:.4f} $ ({jour})")

    pending[:] = restants
    return ouvertes


# ── 3. Sortie à la clôture ────────────────────────────────────────────────────

def _pnl_net(position: dict, prix: float) -> tuple[float, float]:
    """P&L net si la position était fermée à ce prix. Retourne (P&L $, prix d'exécution)."""
    long   = position["direction"] == "long"
    couts  = calculer_couts_sortie if long else calculer_couts_entree  # racheter = acheter
    sortie = couts(prix, position["nb_unites"])["prix_execution"]
    ecart  = sortie - position["prix_entree"]
    return round((ecart if long else -ecart) * position["nb_unites"], 2), sortie


def surveiller_positions(data, portefeuille, trades, seance_max: date) -> list[dict]:
    """Ferme à la première clôture profitable, ou à la 4e séance."""
    positions = portefeuille.setdefault("positions_contagion", {})
    fermees   = []

    for cle, pos in list(positions.items()):
        clotures = _serie(data, pos["ticker"], "Close")
        if not clotures.empty:
            pos["prix_actuel"] = round(float(clotures.iloc[-1]), 4)
        entree  = datetime.fromisoformat(pos["date_entree"]).date()
        seances = seances_apres(entree - timedelta(days=1), seance_max)

        for jour in seances[pos["clotures_evaluees"]:]:
            if jour not in clotures.index:
                break  # clôture manquante : reprise au prochain scan
            pos["clotures_evaluees"] += 1
            pnl, prix_sortie = _pnl_net(pos, float(clotures[jour]))
            derniere = pos["clotures_evaluees"] >= SEANCES_MAX
            if pnl <= 0 and not derniere:
                continue

            pos.update({
                "statut":        "fermé",
                "date_sortie":   datetime.combine(jour, heure_fermeture(jour), tzinfo=EASTERN).isoformat(),
                "prix_sortie":   prix_sortie,
                "raison_sortie": "profitable à la clôture" if pnl > 0 else f"{SEANCES_MAX} séances atteintes",
                "pnl_net_cad":   pnl,
                "pnl_net_pct":   round(pnl / pos["capital_investi"] * 100, 4),
                "gagnant":       pnl > 0,
            })
            portefeuille["capital_disponible"] = round(
                portefeuille["capital_disponible"] + pos["capital_investi"] + pnl, 2)
            trades.append(pos)
            fermees.append(pos)
            del positions[cle]
            print(f"   📤 {pos['sid']} FERMÉ — {pos['ticker']} @ {prix_sortie:.4f} $ le {jour} "
                  f"| {pnl:+.2f} $ ({pos['pnl_net_pct']:+.2f} %)")
            break
        if pos["statut"] == "ouvert":
            pos["pnl_net_cad"] = _pnl_net(pos, pos["prix_actuel"])[0]
            pos["pnl_net_pct"] = round(pos["pnl_net_cad"] / pos["capital_investi"] * 100, 4)
    return fermees


# ── Cycle complet ─────────────────────────────────────────────────────────────

def libelle_direction(signal: dict) -> str:
    verbe = "Achat" if signal["direction"] == "long" else "Vente à découvert"
    return f"{verbe} {signal['recepteur'].replace('.TO', '')}"


def cycle_contagion(data: pd.DataFrame, vix: pd.Series, zscore) -> dict:
    """
    Déclenchement → exécution → sortie. Rien n'est enregistré si une étape échoue.
    Retourne les événements du cycle (utilisés par notifier.py et le tableau de bord).
    """
    maintenant   = maintenant_et()
    seance_max   = derniere_seance_terminee(maintenant)
    portefeuille = charger_positions()
    pending      = charger_pending()
    trades       = charger_trades_contagion()

    declenches = evaluer_signaux(data, vix, zscore, portefeuille, pending, seance_max)
    ouvertes   = ouvrir_positions(data, portefeuille, pending, maintenant)
    fermees    = surveiller_positions(data, portefeuille, trades, seance_max)

    sauvegarder_positions(portefeuille)
    _sauvegarder(FICHIER_PENDING, pending)
    _sauvegarder(FICHIER_TRADES, trades)

    n_ouvertes = len(portefeuille["positions_contagion"])
    print(f"   ✅ Séance du {seance_max} évaluée — {len(declenches)} déclenché(s), "
          f"{len(pending)} en attente, {n_ouvertes} ouverte(s), {len(fermees)} fermée(s)")
    return {"declenches": declenches, "ouvertes": [p["id"] for p in ouvertes],
            "fermees": [p["id"] for p in fermees], "n_pending": len(pending), "n_ouvertes": n_ouvertes}


# ── Métriques de performance ───────────────────────────────────────────────────

def calculer_metriques_contagion(trades_contagion: list[dict]) -> dict:
    """
    Calcule les métriques de performance pour les signaux de contagion.
    Aligné avec les métriques PRD §9.1 — suivi par signal et global.
    """
    fermes = trades_contagion
    if not fermes:
        return {"n_trades": 0, "message": "Aucun trade de contagion fermé"}

    pnls      = [t["pnl_net_pct"] for t in fermes]
    gagnants  = [t for t in fermes if t.get("gagnant")]
    hit_rate  = len(gagnants) / len(fermes) * 100
    rend_moy  = sum(pnls) / len(pnls)

    # Par signal
    par_signal: dict[str, dict] = {}
    for sid in SIGNAUX_CONTAGION:
        trades_sid = [t for t in fermes if t.get("sid") == sid]
        if not trades_sid:
            continue
        pnls_sid  = [t["pnl_net_pct"] for t in trades_sid]
        wins_sid  = [t for t in trades_sid if t.get("gagnant")]
        par_signal[sid] = {
            "label":       SIGNAUX_CONTAGION[sid]["label"],
            "n_trades":    len(trades_sid),
            "hit_rate":    round(len(wins_sid) / len(trades_sid) * 100, 1),
            "rend_moy":    round(sum(pnls_sid) / len(pnls_sid), 4),
            "rend_total":  round(sum(pnls_sid), 4),
            "niveau":      SIGNAUX_CONTAGION[sid]["niveau"],
            "alerte_erosion": (
                len(wins_sid) / len(trades_sid) < 0.45 and len(trades_sid) >= 5
            ),
        }

    return {
        "n_trades":         len(fermes),
        "hit_rate_pct":     round(hit_rate, 1),
        "rendement_moy_pct": round(rend_moy, 4),
        "rendement_total_pct": round(sum(pnls), 4),
        "n_gagnants":       len(gagnants),
        "n_perdants":       len(fermes) - len(gagnants),
        "par_signal":       par_signal,
    }
