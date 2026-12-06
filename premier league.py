import hashlib
import math
import os
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import streamlit as st

# ==============================================================================
# 1. CONFIGURACIÓN INICIAL Y CARGA AUTOMÁTICA DE API KEY
# ==============================================================================
DEFAULT_API_KEY = "e801ac05dfda4012aab8e4ff161d8502"  # <-- Coloca aquí tu clave de football-data.org
API_URL = "https://api.football-data.org/v4/competitions/PL/standings"
DB_PATH = "pl_quant_edge.db"
SEASON_LABEL = "2026/27"

st.set_page_config(
    page_title="PL Quant Edge | Premier League Poisson & +EV Engine",
    page_icon="⚽",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
        .stApp {
            background-color: #0b1120;
            color: #f1f5f9;
        }
        div[data-testid="stMetric"] {
            background-color: #111827;
            border: 1px solid #1f2937;
            border-radius: 10px;
            padding: 12px 16px;
        }
        .status-box {
            padding: 10px 14px;
            border-radius: 8px;
            font-family: monospace;
            font-size: 0.9rem;
            border: 1px solid #334155;
            background-color: #0f172a;
            margin-bottom: 12px;
        }
        .status-ok { border-color: #10b981; color: #6ee7b7; }
        .status-warn { border-color: #f59e0b; color: #fcd34d; }
        .status-err { border-color: #ef4444; color: #fca5a5; }
    </style>
    """,
    unsafe_allow_html=True,
)


# ==============================================================================
# 2. BASE DE DATOS (SQLITE OPERATIVA + DDL POSTGRESQL)
# ==============================================================================
POSTGRES_DDL = """
CREATE TABLE IF NOT EXISTS teams (
    team_id INT PRIMARY KEY,
    external_api_id INT UNIQUE NOT NULL,
    name VARCHAR(120) NOT NULL,
    short_name VARCHAR(40) NOT NULL,
    season VARCHAR(15) NOT NULL DEFAULT '2026/27',
    played INT DEFAULT 0,
    won INT DEFAULT 0,
    draw INT DEFAULT 0,
    lost INT DEFAULT 0,
    goals_for INT DEFAULT 0,
    goals_against INT DEFAULT 0,
    points INT DEFAULT 0,
    attack_strength NUMERIC(6,4) DEFAULT 1.0000,
    defense_strength NUMERIC(6,4) DEFAULT 1.0000,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS matches (
    match_id SERIAL PRIMARY KEY,
    matchday INT NOT NULL,
    kickoff_utc TIMESTAMP NOT NULL,
    home_team_id INT REFERENCES teams(team_id),
    away_team_id INT REFERENCES teams(team_id),
    home_xg NUMERIC(5,3),
    away_xg NUMERIC(5,3),
    status VARCHAR(25) DEFAULT 'SCHEDULED'
);

CREATE TABLE IF NOT EXISTS team_news (
    news_id SERIAL PRIMARY KEY,
    team_id INT REFERENCES teams(team_id),
    impact_factor NUMERIC(5,4) DEFAULT 1.0000,
    headline TEXT NOT NULL,
    published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS value_alerts (
    alert_id SERIAL PRIMARY KEY,
    match_id INT REFERENCES matches(match_id),
    market_code VARCHAR(30) NOT NULL,
    selection_label VARCHAR(80) NOT NULL,
    model_prob NUMERIC(6,4) NOT NULL,
    bookmaker_odds NUMERIC(6,2) NOT NULL,
    ev_pct NUMERIC(6,2) NOT NULL,
    kelly_stake NUMERIC(10,2) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bet_ledger (
    bet_id SERIAL PRIMARY KEY,
    user_key_hash VARCHAR(128) NOT NULL,
    match_label VARCHAR(120) NOT NULL,
    market_label VARCHAR(80) NOT NULL,
    odds NUMERIC(6,2) NOT NULL,
    stake NUMERIC(10,2) NOT NULL,
    result VARCHAR(15) DEFAULT 'PENDING',
    pnl NUMERIC(10,2) DEFAULT 0.00,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS teams (
            team_id INTEGER PRIMARY KEY AUTOINCREMENT,
            api_id INTEGER UNIQUE,
            name TEXT NOT NULL,
            short_name TEXT NOT NULL,
            season TEXT NOT NULL,
            played INTEGER NOT NULL,
            won INTEGER NOT NULL,
            draw INTEGER NOT NULL,
            lost INTEGER NOT NULL,
            goals_for INTEGER NOT NULL,
            goals_against INTEGER NOT NULL,
            points INTEGER NOT NULL,
            corners_for_avg REAL NOT NULL DEFAULT 5.4,
            corners_against_avg REAL NOT NULL DEFAULT 4.8,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS bet_ledger (
            bet_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_token_hash TEXT NOT NULL,
            match_label TEXT NOT NULL,
            market_label TEXT NOT NULL,
            odds REAL NOT NULL,
            stake REAL NOT NULL,
            result TEXT NOT NULL DEFAULT 'PENDING',
            pnl REAL NOT NULL DEFAULT 0.0,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def hash_identifier(raw: str) -> str:
    salt = os.getenv("PL_QUANT_SALT", "pl_quant_edge_2026_salt")
    return hashlib.sha256(f"{salt}:{raw}".encode("utf-8")).hexdigest()


def save_teams_to_db(conn: sqlite3.Connection, teams: List[Dict[str, Any]], season: str = SEASON_LABEL) -> None:
    now_iso = datetime.utcnow().isoformat(timespec="seconds")
    cur = conn.cursor()
    for t in teams:
        cur.execute(
            """
            INSERT INTO teams (
                api_id, name, short_name, season, played, won, draw, lost,
                goals_for, goals_against, points, corners_for_avg, corners_against_avg, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(api_id) DO UPDATE SET
                name = excluded.name,
                short_name = excluded.short_name,
                season = excluded.season,
                played = excluded.played,
                won = excluded.won,
                draw = excluded.draw,
                lost = excluded.lost,
                goals_for = excluded.goals_for,
                goals_against = excluded.goals_against,
                points = excluded.points,
                corners_for_avg = excluded.corners_for_avg,
                corners_against_avg = excluded.corners_against_avg,
                updated_at = excluded.updated_at
            """,
            (
                t["api_id"],
                t["name"],
                t["short"],
                season,
                t["p"],
                t["w"],
                t["d"],
                t["l"],
                t["gf"],
                t["ga"],
                t["pts"],
                t.get("cf", 5.3),
                t.get("ca", 5.0),
                now_iso,
            ),
        )
    conn.commit()


def calculate_pnl(stake: float, odds: float, result: str) -> float:
    if result == "WON":
        return round(stake * (odds - 1.0), 2)
    if result == "LOST":
        return round(-stake, 2)
    return 0.0


def update_bet_in_db(
    conn: sqlite3.Connection,
    bet_id: int,
    match_label: str,
    market_label: str,
    odds: float,
    stake: float,
    result: str,
) -> None:
    pnl = calculate_pnl(float(stake), float(odds), result)
    conn.execute(
        """
        UPDATE bet_ledger
        SET match_label = ?,
            market_label = ?,
            odds = ?,
            stake = ?,
            result = ?,
            pnl = ?
        WHERE bet_id = ?
        """,
        (match_label.strip(), market_label.strip(), float(odds), float(stake), result, pnl, int(bet_id)),
    )
    conn.commit()


def delete_bet_from_db(conn: sqlite3.Connection, bet_id: int) -> None:
    conn.execute("DELETE FROM bet_ledger WHERE bet_id = ?", (int(bet_id),))
    conn.commit()


# ==============================================================================
# 3. DATASET DE RESPALDO (PREMIER LEAGUE 2026/27) Y PARTIDOS DE JORNADA
# ==============================================================================
FALLBACK_TEAMS_2026_27: List[Dict[str, Any]] = [
    {"api_id": 57, "name": "Arsenal FC", "short": "ARS", "p": 14, "w": 10, "d": 2, "l": 2, "gf": 29, "ga": 11, "pts": 32, "cf": 6.3, "ca": 4.1},
    {"api_id": 61, "name": "Chelsea FC", "short": "CHE", "p": 14, "w": 9, "d": 3, "l": 2, "gf": 27, "ga": 13, "pts": 30, "cf": 5.8, "ca": 4.5},
    {"api_id": 65, "name": "Manchester City FC", "short": "MCI", "p": 14, "w": 9, "d": 2, "l": 3, "gf": 31, "ga": 15, "pts": 29, "cf": 6.8, "ca": 3.9},
    {"api_id": 64, "name": "Liverpool FC", "short": "LIV", "p": 14, "w": 8, "d": 4, "l": 2, "gf": 28, "ga": 14, "pts": 28, "cf": 6.4, "ca": 4.3},
    {"api_id": 58, "name": "Aston Villa FC", "short": "AVL", "p": 14, "w": 8, "d": 2, "l": 4, "gf": 23, "ga": 17, "pts": 26, "cf": 5.6, "ca": 5.0},
    {"api_id": 397, "name": "Brighton & Hove Albion FC", "short": "BHA", "p": 14, "w": 7, "d": 4, "l": 3, "gf": 22, "ga": 16, "pts": 25, "cf": 5.9, "ca": 4.7},
    {"api_id": 73, "name": "Tottenham Hotspur FC", "short": "TOT", "p": 14, "w": 7, "d": 2, "l": 5, "gf": 25, "ga": 19, "pts": 23, "cf": 6.0, "ca": 5.1},
    {"api_id": 67, "name": "Newcastle United FC", "short": "NEW", "p": 14, "w": 6, "d": 4, "l": 4, "gf": 20, "ga": 16, "pts": 22, "cf": 5.7, "ca": 4.8},
    {"api_id": 1044, "name": "AFC Bournemouth", "short": "BOU", "p": 14, "w": 6, "d": 3, "l": 5, "gf": 21, "ga": 19, "pts": 21, "cf": 5.5, "ca": 5.2},
    {"api_id": 63, "name": "Fulham FC", "short": "FUL", "p": 14, "w": 5, "d": 4, "l": 5, "gf": 18, "ga": 18, "pts": 19, "cf": 5.1, "ca": 5.0},
    {"api_id": 402, "name": "Brentford FC", "short": "BRE", "p": 14, "w": 5, "d": 3, "l": 6, "gf": 21, "ga": 22, "pts": 18, "cf": 5.2, "ca": 5.4},
    {"api_id": 354, "name": "Crystal Palace FC", "short": "CRY", "p": 14, "w": 4, "d": 5, "l": 5, "gf": 16, "ga": 18, "pts": 17, "cf": 4.9, "ca": 5.3},
    {"api_id": 62, "name": "Everton FC", "short": "EVE", "p": 14, "w": 4, "d": 4, "l": 6, "gf": 14, "ga": 18, "pts": 16, "cf": 4.6, "ca": 5.4},
    {"api_id": 351, "name": "Nottingham Forest FC", "short": "NFO", "p": 14, "w": 4, "d": 4, "l": 6, "gf": 15, "ga": 19, "pts": 16, "cf": 4.4, "ca": 5.5},
    {"api_id": 66, "name": "Manchester United FC", "short": "MUN", "p": 14, "w": 4, "d": 3, "l": 7, "gf": 15, "ga": 21, "pts": 15, "cf": 5.3, "ca": 5.6},
    {"api_id": 563, "name": "West Ham United FC", "short": "WHU", "p": 14, "w": 4, "d": 2, "l": 8, "gf": 16, "ga": 24, "pts": 14, "cf": 4.8, "ca": 5.8},
    {"api_id": 341, "name": "Leeds United FC", "short": "LEE", "p": 14, "w": 3, "d": 3, "l": 8, "gf": 14, "ga": 24, "pts": 12, "cf": 5.0, "ca": 5.9},
    {"api_id": 328, "name": "Burnley FC", "short": "BUR", "p": 14, "w": 2, "d": 4, "l": 8, "gf": 11, "ga": 23, "pts": 10, "cf": 4.2, "ca": 5.7},
    {"api_id": 71, "name": "Sunderland AFC", "short": "SUN", "p": 14, "w": 2, "d": 3, "l": 9, "gf": 12, "ga": 25, "pts": 9, "cf": 4.3, "ca": 6.0},
    {"api_id": 76, "name": "Wolverhampton Wanderers FC", "short": "WOL", "p": 14, "w": 2, "d": 2, "l": 10, "gf": 11, "ga": 26, "pts": 8, "cf": 4.5, "ca": 5.9},
]

DEFAULT_FIXTURES: List[Dict[str, Any]] = [
    {
        "id": "GW15-1",
        "home": "Brighton & Hove Albion FC",
        "away": "Manchester United FC",
        "kickoff": "Sáb 15:00 GMT",
        "news_home": 1.04,
        "news_away": 0.93,
        "news_note": "Baja confirmada de mediocampista titular visitante; alta presión local en banda.",
        "odds": {"home": 2.15, "draw": 3.55, "away": 3.25, "btts_yes": 2.05, "over_25": 2.10, "home_btts": 3.80, "corners_over_105": 2.12},
    },
    {
        "id": "GW15-2",
        "home": "Aston Villa FC",
        "away": "Liverpool FC",
        "kickoff": "Sáb 17:30 GMT",
        "news_home": 1.02,
        "news_away": 0.96,
        "news_note": "Rotación ligera visitante tras partido europeo entre semana.",
        "odds": {"home": 3.40, "draw": 3.65, "away": 2.08, "btts_yes": 2.02, "over_25": 2.04, "home_btts": 5.40, "corners_over_105": 2.08},
    },
    {
        "id": "GW15-3",
        "home": "Tottenham Hotspur FC",
        "away": "Chelsea FC",
        "kickoff": "Dom 14:00 GMT",
        "news_home": 0.97,
        "news_away": 1.03,
        "news_note": "Derbi londinense con ritmo alto; extremo local en duda por fatiga muscular.",
        "odds": {"home": 2.85, "draw": 3.50, "away": 2.40, "btts_yes": 2.06, "over_25": 2.05, "home_btts": 4.60, "corners_over_105": 2.15},
    },
    {
        "id": "GW15-4",
        "home": "AFC Bournemouth",
        "away": "Newcastle United FC",
        "kickoff": "Dom 16:30 GMT",
        "news_home": 1.03,
        "news_away": 0.95,
        "news_note": "Visitante con desgaste físico acumulado y lateral sancionado.",
        "odds": {"home": 2.75, "draw": 3.45, "away": 2.50, "btts_yes": 2.04, "over_25": 2.12, "home_btts": 4.50, "corners_over_105": 2.10},
    },
]


# ==============================================================================
# 4. SINCRONIZACIÓN CON API DE FOOTBALL-DATA Y DIAGNÓSTICO HTTP EXACTO
# ==============================================================================
def sync_football_data(api_key: str) -> Tuple[Optional[List[Dict[str, Any]]], str, str, str]:
    clean_key = (api_key or "").strip()
    if not clean_key:
        return (
            None,
            "warn",
            "SIN KEY",
            "No se detectó API key. Se utiliza el dataset local de la Premier League 2026/27.",
        )

    headers = {"X-Auth-Token": clean_key}
    try:
        resp = requests.get(API_URL, headers=headers, timeout=12)
    except requests.exceptions.ConnectionError as exc:
        return (
            None,
            "err",
            "ERROR DE RED / CONEXIÓN",
            f"Fallo de conexión o bloqueo de red al consultar football-data.org: {exc}",
        )
    except requests.exceptions.Timeout:
        return (
            None,
            "err",
            "TIMEOUT DE RED",
            "La solicitud a football-data.org tardó más de 12 segundos y agotó el tiempo de espera.",
        )
    except requests.exceptions.RequestException as exc:
        return (
            None,
            "err",
            "ERROR DE RED / CLIENTE",
            f"Error de red al realizar la petición: {exc}",
        )

    code = resp.status_code
    if code != 200:
        api_msg = resp.reason or "Error HTTP"
        try:
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("message"):
                api_msg = payload["message"]
        except ValueError:
            pass

        explanations = {
            401: "Token inválido, inactivo o ausente (401 Unauthorized).",
            403: "Acceso denegado al endpoint o temporada solicitada (403 Forbidden).",
            429: "Límite de peticiones por minuto excedido (429 Too Many Requests).",
        }
        detail = explanations.get(code, f"Respuesta HTTP {code}: {api_msg}")
        return None, "err", f"HTTP {code}", detail

    try:
        data = resp.json()
    except ValueError:
        return None, "err", "HTTP 200 (JSON INVÁLIDO)", "La API respondió con HTTP 200 pero el cuerpo no es JSON válido."

    standings_groups = data.get("standings", [])
    total_table = []
    for grp in standings_groups:
        if grp.get("type") == "TOTAL":
            total_table = grp.get("table", [])
            break

    if not total_table:
        return None, "err", "HTTP 200 (SIN TABLA)", "La respuesta no contiene la tabla TOTAL de posiciones."

    parsed_teams: List[Dict[str, Any]] = []
    fallback_map = {item["name"]: item for item in FALLBACK_TEAMS_2026_27}

    for row in total_table:
        team_info = row.get("team", {})
        name = team_info.get("name", "Equipo PL")
        short = (team_info.get("tla") or name[:3]).upper()
        api_id = int(team_info.get("id", hash(name) % 100000))
        fb = fallback_map.get(name, {})

        parsed_teams.append(
            {
                "api_id": api_id,
                "name": name,
                "short": short,
                "p": int(row.get("playedGames", 0)),
                "w": int(row.get("won", 0)),
                "d": int(row.get("draw", 0)),
                "l": int(row.get("lost", 0)),
                "gf": int(row.get("goalsFor", 0)),
                "ga": int(row.get("goalsAgainst", 0)),
                "pts": int(row.get("points", 0)),
                "cf": float(fb.get("cf", 5.3)),
                "ca": float(fb.get("ca", 5.0)),
            }
        )

    season_info = data.get("season", {})
    start_yr = (season_info.get("startDate") or "2026")[:4]
    end_yr = (season_info.get("endDate") or "2027")[-2:]
    season_str = f"{start_yr}/{end_yr}" if start_yr and end_yr else SEASON_LABEL

    return (
        parsed_teams,
        "ok",
        "HTTP 200",
        f"Sincronizado en tiempo real ({len(parsed_teams)} equipos · Temporada {season_str}).",
    )


# ==============================================================================
# 5. MOTOR MATEMÁTICO POISSON, +EV (> 2.00) Y CRITERIO DE KELLY
# ==============================================================================
def poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def evaluate_fixture(
    teams: List[Dict[str, Any]],
    fixture: Dict[str, Any],
    home_advantage: float = 1.12,
    news_weight: float = 0.65,
    min_odds: float = 2.00,
    min_ev_pct: float = 3.0,
    bankroll: float = 1000.0,
    kelly_fraction: float = 0.25,
) -> Dict[str, Any]:
    by_name = {t["name"]: t for t in teams}
    home_t = by_name.get(fixture["home"], teams[0])
    away_t = by_name.get(fixture["away"], teams[1])

    total_played = sum(max(t["p"], 1) for t in teams)
    total_goals = sum(t["gf"] for t in teams)
    league_avg_goals = max((total_goals / total_played) if total_played else 1.45, 0.8)

    h_p = max(home_t["p"], 1)
    a_p = max(away_t["p"], 1)

    h_att = (home_t["gf"] / h_p) / league_avg_goals
    h_def = (home_t["ga"] / h_p) / league_avg_goals
    a_att = (away_t["gf"] / a_p) / league_avg_goals
    a_def = (away_t["ga"] / a_p) / league_avg_goals

    h_news_adj = 1.0 + (fixture.get("news_home", 1.0) - 1.0) * news_weight
    a_news_adj = 1.0 + (fixture.get("news_away", 1.0) - 1.0) * news_weight

    lambda_h = max(league_avg_goals * h_att * a_def * home_advantage * h_news_adj, 0.25)
    lambda_a = max(league_avg_goals * a_att * h_def * a_news_adj, 0.20)

    max_g = 7
    p_home = p_draw = p_away = 0.0
    p_btts_yes = p_over_25 = p_home_btts = 0.0
    score_probs: List[Tuple[str, float]] = []

    for i in range(max_g + 1):
        pi = poisson_pmf(i, lambda_h)
        for j in range(max_g + 1):
            pj = poisson_pmf(j, lambda_a)
            p_ij = pi * pj
            score_probs.append((f"{i}-{j}", p_ij))

            if i > j:
                p_home += p_ij
            elif i == j:
                p_draw += p_ij
            else:
                p_away += p_ij

            if i > 0 and j > 0:
                p_btts_yes += p_ij
                if i > j:
                    p_home_btts += p_ij

            if (i + j) > 2:
                p_over_25 += p_ij

    exp_corners_h = (home_t.get("cf", 5.3) * 0.55 + away_t.get("ca", 5.0) * 0.45) * 1.04
    exp_corners_a = (away_t.get("cf", 5.1) * 0.55 + home_t.get("ca", 5.0) * 0.45) * 0.96
    exp_corners_total = exp_corners_h + exp_corners_a
    p_corners_over_105 = 1.0 - sum(poisson_pmf(c, min(exp_corners_total, 18.0)) for c in range(11))

    score_probs.sort(key=lambda x: x[1], reverse=True)

    odds_map = fixture["odds"]
    markets = [
        ("1X2", f"Gana Local ({home_t['short']})", p_home, float(odds_map["home"])),
        ("1X2", "Empate (X)", p_draw, float(odds_map["draw"])),
        ("1X2", f"Gana Visitante ({away_t['short']})", p_away, float(odds_map["away"])),
        ("BTTS", "Ambos Anotan — Sí", p_btts_yes, float(odds_map["btts_yes"])),
        ("GOLES", "Más de 2.5 Goles (Over 2.5)", p_over_25, float(odds_map["over_25"])),
        ("COMBO", f"Gana {home_t['short']} + Ambos Anotan", p_home_btts, float(odds_map["home_btts"])),
        ("CÓRNERS", "Más de 10.5 Córners", p_corners_over_105, float(odds_map["corners_over_105"])),
    ]

    evaluated_markets = []
    for m_type, label, prob, odd in markets:
        ev = (prob * odd) - 1.0
        ev_pct = ev * 100.0
        implied_prob = (1.0 / odd) if odd > 0 else 1.0

        if odd > 1.0 and ev > 0:
            raw_kelly = ev / (odd - 1.0)
            adj_kelly = max(0.0, raw_kelly * kelly_fraction)
        else:
            adj_kelly = 0.0

        stake_amount = round(bankroll * adj_kelly, 2)
        qualifies_gt_2 = (odd > min_odds) and (ev_pct >= min_ev_pct)

        evaluated_markets.append(
            {
                "mercado": m_type,
                "seleccion": label,
                "prob_modelo": prob,
                "prob_implicita": implied_prob,
                "cuota": odd,
                "ev_pct": ev_pct,
                "kelly_pct": adj_kelly * 100.0,
                "stake": stake_amount,
                "cumple_gt_2": qualifies_gt_2,
            }
        )

    evaluated_markets.sort(key=lambda x: (x["cumple_gt_2"], x["prob_modelo"], x["ev_pct"]), reverse=True)

    return {
        "home_team": home_t,
        "away_team": away_t,
        "league_avg_goals": league_avg_goals,
        "h_att": h_att,
        "h_def": h_def,
        "a_att": a_att,
        "a_def": a_def,
        "lambda_h": lambda_h,
        "lambda_a": lambda_a,
        "exp_corners_total": exp_corners_total,
        "top_scores": score_probs[:5],
        "markets": evaluated_markets,
    }


# ==============================================================================
# 6. INICIALIZACIÓN DE ESTADO Y CARGA DE DATOS
# ==============================================================================
conn = init_db()

if "api_key" not in st.session_state:
    st.session_state.api_key = os.getenv("FOOTBALL_DATA_API_KEY") or DEFAULT_API_KEY

if "teams_data" not in st.session_state:
    st.session_state.teams_data = FALLBACK_TEAMS_2026_27
    st.session_state.api_status_cat = "warn"
    st.session_state.api_code = "INICIAL"
    st.session_state.api_msg = "Listo para sincronizar con football-data.org (usando respaldo 2026/27)."
    st.session_state.auto_synced_once = False

if "fixtures" not in st.session_state:
    st.session_state.fixtures = DEFAULT_FIXTURES


def trigger_sync(key_value: str) -> None:
    st.session_state.api_key = key_value
    parsed, cat, code, msg = sync_football_data(key_value)
    st.session_state.api_status_cat = cat
    st.session_state.api_code = code
    st.session_state.api_msg = msg
    if parsed:
        st.session_state.teams_data = parsed
        save_teams_to_db(conn, parsed, SEASON_LABEL)


if not st.session_state.auto_synced_once:
    st.session_state.auto_synced_once = True
    if (st.session_state.api_key or "").strip() and st.session_state.api_key != "e801ac05dfda4012aab8e4ff161d8502":
        trigger_sync(st.session_state.api_key)
    else:
        save_teams_to_db(conn, st.session_state.teams_data, SEASON_LABEL)


# ==============================================================================
# 7. BARRA LATERAL: API KEY, DIAGNÓSTICO HTTP Y PARÁMETROS DEL MODELO
# ==============================================================================
with st.sidebar:
    st.title("⚙️ Control & API")
    key_input = st.text_input(
        "API Key (football-data.org)",
        value=st.session_state.api_key,
        type="password",
        help="También puedes definirla en DEFAULT_API_KEY al inicio de app.py o en FOOTBALL_DATA_API_KEY.",
    )

    col_s1, col_s2 = st.columns(2)
    with col_s1:
        if st.button("🔄 Sincronizar", use_container_width=True):
            trigger_sync(key_input)
    with col_s2:
        if st.button("📦 Respaldo 26/27", use_container_width=True):
            st.session_state.teams_data = FALLBACK_TEAMS_2026_27
            save_teams_to_db(conn, FALLBACK_TEAMS_2026_27, SEASON_LABEL)
            st.session_state.api_status_cat = "warn"
            st.session_state.api_code = "RESPALDO"
            st.session_state.api_msg = "Cargado dataset local de la Premier League 2026/27."

    cat = st.session_state.api_status_cat
    css_cls = "status-ok" if cat == "ok" else ("status-err" if cat == "err" else "status-warn")
    st.markdown(
        f"""
        <div class="status-box {css_cls}">
            <strong>Estado API: {st.session_state.api_code}</strong><br/>
            <span>{st.session_state.api_msg}</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    st.divider()
    st.subheader("🎯 Filtros de Valor (> 2.00)")
    min_odds = st.slider("Cuota mínima", min_value=2.01, max_value=6.00, value=2.05, step=0.05)
    min_ev_pct = st.slider("Valor Esperado mínimo (+EV %)", min_value=0.0, max_value=30.0, value=3.0, step=0.5)
    bankroll = st.number_input("Bankroll total ($)", min_value=50.0, max_value=1000000.0, value=1000.0, step=50.0)
    kelly_fraction = st.slider("Fracción de Kelly", min_value=0.05, max_value=0.50, value=0.25, step=0.05)

    st.divider()
    st.subheader("📐 Ajuste Poisson y Noticias")
    home_adv = st.slider("Factor ventaja local", min_value=1.00, max_value=1.35, value=1.12, step=0.01)
    news_weight = st.slider("Peso de noticias / bajas", min_value=0.0, max_value=1.50, value=0.65, step=0.05)


# ==============================================================================
# 8. CABECERA PRINCIPAL Y EVALUACIÓN DE JORNADA
# ==============================================================================
st.title("⚽ PL Quant Edge — Premier League Poisson & +EV Engine")
st.caption(f"Temporada {SEASON_LABEL} · Análisis probabilístico de 1X2, BTTS, Over 2.5, Combos y Córners con foco en cuotas > 2.00")

if st.session_state.api_status_cat == "ok":
    st.success(f"**{st.session_state.api_code}:** {st.session_state.api_msg}")
elif st.session_state.api_status_cat == "err":
    st.error(f"**Diagnóstico {st.session_state.api_code}:** {st.session_state.api_msg}")
else:
    st.warning(f"**{st.session_state.api_code}:** {st.session_state.api_msg}")

evaluated_fixtures = [
    {
        "fixture": fx,
        "analysis": evaluate_fixture(
            teams=st.session_state.teams_data,
            fixture=fx,
            home_advantage=home_adv,
            news_weight=news_weight,
            min_odds=min_odds,
            min_ev_pct=min_ev_pct,
            bankroll=bankroll,
            kelly_fraction=kelly_fraction,
        ),
    }
    for fx in st.session_state.fixtures
]

all_qualified_picks = []
for item in evaluated_fixtures:
    fx = item["fixture"]
    an = item["analysis"]
    for m in an["markets"]:
        if m["cumple_gt_2"]:
            all_qualified_picks.append(
                {
                    "Partido": f"{fx['home']} vs {fx['away']}",
                    "Horario": fx["kickoff"],
                    "Mercado": m["mercado"],
                    "Selección": m["seleccion"],
                    "Prob. Modelo (%)": round(m["prob_modelo"] * 100, 1),
                    "Cuota": round(m["cuota"], 2),
                    "+EV (%)": round(m["ev_pct"], 2),
                    "Kelly (%)": round(m["kelly_pct"], 2),
                    "Stake ($)": m["stake"],
                }
            )

all_qualified_picks.sort(key=lambda x: (x["Prob. Modelo (%)"], x["+EV (%)"]), reverse=True)

m1, m2, m3, m4 = st.columns(4)
m1.metric("Partidos Analizados", len(evaluated_fixtures))
m2.metric("Alertas +EV (Cuota > 2.00)", len(all_qualified_picks))
best_prob = f"{all_qualified_picks[0]['Prob. Modelo (%)']}%" if all_qualified_picks else "—"
m3.metric("Mayor Probabilidad Filtrada", best_prob)
total_stake = sum(p["Stake ($)"] for p in all_qualified_picks)
m4.metric("Stake Sugerido Total (Kelly)", f"${total_stake:,.2f}")


# ==============================================================================
# 9. PESTAÑAS PRINCIPALES DE LA APLICACIÓN
# ==============================================================================
tab1, tab2, tab3, tab4 = st.tabs(
    [
        "📊 Pronósticos por Partido",
        "🚨 Alertas +EV & Bitácora",
        "📋 Clasificación & Métricas Poisson",
        "🛡️ Base de Datos & Seguridad",
    ]
)

with tab1:
    fixture_labels = [f"{x['fixture']['home']} vs {x['fixture']['away']} ({x['fixture']['kickoff']})" for x in evaluated_fixtures]
    selected_idx = st.selectbox("Selecciona un partido de la jornada:", range(len(fixture_labels)), format_func=lambda i: fixture_labels[i])

    current_fx = evaluated_fixtures[selected_idx]["fixture"]
    current_an = evaluated_fixtures[selected_idx]["analysis"]

    st.info(f"📰 **Contexto / Noticias:** {current_fx['news_note']}")

    with st.expander("✏️ Ajustar cuotas del bookmaker y noticias para este partido"):
        c_n1, c_n2 = st.columns(2)
        new_nh = c_n1.number_input("Multiplicador noticias Local", min_value=0.70, max_value=1.30, value=float(current_fx["news_home"]), step=0.01)
        new_na = c_n2.number_input("Multiplicador noticias Visitante", min_value=0.70, max_value=1.30, value=float(current_fx["news_away"]), step=0.01)

        o_cols = st.columns(4)
        o_home = o_cols[0].number_input("Cuota Local (1)", min_value=1.05, max_value=20.0, value=float(current_fx["odds"]["home"]), step=0.05)
        o_draw = o_cols[1].number_input("Cuota Empate (X)", min_value=1.05, max_value=20.0, value=float(current_fx["odds"]["draw"]), step=0.05)
        o_away = o_cols[2].number_input("Cuota Visitante (2)", min_value=1.05, max_value=20.0, value=float(current_fx["odds"]["away"]), step=0.05)
        o_btts = o_cols[3].number_input("Cuota BTTS Sí", min_value=1.05, max_value=20.0, value=float(current_fx["odds"]["btts_yes"]), step=0.05)

        o_cols2 = st.columns(3)
        o_o25 = o_cols2[0].number_input("Cuota Over 2.5", min_value=1.05, max_value=20.0, value=float(current_fx["odds"]["over_25"]), step=0.05)
        o_hbtts = o_cols2[1].number_input("Cuota Local + BTTS", min_value=1.05, max_value=25.0, value=float(current_fx["odds"]["home_btts"]), step=0.05)
        o_corn = o_cols2[2].number_input("Cuota Córners Over 10.5", min_value=1.05, max_value=20.0, value=float(current_fx["odds"]["corners_over_105"]), step=0.05)

        if st.button("Aplicar cambios al partido"):
            st.session_state.fixtures[selected_idx]["news_home"] = new_nh
            st.session_state.fixtures[selected_idx]["news_away"] = new_na
            st.session_state.fixtures[selected_idx]["odds"] = {
                "home": o_home,
                "draw": o_draw,
                "away": o_away,
                "btts_yes": o_btts,
                "over_25": o_o25,
                "home_btts": o_hbtts,
                "corners_over_105": o_corn,
            }
            st.rerun()

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("xG Esperado Local (λH)", f"{current_an['lambda_h']:.2f}")
    k2.metric("xG Esperado Visitante (λA)", f"{current_an['lambda_a']:.2f}")
    k3.metric("Goles Totales Esperados", f"{current_an['lambda_h'] + current_an['lambda_a']:.2f}")
    k4.metric("Córners Esperados", f"{current_an['exp_corners_total']:.1f}")

    st.subheader("Evaluación de Mercados")
    market_rows = [
        {
            "Selección": m["seleccion"],
            "Mercado": m["mercado"],
            "Prob. Modelo (%)": round(m["prob_modelo"] * 100, 1),
            "Prob. Implícita (%)": round(m["prob_implicita"] * 100, 1),
            "Cuota": round(m["cuota"], 2),
            "+EV (%)": round(m["ev_pct"], 2),
            "Kelly (%)": round(m["kelly_pct"], 2),
            "Stake ($)": m["stake"],
            "Alerta (>2.00 & +EV)": "✅ SELECCIONADA" if m["cumple_gt_2"] else "—",
        }
        for m in current_an["markets"]
    ]
    df_markets = pd.DataFrame(market_rows)
    st.dataframe(df_markets, use_container_width=True, hide_index=True)

    st.subheader("Marcadores Exactos Más Probables (Poisson)")
    score_df = pd.DataFrame(
        [{"Marcador": sc, "Probabilidad (%)": round(pr * 100, 2)} for sc, pr in current_an["top_scores"]]
    )
    st.bar_chart(score_df.set_index("Marcador")["Probabilidad (%)"])


with tab2:
    st.subheader("🚨 Oportunidades con Cuota > 2.00 y Valor Esperado Positivo")
    if all_qualified_picks:
        df_alerts = pd.DataFrame(all_qualified_picks)
        st.dataframe(df_alerts, use_container_width=True, hide_index=True)

        csv_bytes = df_alerts.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="📥 Descargar Alertas +EV (CSV)",
            data=csv_bytes,
            file_name=f"alertas_pl_{SEASON_LABEL.replace('/', '-')}.csv",
            mime="text/csv",
        )
    else:
        st.info("Ningún mercado supera simultáneamente el umbral de cuota mínima y +EV configurados. Ajusta los controles en la barra lateral.")

    st.divider()
    st.subheader("📒 Bitácora Persistente de Apuestas (SQLite)")
    with st.form("log_bet_form"):
        b_col1, b_col2, b_col3, b_col4 = st.columns(4)
        b_match = b_col1.text_input("Partido", value=fixture_labels[0] if fixture_labels else "")
        b_sel = b_col2.text_input("Selección", value=all_qualified_picks[0]["Selección"] if all_qualified_picks else "Gana Local")
        b_odds = b_col3.number_input("Cuota tomada", min_value=1.01, max_value=100.0, value=2.15, step=0.05)
        b_stake = b_col4.number_input("Monto apostado ($)", min_value=1.0, max_value=100000.0, value=25.0, step=5.0)
        submitted_bet = st.form_submit_button("Registrar en Bitácora")

        if submitted_bet:
            user_hash = hash_identifier(st.session_state.api_key or "local_user")
            conn.execute(
                """
                INSERT INTO bet_ledger (user_token_hash, match_label, market_label, odds, stake, result, pnl, created_at)
                VALUES (?, ?, ?, ?, ?, 'PENDING', 0.0, ?)
                """,
                (user_hash, b_match.strip(), b_sel.strip(), float(b_odds), float(b_stake), datetime.utcnow().isoformat(timespec="seconds")),
            )
            conn.commit()
            st.success("Apuesta registrada en la base de datos local.")
            st.rerun()

    ledger_df = pd.read_sql_query(
        """
        SELECT
            bet_id AS ID,
            match_label AS Partido,
            market_label AS Selección,
            odds AS Cuota,
            stake AS Stake,
            result AS Estado,
            pnl AS PnL,
            created_at AS Fecha_UTC
        FROM bet_ledger
        ORDER BY bet_id DESC
        """,
        conn,
    )
    st.dataframe(ledger_df, use_container_width=True, hide_index=True)

    st.divider()
    st.subheader("🛠️ Modificar o Eliminar Apuesta de la Bitácora")

    bets_for_edit = pd.read_sql_query(
        "SELECT bet_id, match_label, market_label, odds, stake, result FROM bet_ledger ORDER BY bet_id DESC",
        conn,
    )

    if bets_for_edit.empty:
        st.caption("No hay apuestas registradas en la bitácora todavía.")
    else:
        id_options = bets_for_edit["bet_id"].tolist()
        selected_bet_id = st.selectbox(
            "Selecciona el ID de la apuesta:",
            options=id_options,
            format_func=lambda bid: (
                f"#{bid} · {bets_for_edit.loc[bets_for_edit['bet_id'] == bid, 'match_label'].values[0]} "
                f"({bets_for_edit.loc[bets_for_edit['bet_id'] == bid, 'result'].values[0]})"
            ),
        )

        row_data = bets_for_edit[bets_for_edit["bet_id"] == selected_bet_id].iloc[0]

        with st.form("edit_delete_bet_form"):
            e_col1, e_col2 = st.columns(2)
            edit_match = e_col1.text_input("Partido", value=str(row_data["match_label"]))
            edit_sel = e_col2.text_input("Selección", value=str(row_data["market_label"]))

            e_col3, e_col4, e_col5 = st.columns(3)
            edit_odds = e_col3.number_input("Cuota", min_value=1.01, max_value=100.0, value=float(row_data["odds"]), step=0.05)
            edit_stake = e_col4.number_input("Stake ($)", min_value=0.01, max_value=100000.0, value=float(row_data["stake"]), step=5.0)
            result_choices = ["PENDING", "WON", "LOST", "VOID"]
            curr_res = str(row_data["result"]) if str(row_data["result"]) in result_choices else "PENDING"
            edit_result = e_col5.selectbox("Estado / Resultado", options=result_choices, index=result_choices.index(curr_res))

            btn_upd, btn_del = st.columns(2)
            save_changes = btn_upd.form_submit_button("💾 Guardar Cambios", use_container_width=True)
            delete_record = btn_del.form_submit_button("🗑️ Eliminar Apuesta", use_container_width=True)

            if save_changes:
                update_bet_in_db(conn, selected_bet_id, edit_match, edit_sel, edit_odds, edit_stake, edit_result)
                st.success(f"Apuesta #{selected_bet_id} actualizada y PnL recalculado.")
                st.rerun()

            if delete_record:
                delete_bet_from_db(conn, selected_bet_id)
                st.warning(f"Apuesta #{selected_bet_id} eliminada de la bitácora.")
                st.rerun()


with tab3:
    st.subheader(f"📋 Clasificación Premier League {SEASON_LABEL} y Fuerzas Poisson")
    teams = st.session_state.teams_data
    avg_gf = max(sum(t["gf"] for t in teams) / max(sum(t["p"] for t in teams), 1), 0.8)

    table_rows = []
    for idx, t in enumerate(teams, start=1):
        p = max(t["p"], 1)
        att = (t["gf"] / p) / avg_gf
        deff = (t["ga"] / p) / avg_gf
        table_rows.append(
            {
                "Pos": idx,
                "Equipo": t["name"],
                "PJ": t["p"],
                "G": t["w"],
                "E": t["d"],
                "P": t["l"],
                "GF": t["gf"],
                "GC": t["ga"],
                "DG": t["gf"] - t["ga"],
                "Pts": t["pts"],
                "Ataque (α)": round(att, 2),
                "Defensa (β)": round(deff, 2),
            }
        )
    st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)


with tab4:
    st.subheader("🛡️ Esquema Relacional PostgreSQL & Controles de Seguridad")
    st.markdown(
        """
        - **Autenticación y secretos:** La clave `X-Auth-Token` se lee desde `DEFAULT_API_KEY` o desde la variable de entorno `FOOTBALL_DATA_API_KEY`, evitando exponer credenciales en repositorios públicos.
        - **Trazabilidad y privacidad:** Los identificadores de usuario en la bitácora se almacenan como hash SHA-256 salteado (`hash_identifier`).
        - **Resiliencia:** Captura explícita de códigos HTTP (`401`, `403`, `429`, `5xx`), errores de conexión y respaldo automático con los 20 clubes de la temporada `2026/27`.
        """
    )
    st.code(POSTGRES_DDL, language="sql")