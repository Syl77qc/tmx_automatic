"""
FNBLab — generate_dashboard.py
Appelé par GitHub Actions après scanner.py.
Lit scan_results.json + positions.json + trades_log.json
Génère index.html, resultats.html et contagion.html
"""

import json
import re
from datetime import datetime, date
from zoneinfo import ZoneInfo
from pathlib import Path

import yfinance as yf

from calendrier_tsx import aujourd_hui_et
from contagion import (
    SIGNAUX_CONTAGION, calculer_metriques_contagion, charger_pending, charger_trades_contagion,
    libelle_direction,
)
from simulateur import agreger_positions, calculer_drawdown_max

EASTERN = ZoneInfo("America/Toronto")

JOURS_FR = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
MOIS_FR  = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
            "août", "septembre", "octobre", "novembre", "décembre"]


def date_fr(moment: datetime) -> str:
    return (f"{JOURS_FR[moment.weekday()]} {moment.day} {MOIS_FR[moment.month - 1]} {moment.year}, "
            f"{moment.hour} h {moment.minute:02d}")


def remplacer(motif: str, nouveau: str, html: str) -> str:
    """Remplace le contenu entre les groupes 1 et 2 du motif; signale si la page a changé de structure."""
    html, n = re.subn(motif, lambda m: m.group(1) + nouveau + m.group(2), html, count=1, flags=re.DOTALL)
    if n == 0:
        print(f"   ⚠️  index.html : section introuvable — {motif[:60]}")
    return html


def calculer_bilan(trades_log: list, portefeuille: dict, trades_contagion: list) -> dict:
    """
    Chiffres affichés sur l'accueil et la page Résultats — mêmes règles que simulateur.py.
    Mean reversion seulement, sauf le drawdown qui porte sur tout le capital virtuel.
    """
    fermees = agreger_positions(trades_log)
    n = len(fermees)
    return {
        "positions": fermees,
        "n":         n,
        "hit_rate":  sum(p["gagnant"] for p in fermees) / n * 100 if n else None,
        "rendement": sum(p["pnl_net_pct"] for p in fermees) / n if n else None,
        "drawdown":  (calculer_drawdown_max(trades_log, portefeuille.get("capital_initial", 100000),
                                            trades_contagion)
                      if trades_log or trades_contagion else None),
    }


def recuperer_prix_actuels(tickers: list[str]) -> dict[str, float]:
    """
    Récupère le dernier prix de clôture disponible pour une liste de tickers.
    Retourne un dict {ticker: prix} — absent si erreur.
    """
    if not tickers:
        return {}
    try:
        data = yf.download(
            tickers=tickers,
            period="2d",
            interval="1d",
            group_by="ticker",
            auto_adjust=True,
            progress=False,
        )
        prix = {}
        for t in tickers:
            try:
                # yfinance ≥ 0.2.47 regroupe par FNB même pour un seul ticker
                bloc   = data[t] if t in data.columns.get_level_values(0) else data
                closes = bloc["Close"].dropna()
                if not closes.empty:
                    prix[t] = float(closes.iloc[-1])
            except Exception:
                pass
        return prix
    except Exception as e:
        print(f"   ⚠️  recuperer_prix_actuels : {e}")
        return {}

SECTEURS = {
    "XIU.TO": "Marché large",  "XFN.TO": "Financières",
    "XEG.TO": "Énergie",       "XUT.TO": "Services pub.",
    "XIT.TO": "Technologie",   "XRE.TO": "FPI",
    "XMA.TO": "Matériaux",     "XIN.TO": "International",
    "XHC.TO": "Santé",         "XST.TO": "Consommation",
    "XGD.TO": "Or",            "ZAG.TO": "Obligations",
}


# ── Helpers dashboard ──────────────────────────────────────────────────────────

