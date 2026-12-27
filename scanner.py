"""
TMX v2 — Scanner de signaux z-scores  [PRD v3.0]
Calcul des z-scores 20j et 60j sur 12 FNBs (7 actifs + 5 contextuels)

Source de données : yfinance (source unique permanente)
                   Questrade abandonné définitivement (Cloudflare + termes API)

Univers actif (7 FNBs) : XIU, XFN, XUT, XRE, XIN, XHC, XST
Univers contextuel (5 FNBs) : XEG, ZAG, XGD, XIT, XMA
  → z-scores calculés mais aucun signal mean reversion généré
  → chocs ≥ 2,5 é.-t. transmis au module de contagion (contagion.py)

Secrets GitHub requis :
  GH_PAT : Personal Access Token GitHub (scope: repo) — pour les mises à jour du dashboard
"""

import json
import argparse
import warnings
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf

from calendrier_tsx import (
    DATES_BDC_RPM, DATES_BDC_SANS_RPM, aujourd_hui_et, avertir_si_calendrier_perime,
    derniere_seance_terminee, maintenant_et, seance_ouverte,
)

warnings.filterwarnings("ignore", category=FutureWarning)

# Rediriger le cache yfinance (peewee/SQLite) vers /tmp — garanti accessible sur GitHub Actions
# yfinance 1.3.0 ne supporte pas None comme valeur (TypeError) — /tmp est éphémère = comportement voulu
yf.set_tz_cache_location("/tmp/yfinance_cache")

EASTERN = ZoneInfo("America/Toronto")

# ── Univers de trading actif — signaux mean reversion validés (Wilcoxon, 25 ans) ──
# Horizons horizon_j corrigés PRD v3.0 (Wilcoxon) vs v2.2 :
#   XIU : 10 → 20  |  XFN : 15 → 20  |  XUT : 10 → 20 (marginal)
#   XRE : 25 → 20  |  XHC : 15 → 10  |  XST : 10 → 15  |  XIN : 10 ✓ confirmé
# Profils : "rapide" (≤15j) / "moyen" (20j) — profil "lent" retiré (aucun FNB lent actif)
# Blocs : "marche_large" {XIU, XFN, XIN} | "taux" {XRE, XUT} — bloc "metaux" retiré
UNIVERSE_ACTIF = {
    "XIU.TO": {"profil": "moyen",  "seuil_min": 2.0, "horizon_j": 20, "bloc": "marche_large"},
    "XFN.TO": {"profil": "moyen",  "seuil_min": 2.0, "horizon_j": 20, "bloc": "marche_large"},
    "XUT.TO": {"profil": "moyen",  "seuil_min": 2.0, "horizon_j": 20, "bloc": "taux"},
    "XRE.TO": {"profil": "moyen",  "seuil_min": 2.0, "horizon_j": 20, "bloc": "taux"},
    "XIN.TO": {"profil": "rapide", "seuil_min": 2.0, "horizon_j": 10, "bloc": "marche_large"},
    "XHC.TO": {"profil": "rapide", "seuil_min": 2.0, "horizon_j": 10, "bloc": None},
    "XST.TO": {"profil": "rapide", "seuil_min": 2.0, "horizon_j": 15, "bloc": None},
}

# ── Univers contextuel — z-scores calculés, aucun signal mean reversion ──────────
# Ces FNBs n'ont pas de signal Wilcoxon validé (ou sont fondamentalement biaisés).
# Leurs chocs ≥ 2,5 é.-t. alimentent les signaux de contagion (contagion.py).
#   XEG : émetteur contagion vers XFN (S2, vente à découvert) et XIU (S5, en veille)
#   XRE_ctx → non : XRE est actif; XUT : émetteur contagion vers XIN (S3) et XFN (S4)
#   XIT : 87 % baisses fondamentales (Shopify) — pas de rebond systématique
#   XGD, XMA : aucun signal Wilcoxon validé
#   ZAG : baromètre taux — aucun signal mean reversion validé
UNIVERSE_CONTEXTUEL = {
    "XEG.TO": {"profil": None, "seuil_min": None, "horizon_j": None, "bloc": None},
    "ZAG.TO": {"profil": None, "seuil_min": None, "horizon_j": None, "bloc": "taux"},
    "XGD.TO": {"profil": None, "seuil_min": None, "horizon_j": None, "bloc": "metaux"},
    "XIT.TO": {"profil": None, "seuil_min": None, "horizon_j": None, "bloc": None},
    "XMA.TO": {"profil": None, "seuil_min": None, "horizon_j": None, "bloc": "metaux"},
}

