"""
TMX v2 — Calendrier de la Bourse de Toronto et de la Banque du Canada

Source unique pour répondre à deux questions, toujours en heure de l'Est
(les serveurs GitHub fonctionnent en UTC : date.today() y change de jour dès 19 h ou 20 h HE) :
  - la Bourse est-elle ouverte en ce moment ?
  - quelle est la dernière séance terminée ?

⚠️  À METTRE À JOUR CHAQUE ANNÉE (jours fériés + dates de la Banque du Canada)
  Bourse : https://www.tsx.com/en/trading/calendars-and-trading-hours/calendar
  BdC    : https://www.bankofcanada.ca (calendrier publié chaque été)
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/Toronto")

OUVERTURE           = time(9, 30)
FERMETURE           = time(16, 0)
FERMETURE_HATIVE    = time(13, 0)
DELAI_PUBLICATION   = timedelta(minutes=30)  # marge avant d'exiger la clôture du jour

JOURS_FERIES = {
    # 2026
    "2026-01-01", "2026-02-16", "2026-04-03", "2026-05-18", "2026-07-01", "2026-08-03",
    "2026-09-07", "2026-10-12", "2026-12-25", "2026-12-28",
    # 2027
    "2027-01-01", "2027-02-15", "2027-03-26", "2027-05-24", "2027-07-01", "2027-08-02",
    "2027-09-06", "2027-10-11", "2027-12-27", "2027-12-28",
}
FERMETURES_HATIVES = {"2026-12-24", "2027-12-24"}  # fermeture à 13 h

# Annonces du taux directeur — avec Rapport sur la politique monétaire (RPM) ou sans
DATES_BDC_RPM = {
    "2026-01-28", "2026-04-29", "2026-07-15", "2026-10-28",
    "2027-01-27", "2027-04-28", "2027-07-21", "2027-10-27",
}
DATES_BDC_SANS_RPM = {
    "2026-03-18", "2026-06-10", "2026-09-02", "2026-12-09",
    "2027-03-03", "2027-06-02", "2027-09-08", "2027-12-08",
}

ANNEES_COUVERTES = {2026, 2027}


def maintenant_et() -> datetime:
    return datetime.now(EASTERN)


def aujourd_hui_et() -> date:
    return maintenant_et().date()


def est_jour_de_bourse(jour: date) -> bool:
    return jour.weekday() < 5 and jour.isoformat() not in JOURS_FERIES


def heure_fermeture(jour: date) -> time:
    return FERMETURE_HATIVE if jour.isoformat() in FERMETURES_HATIVES else FERMETURE


def seance_ouverte(moment: datetime | None = None) -> bool:
    """Vrai seulement pendant la séance régulière du TSX."""
    moment = (moment or maintenant_et()).astimezone(EASTERN)
    jour = moment.date()
    return est_jour_de_bourse(jour) and OUVERTURE <= moment.time() < heure_fermeture(jour)


def derniere_seance_terminee(moment: datetime | None = None) -> date:
    """Dernière séance dont la clôture devrait être publiée (30 min après la fermeture)."""
    moment = (moment or maintenant_et()).astimezone(EASTERN)
    jour = moment.date()
    if est_jour_de_bourse(jour):
        cloture = datetime.combine(jour, heure_fermeture(jour), tzinfo=EASTERN)
        if moment >= cloture + DELAI_PUBLICATION:
            return jour
    jour -= timedelta(days=1)
    while not est_jour_de_bourse(jour):
        jour -= timedelta(days=1)
    return jour


def ajouter_seances(jour: date, n: int) -> date:
    """Date de la n-ième séance après ce jour."""
    while n > 0:
        jour += timedelta(days=1)
        if est_jour_de_bourse(jour):
            n -= 1
    return jour


def seances_apres(debut: date, fin: date) -> list[date]:
    """Séances strictement après debut, jusqu'à fin inclusivement."""
    seances, jour = [], debut + timedelta(days=1)
    while jour <= fin:
        if est_jour_de_bourse(jour):
            seances.append(jour)
        jour += timedelta(days=1)
    return seances


def avertir_si_calendrier_perime() -> None:
    annee = aujourd_hui_et().year
    if annee not in ANNEES_COUVERTES:
        print(f"   🚨 calendrier_tsx.py ne couvre pas {annee} — jours fériés et dates BdC à ajouter.")