def generer_row_fnb(r, regime, filtre_D, cluster_action):
    ticker = r["ticker"]
    z20    = r.get("z20")
    z60    = r.get("z60")
    sma_ok = r.get("dessus_sma50")
    prix   = r.get("prix_cloture", 0)
    rend   = r.get("rendement_jour_pct", 0) or 0
    signal = r.get("signal", False)
    seuil  = r.get("seuil_effectif", 2.0)

    row_class = ' class="signal-row"' if signal else ''

    def z_fmt(z):
        if z is None: return "z-pos", "—"
        t = f"{z:+.2f}"
        if z <= -2.5:   return "z-signal", t
        elif z <= -1.5: return "z-watch",  t
        elif z < 0:     return "z-neg",    t
        else:           return "z-pos",    t

    z20c, z20t = z_fmt(z20)
    z60c, z60t = z_fmt(z60)

    sma_html = ('<span class="sma-ok">✓</span>' if sma_ok else
               ('<span class="sma-warn">✗</span>' if sma_ok is False else "—"))

    reg = regime.get("regime", "inconnu")
    reg_html = {
        "risk_on":  '<span class="badge b-sect">Risk-on</span>',
        "neutre":   '<span class="badge b-watch">Neutre</span>',
        "risk_off": '<span class="badge b-block">Risk-off</span>',
    }.get(reg, '<span class="badge b-watch">—</span>')

    ctx = filtre_D.get("contexte", "")
    fd_html = ("XIU +" if ("positif" in ctx or "stable" in ctx)
               else ("XIU —" if ("systémique" in ctx or "baisse" in ctx)
               else "Zone grise"))

    groq_html = '<span style="color:var(--text3);font-family:var(--mono);font-size:11px;">—</span>'

    # Rôle PRD v3.0 — actif vs contextuel
    role = r.get("role", "actif")
    est_contextuel = (role == "contextuel")
    choc_contagion = r.get("choc_contagion", False)

    if signal:
        # Profil "lent" retiré — aucun FNB actif lent en v3.0
        profil_base = {"rapide": 1.0, "moyen": 0.75}
        profil = r.get("profil", "moyen")
        base   = profil_base.get(profil, 0.75)
        az20   = abs(z20) if z20 else 2.0
        mult   = 2.0 if az20 >= 3.0 else (1.5 if az20 >= 2.5 else 1.0)
        t = base * mult
        if reg == "neutre":                    t /= 2
        if sma_ok is False:                    t /= 2
        if z60 is not None and z60 > -1.5:     t /= 1.5
        if "positif" in ctx or "stable" in ctx: t /= 1.5
        taille_html = f'<span class="taille-actif">{t:.2f}x</span>'
        action_html = '<span class="badge b-signal">Signal</span>'
    elif est_contextuel and choc_contagion:
        taille_html = '<span class="taille-na">—</span>'
        action_html = '<span class="badge b-contagion">⚡ Contagion</span>'
    elif est_contextuel:
        taille_html = '<span class="taille-na">—</span>'
        action_html = '<span class="badge b-ctx">Contextuel</span>'
    else:
        taille_html = '<span class="taille-na">—</span>'
        action_html = '<span class="badge b-watch">Surveiller</span>'

    if rend > 0.05:
        var_html = f'<span class="var-pos">+{rend:.2f}%</span>'
    elif rend < -0.05:
        var_html = f'<span class="var-neg">{rend:.2f}%</span>'
    else:
        var_html = f'<span class="var-neu">{rend:+.2f}%</span>'

    # Indicateur rôle dans la première cellule
    role_badge = ''
    if est_contextuel:
        role_badge = ' <span style="font-family:var(--mono);font-size:9px;color:var(--text3);background:var(--bg3);border:1px solid var(--border);padding:1px 5px;border-radius:3px;vertical-align:middle">CTX</span>'

    row_class = ' class="signal-row"' if signal else (' class="ctx-row"' if est_contextuel else '')

    secteur = SECTEURS.get(ticker, "")
    return f'''<tr{row_class}>
      <td><div class="fnb-name">{ticker}{role_badge}</div><div class="fnb-sector">{secteur}</div></td>
      <td class="r" style="font-family:var(--mono)">{prix:.2f}</td>
      <td class="r">{var_html}</td>
      <td class="r"><span class="{z20c}">{z20t}</span></td>
      <td class="r"><span class="{z60c}">{z60t}</span></td>
      <td class="c">{sma_html}</td>
      <td class="c">{reg_html}</td>
      <td class="c" style="font-size:11px;color:var(--text3)">{fd_html}</td>
      <td>{groq_html}</td>
      <td class="r">{taille_html}</td>
      <td class="c">{action_html}</td>
    </tr>'''