# ── UNIVERSE — fusion pour compatibilité (iteration, téléchargement, dashboard) ─
UNIVERSE = {**UNIVERSE_ACTIF, **UNIVERSE_CONTEXTUEL}

VIX_RISK_ON            = 16.0
VIX_RISK_OFF           = 25.0
WINDOW_COURT           = 20
WINDOW_MOYEN           = 60
Z60_SEUIL_CONFIRMATION = -1.5
JOURS_HISTORIQUE       = 100

# ── Téléchargement des données ─────────────────────────────────────────────────

def verifier_fraicheur(data: pd.DataFrame, tickers: list[str]) -> dict:
    """
    Garde de fraîcheur PRD v3.0 — vérifie que les données yfinance sont à jour.
    Retourne un dict avec le statut global et le détail par FNB.

    Deux notions distinctes, évaluées en heure de l'Est avec le calendrier du TSX :
      - "perime"      : il manque la clôture de la dernière séance terminée → alerte.
                        Soirs, fins de semaine et jours fériés ne déclenchent plus de fausse alerte.
      - "prix_du_jour": la dernière donnée date d'aujourd'hui. Exigé par le simulateur
                        pour transiger (voir simulateur.py).
    """
    maintenant  = maintenant_et()
    aujourd_hui = maintenant.date()
    attendue    = derniere_seance_terminee(maintenant)

    details: dict[str, dict] = {}
    fnbs_perimes: list[str]  = []

    for ticker in tickers:
        closes = extraire_closes(data, ticker)
        if closes.empty:
            details[ticker] = {"statut": "ERREUR", "derniere_date": None,
                               "perime": True, "prix_du_jour": False}
            fnbs_perimes.append(ticker)
            continue
        derniere_date = closes.index[-1].date()
        perime        = derniere_date < attendue
        details[ticker] = {
            "statut":        "PÉRIMÉ" if perime else "OK",
            "derniere_date": derniere_date.isoformat(),
            "perime":        perime,
            "prix_du_jour":  derniere_date == aujourd_hui,
        }
        if perime:
            fnbs_perimes.append(ticker)

    return {
        "alerte":           len(fnbs_perimes) > 0,
        "fnbs_perimes":     fnbs_perimes,
        "n_perimes":        len(fnbs_perimes),
        "aujourd_hui":      aujourd_hui.isoformat(),
        "seance_attendue":  attendue.isoformat(),
        "marche_clos_aujourd_hui": attendue == aujourd_hui,
        "details":          details,
    }


def _telecharger(tickers: list[str], debut: date, fin: date) -> pd.DataFrame:
    return yf.download(
        tickers=tickers,
        start=debut.strftime("%Y-%m-%d"),
        end=(fin + timedelta(days=1)).strftime("%Y-%m-%d"),  # +1j : end exclusif dans yfinance — inclut les données d'aujourd'hui
        interval="1d",
        group_by="ticker",
        auto_adjust=True,
        progress=False,
    )


def telecharger_historique(tickers: list[str], jours: int = JOURS_HISTORIQUE) -> pd.DataFrame:
    """
    Télécharge l'historique de prix via yfinance (source unique permanente — PRD v3.0).
    Questrade abandonné définitivement (Cloudflare + termes API).
    La garde de fraîcheur est vérifiée après le téléchargement — voir verifier_fraicheur().
    """
    print(f"\n📥 Téléchargement des données ({jours} jours) via yfinance...")
    fin   = aujourd_hui_et()
    debut = fin - timedelta(days=jours)
    data  = _telecharger(tickers, debut, fin)

    # yfinance échoue parfois sur un seul FNB : une deuxième tentative pour les manquants
    manquants = [t for t in tickers if extraire_closes(data, t).empty]
    if manquants:
        print(f"   🔁 Nouvelle tentative pour : {', '.join(manquants)}")
        try:
            reprise = _telecharger(manquants, debut, fin)
            recus   = [t for t in manquants if not extraire_closes(reprise, t).empty]
            if recus:
                data = data.drop(columns=recus, level=0, errors="ignore")
                data = pd.concat([data, reprise[recus]], axis=1).sort_index()
        except Exception as e:
            print(f"   ⚠️  Deuxième tentative échouée : {e}")

    data    = data.dropna(how="all")
    n_jours = len(data)
    print(f"   ✅ {n_jours} jours de bourse récupérés ({debut} → {fin})")
    if n_jours < WINDOW_MOYEN:
        print(f"   ⚠️  {n_jours} jours < {WINDOW_MOYEN} requis pour z-score 60j — résultats partiels")
    return data


