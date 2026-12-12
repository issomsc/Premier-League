import hashlib
import itertools
import math
import os
import sqlite3
import unicodedata
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import streamlit as st

# ==============================================================================
# 1. CONFIGURACIÓN INICIAL, COMPETICIONES Y RESOLUCIÓN DE CREDENCIALES
# ==============================================================================
DEFAULT_API_KEY = "e801ac05dfda4012aab8e4ff161d8502"
BASE_API_URL = "https://api.football-data.org/v4"
DB_PATH = "pl_quant_edge_live.db"

COMPETICIONES: Dict[str, str] = {
    "Premier League": "PL",
    "La Liga (España)": "PD",
    "Serie A (Italia)": "SA",
    "Bundesliga (Alemania)": "BL1",
    "Ligue 1 (Francia)": "FL1",
    "Champions League": "CL",
}

ESTADOS_POR_JUGAR = {"SCHEDULED", "TIMED", "IN_PLAY", "PAUSED"}

st.set_page_config(
    page_title="Quant Edge | 1X2 Multi-League Engine",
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
            font-size: 0.88rem;
            border: 1px solid #334155;
            background-color: #0f172a;
            margin-bottom: 12px;
            word-break: break-word;
        }
        .status-ok { border-color: #10b981; color: #6ee7b7; }
        .status-err { border-color: #ef4444; color: #fca5a5; }
    </style>
    """,
    unsafe_allow_html=True,
)


def resolve_api_key_with_source() -> Tuple[str, str]:
    """Devuelve (token, origen) buscando en st.secrets, entorno o DEFAULT_API_KEY."""
    try:
        secret_val = str(st.secrets.get("FOOTBALL_DATA_API_KEY", "")).strip()
        if secret_val:
            return secret_val, "st.secrets"
    except Exception:
        pass

    env_val = (os.getenv("FOOTBALL_DATA_API_KEY") or "").strip()
    if env_val:
        return env_val, "os.getenv"

    default_val = (DEFAULT_API_KEY or "").strip()
    if default_val and default_val != "e801ac05dfda4012aab8e4ff161d8502":
        return default_val, "DEFAULT_API_KEY"

    return "", "NINGUNA"


def mask_api_key(key: str) -> str:
    cleaned = (key or "").strip()
    if not cleaned:
        return "NO CONFIGURADA"
    if len(cleaned) <= 8:
        return f"{cleaned[:2]}*** (len={len(cleaned)})"
    return f"{cleaned[:4]}...{cleaned[-4:]} (len={len(cleaned)})"


# ==============================================================================
# 2. BASE DE DATOS LOCAL PARA BITÁCORA (SQLITE)
# ==============================================================================
def init_ledger_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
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
# 3. CARGA Y EMPAREJAMIENTO DE CUOTAS 1X2 DESDE CSV
# ==============================================================================
def normalize_team_name(name: str) -> str:
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    text = text.lower().strip()
    for token in [
        "fc",
        "afc",
        "cf",
        "ac",
        "as",
        "ssc",
        "rc",
        "1.",
        "&",
        "and",
        "united",
        "city",
        "albion",
        "wanderers",
        "hotspur",
        "saint-germain",
    ]:
        text = text.replace(f" {token}", " ").replace(f"{token} ", " ")
    return " ".join(text.split())


def apply_csv_odds_to_fixtures(fixtures: List[Dict[str, Any]], df_csv: pd.DataFrame) -> Tuple[List[Dict[str, Any]], int]:
    """Actualiza cuotas 1X2 (home, draw, away) en fixtures a partir de un DataFrame CSV."""
    col_map = {str(c).strip().lower(): c for c in df_csv.columns}

    home_col = col_map.get("home_team") or col_map.get("home") or col_map.get("local")
    away_col = col_map.get("away_team") or col_map.get("away") or col_map.get("visitante")

    odd_1_col = col_map.get("home") or col_map.get("home_odds") or col_map.get("1") or col_map.get("odds_1")
    odd_x_col = col_map.get("draw") or col_map.get("draw_odds") or col_map.get("x") or col_map.get("odds_x")
    odd_2_col = col_map.get("away") or col_map.get("away_odds") or col_map.get("2") or col_map.get("odds_2")

    if not all([home_col, away_col, odd_1_col, odd_x_col, odd_2_col]):
        raise ValueError(
            "El CSV debe incluir columnas para equipos (home_team, away_team) y cuotas 1X2 (home, draw, away)."
        )

    csv_lookup: Dict[Tuple[str, str], Dict[str, float]] = {}
    for _, row in df_csv.iterrows():
        h_norm = normalize_team_name(str(row[home_col]))
        a_norm = normalize_team_name(str(row[away_col]))
        if not h_norm or not a_norm:
            continue
        try:
            o1 = float(row[odd_1_col])
            ox = float(row[odd_x_col])
            o2 = float(row[odd_2_col])
        except (TypeError, ValueError):
            continue

        if o1 > 1.0 and ox > 1.0 and o2 > 1.0:
            csv_lookup[(h_norm, a_norm)] = {"home": o1, "draw": ox, "away": o2}

    matched_count = 0
    updated_fixtures: List[Dict[str, Any]] = []
    for fx in fixtures:
        fx_copy = {**fx, "odds": {**fx["odds"]}}
        key = (normalize_team_name(fx["home"]), normalize_team_name(fx["away"]))
        if key in csv_lookup:
            fx_copy["odds"]["home"] = csv_lookup[key]["home"]
            fx_copy["odds"]["draw"] = csv_lookup[key]["draw"]
            fx_copy["odds"]["away"] = csv_lookup[key]["away"]
            matched_count += 1
        updated_fixtures.append(fx_copy)

    return updated_fixtures, matched_count


def build_csv_template(fixtures: List[Dict[str, Any]]) -> bytes:
    rows = [
        {
            "competition": fx.get("competition_code", ""),
            "matchday": fx.get("matchday", ""),
            "home_team": fx["home"],
            "away_team": fx["away"],
            "home": fx["odds"]["home"],
            "draw": fx["odds"]["draw"],
            "away": fx["odds"]["away"],
        }
        for fx in fixtures
    ]
    return pd.DataFrame(rows).to_csv(index=False).encode("utf-8")


# ==============================================================================
# 4. CONSULTA ESTRICTA A FOOTBALL-DATA API (MULTI-LIGA + JORNADA POR JUGAR)
# ==============================================================================
def _parse_http_error(resp: requests.Response, endpoint_name: str) -> Tuple[str, str]:
    code = resp.status_code
    api_detail = resp.reason or "Sin detalle"
    raw_snippet = ""
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            api_detail = payload.get("message") or payload.get("error") or api_detail
    except ValueError:
        raw_snippet = (resp.text or "")[:180].strip()

    explanations = {
        400: f"[{endpoint_name}] Solicitud mal formada (400): {api_detail}",
        401: f"[{endpoint_name}] Token rechazado o inválido (401): {api_detail}",
        403: f"[{endpoint_name}] Acceso denegado a la competición/recurso (403): {api_detail}",
        404: f"[{endpoint_name}] Recurso no encontrado (404): {api_detail}",
        429: f"[{endpoint_name}] Límite de peticiones superado (429): {api_detail}",
    }
    base_msg = explanations.get(code, f"[{endpoint_name}] HTTP {code}: {api_detail}")
    if raw_snippet:
        base_msg = f"{base_msg} | Respuesta: {raw_snippet}"
    return f"HTTP {code}", base_msg


@st.cache_data(ttl=300, show_spinner=False)
def _cached_competition_request(api_key: str, comp_code: str) -> Tuple[bool, str, str, Dict[str, Any]]:
    standings_url = f"{BASE_API_URL}/competitions/{comp_code}/standings"
    matches_url = f"{BASE_API_URL}/competitions/{comp_code}/matches"

    headers = {
        "X-Auth-Token": api_key,
        "Accept": "application/json",
    }
    session = requests.Session()

    try:
        r_standings = session.get(standings_url, headers=headers, timeout=15)
    except requests.exceptions.SSLError as exc:
        return False, "ERROR SSL / CERTIFICADO", f"Fallo TLS/SSL en {standings_url}: {exc}", {}
    except requests.exceptions.ConnectionError as exc:
        return False, "ERROR DE RED / CONEXIÓN", f"No se pudo conectar a {standings_url}: {exc}", {}
    except requests.exceptions.Timeout:
        return False, "TIMEOUT DE RED", f"Tiempo de espera agotado (15s) en {standings_url}.", {}
    except requests.exceptions.RequestException as exc:
        return False, "ERROR DE PETICIÓN", f"Error inesperado en /standings: {exc}", {}

    if r_standings.status_code != 200:
        code_str, detail = _parse_http_error(r_standings, f"STANDINGS {comp_code}")
        return False, code_str, detail, {}

    try:
        standings_json = r_standings.json()
    except ValueError as exc:
        return False, "JSON INVÁLIDO", f"Error al decodificar JSON de /standings: {exc}", {}

    teams: List[Dict[str, Any]] = []
    seen_team_ids = set()

    for grp in standings_json.get("standings", []):
        if grp.get("type") == "TOTAL" or len(standings_json.get("standings", [])) == 1:
            for row in grp.get("table", []):
                t_info = row.get("team") or {}
                tid = int(t_info.get("id", 0))
                if tid in seen_team_ids and tid != 0:
                    continue
                seen_team_ids.add(tid)
                name = t_info.get("name", "Equipo")
                short = (t_info.get("tla") or name[:3]).upper()
                teams.append(
                    {
                        "api_id": tid,
                        "name": name,
                        "short": short,
                        "p": int(row.get("playedGames", 0)),
                        "w": int(row.get("won", 0)),
                        "d": int(row.get("draw", 0)),
                        "l": int(row.get("lost", 0)),
                        "gf": int(row.get("goalsFor", 0)),
                        "ga": int(row.get("goalsAgainst", 0)),
                        "pts": int(row.get("points", 0)),
                    }
                )
            if teams:
                break

    season_info = standings_json.get("season") or {}
    current_matchday = season_info.get("currentMatchday")

    matches_params: Dict[str, Any] = {}
    if current_matchday is not None and comp_code != "CL":
        matches_params["matchday"] = int(current_matchday)

    try:
        r_matches = session.get(matches_url, headers=headers, params=matches_params, timeout=15)
    except requests.exceptions.SSLError as exc:
        return False, "ERROR SSL / CERTIFICADO", f"Fallo TLS/SSL en {matches_url}: {exc}", {}
    except requests.exceptions.ConnectionError as exc:
        return False, "ERROR DE RED / CONEXIÓN", f"No se pudo conectar a {matches_url}: {exc}", {}
    except requests.exceptions.Timeout:
        return False, "TIMEOUT DE RED", f"Tiempo de espera agotado (15s) en {matches_url}.", {}
    except requests.exceptions.RequestException as exc:
        return False, "ERROR DE PETICIÓN", f"Error inesperado en /matches: {exc}", {}

    if r_matches.status_code != 200:
        code_str, detail = _parse_http_error(r_matches, f"MATCHES {comp_code}")
        return False, code_str, detail, {}

    try:
        matches_json = r_matches.json()
    except ValueError as exc:
        return False, "JSON INVÁLIDO", f"Error al decodificar JSON de /matches: {exc}", {}

    raw_matches = matches_json.get("matches", [])

    # Filtrar estrictamente partidos de la jornada por jugar (pendientes / en juego, sin finalizados)
    pending_matches = [m for m in raw_matches if m.get("status") in ESTADOS_POR_JUGAR]

    if current_matchday is not None:
        md_pending = [m for m in pending_matches if m.get("matchday") == current_matchday]
        if md_pending:
            selected_matches = md_pending
        else:
            # Si ya no quedan pendientes en currentMatchday, tomar la siguiente jornada con partidos por jugar
            future_mds = sorted(
                {m.get("matchday") for m in pending_matches if isinstance(m.get("matchday"), int) and m.get("matchday") > current_matchday}
            )
            if future_mds:
                next_md = future_mds[0]
                current_matchday = next_md
                selected_matches = [m for m in pending_matches if m.get("matchday") == next_md]
            else:
                selected_matches = pending_matches
    else:
        # En Champions League o competiciones sin currentMatchday, tomar la próxima jornada/etapa con partidos por jugar
        pending_mds = sorted({m.get("matchday") for m in pending_matches if isinstance(m.get("matchday"), int)})
        if pending_mds:
            current_matchday = pending_mds[0]
            selected_matches = [m for m in pending_matches if m.get("matchday") == current_matchday]
        else:
            selected_matches = pending_matches

    # Si no hay equipos en clasificación (p. ej., fases eliminatorias de CL), construir base mínima desde partidos
    if not teams and selected_matches:
        t_names = {}
        for m in selected_matches:
            for side in ("homeTeam", "awayTeam"):
                ti = m.get(side) or {}
                nm = ti.get("name")
                if nm and nm not in t_names:
                    t_names[nm] = {
                        "api_id": int(ti.get("id", 0)),
                        "name": nm,
                        "short": (ti.get("tla") or nm[:3]).upper(),
                        "p": 1,
                        "w": 0,
                        "d": 0,
                        "l": 0,
                        "gf": 1,
                        "ga": 1,
                        "pts": 0,
                    }
        teams = list(t_names.values())

    fixtures: List[Dict[str, Any]] = []
    for idx, m in enumerate(selected_matches, start=1):
        home_name = ((m.get("homeTeam") or {}).get("name")) or "Local"
        away_name = ((m.get("awayTeam") or {}).get("name")) or "Visitante"
        utc_raw = (m.get("utcDate") or "")[:16].replace("T", " ")
        matchday = m.get("matchday", current_matchday or "—")
        stage = m.get("stage") or ""
        status = m.get("status", "TIMED")

        fixtures.append(
            {
                "id": f"{comp_code}-M-{m.get('id', idx)}",
                "competition_code": comp_code,
                "matchday": matchday,
                "stage": stage,
                "status": status,
                "home": home_name,
                "away": away_name,
                "kickoff": f"{utc_raw} UTC" if utc_raw else "Fecha por confirmar",
                "news_home": 1.00,
                "news_away": 1.00,
                "news_note": f"{comp_code} · Jornada {matchday}" + (f" ({stage})" if stage else "") + f" · {status}.",
                "odds": {
                    "home": 2.15,
                    "draw": 3.50,
                    "away": 3.20,
                },
            }
        )

    start_yr = (season_info.get("startDate") or "")[:4]
    end_yr = (season_info.get("endDate") or "")[2:4]
    season_label = f"{start_yr}/{end_yr}" if start_yr and end_yr else "Actual"

    if not fixtures:
        return (
            True,
            "HTTP 200 · SIN PENDIENTES",
            f"Conexión activa ({comp_code} · Temp. {season_label}), sin partidos pendientes por jugar en la jornada actual.",
            {
                "competition_code": comp_code,
                "season": season_label,
                "matchday": current_matchday,
                "teams": teams,
                "fixtures": [],
            },
        )

    return (
        True,
        "HTTP 200",
        f"Conexión activa ({comp_code} · Jornada {current_matchday or '—'} · {len(fixtures)} partidos por jugar · Temp. {season_label}).",
        {
            "competition_code": comp_code,
            "season": season_label,
            "matchday": current_matchday,
            "teams": teams,
            "fixtures": fixtures,
        },
    )


def fetch_live_data(api_key: str, comp_code: str) -> Tuple[bool, str, str, Dict[str, Any]]:
    clean_key = (api_key or "").strip()
    if not clean_key:
        return (
            False,
            "SIN API KEY",
            "Configura FOOTBALL_DATA_API_KEY en .streamlit/secrets.toml, en el entorno o en DEFAULT_API_KEY.",
            {},
        )
    return _cached_competition_request(clean_key, comp_code)


# ==============================================================================
# 5. MOTOR MATEMÁTICO POISSON EXCLUSIVO 1X2, CUOTA JUSTA, +EV, KELLY Y PARLAYS
# ==============================================================================
def poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def calculate_fair_odds(prob: float, min_prob: float = 1e-4) -> Optional[float]:
    if prob is None or prob < min_prob:
        return None
    return round(1.0 / prob, 2)


def evaluate_fixture_1x2(
    teams: List[Dict[str, Any]],
    fixture: Dict[str, Any],
    home_advantage: float = 1.12,
    news_weight: float = 0.65,
    min_odds: float = 2.01,
    min_ev_pct: float = 3.0,
    bankroll: float = 1000.0,
    kelly_fraction: float = 0.25,
) -> Dict[str, Any]:
    by_name = {t["name"]: t for t in teams}
    fallback_team = {"name": fixture["home"], "short": fixture["home"][:3].upper(), "p": 1, "gf": 1, "ga": 1}
    home_t = by_name.get(fixture["home"], teams[0] if teams else fallback_team)
    away_t = by_name.get(fixture["away"], teams[0] if teams else fallback_team)

    total_played = sum(max(t["p"], 1) for t in teams) if teams else 2
    total_goals = sum(t["gf"] for t in teams) if teams else 2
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

    score_probs.sort(key=lambda x: x[1], reverse=True)

    odds_map = fixture["odds"]
    markets_1x2 = [
        ("1X2", f"Gana Local ({home_t['short']})", p_home, float(odds_map["home"])),
        ("1X2", "Empate (X)", p_draw, float(odds_map["draw"])),
        ("1X2", f"Gana Visitante ({away_t['short']})", p_away, float(odds_map["away"])),
    ]

    evaluated_markets = []
    for m_type, label, prob, odd in markets_1x2:
        fair_odd = calculate_fair_odds(prob)
        ev = (prob * odd) - 1.0
        ev_pct = ev * 100.0
        implied_prob = (1.0 / odd) if odd > 0 else 1.0
        edge_vs_fair_pct = ((odd / fair_odd) - 1.0) * 100.0 if fair_odd else 0.0

        if odd > 1.0 and ev > 0:
            raw_kelly = ev / (odd - 1.0)
            adj_kelly = max(0.0, raw_kelly * kelly_fraction)
        else:
            adj_kelly = 0.0

        stake_amount = round(bankroll * adj_kelly, 2)
        qualifies = (odd > min_odds) and (ev_pct >= min_ev_pct)

        evaluated_markets.append(
            {
                "mercado": m_type,
                "seleccion": label,
                "prob_modelo": prob,
                "prob_implicita": implied_prob,
                "cuota_justa": fair_odd,
                "cuota": odd,
                "edge_justa_pct": edge_vs_fair_pct,
                "ev_pct": ev_pct,
                "kelly_pct": adj_kelly * 100.0,
                "stake": stake_amount,
                "cumple": qualifies,
            }
        )

    evaluated_markets.sort(key=lambda x: (x["cumple"], x["prob_modelo"], x["ev_pct"]), reverse=True)

    return {
        "home_team": home_t,
        "away_team": away_t,
        "lambda_h": lambda_h,
        "lambda_a": lambda_a,
        "top_scores": score_probs[:5],
        "markets": evaluated_markets,
    }


def build_combo_picks(
    evaluated_fixtures: List[Dict[str, Any]],
    combo_size: int,
    bankroll: float = 1000.0,
    kelly_fraction: float = 0.25,
    only_ev_positive: bool = False,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """Genera combinadas de 2 o 3 selecciones de distintos partidos con probabilidad conjunta."""
    leg_pool: List[Dict[str, Any]] = []
    for item in evaluated_fixtures:
        fx = item["fixture"]
        match_label = f"{fx['home']} vs {fx['away']}"
        best_leg = None
        for m in item["analysis"]["markets"]:
            if only_ev_positive and m["ev_pct"] <= 0:
                continue
            cand = {
                "fixture_id": fx["id"],
                "partido": match_label,
                "seleccion": m["seleccion"],
                "prob": float(m["prob_modelo"]),
                "cuota": float(m["cuota"]),
                "ev_pct": float(m["ev_pct"]),
                "cumple": bool(m["cumple"]),
            }
            if best_leg is None or (cand["cumple"], cand["ev_pct"], cand["prob"]) > (
                best_leg["cumple"],
                best_leg["ev_pct"],
                best_leg["prob"],
            ):
                best_leg = cand
        if best_leg is not None:
            leg_pool.append(best_leg)

    if len(leg_pool) < combo_size:
        return []

    combos: List[Dict[str, Any]] = []
    for group in itertools.combinations(leg_pool, combo_size):
        joint_prob = 1.0
        combo_odds = 1.0
        for g in group:
            joint_prob *= g["prob"]
            combo_odds *= g["cuota"]

        fair_combo_odds = calculate_fair_odds(joint_prob)
        ev = (joint_prob * combo_odds) - 1.0
        ev_pct = ev * 100.0

        if only_ev_positive and ev <= 0:
            continue

        if combo_odds > 1.0 and ev > 0:
            raw_kelly = ev / (combo_odds - 1.0)
            adj_kelly = max(0.0, raw_kelly * kelly_fraction)
        else:
            adj_kelly = 0.0

        stake_amt = round(bankroll * adj_kelly, 2)
        summary_matches = " | ".join(f"{g['partido']}: {g['seleccion']} (@{g['cuota']:.2f})" for g in group)
        short_legs = " + ".join(
            f"{g['partido'].split(' vs ')[0][:8]}/{g['partido'].split(' vs ')[-1][:8]} ({g['seleccion'].split(' ')[0]})"
            for g in group
        )

        combos.append(
            {
                "Tipo": f"Combinada {combo_size}x",
                "Partidos y Selecciones": summary_matches,
                "Etiqueta Corta": short_legs,
                "Prob. Conjunta (%)": round(joint_prob * 100.0, 2),
                "Cuota Justa": fair_combo_odds if fair_combo_odds is not None else "—",
                "Cuota Total": round(combo_odds, 2),
                "+EV (%)": round(ev_pct, 2),
                "Kelly (%)": round(adj_kelly * 100.0, 2),
                "Stake ($)": stake_amt,
                "_raw_stake": stake_amt,
                "_raw_odds": round(combo_odds, 2),
                "_raw_summary": summary_matches,
            }
        )

    combos.sort(key=lambda x: (x["+EV (%)"], x["Prob. Conjunta (%)"]), reverse=True)
    return combos[:limit]


# ==============================================================================
# 6. RESOLUCIÓN AUTOMÁTICA, SELECCIÓN DE LIGA Y DIAGNÓSTICO DE ENTORNO
# ==============================================================================
conn = init_ledger_db()
resolved_token, token_source = resolve_api_key_with_source()

if "selected_league_name" not in st.session_state:
    st.session_state.selected_league_name = "Premier League"
if "draft_bet" not in st.session_state:
    st.session_state.draft_bet = None
if "jump_to_ledger" not in st.session_state:
    st.session_state.jump_to_ledger = False

with st.sidebar:
    st.title("🔌 Conexión & Liga")

    selected_league_name = st.selectbox(
        "Competición",
        options=list(COMPETICIONES.keys()),
        index=list(COMPETICIONES.keys()).index(st.session_state.selected_league_name),
        key="league_selector",
    )
    if selected_league_name != st.session_state.selected_league_name:
        st.session_state.selected_league_name = selected_league_name

    if st.button("🔄 Actualizar datos de la API", use_container_width=True):
        _cached_competition_request.clear()
        st.rerun()

    selected_comp_code = COMPETICIONES[selected_league_name]

    with st.expander("🛠️ Diagnóstico de Credenciales y Ruta", expanded=False):
        st.caption(f"**Ruta de ejecución:** `{os.getcwd()}`")
        st.caption(f"**Archivo actual:** `{__file__}`")
        st.caption(f"**Origen detectado:** `{token_source}`")
        st.caption(f"**Longitud del token:** `{len(resolved_token)}`")

    st.caption(f"Token activo: `{mask_api_key(resolved_token)}`")

    ok, code_str, detail, payload = fetch_live_data(resolved_token, selected_comp_code)
    st.session_state.api_key = resolved_token
    st.session_state.connected = ok
    st.session_state.status_code = code_str
    st.session_state.status_detail = detail

    # Mantener caché de ajustes manuales por competición
    if "league_fixtures_cache" not in st.session_state:
        st.session_state.league_fixtures_cache = {}

    if ok:
        if selected_comp_code not in st.session_state.league_fixtures_cache:
            st.session_state.league_fixtures_cache[selected_comp_code] = payload["fixtures"]
        st.session_state.live_payload = payload

    box_cls = "status-ok" if ok else "status-err"
    st.markdown(
        f"""
        <div class="status-box {box_cls}">
            <strong>{code_str}</strong><br/>
            <span>{detail}</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if ok:
        st.divider()
        st.subheader("🎯 Filtros 1X2 (> 2.00 & +EV)")
        min_odds = st.slider("Cuota mínima", min_value=2.01, max_value=6.00, value=2.05, step=0.05)
        min_ev_pct = st.slider("Valor Esperado mínimo (+EV %)", min_value=0.0, max_value=30.0, value=3.0, step=0.5)
        bankroll = st.number_input("Bankroll ($)", min_value=50.0, max_value=1000000.0, value=1000.0, step=50.0)
        kelly_fraction = st.slider("Fracción de Kelly", min_value=0.05, max_value=0.50, value=0.25, step=0.05)

        st.divider()
        st.subheader("📐 Ajuste Poisson y Noticias")
        home_adv = st.slider("Factor ventaja local", min_value=1.00, max_value=1.35, value=1.12, step=0.01)
        news_weight = st.slider("Peso noticias / bajas", min_value=0.0, max_value=1.50, value=0.65, step=0.05)


def stage_bet_for_ledger(pick: Dict[str, Any]) -> None:
    """Carga un pick simple o combinado en el borrador de la bitácora y sincroniza los inputs."""
    if "Partidos y Selecciones" in pick:
        match_str = f"{pick['Tipo']} · {pick['Etiqueta Corta']}"
        sel_str = str(pick["Partidos y Selecciones"])
        odds_val = max(1.01, min(100.0, float(pick["_raw_odds"])))
        stake_val = float(pick["_raw_stake"]) if float(pick["_raw_stake"]) > 0 else 15.0
    else:
        match_str = str(pick["Partido"])
        sel_str = f"{pick['Mercado']} · {pick['Selección']}"
        odds_val = max(1.01, min(100.0, float(pick["Cuota"])))
        stake_val = float(pick["Stake ($)"]) if float(pick["Stake ($)"]) > 0 else 25.0

    st.session_state.draft_bet = {
        "match": match_str,
        "selection": sel_str,
        "odds": odds_val,
        "stake": stake_val,
    }
    st.session_state["add_bet_match"] = match_str
    st.session_state["add_bet_sel"] = sel_str
    st.session_state["add_bet_odds"] = odds_val
    st.session_state["add_bet_stake"] = stake_val
    st.session_state.jump_to_ledger = True


# ==============================================================================
# 7. BLOQUEO TOTAL SI NO HAY CONEXIÓN EXITOSA CON LA API
# ==============================================================================
st.title(f"⚽ Quant Edge — {selected_league_name} (1X2)")

if not ok:
    st.error(f"**{code_str}:** {detail}")
    st.caption("No se muestra información de equipos, jornada ni pronósticos sin conexión activa con la API.")
    st.stop()


# ==============================================================================
# 8. CARGA DE CSV DE CUOTAS 1X2 Y CONTENIDO PRINCIPAL (HTTP 200)
# ==============================================================================
teams = st.session_state.live_payload["teams"]
base_fixtures = st.session_state.league_fixtures_cache.get(selected_comp_code, st.session_state.live_payload["fixtures"])
season_label = st.session_state.live_payload["season"]
current_md = st.session_state.live_payload.get("matchday")

st.success(f"**{code_str}:** {detail}")

with st.expander("📤 Cargar Cuotas 1X2 desde CSV", expanded=False):
    c_up, c_tpl = st.columns([2.5, 1])
    uploaded_csv = c_up.file_uploader(
        "Sube tu archivo CSV con cuotas 1X2 (columnas: home_team, away_team, home, draw, away)",
        type=["csv"],
        key=f"csv_1x2_uploader_{selected_comp_code}",
    )
    c_tpl.download_button(
        "📄 Descargar Plantilla CSV",
        data=build_csv_template(base_fixtures),
        file_name=f"plantilla_cuotas_1x2_{selected_comp_code.lower()}.csv",
        mime="text/csv",
        use_container_width=True,
    )

    fixtures = base_fixtures
    if uploaded_csv is not None:
        try:
            df_uploaded = pd.read_csv(uploaded_csv)
            fixtures, matched = apply_csv_odds_to_fixtures(base_fixtures, df_uploaded)
            st.session_state.league_fixtures_cache[selected_comp_code] = fixtures
            st.success(f"CSV aplicado: {matched} de {len(base_fixtures)} partidos por jugar actualizados con cuotas 1X2.")
        except Exception as exc:
            st.error(f"Error al procesar el CSV: {exc}")

if not fixtures:
    st.info(
        f"No hay partidos pendientes por jugar en la jornada actual ({current_md or '—'}) para **{selected_league_name}**. "
        "Selecciona otra competición desde la barra lateral."
    )
    st.stop()

evaluated_fixtures = [
    {
        "fixture": fx,
        "analysis": evaluate_fixture_1x2(
            teams=teams,
            fixture=fx,
            home_advantage=home_adv,
            news_weight=news_weight,
            min_odds=min_odds,
            min_ev_pct=min_ev_pct,
            bankroll=bankroll,
            kelly_fraction=kelly_fraction,
        ),
    }
    for fx in fixtures
]

qualified_picks = []
for item in evaluated_fixtures:
    fx = item["fixture"]
    for m in item["analysis"]["markets"]:
        if m["cumple"]:
            qualified_picks.append(
                {
                    "Competición": fx["competition_code"],
                    "Partido": f"{fx['home']} vs {fx['away']}",
                    "Horario": fx["kickoff"],
                    "Mercado": m["mercado"],
                    "Selección": m["seleccion"],
                    "Prob. Modelo (%)": round(m["prob_modelo"] * 100, 1),
                    "Cuota Justa": m["cuota_justa"] if m["cuota_justa"] is not None else "—",
                    "Cuota": round(m["cuota"], 2),
                    "+EV (%)": round(m["ev_pct"], 2),
                    "Kelly (%)": round(m["kelly_pct"], 2),
                    "Stake ($)": m["stake"],
                }
            )

qualified_picks.sort(key=lambda x: (x["Prob. Modelo (%)"], x["+EV (%)"]), reverse=True)

combos_2x = build_combo_picks(
    evaluated_fixtures=evaluated_fixtures,
    combo_size=2,
    bankroll=bankroll,
    kelly_fraction=kelly_fraction,
    only_ev_positive=False,
    limit=6,
)
combos_3x = build_combo_picks(
    evaluated_fixtures=evaluated_fixtures,
    combo_size=3,
    bankroll=bankroll,
    kelly_fraction=kelly_fraction,
    only_ev_positive=False,
    limit=6,
)

m1, m2, m3, m4 = st.columns(4)
m1.metric("Por Jugar en Jornada", f"{len(fixtures)} (J{current_md or '—'})")
m2.metric("Alertas 1X2 (> 2.00 & +EV)", len(qualified_picks))
m3.metric("Combinadas 2x / 3x", f"{len(combos_2x)} / {len(combos_3x)}")
m4.metric("Stake Kelly Total", f"${sum(p['Stake ($)'] for p in qualified_picks):,.2f}")

section_options = [
    "📊 Jornada & Pronósticos 1X2",
    "🚨 Alertas & Bitácora",
    "📋 Clasificación Oficial API",
]
if st.session_state.jump_to_ledger:
    st.session_state["active_section"] = "🚨 Alertas & Bitácora"
    st.session_state.jump_to_ledger = False

if "active_section" not in st.session_state:
    st.session_state["active_section"] = section_options[0]

active_section = st.radio(
    "Sección activa",
    options=section_options,
    horizontal=True,
    key="active_section",
    label_visibility="collapsed",
)

if active_section == "📊 Jornada & Pronósticos 1X2":
    fixture_labels = [
        f"J{x['fixture']['matchday']} · {x['fixture']['home']} vs {x['fixture']['away']} ({x['fixture']['kickoff']})"
        for x in evaluated_fixtures
    ]
    sel_idx = st.selectbox("Selecciona un partido por jugar de la jornada:", range(len(fixture_labels)), format_func=lambda i: fixture_labels[i])

    cur_fx = evaluated_fixtures[sel_idx]["fixture"]
    cur_an = evaluated_fixtures[sel_idx]["analysis"]

    st.info(f"📰 {cur_fx['news_note']}")

    with st.expander("✏️ Ajustar cuotas 1X2 y noticias para este partido"):
        c_n1, c_n2 = st.columns(2)
        new_nh = c_n1.number_input("Multiplicador noticias Local", min_value=0.70, max_value=1.30, value=float(cur_fx["news_home"]), step=0.01)
        new_na = c_n2.number_input("Multiplicador noticias Visitante", min_value=0.70, max_value=1.30, value=float(cur_fx["news_away"]), step=0.01)

        o1, o2, o3 = st.columns(3)
        o_home = o1.number_input("Cuota Local (1)", min_value=1.05, max_value=25.0, value=float(cur_fx["odds"]["home"]), step=0.05)
        o_draw = o2.number_input("Cuota Empate (X)", min_value=1.05, max_value=25.0, value=float(cur_fx["odds"]["draw"]), step=0.05)
        o_away = o3.number_input("Cuota Visitante (2)", min_value=1.05, max_value=25.0, value=float(cur_fx["odds"]["away"]), step=0.05)

        if st.button("Guardar cambios del partido"):
            updated_list = [dict(item) for item in st.session_state.league_fixtures_cache[selected_comp_code]]
            updated_list[sel_idx]["news_home"] = new_nh
            updated_list[sel_idx]["news_away"] = new_na
            updated_list[sel_idx]["odds"] = {
                "home": o_home,
                "draw": o_draw,
                "away": o_away,
            }
            st.session_state.league_fixtures_cache[selected_comp_code] = updated_list
            st.rerun()

    k1, k2, k3 = st.columns(3)
    k1.metric("xG Local (λH)", f"{cur_an['lambda_h']:.2f}")
    k2.metric("xG Visitante (λA)", f"{cur_an['lambda_a']:.2f}")
    k3.metric("Goles Esperados Totales", f"{cur_an['lambda_h'] + cur_an['lambda_a']:.2f}")

    market_rows = [
        {
            "Selección": m["seleccion"],
            "Mercado": m["mercado"],
            "Prob. Modelo (%)": round(m["prob_modelo"] * 100, 1),
            "Prob. Implícita (%)": round(m["prob_implicita"] * 100, 1),
            "Cuota Justa": m["cuota_justa"] if m["cuota_justa"] is not None else "—",
            "Cuota": round(m["cuota"], 2),
            "Edge vs Justa (%)": round(m["edge_justa_pct"], 2),
            "+EV (%)": round(m["ev_pct"], 2),
            "Kelly (%)": round(m["kelly_pct"], 2),
            "Stake ($)": m["stake"],
            "Alerta": "✅ ACTIVA" if m["cumple"] else "—",
        }
        for m in cur_an["markets"]
    ]
    st.dataframe(pd.DataFrame(market_rows), use_container_width=True, hide_index=True)

    score_df = pd.DataFrame(
        [{"Marcador": sc, "Probabilidad (%)": round(pr * 100, 2)} for sc, pr in cur_an["top_scores"]]
    )
    st.bar_chart(score_df.set_index("Marcador")["Probabilidad (%)"])

elif active_section == "🚨 Alertas & Bitácora":
    st.subheader("🚨 Alertas 1X2 con Cuota > 2.00 y +EV")
    if qualified_picks:
        df_alerts = pd.DataFrame(qualified_picks)
        st.dataframe(df_alerts, use_container_width=True, hide_index=True)

        st.markdown("**Enviar alerta simple a la bitácora:**")
        for idx_p, pick in enumerate(qualified_picks):
            c_info, c_btn = st.columns([4, 1.3])
            c_info.write(
                f"**{pick['Partido']}** · {pick['Selección']} · Cuota `{pick['Cuota']}` · "
                f"+EV `{pick['+EV (%)']}%` · Stake Kelly `${pick['Stake ($)']:.2f}`"
            )
            if c_btn.button("📌 Cargar en Bitácora", key=f"stage_pick_{selected_comp_code}_{idx_p}", use_container_width=True):
                stage_bet_for_ledger(pick)
                st.rerun()

        st.download_button(
            "📥 Exportar Alertas 1X2 (CSV)",
            data=df_alerts.to_csv(index=False).encode("utf-8"),
            file_name=f"alertas_1x2_{selected_comp_code.lower()}_live.csv",
            mime="text/csv",
        )
    else:
        st.info("No hay selecciones 1X2 que cumplan los filtros actuales de cuota y +EV.")

    st.divider()
    st.subheader("🎰 Combinadas 1X2 (2 y 3 Selecciones)")
    st.caption(
        "Probabilidad conjunta calculada como producto de probabilidades del modelo ($p_1 \\times p_2$ o $p_1 \\times p_2 \\times p_3$)."
    )

    tab_c2, tab_c3 = st.tabs(["✌️ Combinadas de 2 (2x)", "🤟 Combinadas de 3 (3x)"])

    with tab_c2:
        if combos_2x:
            df_c2 = pd.DataFrame(
                [
                    {
                        "Combinación": c["Partidos y Selecciones"],
                        "Prob. Conjunta (%)": c["Prob. Conjunta (%)"],
                        "Cuota Justa": c["Cuota Justa"],
                        "Cuota Total": c["Cuota Total"],
                        "+EV (%)": c["+EV (%)"],
                        "Kelly (%)": c["Kelly (%)"],
                        "Stake ($)": c["Stake ($)"],
                    }
                    for c in combos_2x
                ]
            )
            st.dataframe(df_c2, use_container_width=True, hide_index=True)
            for idx_c2, cb in enumerate(combos_2x):
                cc_info, cc_btn = st.columns([4.2, 1.3])
                cc_info.write(
                    f"**2x ({cb['Prob. Conjunta (%)']}% prob. · @{cb['Cuota Total']} · +EV {cb['+EV (%)']}%):** "
                    f"{cb['Partidos y Selecciones']}"
                )
                if cc_btn.button("📌 A Bitácora", key=f"stage_c2_{selected_comp_code}_{idx_c2}", use_container_width=True):
                    stage_bet_for_ledger(cb)
                    st.rerun()
        else:
            st.info("Se necesitan al menos 2 partidos por jugar en la jornada para formar combinadas 2x.")

    with tab_c3:
        if combos_3x:
            df_c3 = pd.DataFrame(
                [
                    {
                        "Combinación": c["Partidos y Selecciones"],
                        "Prob. Conjunta (%)": c["Prob. Conjunta (%)"],
                        "Cuota Justa": c["Cuota Justa"],
                        "Cuota Total": c["Cuota Total"],
                        "+EV (%)": c["+EV (%)"],
                        "Kelly (%)": c["Kelly (%)"],
                        "Stake ($)": c["Stake ($)"],
                    }
                    for c in combos_3x
                ]
            )
            st.dataframe(df_c3, use_container_width=True, hide_index=True)
            for idx_c3, cb in enumerate(combos_3x):
                cc_info, cc_btn = st.columns([4.2, 1.3])
                cc_info.write(
                    f"**3x ({cb['Prob. Conjunta (%)']}% prob. · @{cb['Cuota Total']} · +EV {cb['+EV (%)']}%):** "
                    f"{cb['Partidos y Selecciones']}"
                )
                if cc_btn.button("📌 A Bitácora", key=f"stage_c3_{selected_comp_code}_{idx_c3}", use_container_width=True):
                    stage_bet_for_ledger(cb)
                    st.rerun()
        else:
            st.info("Se necesitan al menos 3 partidos por jugar en la jornada para formar combinadas 3x.")

    st.divider()
    st.subheader("📒 Bitácora de Apuestas")

    default_match = f"{fixtures[0]['home']} vs {fixtures[0]['away']}" if fixtures else selected_league_name
    default_sel = "1X2 · Gana Local"
    default_odds = 2.15
    default_stake = 25.0

    if st.session_state.draft_bet:
        st.success(
            f"Datos cargados en formulario: **{st.session_state.draft_bet['match']}** — "
            f"**{st.session_state.draft_bet['selection']}** (@ {st.session_state.draft_bet['odds']}, "
            f"Stake ${st.session_state.draft_bet['stake']:.2f})"
        )

    with st.form("add_bet_form"):
        b1, b2, b3, b4 = st.columns(4)
        b_match = b1.text_input(
            "Partido / Combinada",
            value=st.session_state.get("add_bet_match", default_match),
            key="add_bet_match",
        )
        b_sel = b2.text_input(
            "Selección 1X2 / Detalle",
            value=st.session_state.get("add_bet_sel", default_sel),
            key="add_bet_sel",
        )
        b_odds = b3.number_input(
            "Cuota",
            min_value=1.01,
            max_value=100.0,
            value=float(st.session_state.get("add_bet_odds", default_odds)),
            step=0.05,
            key="add_bet_odds",
        )
        b_stake = b4.number_input(
            "Stake ($)",
            min_value=0.01,
            max_value=100000.0,
            value=float(st.session_state.get("add_bet_stake", default_stake)),
            step=5.0,
            key="add_bet_stake",
        )
        if st.form_submit_button("Registrar Apuesta"):
            user_hash = hash_identifier(resolved_token)
            conn.execute(
                """
                INSERT INTO bet_ledger (user_token_hash, match_label, market_label, odds, stake, result, pnl, created_at)
                VALUES (?, ?, ?, ?, ?, 'PENDING', 0.0, ?)
                """,
                (user_hash, b_match.strip(), b_sel.strip(), float(b_odds), float(b_stake), datetime.utcnow().isoformat(timespec="seconds")),
            )
            conn.commit()
            st.session_state.draft_bet = None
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
    st.subheader("🛠️ Modificar o Eliminar Apuesta")
    bets_raw = pd.read_sql_query(
        "SELECT bet_id, match_label, market_label, odds, stake, result FROM bet_ledger ORDER BY bet_id DESC",
        conn,
    )
    if not bets_raw.empty:
        bet_ids = bets_raw["bet_id"].tolist()
        sel_bet = st.selectbox(
            "Selecciona ID:",
            options=bet_ids,
            format_func=lambda bid: f"#{bid} · {bets_raw.loc[bets_raw['bet_id'] == bid, 'match_label'].values[0]} ({bets_raw.loc[bets_raw['bet_id'] == bid, 'result'].values[0]})",
        )
        r_bet = bets_raw[bets_raw["bet_id"] == sel_bet].iloc[0]
        with st.form("edit_bet_form"):
            e1, e2 = st.columns(2)
            ed_match = e1.text_input("Partido", value=str(r_bet["match_label"]))
            ed_sel = e2.text_input("Selección", value=str(r_bet["market_label"]))

            e3, e4, e5 = st.columns(3)
            ed_odds = e3.number_input("Cuota", min_value=1.01, max_value=100.0, value=float(r_bet["odds"]), step=0.05)
            ed_stake = e4.number_input("Stake ($)", min_value=0.01, max_value=100000.0, value=float(r_bet["stake"]), step=5.0)
            res_opts = ["PENDING", "WON", "LOST", "VOID"]
            cur_r = str(r_bet["result"]) if str(r_bet["result"]) in res_opts else "PENDING"
            ed_res = e5.selectbox("Estado", options=res_opts, index=res_opts.index(cur_r))

            u_col, d_col = st.columns(2)
            if u_col.form_submit_button("💾 Guardar Cambios", use_container_width=True):
                update_bet_in_db(conn, sel_bet, ed_match, ed_sel, ed_odds, ed_stake, ed_res)
                st.rerun()
            if d_col.form_submit_button("🗑️ Eliminar Apuesta", use_container_width=True):
                delete_bet_from_db(conn, sel_bet)
                st.rerun()

else:
    st.subheader(f"📋 Clasificación {selected_league_name} ({season_label})")
    if teams:
        avg_gf = max(sum(t["gf"] for t in teams) / max(sum(t["p"] for t in teams), 1), 0.8)
        standings_rows = []
        for pos, t in enumerate(teams, start=1):
            p = max(t["p"], 1)
            standings_rows.append(
                {
                    "Pos": pos,
                    "Equipo": t["name"],
                    "PJ": t["p"],
                    "G": t["w"],
                    "E": t["d"],
                    "P": t["l"],
                    "GF": t["gf"],
                    "GC": t["ga"],
                    "DG": t["gf"] - t["ga"],
                    "Pts": t["pts"],
                    "Ataque (α)": round((t["gf"] / p) / avg_gf, 2),
                    "Defensa (β)": round((t["ga"] / p) / avg_gf, 2),
                }
            )
        st.dataframe(pd.DataFrame(standings_rows), use_container_width=True, hide_index=True)
    else:
        st.info("No hay tabla de clasificación disponible para esta competición o fase.")