def generer_positions_html(positions):
    ouvertes = [p for p in positions if p.get("statut") == "ouvert"]
    if not ouvertes:
        return '''<div class="positions-empty">
          <span>[ ]</span>
          Aucune position ouverte pour le moment.
        </div>'''

    # Récupérer les prix actuels via yfinance (un seul appel groupé)
    tickers_ouverts = [p.get("ticker", "") for p in ouvertes if p.get("ticker")]
    prix_actuels = recuperer_prix_actuels(tickers_ouverts)

    rows = ""
    for p in ouvertes:
        ticker  = p.get("ticker", "")
        prix_e  = p.get("prix_entree", 0)
        prix_a  = prix_actuels.get(ticker, prix_e)  # prix live, fallback sur prix_entree
        pnl     = (prix_a - prix_e) / prix_e * 100 if prix_e else 0
        date_e  = p.get("date_entree", "")[:10]
        taille  = p.get("multiplicateur", 0)
        # Jours réels écoulés depuis l'entrée (recalculé dynamiquement)
        try:
            jours_ecoules = (aujourd_hui_et() - date.fromisoformat(date_e)).days
        except Exception:
            jours_ecoules = p.get("jours_restants", "?")
        pnl_cls = "var-pos" if pnl >= 0 else "var-neg"
        prix_source = "" if ticker in prix_actuels else ' title="Prix non disponible — fallback prix entrée"'
        rows += f'''<tr>
          <td><span class="fnb-name">{ticker}</span></td>
          <td style="font-family:var(--mono)">{prix_e:.2f}</td>
          <td style="font-family:var(--mono)"{prix_source}>{prix_a:.2f}</td>
          <td><span class="{pnl_cls}">{pnl:+.2f}%</span></td>
          <td style="font-family:var(--mono)">{taille:.2f}x</td>
          <td style="font-family:var(--mono);color:var(--text3)">{date_e}</td>
          <td style="font-family:var(--mono);color:var(--text3)">{jours_ecoules}j</td>
        </tr>'''
    return f'''<table>
      <thead><tr>
        <th>FNB</th><th class="r">Prix entrée</th><th class="r">Prix actuel</th>
        <th class="r">P&amp;L</th><th class="r">Taille</th>
        <th>Date entrée</th><th>Horizon</th>
      </tr></thead>
      <tbody>{rows}</tbody>
    </table>'''


def generer_status_pills(rapport):
    regime = rapport.get("regime_marche", {})
    bdc    = rapport.get("jour_bdc", {})
    n_sig  = rapport.get("n_signaux", 0)
    source = rapport.get("source_donnees", "yfinance")
    vix    = regime.get("vix", "?")
    reg    = regime.get("regime", "inconnu")

    contagion   = rapport.get("contagion", {})
    n_contagion = contagion.get("n_pending", 0) + contagion.get("n_ouvertes", 0)
    fraicheur   = rapport.get("fraicheur", {})

    vix_pill = {
        "risk_on":  f'<span class="status-pill sp-green">VIX {vix} — Risk-on</span>',
        "neutre":   f'<span class="status-pill sp-amber">VIX {vix} — Neutre</span>',
        "risk_off": f'<span class="status-pill sp-red">VIX {vix} — Risk-off</span>',
    }.get(reg, f'<span class="status-pill sp-gray">VIX {vix}</span>')

    sig_pill = ('<span class="status-pill sp-gray">Aucun signal MR</span>' if n_sig == 0
                else f'<span class="status-pill sp-amber">{n_sig} signal(s) mean reversion</span>')

    contagion_pill = (f'<span class="status-pill sp-blue">⚡ Contagion : {n_contagion} signal(s) en cours</span>'
                      if n_contagion > 0 else "")

    src_pill = f'<span class="status-pill sp-gray">yfinance</span>'

    fraicheur_pill = ('<span class="status-pill sp-red">🚨 Données périmées</span>'
                      if fraicheur.get("alerte") else "")

    bdc_pill = (f'<span class="status-pill sp-amber">Jour BdC : {bdc["type_bdc"]}</span>'
                if bdc.get("est_jour_bdc") else "")

    return vix_pill + sig_pill + contagion_pill + src_pill + fraicheur_pill + bdc_pill