def telecharger_vix() -> float | None:
    try:
        vix = yf.Ticker("^VIX")
        hist = vix.history(period="2d", interval="1d")
        if not hist.empty:
            return float(hist["Close"].iloc[-1])
    except Exception as e:
        print(f"   ⚠️  Impossible de récupérer le VIX : {e}")
    return None


def telecharger_vix_quotidien() -> pd.Series:
    """Clôtures quotidiennes du VIX (1 mois) — régime du jour du choc pour la contagion."""
    return yf.Ticker("^VIX").history(period="1mo", interval="1d")["Close"].dropna()


def telecharger_intraday(ticker: str, interval: str = "5m") -> pd.DataFrame:
    try:
        t = yf.Ticker(ticker)
        return t.history(period="1d", interval=interval)
    except Exception:
        return pd.DataFrame()


# ── Calculs z-scores ───────────────────────────────────────────────────────────

def extraire_closes(data: pd.DataFrame, ticker: str) -> pd.Series:
    try:
        return data[ticker]["Close"].dropna()
    except KeyError:
        return pd.Series(dtype=float)


def calculer_rendements(closes: pd.Series) -> pd.Series:
    return closes.pct_change().dropna()


def calculer_zscore(rendements: pd.Series, fenetre: int) -> float | None:
    if len(rendements) < fenetre + 1:
        return None
    rendement_jour = rendements.iloc[-1]
    historique     = rendements.iloc[-(fenetre + 1):-1]
    moyenne        = historique.mean()
    ecart_type     = historique.std(ddof=1)
    if ecart_type == 0 or np.isnan(ecart_type):
        return None
    return float((rendement_jour - moyenne) / ecart_type)


def calculer_sma50(closes: pd.Series) -> dict:
    if len(closes) < 50:
        return {"sma50": None, "dessus_sma50": None}
    sma50       = float(closes.iloc[-50:].mean())
    prix_actuel = float(closes.iloc[-1])
    return {
        "sma50":        round(sma50, 4),
        "prix_actuel":  round(prix_actuel, 4),
        "dessus_sma50": prix_actuel >= sma50,
    }


def calculer_momentum_intraday(ticker: str) -> dict:
    data_5m = telecharger_intraday(ticker)
    if data_5m.empty or len(data_5m) < 2:
        return {"momentum_intraday_pct": None, "velocite_1h_pct": None, "source": "indisponible"}
    prix_ouverture = float(data_5m["Open"].iloc[0])
    prix_actuel    = float(data_5m["Close"].iloc[-1])
    momentum       = (prix_actuel - prix_ouverture) / prix_ouverture * 100
    n_bougies_1h   = min(12, len(data_5m))
    prix_1h_avant  = float(data_5m["Close"].iloc[-n_bougies_1h])
    velocite       = (prix_actuel - prix_1h_avant) / prix_1h_avant * 100
    return {
        "momentum_intraday_pct": round(momentum, 4),
        "velocite_1h_pct":       round(velocite, 4),
        "source":                "yfinance_5m",
    }


# ── Régime de marché ───────────────────────────────────────────────────────────

def determiner_regime_vix(vix: float | None) -> dict:
    if vix is None:
        return {"vix": None, "regime": "inconnu", "description": "VIX indisponible", "tag": "regime:inconnu"}
    if vix < VIX_RISK_ON:
        return {"vix": round(vix,2), "regime": "risk_on",
                "description": f"VIX {vix:.1f} < {VIX_RISK_ON} — opération normale",
                "tag": "regime:VIX_risk_on"}
    elif vix <= VIX_RISK_OFF:
        return {"vix": round(vix,2), "regime": "neutre",
                "description": f"VIX {vix:.1f} entre {VIX_RISK_ON}-{VIX_RISK_OFF} — tailles réduites",
                "tag": "regime:VIX_neutre"}
    else:
        return {"vix": round(vix,2), "regime": "risk_off",
                "description": f"VIX {vix:.1f} > {VIX_RISK_OFF} — pause ou signaux extrêmes seulement",
                "tag": "regime:VIX_risk_off"}


# ── Filtre D ───────────────────────────────────────────────────────────────────