def generer_metriques_html(bilan: dict, n_ouvertes: int) -> str:
    def carte(libelle, valeur, sous, classe=""):
        return f'''
    <div class="metric {classe}">
      <div class="metric-label">{libelle}</div>
      <div class="metric-value">{valeur}</div>
      <div class="metric-sub">{sous}</div>
    </div>'''

    hr, dd = bilan["hit_rate"], bilan["drawdown"]
    return (
        carte("Trades complétés", bilan["n"], "Cible : 30 pour validation")
        + carte("Hit rate", "—" if hr is None else f"{hr:.0f}%", "Cible : ≥ 60%",
                "" if hr is None else ("metric-ok" if hr >= 60 else "metric-warn"))
        + carte("Positions ouvertes", n_ouvertes, "Paper trading actif")
        + carte("Drawdown max", "—" if dd is None else f"{dd:.1f}%", "Limite : &lt; 15%",
                "" if dd is None else ("metric-ok" if dd < 15 else "metric-warn"))
    )


def generer_dashboard(rapport, positions, bilan):
    scan_at  = datetime.fromisoformat(rapport["scan_at"])
    regime   = rapport.get("regime_marche", {})
    filtre_D = rapport.get("filtre_D", {})
    cluster  = rapport.get("cluster", {})
    n_sig    = rapport.get("n_signaux", 0)

    pulse_color = {"risk_on": "#4ade80", "neutre": "#f59e0b", "risk_off": "#f87171"}.get(
        regime.get("regime", "inconnu"), "#888888")

    template_path = Path("index.html")
    if not template_path.exists():
        print("❌ index.html introuvable")
        return False
    html = template_path.read_text(encoding="utf-8")

    n_ouvertes = len([p for p in positions if p.get("statut") == "ouvert"])
    rows = "\n".join(generer_row_fnb(r, regime, filtre_D, cluster.get("action", "normal"))
                     for r in rapport.get("tous_fnbs", []) if not r.get("erreur"))
    seance = "Séance ouverte" if rapport.get("heures_marche") else "Bourse fermée"

    html = remplacer(r'(<div class="hero-meta">).*?(</div>)',
                     f"\n      Dernier scan : {date_fr(scan_at)}<br>\n"
                     f"      Source : yfinance<br>\n      {seance}\n    ", html)
    html = remplacer(r'(<div class="status-bar">).*?(</div>)', generer_status_pills(rapport), html)
    html = remplacer(r'(<div class="metrics">).*?(\n  </div>\s*<div class="section-header">)',
                     generer_metriques_html(bilan, n_ouvertes), html)
    html = remplacer(r'(<div class="section-sub">)Scan complet.*?(</div>)',
                     f"Scan complet · {rapport.get('n_fnbs_scannes', 12)} FNBs analysés · "
                     f"{n_sig} signal(s) actif(s)", html)
    html = remplacer(r"(<tbody>).*?(</tbody>)", rows, html)
    # Le \s* final absorbe les lignes vides que l'ancienne version ajoutait à chaque scan
    html = remplacer(r'(<div class="positions-wrap">).*?</div>\s*(<div class="section-header")',
                     f"\n    {generer_positions_html(positions)}\n  </div>\n\n  ", html)
    html = remplacer(r"(background: )#[0-9a-f]{3,8}(;\s*animation: pulse)", pulse_color, html)

    template_path.write_text(html, encoding="utf-8")
    print(f"✅ index.html mis à jour — {len(html):,} chars — {n_sig} signal(s)")
    return True


# ── Helpers résultats ──────────────────────────────────────────────────────────