def determiner_filtre_D(data: pd.DataFrame) -> dict:
    closes_xiu = extraire_closes(data, "XIU.TO")
    if len(closes_xiu) < 2:
        return {"xiu_rendement_pct": None, "contexte": "indisponible", "ajustement": "aucun"}
    rendement_xiu = float((closes_xiu.iloc[-1] - closes_xiu.iloc[-2]) / closes_xiu.iloc[-2] * 100)
    if rendement_xiu >= 0:
        return {"xiu_rendement_pct": round(rendement_xiu,4),
                "contexte": "XIU_stable_ou_positif", "ajustement": "seuil+0.5_taille÷1.5"}
    elif rendement_xiu < -0.5:
        return {"xiu_rendement_pct": round(rendement_xiu,4),
                "contexte": "XIU_en_baisse_systémique", "ajustement": "règles_normales"}
    else:
        return {"xiu_rendement_pct": round(rendement_xiu,4),
                "contexte": "zone_grise", "ajustement": "log_observation"}


# ── Cluster ────────────────────────────────────────────────────────────────────

def compter_cluster(signaux: list[dict]) -> dict:
    n = len(signaux)
    if n <= 3:
        return {"n_signaux": n, "action": "normal", "tag": "cluster:1_3"}
    elif n <= 6:
        return {"n_signaux": n, "action": "reduire_taille_50pct_et_seuil_2.5", "tag": "cluster:4_6"}
    else:
        return {"n_signaux": n, "action": "bloquer", "tag": "cluster:7+"}


# ── Calendrier BdC ─────────────────────────────────────────────────────────────

# Les dates sont dans calendrier_tsx.py (à mettre à jour chaque année)

def verifier_jour_bdc() -> dict:
    aujourd_hui = aujourd_hui_et().isoformat()
    if aujourd_hui in DATES_BDC_RPM:
        return {"est_jour_bdc": True, "type_bdc": "RPM", "tag": "boc:RPM",
                "regle": "Attendre 10h00 HE. Seuil +0.5 é.-t. pour XRE, XUT, XFN, ZAG."}
    elif aujourd_hui in DATES_BDC_SANS_RPM:
        return {"est_jour_bdc": True, "type_bdc": "sans_RPM", "tag": "boc:sans_RPM",
                "regle": "Règles normales — ZAG tend à être positif ces jours."}
    else:
        return {"est_jour_bdc": False, "type_bdc": None, "tag": "boc:non_BdC", "regle": None}


# ── Taille de position ─────────────────────────────────────────────────────────

def calculer_multiplicateur_taille(
    ticker: str, z20: float, z60: float | None,
    regime: str, filtre_D: dict, dessus_sma50: bool | None, cluster_action: str,
) -> dict:
    cfg    = UNIVERSE[ticker]
    profil = cfg["profil"]
    # Profil "lent" retiré en v3.0 — aucun FNB actif n'a ce profil
    # Les FNBs contextuels ne doivent jamais atteindre ce calcul
    base   = {"rapide": 1.00, "moyen": 0.75}[profil]
    az20   = abs(z20)
    if az20 >= 3.0:
        mult_signal, bucket_z20 = 2.0, "z20:≥3.0"
    elif az20 >= 2.5:
        mult_signal, bucket_z20 = 1.5, "z20:2.5-2.99"
    else:
        mult_signal, bucket_z20 = 1.0, "z20:2.0-2.49"
    taille      = base * mult_signal
    ajustements = []
    if regime == "neutre":
        taille /= 2; ajustements.append("régime_neutre÷2")
    if dessus_sma50 is False:
        taille /= 2; ajustements.append("sous_SMA50÷2")
    if z60 is not None and z60 > Z60_SEUIL_CONFIRMATION:
        taille /= 1.5; ajustements.append("z60_faible÷1.5")
    if filtre_D.get("ajustement") == "seuil+0.5_taille÷1.5":
        taille /= 1.5; ajustements.append("filtreD_XIU_stable÷1.5")
    if cluster_action == "reduire_taille_50pct_et_seuil_2.5":
        taille /= 2; ajustements.append("cluster_4_6÷2")
    tag_z60 = ("z60:N/A" if z60 is None
               else ("z60:confirmé" if z60 <= Z60_SEUIL_CONFIRMATION else "z60:faible"))
    return {"taille_finale": round(taille,4), "base_profil": base,
            "mult_signal": mult_signal, "ajustements": ajustements,
            "bucket_z20": bucket_z20, "tag_z60": tag_z60}