def generer_trades_html(trades_fermes):
    if not trades_fermes:
        return '''<div class="empty-state">
          <div class="big">[ ]</div>
          <div>Aucun trade complété pour le moment.<br>
          Les résultats apparaîtront ici dès la première position fermée.</div>
        </div>'''
    rows = ""
    for t in sorted(trades_fermes, key=lambda x: x.get("date_sortie", ""), reverse=True):
        ticker      = t.get("ticker", "")
        pnl         = t.get("pnl_net_pct", 0)
        pnl_cad     = t.get("pnl_net_cad", 0)
        gagnant     = t.get("gagnant", False)
        date_e      = t.get("date_entree", "")[:10]
        date_s      = t.get("date_sortie", "")[:10]
        jours       = t.get("jours_detenus", 0)
        type_sortie = t.get("type_sortie", "")
        z20         = t.get("z20_entree")
        z20_str     = f"{z20:+.2f}" if z20 else "—"
        pnl_class   = "win" if gagnant else "loss"
        badge       = '<span class="badge-win">✓ gain</span>' if gagnant else '<span class="badge-loss">✗ perte</span>'
        rows += f'''<tr>
          <td style="font-family:var(--mono);font-weight:500">{ticker}</td>
          <td>{date_e}</td><td>{date_s}</td>
          <td class="r" style="font-family:var(--mono)">{jours}j</td>
          <td class="r"><span class="neutral">{z20_str}</span></td>
          <td class="r"><span class="{pnl_class}">{pnl:+.2f}%</span></td>
          <td class="r"><span class="{pnl_class}">{pnl_cad:+.2f}$</span></td>
          <td style="font-size:11px;color:var(--text3)">{type_sortie}</td>
          <td>{badge}</td>
        </tr>'''
    return f'''<table>
      <thead><tr>
        <th>FNB</th><th>Entrée</th><th>Sortie</th>
        <th class="r">Durée</th><th class="r">Z20</th>
        <th class="r">Rend. %</th><th class="r">P&amp;L $</th>
        <th>Type sortie</th><th>Résultat</th>
      </tr></thead><tbody>{rows}</tbody></table>'''


def generer_resultats(bilan, scan_at, scan_year):
    template_path = Path("resultats_template.html")
    if not template_path.exists():
        print("⚠️  resultats_template.html introuvable — resultats.html non généré")
        return False

    template = template_path.read_text(encoding="utf-8")
    n = bilan["n"]

    hit_rate = "—"; hit_class = ""
    rendement = "—"; rend_class = ""
    drawdown = "—"; dd_class = ""
    pb_trades_pct   = min(100, n / 30 * 100)
    pb_trades_class = "pb-ok" if n >= 30 else "pb-neutral"
    pb_hr_pct = 0; pb_hr_class = "pb-neutral"
    pb_dd_pct = 0; pb_dd_class = "pb-neutral"

    if n:
        hr, rend_moy = bilan["hit_rate"], bilan["rendement"]
        hit_rate    = f"{hr:.0f}%"
        hit_class   = "metric-ok" if hr >= 60 else "metric-warn"
        pb_hr_pct   = min(100, hr / 60 * 100)
        pb_hr_class = "pb-ok" if hr >= 60 else "pb-warn"
        rendement   = f"{rend_moy:+.2f}%"
        rend_class  = "metric-ok" if rend_moy >= 1.5 else "metric-warn"
    if bilan["drawdown"] is not None:
        dd          = bilan["drawdown"]
        drawdown    = f"{dd:.1f}%"
        dd_class    = "metric-ok" if dd < 15 else "metric-warn"
        pb_dd_pct   = min(100, dd / 15 * 100)
        pb_dd_class = "pb-ok" if dd < 15 else "pb-warn"

    html = template
    for k, v in {
        "{SCAN_AT}": scan_at,
        "{SCAN_YEAR}": scan_year,
        "{HIT_RATE}": hit_rate,
        "{HIT_RATE_CLASS}": hit_class,
        "{RENDEMENT_MOYEN}": rendement,
        "{RENDEMENT_CLASS}": rend_class,
        "{DRAWDOWN}": drawdown,
        "{DRAWDOWN_CLASS}": dd_class,
        "{N_TRADES}": str(n),
        "{PB_TRADES_PCT}": f"{pb_trades_pct:.0f}",
        "{PB_TRADES_CLASS}": pb_trades_class,
        "{PB_HR_PCT}": f"{pb_hr_pct:.0f}",
        "{PB_HR_CLASS}": pb_hr_class,
        "{PB_DD_PCT}": f"{pb_dd_pct:.0f}",
        "{PB_DD_CLASS}": pb_dd_class,
        "{TRADES_HTML}": generer_trades_html(bilan["positions"]),
    }.items():
        html = html.replace(k, v)

    Path("resultats.html").write_text(html, encoding="utf-8")
    print(f"✅ resultats.html généré — {n} trade(s)")
    return True