# ── Analyse FNB ────────────────────────────────────────────────────────────────

def analyser_fnb(ticker, data, regime_info, filtre_D, jour_bdc, mode):
    cfg    = UNIVERSE[ticker]
    est_contextuel = ticker in UNIVERSE_CONTEXTUEL
    closes = extraire_closes(data, ticker)
    if closes.empty or len(closes) < WINDOW_COURT + 1:
        return {"ticker": ticker, "erreur": f"Données insuffisantes ({len(closes)} jours)",
                "signal": False, "role": "contextuel" if est_contextuel else "actif"}
    rendements     = calculer_rendements(closes)
    z20            = calculer_zscore(rendements, WINDOW_COURT)
    z60            = calculer_zscore(rendements, WINDOW_MOYEN)
    sma_info       = calculer_sma50(closes)
    rendement_jour = float(rendements.iloc[-1]) if len(rendements) > 0 else None

    # ── FNB contextuel : z-scores calculés, signal mean reversion toujours False ──
    if est_contextuel:
        choc_contagion = z20 is not None and z20 <= -2.5
        return {
            "ticker":            ticker,
            "role":              "contextuel",
            "profil":            None,
            "seuil_min_base":    None,
            "seuil_effectif":    None,
            "horizon_j":         None,
            "bloc":              cfg["bloc"],
            "prix_cloture":      float(closes.iloc[-1]),
            "rendement_jour_pct": round(rendement_jour * 100, 4) if rendement_jour else None,
            "z20":               round(z20, 4) if z20 is not None else None,
            "z60":               round(z60, 4) if z60 is not None else None,
            "sma50":             sma_info.get("sma50"),
            "dessus_sma50":      sma_info.get("dessus_sma50"),
            "signal":            False,
            "choc_contagion":    choc_contagion,  # indicatif — contagion.py évalue lui-même les clôtures
            "tags":              [f"role:contextuel", f"bloc:{cfg['bloc'] or 'autre'}",
                                  "choc_contagion:oui" if choc_contagion else "choc_contagion:non"],
        }
    if closes.empty or len(closes) < WINDOW_COURT + 1:
        return {"ticker": ticker, "erreur": f"Données insuffisantes ({len(closes)} jours)", "signal": False}
    rendements     = calculer_rendements(closes)
    z20            = calculer_zscore(rendements, WINDOW_COURT)
    z60            = calculer_zscore(rendements, WINDOW_MOYEN)
    sma_info       = calculer_sma50(closes)
    rendement_jour = float(rendements.iloc[-1]) if len(rendements) > 0 else None
    seuil_effectif = cfg["seuil_min"]
    fnbs_taux      = {"XRE.TO", "XUT.TO", "XFN.TO"}  # ZAG retiré (contextuel en v3.0)
    if jour_bdc["type_bdc"] == "RPM" and ticker in fnbs_taux:
        seuil_effectif += 0.5
    if filtre_D.get("ajustement") == "seuil+0.5_taille÷1.5":
        seuil_effectif += 0.5
    signal_actif = z20 is not None and z20 <= -seuil_effectif
    intraday = {}
    if mode == "live" and signal_actif:
        intraday = calculer_momentum_intraday(ticker)
    tags = [jour_bdc["tag"], regime_info["tag"],
            f"bloc:{cfg['bloc'] or 'autre'}", f"profil:{cfg['profil']}"]
    if z20 is not None:
        az20 = abs(z20)
        tags.append("z20:2.0-2.49" if az20 < 2.5 else ("z20:2.5-2.99" if az20 < 3.0 else "z20:≥3.0"))
    tags.append("z60:confirmé" if (z60 is not None and z60 <= Z60_SEUIL_CONFIRMATION)
                else ("z60:faible" if z60 is not None else "z60:N/A"))
    if sma_info["dessus_sma50"] is not None:
        tags.append("trend:SMA50_dessus" if sma_info["dessus_sma50"] else "trend:SMA50_sous")
    resultat = {
        "ticker": ticker, "role": "actif", "profil": cfg["profil"],
        "seuil_min_base": cfg["seuil_min"], "seuil_effectif": seuil_effectif,
        "horizon_j": cfg["horizon_j"], "bloc": cfg["bloc"],
        "prix_cloture": float(closes.iloc[-1]),
        "rendement_jour_pct": round(rendement_jour * 100, 4) if rendement_jour else None,
        "z20": round(z20, 4) if z20 is not None else None,
        "z60": round(z60, 4) if z60 is not None else None,
        "sma50": sma_info.get("sma50"), "dessus_sma50": sma_info.get("dessus_sma50"),
        "signal": signal_actif, "tags": tags,
    }
    if intraday:
        resultat["intraday"] = intraday
    return resultat