# ── Page Contagion ─────────────────────────────────────────────────────────────

def _tableau(entetes: list[str], lignes: list[list[str]], vide: str) -> str:
    if not lignes:
        return f'<div class="empty-state"><div class="big">[ ]</div><div>{vide}</div></div>'
    tete  = "".join(f"<th>{e}</th>" for e in entetes)
    corps = "\n".join("<tr>" + "".join(f"<td>{c}</td>" for c in l) + "</tr>" for l in lignes)
    return f"<table>\n    <thead><tr>{tete}</tr></thead>\n    <tbody>\n{corps}\n    </tbody>\n  </table>"


def _montant(valeur: float, suffixe: str) -> str:
    return f'<span class="{"win" if valeur > 0 else "loss"}">{valeur:+.2f} {suffixe}</span>'


def generer_contagion(rapport, portefeuille, pending, trades):
    """Génère contagion.html à partir des données réelles du simulateur de contagion."""
    template_path = Path("contagion_template.html")
    if not template_path.exists():
        print("⚠️  contagion_template.html introuvable — contagion.html non généré")
        return False

    ouvertes = list(portefeuille.get("positions_contagion", {}).values())
    m        = calculer_metriques_contagion(trades)
    n        = m["n_trades"]
    regime   = rapport.get("regime_marche", {})
    couleur  = {"risk_on": "sp-green", "neutre": "sp-amber", "risk_off": "sp-red"}.get(regime.get("regime"), "sp-gray")
    nom      = {"risk_on": "Risk-on", "neutre": "Neutre", "risk_off": "Risk-off"}.get(regime.get("regime"), "Inconnu")
    scan_at  = datetime.fromisoformat(rapport["scan_at"])

    status = (
        f'<span class="status-pill {couleur}">VIX {regime.get("vix", "?")} — {nom}</span>\n    '
        f'<span class="status-pill sp-blue">⚡ {len(pending)} signal(s) en attente</span>\n    '
        f'<span class="status-pill sp-gray">{n} trade(s) fermé(s)</span>\n    '
        f'<span class="status-pill sp-gray">Dernier scan : {date_fr(scan_at)}</span>'
    )

    pnl_total = sum(t["pnl_net_cad"] for t in trades)
    metriques = "".join(f"""
  <div class="metric-card">
    <div class="metric-label">{libelle}</div>
    <div class="metric-value {classe}">{valeur}</div>
  </div>""" for libelle, valeur, classe in [
        ("Hit rate global", f"{m['hit_rate_pct']:.0f}%" if n else "—",
         ("metric-ok" if m["hit_rate_pct"] >= 45 else "metric-warn") if n else "metric-neu"),
        ("Rend. moyen / trade", f"{m['rendement_moy_pct']:+.2f}%" if n else "—", "metric-neu"),
        ("P&amp;L net total", f"{pnl_total:+.2f} $" if n else "—", "metric-neu"),
        ("Trades fermés", n, "metric-neu"),
        ("En attente", len(pending), "metric-neu"),
        ("Positions ouvertes", len(ouvertes), "metric-neu"),
    ])

    signaux = ""
    for sid, cfg in SIGNAUX_CONTAGION.items():
        ps     = m.get("par_signal", {}).get(sid)
        perm   = cfg["p_permutation"]
        perm_s = "—" if perm is None else ("&lt;0,001" if sid == "S4" else f"{perm:.3f}".replace(".", ","))
        badge  = ('<span class="badge b-signal">🟢 ACTIF</span>' if cfg["deploye"]
                  else '<span class="badge b-ctx">⏸ VEILLE</span>')
        ero    = "ero-ok" if cfg["risque_erosion"] == "FAIBLE" else "ero-mod"
        signaux += f"""        <tr>
          <td style="font-family:var(--mono);font-weight:600">{sid}</td>
          <td>{cfg["label"]}<br><span class="section-sub">{libelle_direction(cfg)}</span></td>
          <td class="c">{badge}</td>
          <td class="c"><span class="niv-{cfg["niveau"]}">Niv. {cfg["niveau"]}</span></td>
          <td class="r" style="font-family:var(--mono)">{perm_s}</td>
          <td class="c" style="font-family:var(--mono)">{cfg["stabilite"]}</td>
          <td class="c"><span class="{ero}">{cfg["risque_erosion"]}</span></td>
          <td class="r">{ps["n_trades"] if ps else "—"}</td>
          <td class="r">{f"{ps['hit_rate']:.0f}%" if ps else "—"}</td>
          <td class="r">{f"{ps['rend_moy']:+.2f}%" if ps else "—"}</td>
        </tr>
"""

    html = template_path.read_text(encoding="utf-8")
    for k, v in {
        "{STATUS}": status,
        "{METRIQUES}": metriques,
        "{SIGNAUX}": signaux,
        "{PENDING}": _tableau(
            ["Signal", "Paire", "Action", "Déclenché", "Exécution", "Z20 émetteur", "Taille"],
            [[p["sid"], p["label"], libelle_direction(p), p["date_declenchement"], p["date_execution"],
              f"{p['z20_emetteur']:+.2f}", f"{p['taille_ajustee']:.3g}x"] for p in pending],
            "Aucun signal en attente."),
        "{OUVERTES}": _tableau(
            ["Signal", "Paire", "Action", "Entrée", "Prix entrée", "Prix actuel", "P&amp;L net", "Sortie au plus tard"],
            [[p["sid"], p["label"], libelle_direction(p), p["date_entree"][:10], f"{p['prix_entree']:.2f}",
              f"{p['prix_actuel']:.2f}", _montant(p["pnl_net_pct"], "%"), p["date_horizon_max"]] for p in ouvertes],
            "Aucune position de contagion ouverte."),
        "{FERMES}": _tableau(
            ["Signal", "Paire", "Action", "Entrée", "Sortie", "Rend. %", "P&amp;L $", "Raison"],
            [[t["sid"], t["label"], libelle_direction(t), t["date_entree"][:10], t["date_sortie"][:10],
              _montant(t["pnl_net_pct"], "%"), _montant(t["pnl_net_cad"], "$"), t["raison_sortie"]]
             for t in sorted(trades, key=lambda x: x["date_sortie"], reverse=True)],
            "Aucun trade de contagion fermé pour le moment."),
        "{ANNEE}": str(scan_at.year),
    }.items():
        html = html.replace(k, v)

    Path("contagion.html").write_text(html, encoding="utf-8")
    print(f"✅ contagion.html généré — {len(pending)} en attente, {len(ouvertes)} ouverte(s), {n} fermée(s)")
    return True