# ── Rapport ────────────────────────────────────────────────────────────────────

def generer_rapport(resultats, regime_info, filtre_D, jour_bdc, cluster_info, fraicheur):
    signaux = [r for r in resultats if r.get("signal")]
    for s in signaux:
        s["tags"].append(cluster_info["tag"])
    maintenant        = maintenant_et()
    est_heures_marche = seance_ouverte(maintenant)
    return {
        "scan_at": maintenant.isoformat(),
        "source_donnees": "yfinance (source unique permanente — PRD v3.0)",
        "alerte_fraicheur": fraicheur["alerte"],
        "fraicheur":        fraicheur,
        "heures_marche": est_heures_marche,
        "regime_marche": regime_info, "filtre_D": filtre_D,
        "jour_bdc": jour_bdc, "cluster": cluster_info,
        "n_fnbs_scannes": len(resultats), "n_signaux": len(signaux),
        "signaux": signaux, "tous_fnbs": resultats,
    }


def append_historique_csv(rapport: dict, path: str = "historique_scans.csv") -> None:
    """
    Ajoute une ligne à historique_scans.csv à chaque scan.
    Format : une ligne par scan, z-scores de tous les FNBs en colonnes.
    Le fichier est créé avec en-tête si absent — append-only sinon.
    """
    import csv

    # ── Index des FNBs par ticker pour accès rapide ───────────────────────────
    fnb_index = {r["ticker"]: r for r in rapport.get("tous_fnbs", [])}

    # ── Colonnes fixes ────────────────────────────────────────────────────────
    row: dict = {
        "scan_at":         rapport["scan_at"][:19].replace("T", " "),
        "regime":          rapport["regime_marche"].get("regime", ""),
        "vix":             rapport["regime_marche"].get("vix"),
        "filtre_D":        rapport["filtre_D"].get("ajustement", ""),
        "n_signaux":       rapport["n_signaux"],
        "cluster_action":  rapport["cluster"].get("action", ""),
        "alerte_fraicheur": int(rapport.get("alerte_fraicheur", False)),
        "jour_bdc":        int(rapport["jour_bdc"].get("est_jour_bdc", False)),
    }

    # ── Colonnes par FNB (z20, z60, signal/choc) ──────────────────────────────
    for ticker_full in [
        "XIU.TO", "XFN.TO", "XUT.TO", "XRE.TO", "XIN.TO", "XHC.TO", "XST.TO",
        "XEG.TO", "ZAG.TO", "XGD.TO", "XIT.TO", "XMA.TO",
    ]:
        prefix = ticker_full.replace(".TO", "")
        fnb    = fnb_index.get(ticker_full, {})
        row[f"{prefix}_z20"]   = round(fnb["z20"], 4)   if fnb.get("z20")   is not None else ""
        row[f"{prefix}_z60"]   = round(fnb["z60"], 4)   if fnb.get("z60")   is not None else ""
        # FNBs actifs : colonne "signal" (0/1) | FNBs contextuels : colonne "choc" (0/1)
        if fnb.get("role") == "contextuel":
            row[f"{prefix}_choc"] = int(fnb.get("choc_contagion", False))
        else:
            row[f"{prefix}_signal"] = int(fnb.get("signal", False))

    # ── Écriture CSV (création avec en-tête si absent) ────────────────────────
    csv_path   = Path(path)
    fieldnames = list(row.keys())
    ecrire_entete = not csv_path.exists() or csv_path.stat().st_size == 0

    try:
        with open(csv_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if ecrire_entete:
                writer.writeheader()
                print(f"   📋 Nouveau fichier historique créé : {csv_path.resolve()}")
            writer.writerow(row)
        print(f"   ✅ Historique CSV mis à jour ({csv_path.name})")
    except Exception as e:
        print(f"   ⚠️  Erreur écriture historique CSV : {e}")


def afficher_console(rapport):
    now     = rapport["scan_at"][:19].replace("T", " ")
    regime  = rapport["regime_marche"]
    bdc     = rapport["jour_bdc"]
    cluster = rapport["cluster"]
    print("\n" + "=" * 65)
    print(f"  TMX v2 — Scan z-scores   {now}")
    print("=" * 65)
    icone_regime = {"risk_on": "🟢", "neutre": "🟡", "risk_off": "🔴"}.get(regime["regime"], "⚪")
    print(f"\n  {icone_regime} Régime VIX : {regime.get('description', 'inconnu')}")
    fraicheur = rapport.get("fraicheur", {})
    if fraicheur.get("alerte"):
        print(f"  🚨 DONNÉES PÉRIMÉES : {', '.join(fraicheur.get('fnbs_perimes', []))}")
    if bdc["est_jour_bdc"]:
        print(f"  ⚠️  Jour BdC ({bdc['type_bdc']}) : {bdc['regle']}")
    n = cluster["n_signaux"]
    if n == 0:
        print(f"\n  Aucun signal actif sur les {rapport['n_fnbs_scannes']} FNBs scannés.")
    else:
        icone_cluster = "🟢" if n <= 3 else ("🟡" if n <= 6 else "🔴")
        print(f"\n  {icone_cluster} {n} signal(s) — {cluster['action']}")
    if rapport["signaux"]:
        print(f"\n  {'FNB':<10} {'Profil':<8} {'Z20':>7} {'Z60':>7} {'SMA50':>8} {'Seuil':>7} {'Taille':>8}")
        print("  " + "-" * 58)
        for s in rapport["signaux"]:
            z20_str = f"{s['z20']:+.2f}" if s["z20"] is not None else "  N/A"
            z60_str = f"{s['z60']:+.2f}" if s["z60"] is not None else "  N/A"
            sma_str = "✓" if s.get("dessus_sma50") else ("✗" if s.get("dessus_sma50") is False else "?")
            taille_info = calculer_multiplicateur_taille(
                s["ticker"], s["z20"], s["z60"],
                rapport["regime_marche"]["regime"], rapport["filtre_D"],
                s.get("dessus_sma50"), cluster["action"],
            )
            print(f"  {s['ticker']:<10} {s['profil']:<8} {z20_str:>7} {z60_str:>7} "
                  f"{sma_str:>8} {s['seuil_effectif']:>7.1f} {taille_info['taille_finale']:.2f}x")
    print(f"\n  {'':2}{'FNB':<10} {'Rôle':<5} {'Z20':>7} {'Z60':>7} {'SMA50':>8} {'Prix':>8}")
    print("  " + "-" * 50)
    for r in rapport["tous_fnbs"]:
        if r.get("erreur"):
            role_str = "[C]" if r.get("role") == "contextuel" else "[A]"
            print(f"  {role_str} {r['ticker']:<10} ERREUR"); continue
        z20_str  = f"{r['z20']:+.2f}" if r["z20"] is not None else "  N/A"
        z60_str  = f"{r['z60']:+.2f}" if r["z60"] is not None else "  N/A"
        sma_str  = "✓" if r.get("dessus_sma50") else ("✗" if r.get("dessus_sma50") is False else "?")
        prix_str = f"{r['prix_cloture']:.2f}" if r.get("prix_cloture") else "N/A"
        role_str = "[C]" if r.get("role") == "contextuel" else "[A]"
        flag     = " ◄ SIGNAL" if r.get("signal") else ""
        contagion_flag = " ◄ CHOC CONTAGION" if r.get("choc_contagion") else ""
        print(f"  {role_str} {r['ticker']:<10} {z20_str:>7} {z60_str:>7} {sma_str:>8} {prix_str:>8}{flag}{contagion_flag}")
    print()


# ── Point d'entrée ─────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="TMX v2 — Scanner z-scores")
    parser.add_argument("--mode", choices=["daily", "live"], default="daily")
    parser.add_argument("--output", default="scan_results.json")
    args, _ = parser.parse_known_args()

    print("=" * 65)
    print("  TMX v2 — Scanner de signaux z-scores")
    print(f"  Mode : {args.mode.upper()}")
    print("=" * 65)

    avertir_si_calendrier_perime()
    tickers = list(UNIVERSE.keys())
    data    = telecharger_historique(tickers)

    # ── Garde de fraîcheur (PRD v3.0) ─────────────────────────────────────────
    print("\n🕐 Vérification de la fraîcheur des données...")
    fraicheur = verifier_fraicheur(data, tickers)
    if fraicheur["alerte"]:
        print(f"   🚨 ALERTE FRAÎCHEUR — {fraicheur['n_perimes']} FNB(s) avec données périmées :")
        for t in fraicheur["fnbs_perimes"]:
            det = fraicheur["details"][t]
            print(f"      {t:<10} dernière date : {det['derniere_date']} — statut : {det['statut']}")
        print("   🚨 Le rapport de scan sera marqué alerte_fraicheur=True.")
        print("   🚨 Une notification courriel sera envoyée.")
    else:
        print(f"   ✅ Données à jour (dernière séance terminée : {fraicheur['seance_attendue']})")

    print("\n📊 Récupération du VIX...")
    vix         = telecharger_vix()
    regime_info = determiner_regime_vix(vix)
    print(f"   {regime_info['description']}")

    filtre_D = determiner_filtre_D(data)
    print(f"\n🔍 Filtre D (XIU) : {filtre_D['contexte']} "
          f"(rendement : {filtre_D.get('xiu_rendement_pct', 'N/A')}%)")

    jour_bdc = verifier_jour_bdc()
    if jour_bdc["est_jour_bdc"]:
        print(f"\n⚠️  Jour BdC détecté : {jour_bdc['type_bdc']}")

    print(f"\n🔎 Analyse des {len(tickers)} FNBs ({len(UNIVERSE_ACTIF)} actifs [A] + {len(UNIVERSE_CONTEXTUEL)} contextuels [C])...")
    resultats = []
    for ticker in tickers:
        r = analyser_fnb(ticker, data, regime_info, filtre_D, jour_bdc, args.mode)
        resultats.append(r)
        z20_str  = f"{r['z20']:+.3f}" if r.get("z20") is not None else "N/A"
        z60_str  = f"{r['z60']:+.3f}" if r.get("z60") is not None else "N/A"
        role_str = "[C]" if r.get("role") == "contextuel" else "[A]"
        flag     = " ◄ SIGNAL" if r.get("signal") else ""
        contagion_flag = " ◄ CHOC CONTAGION" if r.get("choc_contagion") else ""
        print(f"   {role_str} {ticker:<10} z20: {z20_str:>8}  z60: {z60_str:>8}{flag}{contagion_flag}")

    signaux_actifs = [r for r in resultats if r.get("signal")]
    cluster_info   = compter_cluster(signaux_actifs)
    rapport        = generer_rapport(resultats, regime_info, filtre_D, jour_bdc, cluster_info, fraicheur)
    afficher_console(rapport)

    # ── Contagion (PRD §5bis) ──────────────────────────────────────────────────
    # Avant les notifications : le courriel annonce les signaux réellement déclenchés.
    print("\n⚡ Signaux de contagion...")
    try:
        from contagion import cycle_contagion
        rapport["contagion"] = cycle_contagion(data, telecharger_vix_quotidien(), calculer_zscore)
    except Exception as e:
        print(f"   ⚠️  Contagion : {e} — aucun changement enregistré, reprise au prochain scan")

    output_path = Path(args.output)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(rapport, f, ensure_ascii=False, indent=2, default=str)
    print(f"  📄 Rapport sauvegardé : {output_path.resolve()}")

    # ── Historique CSV append-only ─────────────────────────────────────────────
    print("\n📋 Mise à jour de l'historique CSV...")
    append_historique_csv(rapport)

    # ── Notifications ──────────────────────────────────────────────────────────
    print("\n📬 Envoi des notifications...")
    try:
        from notifier import envoyer_notifications
        envoyer_notifications(rapport)
        if rapport.get("alerte_fraicheur"):
            print("   🚨 Notification fraîcheur envoyée (données périmées).")
    except Exception as e:
        print(f"   ⚠️  Notifications : {e}")

    # ── Simulateur paper trading ───────────────────────────────────────────────
    print("\n📊 Mise à jour du simulateur paper trading...")
    try:
        from simulateur import (
            charger_positions, charger_trades_log,
            action_evaluer, action_surveiller,
            sauvegarder_positions, sauvegarder_trades_log,
        )
        portefeuille = charger_positions()
        trades_log   = charger_trades_log()
        action_evaluer(portefeuille, trades_log, 100_000.0)
        action_surveiller(portefeuille, trades_log)
        sauvegarder_positions(portefeuille)
        sauvegarder_trades_log(trades_log)
        print("   ✅ Simulateur mis à jour")
    except Exception as e:
        print(f"   ⚠️  Simulateur : {e}")

    print()


if __name__ == "__main__":
    main()