# ── Point d'entrée ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    scan_path = Path("scan_results.json")
    if not scan_path.exists():
        print("❌ scan_results.json introuvable")
        exit(1)

    rapport = json.loads(scan_path.read_text(encoding="utf-8"))

    # Lire positions.json
    portefeuille = {"capital_initial": 100000, "capital_disponible": 100000}
    positions = []
    pos_path = Path("positions.json")
    if pos_path.exists():
        try:
            data = json.loads(pos_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "positions_ouvertes" in data:
                portefeuille = data
                positions = list(data.get("positions_ouvertes", {}).values())
            elif isinstance(data, list):
                positions = data
        except Exception as e:
            print(f"⚠️  positions.json illisible : {e}")

    # Lire trades_log.json
    trades_log = []
    trades_path = Path("trades_log.json")
    if trades_path.exists():
        try:
            trades_log = json.loads(trades_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"⚠️  trades_log.json illisible : {e}")

    trades_contagion = charger_trades_contagion()
    bilan = calculer_bilan(trades_log, portefeuille, trades_contagion)
    ok = generer_dashboard(rapport, positions, bilan)

    now = datetime.now(EASTERN)
    generer_resultats(
        bilan,
        now.strftime("%Y-%m-%d %H:%M"),
        str(now.year)
    )

    generer_contagion(rapport, portefeuille, charger_pending(), trades_contagion)

    exit(0 if ok else 1)
