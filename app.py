"""Trading Desk ダッシュボード (Streamlit)

.desk/ のファイルとエンジンDB(読み取り専用)だけを読み、数値はそこにあるものだけを表示する。
APIキー等の秘密情報は一切読まない(.env や secrets は開かない)。

動作モード:
- ボックス上 (ライブ): /workspace/grok-bot-trader/.desk を直接読む。
- Streamlit Community Cloud: リポジトリ内の snapshot/ を読む (DATA_DIR 環境変数でも指定可)。
"""
from __future__ import annotations

import html
import hmac
import json
import re
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import yaml

APP_DIR = Path(__file__).resolve().parent
DESK_ROOT = Path(os.environ.get("DESK_ROOT", "/workspace/grok-bot-trader"))
LIVE_DESK = DESK_ROOT / ".desk"


def _detect_mode() -> tuple[str, Path]:
    """(mode, snapshot_dir) を返す。mode は 'live' か 'snapshot'。"""
    env = os.environ.get("DATA_DIR")
    if env:
        return "snapshot", Path(env)
    snap = APP_DIR / "snapshot"
    if (LIVE_DESK / "state").is_dir():
        return "live", snap
    return "snapshot", snap


MODE, SNAPSHOT = _detect_mode()
if MODE == "live":
    DESK = LIVE_DESK
    STATE = DESK / "state"
    MESSAGES = APP_DIR / "data" / "messages.jsonl"
    JA_SUMMARIES = APP_DIR / "data" / "ja_summaries.json"
    REPORTS = DESK / "reports"
else:
    # snapshot/ の構成: state/, logs/, reports/, journal.csv, limits.json, engine_runs.json, messages.jsonl, meta.json
    DESK = SNAPSHOT
    STATE = SNAPSHOT / "state"
    MESSAGES = SNAPSHOT / "messages.jsonl"
    JA_SUMMARIES = SNAPSHOT / "ja_summaries.json"
    REPORTS = SNAPSHOT / "reports"
JST = timezone(timedelta(hours=9))
REFRESH_SEC = 60

# 現行デスク銘柄（日足 desk.yaml の markets.symbols）。2026-12-18: 旧 NVDA 等の残存カードを表示しないための基準。2026-12-18: USDJPY=X / EURUSD=X を追加。
CURRENT_SYMBOLS_FALLBACK = ["YM=F", "NQ=F", "BTC-USD", "ETH-USD", "SOL-USD", "GC=F", "SPCX", "USDJPY=X", "EURUSD=X"]


def load_current_symbols() -> list[str]:
    """現行デスク銘柄リスト。ライブ時は desk.yaml の markets.symbols（読むだけ）、
    スナップショット時（Community Cloud）は固定のフォールバックを使う。"""
    if MODE == "live":
        try:
            cfg = yaml.safe_load((DESK_ROOT / "desk.yaml").read_text()) or {}
            syms = (cfg.get("markets") or {}).get("symbols") or []
            syms = [str(x) for x in syms if x]
            if syms:
                return syms
        except Exception:
            pass
    return list(CURRENT_SYMBOLS_FALLBACK)


CURRENT_SYMBOLS = load_current_symbols()
SYMBOLS = list(CURRENT_SYMBOLS)


def in_current_universe(sym) -> bool:
    return str(sym) in CURRENT_SYMBOLS
# 表示用: ティッカーに一般名称を併記する（内部の照合・辞書キー・ソートは元のティッカーのまま）
SYMBOL_NAMES = {
    "YM=F": "US30 / ダウ先物",
    "NQ=F": "NASDAQ100先物",
    "GC=F": "ゴールド先物",
    "BTC-USD": "ビットコイン",
    "BTCUSDT": "ビットコイン",
    "ETH-USD": "イーサリアム",
    "ETHUSDT": "イーサリアム",
    "SOL-USD": "ソラナ",
    "SOLUSDT": "ソラナ",
    "SPCX": "SpaceX",
    "NVDA": "NVIDIA",
    "USDJPY=X": "ドル円",
    "EURUSD=X": "ユーロドル",
    "EURUSD": "ユーロドル",
    "USDJPY": "ドル円",
    "SPY": "S&P500 ETF",
    "QQQ": "NASDAQ100 ETF",
    "GLD": "ゴールド ETF",
    "^DJI": "US30 / ダウ指数",
    "^NDX": "NASDAQ100指数",
}


def format_symbol(sym: str) -> str:
    """表示用に 'YM=F (US30 / ダウ先物)' の形にする。未知のティッカーはそのまま返す。"""
    s = str(sym).strip()
    name = SYMBOL_NAMES.get(s) or SYMBOL_NAMES.get(s.upper())
    return f"{s} ({name})" if name else s


def disp_sym(s) -> str:
    return format_symbol(s) if s else "—"


def format_symbol_col(df: "pd.DataFrame") -> "pd.DataFrame":
    """DataFrame の銘柄列（symbol / 銘柄）だけを表示用に整形したコピーを返す。"""
    out = df.copy()
    for c in ("symbol", "銘柄"):
        if c in out.columns:
            out[c] = out[c].map(disp_sym)
    return out
AGENT_JA = {
    "chief": "Scope (Chief of Staff)",
    "scout": "Market Scout",
    "research": "Strategy Researcher",
    "validate": "Validator",
    "portfolio": "Portfolio Manager",
    "risk": "Risk Officer",
    "execute": "Execution Trader",
    "supervisor": "デスク本体 (supervisor)",
}
TREND_JA = {"uptrend": "上昇トレンド", "downtrend": "下降トレンド", "range/transition": "レンジ/移行"}
VOL_JA = {"high": "高", "normal": "通常", "low": "低"}

st.set_page_config(page_title="Trading Desk ダッシュボード", page_icon="📊", layout="wide",
                   initial_sidebar_state="collapsed")



# ---------------------------------------------------------------- Japanese translation
STATUS_JA = {"ok": "正常", "error": "エラー", "stale": "更新停止", "running": "実行中", "warn": "警告",
             "warning": "警告", "failed": "失敗", "skipped": "スキップ", "idle": "待機中", "-": "—"}
CHAR_JA = {
    "mean-reverting (fade extremes)": "平均回帰型（行き過ぎを逆張り）",
    "near random walk (edges are thin)": "ほぼランダムウォーク（優位性は薄い）",
    "trending (momentum-friendly)": "トレンド型（モメンタム向き）",
}
EVENT_KIND_JA = {
    "start": "起動", "stop": "停止", "hunt_done": "ハント完了", "rejected": "却下", "approved": "承認",
    "fill": "約定", "reconcile_break": "照合不一致", "limit": "リスク制限", "error": "エラー",
    "regime_change": "レジーム変化", "kill": "キルスイッチ", "resume": "再開", "halt": "停止（損失）",
}
SIDE_JA = {"buy": "買い", "sell": "売り", "BUY": "買い", "SELL": "売り"}
JOURNAL_COLS_JA = {"time": "時刻 (JST)", "symbol": "銘柄", "side": "売買", "qty": "数量", "price": "価格",
                   "notional": "金額", "fee": "手数料", "slippage_bps": "スリッページ (bps)", "reason": "理由",
                   "broker": "ブローカー"}
FIELD_JA = {"symbol": "銘柄", "qty": "数量", "quantity": "数量", "avg_price": "平均価格", "price": "価格",
            "market_value": "評価額", "side": "売買", "id": "ID", "name": "戦略", "agent": "担当",
            "score": "スコア", "sharpe_oos": "OOS Sharpe", "dsr": "DSR", "weight": "ウェイト", "trend": "トレンド",
            "from": "変更前", "to": "変更後", "strategy": "戦略", "strategies": "戦略"}

# 英文 -> 日本語 のパターン（順番に適用）
TEXT_PATTERNS: list[tuple[str, str]] = [
    # heartbeats / summaries
    (r"brief written, (\d+) items? needs? a decision", r"ブリーフ作成、判断が必要な項目 \1 件"),
    (r"(\d+) markets read, (\d+) in uptrend, (\d+) regime changes", r"\1 市場を確認、上昇トレンド \2、レジーム変化 \3 件"),
    (r"(\d+) strategies tested, (\d+) passed the gate, (\d+) distinct candidates", r"\1 戦略をテスト、\2 件がゲート通過、候補 \3 件"),
    (r"(\d+) approved, (\d+) rejected of (\d+) candidates", r"候補 \3 件のうち承認 \1、却下 \2"),
    (r"no approved strategies yet, all targets flat", "承認済み戦略がまだないため、目標はすべてフラット"),
    (r"equity \$([\d,.]+), drawdown ([\d.]+%), throttle ([\d.]+), (\d+) flags( \(KILLED\))?",
     r"資産 $\1、ドローダウン \2、スロットル \3、フラグ \4 件\5"),
    (r"(\d+) fills, equity \$([\d,.]+), (\d+) open positions", r"約定 \1 件、資産 $\2、オープンポジション \3 件"),
    (r"\(KILLED\)", "（キル済み）"),
    # events
    (r"desk started with (\d+) schedules \(pid (\d+)\)", r"デスクを起動（スケジュール \1 件、pid \2）"),
    (r"^desk stopped$", "デスクを停止"),
    (r"(\d+) tested, (\d+) passed, (\d+) sent to Validator", r"\1 件テスト、\2 件合格、\3 件を Validator へ送付"),
    (r"positions differ from journal: (.*)", r"ポジションがジャーナルと一致しません: \1"),
    (r"^BUY ([\d.]+) (\S+) @ ([\d,.]+) \((.*)\)$", r"買い \1 \2 @ \3（\4）"),
    (r"^SELL ([\d.]+) (\S+) @ ([\d,.]+) \((.*)\)$", r"売り \1 \2 @ \3（\4）"),
    (r"^(\S+): (\S+)/(\S+) -> (\S+)/(\S+)$", r"\1: \2/\3 → \4/\5"),
    # risk flags
    (r"KILL: drawdown limit, book flattened", "KILL: ドローダウン上限に到達、全ポジション解消"),
    (r"gross (\d+%) scaled to (\d+%)", r"グロス \1 を \2 に縮小"),
    (r"HALT: down ([\d.]+%) today, reduce-only", r"HALT: 本日 \1 下落、縮小のみ許可"),
    (r"(\S+) data (\d+)h old, reduce-only", r"\1 のデータが \2 時間前のもの、縮小のみ許可"),
    (r"KILL SWITCH: ", "キルスイッチ: "),
    (r"drawdown ([\d.]+%) hit the (\d+%) limit", r"ドローダウン \1 が上限 \2 に到達"),
    (r"human request", "人間からの指示"),
    # validator / research rejection reasons
    (r"in-sample Sharpe (-?[\d.]+) < (-?[\d.]+)", r"インサンプル Sharpe \1 < \2"),
    (r"out-of-sample Sharpe (-?[\d.]+) < (-?[\d.]+)", r"アウトオブサンプル Sharpe \1 < \2"),
    (r"dies under ([\d.]+)x costs \(Sharpe (-?[\d.]+)\)", r"\1倍コストで機能しなくなる（Sharpe \2）"),
    (r"max drawdown ([\d.]+%) > ([\d.]+%)", r"最大ドローダウン \1 > \2"),
    (r"trades (\d+) \(needs >= (\d+)\)", r"取引回数 \1（\2 以上が必要）"),
    (r"sharpe_oos (-?[\d.]+) \(needs >= (-?[\d.]+)\)", r"OOS Sharpe \1（\2 以上が必要）"),
    (r"stress_sharpe (-?[\d.]+) \(needs >= (-?[\d.]+) at ([\d.]+)x costs\)", r"ストレステスト Sharpe \1（コスト \3 倍で \2 以上が必要）"),
    (r"dsr ([\d.]+) \(needs >= ([\d.]+)\)", r"DSR \1（\2 以上が必要）"),
    (r"drift_z (-?[\d.]+) \(needs >= (-?[\d.]+)\)", r"ドリフト z \1（\2 以上が必要）"),
    # journal reasons
    (r"rebalance ([+\-]?[\d.]+%) -> ([+\-]?[\d.]+%)", r"リバランス \1 → \2"),
    # trend / vol words inside texts
    (r"\brange/transition\b", "レンジ/移行"),
    (r"\buptrend\b", "上昇トレンド"),
    (r"\bdowntrend\b", "下降トレンド"),
    (r"\bnear random walk \(edges are thin\)", "ほぼランダムウォーク（優位性は薄い）"),
    (r"\bmean-reverting \(fade extremes\)", "平均回帰型（行き過ぎを逆張り）"),
    (r"\btrending \(momentum-friendly\)", "トレンド型（モメンタム向き）"),
]
_COMPILED = [(re.compile(a), b) for a, b in TEXT_PATTERNS]


def ja(text) -> str:
    """既知の英語パターンを日本語にする。当てはまらない部分はそのまま。"""
    if text is None:
        return "—"
    out = str(text)
    for rx, repl in _COMPILED:
        out = rx.sub(repl, out)
    return out


def ja_status(v) -> str:
    return STATUS_JA.get(str(v), str(v)) if v is not None else "—"


def ja_bool(v) -> str:
    if isinstance(v, bool):
        return "はい" if v else "いいえ"
    return str(v)


def ja_columns(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(columns={c: FIELD_JA.get(c, c) for c in df.columns})


def ja_summary_for(path: Path, summaries: dict) -> str | None:
    """ja_summaries.json から '<filename>@<mtime>' で探す。mtime が一致しなければ同じファイル名の最新を使う。"""
    if not summaries or not path.exists():
        return None
    name = path.name
    try:
        key = f"{name}@{int(path.stat().st_mtime)}"
    except OSError:
        key = ""
    if key in summaries:
        return summaries[key]
    cands = [k for k in summaries if k.rsplit("@", 1)[0] in (name, str(path.name)) or k.rsplit("@", 1)[0].endswith("/" + name)]
    if not cands:
        return None
    def mt(k):
        try:
            return int(k.rsplit("@", 1)[1])
        except Exception:
            return 0
    return summaries[sorted(cands, key=mt)[-1]]


def show_report(path: Path, summaries: dict, label: str) -> None:
    summary = ja_summary_for(path, summaries)
    with st.expander(label):
        if summary:
            st.markdown(summary)
            with st.expander("原文"):
                st.markdown(path.read_text())
        else:
            st.caption("日本語要約はまだありません（原文を表示しています）。")
            st.markdown(path.read_text())


# ---------------------------------------------------------------- password gate
def _expected_password() -> str | None:
    # Streamlit Cloud: Secrets の DASHBOARD_PASSWORD
    try:
        if "DASHBOARD_PASSWORD" in st.secrets:
            v = str(st.secrets["DASHBOARD_PASSWORD"]).strip()
            if v:
                return v
    except Exception:
        pass
    env = os.environ.get("DASHBOARD_PASSWORD")
    if env:
        return env.strip()
    p = APP_DIR / ".password"
    if p.exists():
        return p.read_text().strip() or None
    return None


def password_gate() -> None:
    if st.session_state.get("authed"):
        return
    expected = _expected_password()
    st.markdown("## 🔒 Trading Desk ダッシュボード")
    if not expected:
        st.error("パスワードが設定されていません。管理者に連絡してください。")
        st.stop()
    with st.form("login"):
        pw = st.text_input("パスワード", type="password")
        ok = st.form_submit_button("ログイン")
    if ok:
        if hmac.compare_digest(pw.strip().encode(), expected.encode()):
            st.session_state["authed"] = True
            st.rerun()
        st.error("パスワードが違います。")
    st.stop()


# ---------------------------------------------------------------- helpers
def read_json(path: Path):
    try:
        if not path.exists():
            return None
        return json.loads(path.read_text() or "null")
    except Exception:
        return None


def read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        if not path.exists():
            return rows
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except Exception:
        pass
    return rows


def to_jst(ts) -> str:
    if not ts:
        return "—"
    try:
        s = str(ts).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(JST).strftime("%m/%d %H:%M")
    except Exception:
        return str(ts)


def parse_ts(ts):
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def fmt_usd(v) -> str:
    return "—" if v is None else f"${v:,.0f}"


def fmt_pct(v, digits=1, signed=False) -> str:
    if v is None:
        return "—"
    return f"{v * 100:+.{digits}f}%" if signed else f"{v * 100:.{digits}f}%"


def fmt_num(v, digits=2) -> str:
    if v is None:
        return "—"
    try:
        return f"{float(v):,.{digits}f}"
    except Exception:
        return str(v)


def pid_alive(pid) -> bool | None:
    try:
        pid = int(pid)
    except Exception:
        return None
    return Path(f"/proc/{pid}").exists()


LIMIT_SECTIONS = ("risk", "portfolio", "validator")


def load_limits() -> dict:
    """desk.yaml の risk:/portfolio:/validator: だけ読む(秘密情報は含めない)。
    snapshot モードでは書き出し済みの limits.json を読む。"""
    if MODE == "snapshot":
        data = read_json(SNAPSHOT / "limits.json") or {}
        return {k: data.get(k, {}) or {} for k in LIMIT_SECTIONS}
    try:
        cfg = yaml.safe_load((DESK_ROOT / "desk.yaml").read_text()) or {}
    except Exception:
        return {}
    return {k: cfg.get(k, {}) or {} for k in LIMIT_SECTIONS}


def db_query(sql: str, params=()) -> list[tuple]:
    if MODE == "snapshot":
        runs = read_json(SNAPSHOT / "engine_runs.json") or []
        return [tuple(r.get(k) for k in ("id", "started_at", "finished_at", "tested", "winners", "status"))
                for r in runs]
    db = DESK / "engine.db"
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()
    except Exception:
        return []


def load_all() -> dict:
    d = {name: read_json(STATE / f"{name}.json") or {} for name in
         ("account", "chief", "execution", "heartbeats", "portfolio", "research", "risk", "scout",
          "supervisor", "validated")}
    d["events"] = read_jsonl(DESK / "logs" / "events.jsonl")
    d["messages"] = read_jsonl(MESSAGES)
    js = read_json(JA_SUMMARIES)
    d["ja_summaries"] = js if isinstance(js, dict) else {}
    jp = DESK / "journal.csv"
    try:
        d["journal"] = pd.read_csv(jp) if jp.exists() and jp.stat().st_size > 0 else pd.DataFrame()
    except Exception:
        d["journal"] = pd.DataFrame()
    kill = STATE / "KILL"
    d["kill"] = kill.read_text().strip() if kill.exists() else None
    d["limits"] = load_limits()
    d["runs"] = db_query("select id, started_at, finished_at, tested, winners, status from runs order by id")
    d["meta"] = read_json(SNAPSHOT / "meta.json") or {} if MODE == "snapshot" else {}
    return d




# ---------------------------------------------------------------- tabs
def champion_of(approved: list[dict]):
    """承認済み戦略のうち OOS Sharpe 最大、同点なら DSR、次にドローダウンが小さいもの。"""
    if not approved:
        return None

    def key(a):
        checks = a.get("checks") or {}
        dsr = (checks.get("dsr") or {}).get("value", a.get("dsr", 0)) or 0
        dd = a.get("max_drawdown")
        return (a.get("sharpe_oos") or 0, dsr, -(dd if dd is not None else 0))
    return sorted(approved, key=key, reverse=True)[0]


def verdict_rows(items: list[dict], verdict: str) -> list[dict]:
    rows = []
    for it in items:
        checks = it.get("checks") or {}
        oos = (checks.get("sharpe_oos") or {}).get("value", it.get("sharpe_oos"))
        dsr = (checks.get("dsr") or {}).get("value", it.get("dsr"))
        rows.append({
            "判定": verdict, "ID": it.get("id"), "銘柄": disp_sym(it.get("symbol")), "戦略": it.get("name"),
            "OOS Sharpe": fmt_num(oos), "DSR": fmt_num(dsr, 3),
            "理由": "; ".join(ja(x) for x in (it.get("reasons") or [])) or ("全チェック通過" if verdict == "承認" else "—"),
        })
    return rows


# ---------------------------------------------------------------- design system
ACCENT = "#6C8CFF"
GREEN = "#2DD4A7"
RED = "#FF6B81"
AMBER = "#F5B84B"
MUTED = "#8A94AD"
GRID = "rgba(138,148,173,0.14)"
FONT = "'Noto Sans JP','Inter','Hiragino Sans','Noto Sans CJK JP',sans-serif"

AGENT_STYLE = {
    "Scope": ("🧭", "#6C8CFF"),
    "Market Scout": ("🔭", "#38BDF8"),
    "Strategy Researcher": ("🧪", "#A78BFA"),
    "Validator": ("✅", "#2DD4A7"),
    "Portfolio Manager": ("📊", "#F5B84B"),
    "Risk Officer": ("🛡️", "#FF6B81"),
    "Execution Trader": ("⚡", "#FB923C"),
    "デスク本体 (supervisor)": ("🖥️", "#8A94AD"),
}
AGENT_BY_KEY = {"chief": "Scope", "scout": "Market Scout", "research": "Strategy Researcher",
                "validate": "Validator", "portfolio": "Portfolio Manager", "risk": "Risk Officer",
                "execute": "Execution Trader", "supervisor": "デスク本体 (supervisor)"}
STOCKS_ON_HOLD: set[str] = set()


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def agent_style(name: str) -> tuple[str, str]:
    if name in AGENT_STYLE:
        return AGENT_STYLE[name]
    if name and name.startswith("Scope"):
        return AGENT_STYLE["Scope"]
    return ("🤖", MUTED)


def md(s: str) -> None:
    st.markdown(s, unsafe_allow_html=True)


def section(title: str, sub: str = "") -> None:
    md(f'<div class="sec"><span class="sec-bar"></span><span class="sec-title">{esc(title)}</span>'
       + (f'<span class="sec-sub">{esc(sub)}</span>' if sub else "") + "</div>")


def empty(text: str, icon: str = "○") -> None:
    md(f'<div class="empty"><span>{icon}</span>{esc(text)}</div>')


def pill(text: str, tone: str = "neutral", dot: bool = False) -> str:
    d = '<span class="dot"></span>' if dot else ""
    return f'<span class="pill pill-{tone}">{d}{esc(text)}</span>'


def kpi(label: str, value: str, delta: str | None = None, tone: str = "neutral") -> str:
    d = f'<div class="kpi-delta tone-{tone}">{esc(delta)}</div>' if delta else ""
    return f'<div class="kpi"><div class="kpi-label">{esc(label)}</div><div class="kpi-value">{esc(value)}</div>{d}</div>'


def tone_of(v) -> str:
    if v is None:
        return "neutral"
    return "pos" if v > 0 else ("neg" if v < 0 else "neutral")


CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Noto+Sans+JP:wght@400;500;600;700&display=swap');
html, body, [class*="css"], .stApp, button, input, textarea { font-family: 'Noto Sans JP','Inter','Hiragino Sans','Noto Sans CJK JP',sans-serif !important; }
.stApp { background: radial-gradient(1200px 600px at 10% -10%, rgba(108,140,255,0.16), transparent 60%),
                    radial-gradient(900px 500px at 110% 0%, rgba(45,212,167,0.08), transparent 60%), #0B1020; }
#MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"], [data-testid="stStatusWidget"],
[data-testid="stHeader"], [data-testid="stSidebarCollapsedControl"], .stAppDeployButton { display: none !important; }
[data-testid="stHeaderActionElements"] { display: none !important; }
.block-container { padding: 0.9rem 0.9rem 3rem 0.9rem; max-width: 1100px; }
@media (max-width: 640px) { .block-container { padding: 0.6rem 0.65rem 3rem 0.65rem; } }

/* header */
.hero { display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; margin: 2px 0 10px; }
.hero-title { display:flex; align-items:center; gap:10px; }
.hero-logo { width:38px; height:38px; border-radius:12px; display:flex; align-items:center; justify-content:center;
  background: linear-gradient(135deg, #6C8CFF, #8B5CF6); box-shadow: 0 6px 18px rgba(108,140,255,0.35); font-size:19px; }
.hero h1 { font-size: 1.18rem; font-weight: 700; margin:0; letter-spacing:.01em; color:#EEF2FF; line-height:1.2; }
.hero .sub { color:#8A94AD; font-size:.74rem; margin-top:2px; }
.pills { display:flex; gap:6px; flex-wrap:wrap; }
.pill { display:inline-flex; align-items:center; gap:5px; padding: 3px 10px; border-radius: 999px; font-size:.72rem; font-weight:600;
  border:1px solid rgba(255,255,255,0.08); background: rgba(255,255,255,0.04); color:#C9D2EA; white-space:nowrap; }
.pill-accent { color:#B9C7FF; background: rgba(108,140,255,0.14); border-color: rgba(108,140,255,0.35); }
.pill-ok { color:#7EE7C8; background: rgba(45,212,167,0.12); border-color: rgba(45,212,167,0.35); }
.pill-bad { color:#FFA3B1; background: rgba(255,107,129,0.14); border-color: rgba(255,107,129,0.4); }
.pill-warn { color:#F8D48A; background: rgba(245,184,75,0.13); border-color: rgba(245,184,75,0.38); }
.pill .dot { width:7px; height:7px; border-radius:50%; background: currentColor; box-shadow: 0 0 8px currentColor; }

/* KPI strip */
.kpis { display:grid; grid-template-columns: repeat(5, minmax(0,1fr)); gap:8px; margin: 4px 0 10px; }
@media (max-width: 760px) { .kpis { grid-template-columns: repeat(6, minmax(0,1fr)); } .kpi { grid-column: span 2; } .kpi:nth-child(4), .kpi:nth-child(5) { grid-column: span 3; } }
.kpi { background: linear-gradient(180deg, rgba(255,255,255,0.045), rgba(255,255,255,0.02)); border:1px solid rgba(255,255,255,0.07);
  border-radius:16px; padding: 10px 12px; box-shadow: 0 8px 24px rgba(0,0,0,0.22); min-width:0; }
.kpi-label { color:#8A94AD; font-size:.7rem; font-weight:500; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.kpi-value { color:#F3F6FF; font-size:1.18rem; font-weight:700; margin-top:2px; font-variant-numeric: tabular-nums; letter-spacing:-.01em; }
.kpi-delta { font-size:.7rem; margin-top:2px; font-weight:600; }
.kpis3 { grid-template-columns: repeat(3, minmax(0,1fr)) !important; }
.kpis3 .kpi { grid-column: auto !important; }
@media (max-width: 520px) { .kpis3 .kpi { padding: 8px 8px; } .kpis3 .kpi-value { font-size: .95rem; } }
.tone-pos { color:#2DD4A7; } .tone-neg { color:#FF6B81; } .tone-neutral { color:#8A94AD; }

/* sections & cards */
.sec { display:flex; align-items:center; gap:8px; margin: 18px 0 8px; }
.sec-bar { width:4px; height:16px; border-radius:4px; background: linear-gradient(180deg,#6C8CFF,#8B5CF6); }
.sec-title { font-weight:700; color:#E8EDFF; font-size:.98rem; }
.sec-sub { color:#8A94AD; font-size:.72rem; margin-left:auto; text-align:right; }
.card { background: linear-gradient(180deg, rgba(255,255,255,0.04), rgba(255,255,255,0.018)); border:1px solid rgba(255,255,255,0.07);
  border-radius:16px; padding: 12px 14px; box-shadow: 0 8px 24px rgba(0,0,0,0.2); margin-bottom: 8px; }
.empty { border:1px dashed rgba(255,255,255,0.12); border-radius:14px; padding: 14px; color:#8A94AD; font-size:.82rem; text-align:center; }
.empty span { margin-right:6px; opacity:.7; }
.status-row { display:grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap:8px; }
@media (max-width: 520px) {
  .status-row { grid-template-columns: repeat(3, minmax(0,1fr)); gap:6px; }
  .status { flex-direction:column; align-items:flex-start; gap:2px; padding:8px 9px; }
  .status .ico { font-size:.95rem; }
  .status .val { font-size:.78rem; }
}
.status { display:flex; align-items:center; gap:10px; padding:10px 12px; border-radius:14px; border:1px solid rgba(255,255,255,0.07);
  background: rgba(255,255,255,0.03); }
.status .ico { font-size:1.1rem; }
.status .lbl { color:#8A94AD; font-size:.68rem; }
.status .val { font-weight:700; font-size:.86rem; color:#E8EDFF; }
.status.ok { border-color: rgba(45,212,167,0.28); } .status.bad { border-color: rgba(255,107,129,0.45); background: rgba(255,107,129,0.08); }
.status.warn { border-color: rgba(245,184,75,0.4); }

/* positions */
.pos-grid { display:grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap:8px; }
.pos .sym { font-weight:700; color:#EEF2FF; }
.pos .q { color:#C9D2EA; font-size:.8rem; margin-top:2px; }

/* regime cards */
.rg-grid { display:grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap:8px; }
@media (min-width: 900px) { .rg-grid { grid-template-columns: repeat(4, minmax(0,1fr)); } }
.rg { position:relative; overflow:hidden; background: linear-gradient(180deg, rgba(255,255,255,0.045), rgba(255,255,255,0.015));
  border:1px solid rgba(255,255,255,0.07); border-radius:16px; padding: 12px; box-shadow: 0 8px 24px rgba(0,0,0,0.2); }
.rg::before { content:""; position:absolute; left:0; top:0; bottom:0; width:3px; background: var(--c, #8A94AD); }
.rg-top { display:flex; justify-content:space-between; align-items:center; gap:6px; }
.rg-sym { font-weight:700; color:#F3F6FF; font-size:.95rem; }
.rg-trend { display:inline-flex; align-items:center; gap:4px; font-size:.72rem; font-weight:600; color: var(--c); margin-top:4px; }
.rg-price { font-size:1.15rem; font-weight:700; color:#F3F6FF; margin-top:6px; font-variant-numeric: tabular-nums; }
.rg-rets { display:flex; gap:10px; font-size:.7rem; margin-top:2px; color:#8A94AD; }
.badge { font-size:.66rem; padding:2px 7px; border-radius:999px; font-weight:600; border:1px solid rgba(255,255,255,0.1); color:#C9D2EA; }
.badge-high { color:#F8D48A; border-color: rgba(245,184,75,0.4); background: rgba(245,184,75,0.1); }
.badge-low { color:#9CC4FF; border-color: rgba(108,140,255,0.4); background: rgba(108,140,255,0.1); }
.rsi { margin-top:8px; }
.rsi-lbl { display:flex; justify-content:space-between; font-size:.66rem; color:#8A94AD; }
.rsi-track { position:relative; height:6px; border-radius:6px; margin-top:3px;
  background: linear-gradient(90deg, rgba(45,212,167,.55) 0 30%, rgba(138,148,173,.35) 30% 70%, rgba(255,107,129,.55) 70% 100%); }
.rsi-mark { position:absolute; top:-3px; width:3px; height:12px; border-radius:3px; background:#F3F6FF; box-shadow: 0 0 6px rgba(255,255,255,.6); }
.rg-meta { display:flex; justify-content:space-between; font-size:.68rem; color:#8A94AD; margin-top:7px; }
.rg-char { font-size:.68rem; color:#A9B3CC; margin-top:3px; }
.rg.hold { opacity:.92; }
.hold-tag { font-size:.64rem; padding:2px 7px; border-radius:999px; background: rgba(138,148,173,0.16); color:#B7C0D6; font-weight:600; }

/* pipeline */
.pipe { display:flex; align-items:stretch; gap:6px; }
.pipe-step { flex:1; min-width:0; border-radius:14px; padding: 10px 8px; text-align:center; border:1px solid rgba(255,255,255,0.07);
  background: rgba(255,255,255,0.03); }
.pipe-step .n { font-size:1.25rem; font-weight:800; color:#F3F6FF; font-variant-numeric: tabular-nums; }
.pipe-step .l { font-size:.66rem; color:#8A94AD; margin-top:1px; }
.pipe-step .who { font-size:.66rem; color:#B9C7FF; font-weight:600; line-height:1.25; }
.pipe-step .who .pico { display:block; font-size:.95rem; margin-bottom:2px; }
@media (max-width: 520px) { .pipe { gap:3px; } .pipe-step { padding:8px 3px; } .pipe-step .who { font-size:.6rem; } .pipe-arrow { font-size:.75rem; } }
.pipe-arrow { display:flex; align-items:center; color:#5C6786; font-size:.9rem; }
.pipe-step.hi { border-color: rgba(108,140,255,0.45); background: rgba(108,140,255,0.1); }
.pipe-step.win { border-color: rgba(45,212,167,0.45); background: rgba(45,212,167,0.1); }

/* strategy cards */
.sc { border:1px solid rgba(255,255,255,0.07); border-radius:14px; padding:10px 12px; margin-bottom:8px; background: rgba(255,255,255,0.03); }
.sc-top { display:flex; justify-content:space-between; gap:8px; align-items:flex-start; }
.sc-name { font-weight:600; color:#E8EDFF; font-size:.86rem; }
.sc-meta { color:#8A94AD; font-size:.7rem; margin-top:2px; }
.sc-reason { color:#C9D2EA; font-size:.76rem; margin-top:6px; line-height:1.45; }
.tag-ok { color:#7EE7C8; background: rgba(45,212,167,0.12); border:1px solid rgba(45,212,167,0.35); }
.tag-ng { color:#FFA3B1; background: rgba(255,107,129,0.12); border:1px solid rgba(255,107,129,0.35); }
.champ { border-radius:16px; padding:14px; border:1px solid rgba(245,184,75,0.45);
  background: linear-gradient(135deg, rgba(245,184,75,0.14), rgba(108,140,255,0.08)); }
.champ .t { font-size:.7rem; color:#F8D48A; font-weight:700; letter-spacing:.06em; }
.champ .n { font-size:1rem; font-weight:700; color:#FFF7E6; margin-top:3px; }

/* chat timeline */
.chat { display:flex; flex-direction:column; gap:10px; }
.msg { display:flex; gap:8px; align-items:flex-start; }
.msg.me { flex-direction: row-reverse; }
.avatar { flex:0 0 34px; width:34px; height:34px; border-radius:12px; display:flex; align-items:center; justify-content:center; font-size:17px;
  background: color-mix(in srgb, var(--c) 22%, transparent); border:1px solid color-mix(in srgb, var(--c) 45%, transparent); }
.bubble { max-width: 86%; border-radius: 16px; padding: 8px 12px; border:1px solid rgba(255,255,255,0.07); background: rgba(255,255,255,0.04); }
.msg.me .bubble { background: color-mix(in srgb, var(--c) 16%, rgba(255,255,255,0.02)); border-color: color-mix(in srgb, var(--c) 35%, transparent);
  border-top-right-radius: 6px; }
.msg:not(.me) .bubble { border-top-left-radius: 6px; border-left: 3px solid var(--c); }
.bubble.event { background: rgba(138,148,173,0.07); border-style: dashed; }
.b-head { display:flex; gap:6px; align-items:center; flex-wrap:wrap; font-size:.68rem; color:#8A94AD; margin-bottom:3px; }
.b-from { font-weight:700; color: var(--c); }
.b-text { color:#E3E9FA; font-size:.82rem; line-height:1.5; white-space: pre-wrap; word-break: break-word; }
.b-text p { margin: 0 0 4px; }
details.orig { margin-top:6px; }
details.orig summary { cursor:pointer; color:#8A94AD; font-size:.7rem; list-style:none; }
details.orig summary::-webkit-details-marker { display:none; }
details.orig summary::before { content:"▸ "; }
details.orig[open] summary::before { content:"▾ "; }
details.orig .o { margin-top:4px; padding:6px 8px; border-radius:8px; background: rgba(0,0,0,0.25); color:#A9B3CC; font-size:.72rem;
  white-space: pre-wrap; word-break: break-word; }

/* risk */
.lim { margin-bottom: 12px; }
.lim-top { display:flex; justify-content:space-between; font-size:.78rem; color:#C9D2EA; margin-bottom:5px; }
.lim-top b { color:#F3F6FF; font-variant-numeric: tabular-nums; }
.lim-track { height:10px; border-radius:10px; background: rgba(255,255,255,0.06); overflow:hidden; position:relative; }
.lim-fill { height:100%; border-radius:10px; background: var(--c); box-shadow: 0 0 12px var(--c); min-width: 2px; }
.alert { display:flex; gap:10px; align-items:flex-start; padding:10px 12px; border-radius:14px; margin-bottom:8px; font-size:.82rem; }
.alert.ok { background: rgba(45,212,167,0.09); border:1px solid rgba(45,212,167,0.3); color:#BFF3E3; }
.alert.warn { background: rgba(245,184,75,0.1); border:1px solid rgba(245,184,75,0.35); color:#FBE3B2; }
.alert.bad { background: rgba(255,107,129,0.1); border:1px solid rgba(255,107,129,0.4); color:#FFC3CD; }
/* phones: keep the three risk gauges in one row */
[data-testid="stMarkdownContainer"]:has(.gauge-anchor) { display:none; }
@media (max-width: 640px) {
  [data-testid="stHorizontalBlock"]:has(.gauge-anchor), [data-testid="stLayoutWrapper"]:has(.gauge-anchor) [data-testid="stHorizontalBlock"] { flex-wrap: nowrap !important; gap: 2px !important; }
  [data-testid="stHorizontalBlock"]:has(.gauge-anchor) > div, [data-testid="stLayoutWrapper"]:has(.gauge-anchor) [data-testid="stHorizontalBlock"] > div { min-width: 0 !important; flex: 1 1 0 !important; width: auto !important; }
}
.gauge-anchor { display:none; }
.lim-top { display:flex; justify-content:space-between; align-items:baseline; gap:8px; }
.lim-top b { white-space:nowrap; font-variant-numeric: tabular-nums; }
.limits-grid { display:grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap:6px; }
.lim-item { display:flex; justify-content:space-between; gap:6px; padding:8px 10px; border-radius:12px; background: rgba(255,255,255,0.03);
  border:1px solid rgba(255,255,255,0.06); font-size:.76rem; color:#C9D2EA; }
.lim-item b { color:#F3F6FF; }

/* team */
.team { display:grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap:8px; }
@media (min-width: 900px) { .team { grid-template-columns: repeat(4, minmax(0,1fr)); } }
.tm { display:flex; gap:9px; padding:10px; border-radius:14px; background: rgba(255,255,255,0.03); border:1px solid rgba(255,255,255,0.07); }
.tm .avatar { flex-basis:32px; width:32px; height:32px; font-size:16px; }
.tm .nm { font-weight:700; color:#E8EDFF; font-size:.78rem; }
.tm .stt { font-size:.66rem; color:#8A94AD; }
.tm .sm { font-size:.7rem; color:#B7C0D6; margin-top:3px; line-height:1.4; }

/* streamlit widgets */
[data-testid="stTabs"] [data-baseweb="tab-list"] { gap:4px; background: rgba(255,255,255,0.035); border:1px solid rgba(255,255,255,0.06);
  padding:4px; border-radius:14px; }
[data-testid="stTabs"] [data-baseweb="tab"] { border-radius:10px; padding: 6px 10px; color:#9AA5C0; font-weight:600; font-size:.84rem; flex:1; justify-content:center; }
[data-testid="stTabs"] [aria-selected="true"] { background: linear-gradient(135deg, rgba(108,140,255,0.35), rgba(139,92,246,0.28)); color:#F3F6FF !important; }
[data-testid="stTabs"] [data-baseweb="tab-highlight"], [data-testid="stTabs"] [data-baseweb="tab-border"] { display:none; }
.stButton > button, [data-testid="stFormSubmitButton"] > button { border-radius:12px; border:1px solid rgba(255,255,255,0.1);
  background: rgba(255,255,255,0.04); color:#DCE3F7; font-weight:600; }
.stButton > button:hover { border-color: rgba(108,140,255,0.6); color:#fff; }
[data-testid="stExpander"] details { border-radius:14px !important; border:1px solid rgba(255,255,255,0.07) !important; background: rgba(255,255,255,0.025); }
[data-testid="stDataFrame"] { border-radius:14px; overflow:hidden; border:1px solid rgba(255,255,255,0.07); }
[data-testid="stPills"] button { border-radius:999px !important; }
.login-wrap { max-width: 380px; margin: 12vh auto 0; text-align:center; }
.login-logo { width:64px; height:64px; border-radius:20px; margin:0 auto 14px; display:flex; align-items:center; justify-content:center; font-size:30px;
  background: linear-gradient(135deg, #6C8CFF, #8B5CF6); box-shadow: 0 12px 30px rgba(108,140,255,0.4); }
.login-title { font-size:1.25rem; font-weight:700; color:#F3F6FF; }
.login-sub { color:#8A94AD; font-size:.78rem; margin: 4px 0 14px; }
[data-testid="stForm"] { border-radius:18px; border:1px solid rgba(255,255,255,0.08); background: rgba(255,255,255,0.03); padding: 16px; }
</style>
"""


def inject_css() -> None:
    md(CSS)


# ---------------------------------------------------------------- password gate (styled)
def styled_password_gate() -> None:
    if st.session_state.get("authed"):
        return
    inject_css()
    expected = _expected_password()
    md('<div class="login-wrap"><div class="login-logo">📈</div><div class="login-title">Trading Desk ダッシュボード</div>'
       '<div class="login-sub">ペーパー運用 · 閲覧にはパスワードが必要です</div></div>')
    _, mid, _ = st.columns([1, 6, 1]) if True else (None, None, None)
    with mid:
        if not expected:
            st.error("パスワードが設定されていません。管理者に連絡してください。")
            st.stop()
        with st.form("login"):
            pw = st.text_input("パスワード", type="password", placeholder="パスワードを入力")
            ok = st.form_submit_button("ログイン", width="stretch")
        if ok:
            if hmac.compare_digest(pw.strip().encode(), expected.encode()):
                st.session_state["authed"] = True
                st.rerun()
            st.error("パスワードが違います。")
    st.stop()


# ---------------------------------------------------------------- charts
def equity_frame(acct: dict) -> pd.DataFrame:
    hist = acct.get("equity_history") or []
    if not hist:
        return pd.DataFrame()
    df = pd.DataFrame(hist)
    if "at" not in df or "equity" not in df:
        return pd.DataFrame()
    df["t"] = pd.to_datetime(df["at"], utc=True, errors="coerce").dt.tz_convert("Asia/Tokyo").dt.tz_localize(None)
    df["equity"] = pd.to_numeric(df["equity"], errors="coerce")
    df = df.dropna(subset=["t", "equity"]).sort_values("t")
    if df.empty:
        return df
    peak = df["equity"].cummax()
    df["dd"] = (df["equity"] / peak - 1.0) * 100.0
    return df


def _style_fig(fig, height=230):
    fig.update_layout(
        height=height, margin=dict(l=6, r=6, t=8, b=6),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family=FONT, color="#A9B3CC", size=11),
        hovermode="x unified", showlegend=False,
        hoverlabel=dict(bgcolor="#161D33", bordercolor="rgba(255,255,255,0.1)", font=dict(color="#EEF2FF")),
    )
    fig.update_xaxes(tickformat="%H:%M", gridcolor=GRID, zeroline=False, showline=False, tickfont=dict(size=10))
    fig.update_yaxes(gridcolor=GRID, zeroline=False, showline=False, tickfont=dict(size=10))
    return fig


def chart_equity(df: pd.DataFrame) -> None:
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=df["t"], y=df["equity"], mode="lines", line=dict(color=ACCENT, width=2.4, shape="spline"),
                             fill="tozeroy", fillcolor="rgba(108,140,255,0.12)",
                             hovertemplate="%{x|%m/%d %H:%M}<br>資産 $%{y:,.0f}<extra></extra>"))
    _style_fig(fig)
    lo, hi = float(df["equity"].min()), float(df["equity"].max())
    pad = max((hi - lo) * 0.25, hi * 0.002)
    fig.update_yaxes(range=[lo - pad, hi + pad], tickprefix="$", tickformat=",.0f")
    span_h = (df["t"].max() - df["t"].min()).total_seconds() / 3600
    if span_h > 36:
        fig.update_xaxes(tickformat="%m/%d %H:%M")
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})


def chart_drawdown(df: pd.DataFrame, limit: float | None) -> None:
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=df["t"], y=df["dd"], mode="lines", line=dict(color=RED, width=2),
                             fill="tozeroy", fillcolor="rgba(255,107,129,0.18)",
                             hovertemplate="%{x|%m/%d %H:%M}<br>ドローダウン %{y:.2f}%<extra></extra>"))
    _style_fig(fig, height=190)
    if limit:
        fig.add_hline(y=-abs(limit) * 100, line=dict(color=AMBER, width=1, dash="dot"),
                      annotation_text=f"上限 -{abs(limit) * 100:.0f}%", annotation_font=dict(color=AMBER, size=10),
                      annotation_position="bottom right")
        fig.update_yaxes(range=[-abs(limit) * 100 * 1.1, max(0.2, float(df["dd"].max()) + 0.2)])
    else:
        fig.update_yaxes(range=[min(-0.5, float(df["dd"].min()) * 1.2), 0.2])
    fig.update_yaxes(ticksuffix="%")
    span_h = (df["t"].max() - df["t"].min()).total_seconds() / 3600
    if span_h > 36:
        fig.update_xaxes(tickformat="%m/%d %H:%M")
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})


# ---------------------------------------------------------------- header
def desk_numbers(d: dict) -> dict:
    risk, acct, exe = d["risk"], d["account"], d["execution"]
    equity = risk.get("equity", exe.get("equity"))
    if equity is None:
        hist = acct.get("equity_history") or []
        equity = hist[-1]["equity"] if hist else acct.get("cash")
    positions = exe.get("positions") or acct.get("positions") or {}
    approved = (d["validated"] or {}).get("approved") or []
    return {"equity": equity, "start": acct.get("starting_cash"), "positions": positions, "approved": approved}


def render_header(d: dict) -> None:
    n = desk_numbers(d)
    risk = d["risk"]
    killed = bool(d["kill"]) or bool(risk.get("killed"))
    flags = risk.get("flags") or []
    halted = any(str(f).startswith("HALT") for f in flags)
    pills = [pill("ペーパー運用", "accent")]
    pills.append(pill("キルスイッチ 作動中", "bad", dot=True) if killed
                 else pill("キルスイッチ オフ", "ok", dot=True))
    if halted:
        pills.append(pill("日次損失停止", "bad"))
    if MODE == "snapshot":
        snap_at = (d.get("meta") or {}).get("snapshot_at")
        pills.append(pill(f"📸 スナップショット {to_jst(snap_at)} JST", "neutral"))
    else:
        pills.append(pill(f"🟢 ライブ {datetime.now(JST).strftime('%H:%M')} JST", "neutral"))
    md('<div class="hero"><div class="hero-title"><div class="hero-logo">📈</div><div>'
       '<h1>Trading Desk</h1><div class="sub">エージェント運用ダッシュボード</div></div></div>'
       f'<div class="pills">{"".join(pills)}</div></div>')

    eq, start = n["equity"], n["start"]
    since = (eq / start - 1) if (eq is not None and start) else None
    day = risk.get("day_pnl")
    dd = risk.get("drawdown")
    max_dd = ((d["limits"] or {}).get("risk") or {}).get("max_drawdown")
    cards = [
        kpi("資産", fmt_usd(eq), None if since is None else f"{since:+.2%} 開始時比", tone_of(since)),
        kpi("本日損益", fmt_pct(day, 2, signed=True), None, tone_of(day)),
        kpi("ドローダウン", fmt_pct(dd), None if not max_dd else f"上限 {max_dd:.0%}", "neg" if (dd or 0) > 0 else "neutral"),
        kpi("ポジション", f"{len(n['positions'])} 件", "保有なし" if not n["positions"] else "保有中"),
        kpi("承認済み戦略", f"{len(n['approved'])} 件", "Validator 承認"),
    ]
    md(f'<div class="kpis">{"".join(cards)}</div>')


# ---------------------------------------------------------------- 概要
TREND_STYLE = {
    "uptrend": ("▲", "#2DD4A7"),
    "downtrend": ("▼", "#FF6B81"),
    "range/transition": ("◆", "#F5B84B"),
}


def regime_card(sym: str, m: dict | None) -> str:
    hold = sym in STOCKS_ON_HOLD
    if not m:
        return (f'<div class="rg" style="--c:{MUTED}"><div class="rg-top"><span class="rg-sym">{esc(disp_sym(sym))}</span>'
                + ('<span class="hold-tag">保留中</span>' if hold else "") + '</div><div class="rg-char">データなし</div></div>')
    trend = m.get("trend")
    icon, color = TREND_STYLE.get(trend, ("●", MUTED))
    trend_ja = TREND_JA.get(trend, ja(trend) if trend else "—")
    vol = m.get("vol_regime")
    vol_cls = {"high": "badge-high", "low": "badge-low"}.get(vol, "")
    vol_ja = VOL_JA.get(vol, vol or "—")
    price = m.get("price")
    rsi = m.get("rsi_14")
    rsi_html = ""
    if rsi is not None:
        pos = max(0.0, min(100.0, float(rsi)))
        rsi_html = (f'<div class="rsi"><div class="rsi-lbl"><span>RSI14</span><span>{float(rsi):.1f}</span></div>'
                    f'<div class="rsi-track"><div class="rsi-mark" style="left:calc({pos:.1f}% - 1.5px)"></div></div></div>')
    else:
        rsi_html = '<div class="rsi"><div class="rsi-lbl"><span>RSI14</span><span>—</span></div><div class="rsi-track" style="opacity:.35"></div></div>'

    def ret(v):
        if v is None:
            return '<span>—</span>'
        c = GREEN if v > 0 else (RED if v < 0 else MUTED)
        return f'<span style="color:{c}">{v * 100:+.1f}%</span>'
    price_txt = fmt_num(price) if price is not None else ("—" if not hold else "保留中")
    char = CHAR_JA.get(m.get("character"), ja(m.get("character"))) if m.get("character") else "—"
    return (
        f'<div class="rg{" hold" if hold else ""}" style="--c:{color}">'
        f'<div class="rg-top"><span class="rg-sym">{esc(disp_sym(sym))}</span>'
        + ('<span class="hold-tag">保留中</span>' if hold else f'<span class="badge {vol_cls}">ボラ {esc(vol_ja)}</span>')
        + '</div>'
        f'<div class="rg-trend">{icon} {esc(trend_ja)}</div>'
        f'<div class="rg-price">{esc(price_txt)}</div>'
        f'<div class="rg-rets"><span>1週 {ret(m.get("ret_1w"))}</span><span>1ヶ月 {ret(m.get("ret_1m"))}</span>'
        + (f'<span class="badge {vol_cls}">ボラ {esc(vol_ja)}</span>' if hold else "") + '</div>'
        f'{rsi_html}'
        f'<div class="rg-meta"><span>Hurst {fmt_num(m.get("hurst"), 3)}</span></div>'
        f'<div class="rg-char">{esc(char)}</div></div>'
    )


def tab_overview(d: dict) -> None:
    risk, acct, exe = d["risk"], d["account"], d["execution"]
    killed = bool(d["kill"]) or bool(risk.get("killed"))
    flags = risk.get("flags") or []
    halted = any(str(f).startswith("HALT") for f in flags)
    sup = d["supervisor"]
    alive = pid_alive(sup.get("pid"))

    def status(cls, ico, lbl, val):
        return f'<div class="status {cls}"><span class="ico">{ico}</span><div><div class="lbl">{esc(lbl)}</div><div class="val">{esc(val)}</div></div></div>'
    items = [
        status("bad" if killed else "ok", "🛑" if killed else "🟢", "キルスイッチ", "作動中" if killed else "オフ"),
        status("bad" if halted else "ok", "⛔" if halted else "🟢", "日次損失停止", "停止中" if halted else "なし"),
    ]
    if MODE == "snapshot":
        items.append(status("ok", "📸", "デスクプロセス", f"記録時点 pid {sup.get('pid')}"))
    elif alive is True:
        items.append(status("ok", "⚙️", "デスクプロセス", f"稼働中 (pid {sup.get('pid')})"))
    elif alive is False:
        items.append(status("warn", "⚠️", "デスクプロセス", "停止の可能性"))
    else:
        items.append(status("warn", "❔", "デスクプロセス", "状態不明"))
    md(f'<div class="status-row">{"".join(items)}</div>')
    if killed and d["kill"]:
        md(f'<div class="alert bad" style="margin-top:8px"><span>🛑</span><div>{esc(ja(d["kill"]))}</div></div>')
    md(f'<div style="color:#8A94AD;font-size:.68rem;margin-top:6px">デスク最終更新 {esc(to_jst(sup.get("at")))} JST'
       f' ／ リスクスロットル {esc(fmt_num(risk.get("throttle")))}</div>')

    section("ポジション")
    positions = exe.get("positions") or acct.get("positions") or {}
    if positions:
        cards = []
        for sym, p in positions.items():
            if isinstance(p, dict):
                detail = " ／ ".join(f"{FIELD_JA.get(k, k)}: {SIDE_JA.get(v, v) if k == 'side' else fmt_num(v, 4) if isinstance(v, (int, float)) else v}"
                                    for k, v in p.items())
            else:
                detail = f"数量: {fmt_num(p, 4)}"
            cards.append(f'<div class="card pos"><div class="sym">{esc(disp_sym(sym))}</div><div class="q">{esc(detail)}</div></div>')
        md(f'<div class="pos-grid">{"".join(cards)}</div>')
    else:
        empty("オープンポジションはありません。", "💤")

    df = equity_frame(acct)
    lim = ((d["limits"] or {}).get("risk") or {}).get("max_drawdown")
    if len(df) >= 2:
        section("資産推移", "JST")
        chart_equity(df)
        section("ドローダウン", "ピークからの下落率")
        chart_drawdown(df, lim)
    elif len(df) == 1:
        empty("資産履歴が1点のみのため、グラフはまだ描けません。", "📈")

    scout = d["scout"]
    # 現行デスク銘柄以外（旧 NVDA など）の残存データはカードに出さない
    markets = {m.get("symbol"): m for m in (scout.get("markets") or []) if in_current_universe(m.get("symbol"))}
    changes = scout.get("changes") or []
    section("銘柄別レジーム", f"Market Scout {to_jst(scout.get('at'))} JST")
    order = list(CURRENT_SYMBOLS)
    md('<div class="rg-grid">' + "".join(regime_card(s, markets.get(s)) for s in order) + "</div>")
    md(f'<div style="color:#8A94AD;font-size:.7rem;margin-top:6px">レジーム変化: {len(changes)} 件</div>')
    if changes:
        for c in changes:
            txt = ja(c) if not isinstance(c, dict) else " ／ ".join(f"{FIELD_JA.get(k, k)}: {ja(v) if isinstance(v, str) else v}" for k, v in c.items())
            md(f'<div class="alert warn"><span>🔄</span><div>{esc(txt)}</div></div>')
    held = [s for s in STOCKS_ON_HOLD if s in markets and markets[s].get("price") is None]
    if held:
        md(f'<div style="color:#8A94AD;font-size:.68rem;margin-top:4px">※ {esc(" / ".join(disp_sym(h) for h in held))} は保留中のため価格・RSI が空欄です。</div>')

    regime_reference_panel()

    section("チーム状況")
    hb = d["heartbeats"]
    cards = []
    for k in ("chief", "scout", "research", "validate", "portfolio", "risk", "execute"):
        h = hb.get(k)
        if not h:
            continue
        name = AGENT_BY_KEY.get(k, k)
        emoji, color = agent_style(name)
        stt = h.get("status")
        st_color = GREEN if stt == "ok" else (RED if stt == "error" else AMBER)
        cards.append(f'<div class="tm" style="--c:{color}"><div class="avatar">{emoji}</div><div style="min-width:0">'
                     f'<div class="nm">{esc(AGENT_JA.get(k, k))}</div>'
                     f'<div class="stt"><span style="color:{st_color}">●</span> {esc(ja_status(stt))} · {esc(to_jst(h.get("at")))} JST</div>'
                     f'<div class="sm">{esc(ja(h.get("summary")))}</div></div></div>')
    if cards:
        md(f'<div class="team">{"".join(cards)}</div>')
    else:
        empty("ハートビートの記録がありません。")


# ---------------------------------------------------------------- 決定事項
def strategy_card(it: dict, verdict: str) -> str:
    checks = it.get("checks") or {}
    oos = (checks.get("sharpe_oos") or {}).get("value", it.get("sharpe_oos"))
    dsr = (checks.get("dsr") or {}).get("value", it.get("dsr"))
    reasons = [ja(x) for x in (it.get("reasons") or [])]
    tag = f'<span class="badge {"tag-ok" if verdict == "承認" else "tag-ng"}">{esc(verdict)}</span>'
    meta = f'{esc(disp_sym(it.get("symbol")))} · ID {esc(it.get("id") or "—")} · OOS Sharpe {fmt_num(oos)} · DSR {fmt_num(dsr, 3)}'
    reason = "；".join(reasons) if reasons else ("全チェック通過" if verdict == "承認" else "—")
    return (f'<div class="sc"><div class="sc-top"><div><div class="sc-name">{esc(it.get("name") or "—")}</div>'
            f'<div class="sc-meta">{meta}</div></div>{tag}</div><div class="sc-reason">{esc(reason)}</div></div>')


def tab_decisions(d: dict) -> None:
    res = d["research"]
    runs = d["runs"]
    val = d["validated"] or {}
    appr, rej = val.get("approved") or [], val.get("rejected") or []
    tested = sum(int(r[3] or 0) for r in runs) if runs else (res.get("tested") or 0)
    passed = sum(int(r[4] or 0) for r in runs) if runs else (res.get("winners") or 0)
    champ = champion_of(appr)

    section("戦略パイプライン", f"リサーチ実行 {len(runs)} 回")
    steps = [
        ("🧪", "リサーチ", "テスト", tested, ""),
        ("🧪", "ゲート通過", "合格", passed, "hi"),
        ("✅", "Validator", "承認", len(appr), "hi"),
        ("🏆", "チャンピオン", "候補", 1 if champ else 0, "win" if champ else ""),
    ]
    parts = []
    for i, (ico, who, lbl, num, cls) in enumerate(steps):
        if i:
            parts.append('<div class="pipe-arrow">›</div>')
        parts.append(f'<div class="pipe-step {cls}"><div class="who"><span class="pico">{ico}</span>{esc(who)}</div><div class="n">{num:,}</div><div class="l">{esc(lbl)}</div></div>')
    md(f'<div class="pipe">{"".join(parts)}</div>')
    if rej:
        md(f'<div style="color:#8A94AD;font-size:.7rem;margin-top:6px">Validator 却下: {len(rej)} 件</div>')

    section("リサーチ履歴")
    if runs:
        df = pd.DataFrame(runs, columns=["実行", "開始", "終了", "テスト数", "合格数", "状態"])
        df["開始"] = df["開始"].map(to_jst)
        df["終了"] = df["終了"].map(to_jst)
        df["状態"] = df["状態"].map(ja_status)
        st.dataframe(df, hide_index=True, width="stretch")
        md('<div style="color:#8A94AD;font-size:.68rem">時刻は JST</div>')
    elif res:
        md(f'<div class="card">実行 #{esc(res.get("run_id"))}: {esc(res.get("tested"))} 件テスト、{esc(res.get("winners"))} 件合格</div>')
    else:
        empty("リサーチ結果はまだありません。", "🧪")
    if res:
        md(f'<div style="color:#8A94AD;font-size:.7rem;margin-top:4px">最新の実行 #{esc(res.get("run_id"))} ({esc(to_jst(res.get("at")))} JST): '
           f'{esc(res.get("tested"))} 件テスト / {esc(res.get("winners"))} 件ゲート通過 / 候補 {len(res.get("candidates") or [])} 件</div>')
        cands = res.get("candidates") or []
        if cands:
            section("リサーチ候補")
            md("".join(strategy_card(c, "候補") .replace("tag-ng", "") for c in cands))
    report = res.get("report")
    if report:
        rp = (SNAPSHOT / report.replace(".desk/", "", 1)) if MODE == "snapshot" else (DESK_ROOT / report)
        if rp.exists():
            show_report(rp, d["ja_summaries"], "最新リサーチレポート (惜しい戦略と不採用理由を含む)")

    section("検証 (Validator)", f"{to_jst(val.get('at'))} JST" if val else "")
    if val:
        md(f'<div class="card">リサーチ実行 #{esc(val.get("research_run"))} に対して: '
           f'<b style="color:{GREEN}">承認 {len(appr)} 件</b> ／ <b style="color:{RED}">却下 {len(rej)} 件</b></div>')
        if appr or rej:
            md("".join(strategy_card(a, "承認") for a in appr) + "".join(strategy_card(r, "却下") for r in rej))
            with st.expander("表で見る"):
                st.dataframe(pd.DataFrame(verdict_rows(appr, "承認") + verdict_rows(rej, "却下")), hide_index=True, width="stretch")
        else:
            empty("検証対象の候補はありませんでした。", "✅")
    else:
        empty("検証結果はまだありません。", "✅")

    section("チャンピオン候補")
    if champ:
        md(f'<div class="champ"><div class="t">🏆 チャンピオン候補</div><div class="n">{esc(champ.get("name"))}</div>'
           f'<div class="sc-meta">{esc(disp_sym(champ.get("symbol")))} · ID {esc(champ.get("id"))} · OOS Sharpe {fmt_num(champ.get("sharpe_oos"))}</div></div>')
    else:
        empty("承認済み戦略がまだないため、チャンピオン候補はありません。", "🏆")
    md('<div style="color:#8A94AD;font-size:.68rem;margin-top:4px">選定基準: 承認済み戦略のうち out-of-sample Sharpe が最大のもの（同点は DSR、次にドローダウン）。</div>')

    pf = d["portfolio"]
    targets = pf.get("targets") or {}
    risk = d["risk"]
    section("ポートフォリオ目標 (Portfolio Manager)", f"{to_jst(pf.get('at'))} JST")
    if targets:
        syms = sorted(set(targets) | set(risk.get("approved") or {}) | set(risk.get("current") or {}))
        rows = [{"銘柄": disp_sym(s), "要求": fmt_pct(targets.get(s)), "承認 (Risk Officer)": fmt_pct((risk.get("approved") or {}).get(s)),
                 "現在": fmt_pct((risk.get("current") or {}).get(s))} for s in syms]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        empty("目標ウェイトはありません（すべてフラット）。", "📊")
    if pf.get("strategies"):
        st.dataframe(format_symbol_col(ja_columns(pd.DataFrame(pf["strategies"]))), hide_index=True, width="stretch")

    section("約定 / ジャーナル (Execution Trader)")
    j = d["journal"]
    fills = (d["execution"] or {}).get("fills") or []
    if not j.empty:
        jj = j.copy()
        if "time" in jj.columns:
            jj["time"] = jj["time"].map(to_jst)
        if "symbol" in jj.columns:
            jj["symbol"] = jj["symbol"].map(disp_sym)
        if "side" in jj.columns:
            jj["side"] = jj["side"].map(lambda v: SIDE_JA.get(v, v))
        if "reason" in jj.columns:
            jj["reason"] = jj["reason"].map(ja)
        jj = jj.rename(columns=JOURNAL_COLS_JA)
        st.dataframe(jj.iloc[::-1], hide_index=True, width="stretch")
        md(f'<div style="color:#8A94AD;font-size:.68rem">ジャーナル {len(j)} 件（時刻は JST）</div>')
    elif fills:
        st.dataframe(format_symbol_col(ja_columns(pd.DataFrame(fills))).rename(columns=JOURNAL_COLS_JA), hide_index=True, width="stretch")
    else:
        empty("約定はまだありません（ジャーナルなし、約定 0 件）。", "⚡")
    breaks = (d["execution"] or {}).get("reconcile_breaks") or []
    if breaks:
        md(f'<div class="alert warn"><span>⚠️</span><div>照合の不一致: {esc(breaks)}</div></div>')

    decisions = (d["chief"] or {}).get("decisions") or []
    section("Chief of Staff の判断待ち")
    if decisions:
        for x in decisions:
            md(f'<div class="alert warn"><span>🧭</span><div>{esc(ja(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)))}</div></div>')
    else:
        empty("判断待ちの項目はありません。", "🧭")


# ---------------------------------------------------------------- やり取り
def chat_html(x: dict) -> str:
    emoji, color = agent_style(x["送信元"])
    me = " me" if x["送信元"] == "Scope" or str(x["送信元"]).startswith("Scope") else ""
    ev = " event" if x["種類"].startswith("イベント") else ""
    text = esc(x["内容"]).replace("\n", "<br>")
    orig = ""
    if x.get("原文") and x["原文"] != x["内容"]:
        orig = f'<details class="orig"><summary>原文</summary><div class="o">{esc(x["原文"])}</div></details>'
    to = f' → {esc(x["宛先"])}' if x["宛先"] and x["宛先"] != "デスク記録" else ""
    return (f'<div class="msg{me}" style="--c:{color}"><div class="avatar">{emoji}</div><div class="bubble{ev}">'
            f'<div class="b-head"><span class="b-from">{esc(x["送信元"])}{to}</span><span>·</span><span>{esc(x["時刻 (JST)"])}</span>'
            f'<span>·</span><span>{esc(x["種類"])}</span></div><div class="b-text">{text}</div>{orig}</div></div>')


def tab_timeline(d: dict) -> None:
    items = []
    for m in d["messages"]:
        items.append({
            "ts": parse_ts(m.get("timestamp")), "時刻 (JST)": to_jst(m.get("timestamp")),
            "送信元": m.get("from") or m.get("agent") or "?", "宛先": m.get("to") or "—",
            "種類": "エージェント間メッセージ",
            "内容": m.get("text_ja") or ja(m.get("text") or ""),
            "原文": (m.get("text") or "") if m.get("text_ja") else None,
        })
    for e in d["events"]:
        ag = e.get("agent")
        items.append({
            "ts": parse_ts(e.get("at")), "時刻 (JST)": to_jst(e.get("at")),
            "送信元": AGENT_JA.get(ag, ag or "?"), "宛先": "デスク記録",
            "種類": f"イベント: {EVENT_KIND_JA.get(e.get('kind'), e.get('kind'))}",
            "内容": ja(e.get("message") or ""),
            "原文": e.get("message") or "",
        })
    if d["messages"]:
        mt = datetime.fromtimestamp(MESSAGES.stat().st_mtime, JST).strftime("%m/%d %H:%M")
        md(f'<div style="color:#8A94AD;font-size:.7rem;margin:6px 0">エージェント間メッセージ {len(d["messages"])} 件（書き出し {mt} JST）'
           f'＋ デスクのイベントログ {len(d["events"])} 件。メッセージの時刻は分単位です。</div>')
    else:
        md('<div style="color:#8A94AD;font-size:.7rem;margin:6px 0">エージェントのメッセージ書き出しがないため、デスクのイベントログを表示しています。</div>')
    if not items:
        empty("表示できるやり取りがありません。", "💬")
        return
    agents = sorted({x["送信元"] for x in items} | {x["宛先"] for x in items if x["宛先"] != "デスク記録"})
    sel = []
    if hasattr(st, "pills"):
        sel = st.pills("エージェントで絞り込み", agents, selection_mode="multi", default=[],
                       format_func=lambda a: f"{agent_style(a)[0]} {a}", label_visibility="collapsed") or []
    else:
        sel = st.multiselect("エージェントで絞り込み", agents, default=[])
    c1, c2 = st.columns([1, 1])
    kinds = sorted({x["種類"].split(":")[0] for x in items})
    ksel = c1.multiselect("種類", kinds, default=[], placeholder="種類で絞り込み", label_visibility="collapsed")
    q = c2.text_input("キーワード検索", "", placeholder="キーワード検索", label_visibility="collapsed")
    if sel:
        items = [x for x in items if x["送信元"] in sel or x["宛先"] in sel]
    if ksel:
        items = [x for x in items if x["種類"].split(":")[0] in ksel]
    if q:
        items = [x for x in items if q.lower() in str(x["内容"]).lower() or q.lower() in str(x.get("原文") or "").lower()]
    items.sort(key=lambda x: x["ts"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    md(f'<div style="color:#8A94AD;font-size:.7rem;margin-bottom:8px">{len(items)} 件表示（新しい順）</div>')
    shown = items[:80]
    md('<div class="chat">' + "".join(chat_html(x) for x in shown) + "</div>")
    if len(items) > len(shown):
        md(f'<div style="color:#8A94AD;font-size:.7rem;margin-top:6px">新しい順に {len(shown)} 件まで表示しています（全 {len(items)} 件）。</div>')


# ---------------------------------------------------------------- リスク
def limit_bar(label: str, used: float | None, limit: float | None) -> str:
    if used is None or not limit:
        return f'<div class="lim"><div class="lim-top"><span>{esc(label)}</span><b>—</b></div></div>'
    ratio = max(0.0, used / limit)
    color = GREEN if ratio < 0.5 else (AMBER if ratio < 0.8 else RED)
    width = min(100.0, ratio * 100)
    return (f'<div class="lim"><div class="lim-top"><span>{esc(label)}</span>'
            f'<b>{used:.2%} <span style="color:#8A94AD;font-weight:500">/ 上限 {limit:.0%}</span> · {ratio:.0%}</b></div>'
            f'<div class="lim-track"><div class="lim-fill" style="width:{width:.1f}%;--c:{color}"></div></div></div>')


def gauge(label: str, value: float | None, max_v: float, suffix: str = "") -> "go.Figure":
    fig = go.Figure(go.Indicator(
        mode="gauge+number", value=(value or 0) * 100,
        number={"suffix": "%", "font": {"size": 20, "color": "#F3F6FF"}},
        title={"text": label, "font": {"size": 12, "color": "#A9B3CC"}},
        gauge={"axis": {"range": [0, max_v * 100], "tickcolor": "#5C6786", "tickfont": {"size": 9}},
               "bar": {"color": ACCENT, "thickness": 0.28},
               "bgcolor": "rgba(255,255,255,0.04)", "borderwidth": 0,
               "steps": [{"range": [0, max_v * 50], "color": "rgba(45,212,167,0.18)"},
                         {"range": [max_v * 50, max_v * 80], "color": "rgba(245,184,75,0.18)"},
                         {"range": [max_v * 80, max_v * 100], "color": "rgba(255,107,129,0.2)"}],
               "threshold": {"line": {"color": RED, "width": 3}, "thickness": 0.8, "value": max_v * 100}},
    ))
    fig.update_layout(height=170, margin=dict(l=18, r=18, t=36, b=4), paper_bgcolor="rgba(0,0,0,0)",
                      font=dict(family=FONT))
    return fig


def tab_risk(d: dict) -> None:
    risk = d["risk"]
    lim = (d["limits"] or {}).get("risk") or {}
    pfl = (d["limits"] or {}).get("portfolio") or {}
    md(f'<div style="color:#8A94AD;font-size:.7rem;margin:6px 0">Risk Officer 最終更新: {esc(to_jst(risk.get("at")))} JST</div>')

    section("リスクフラグ")
    flags = risk.get("flags") or []
    alerts = []
    if d["kill"]:
        alerts.append(f'<div class="alert bad"><span>🛑</span><div>キルスイッチ作動中: {esc(ja(d["kill"]))}</div></div>')
    for f in flags:
        bad = str(f).startswith(("KILL", "HALT"))
        alerts.append(f'<div class="alert {"bad" if bad else "warn"}"><span>{"🛑" if bad else "⚠️"}</span><div>{esc(ja(f))}</div></div>')
    if not alerts:
        alerts.append(f'<div class="alert ok"><span>🛡️</span><div>フラグなし（{len(flags)} 件）。リスクは上限の範囲内です。</div></div>')
    md("".join(alerts))

    section("上限の使用状況")
    dd = risk.get("drawdown")
    dp = risk.get("day_pnl")
    loss = max(0.0, -dp) if dp is not None else None
    approved = risk.get("approved") or {}
    gross = sum(abs(v) for v in approved.values()) if isinstance(approved, dict) else None
    md('<div class="card">'
       + limit_bar("ドローダウン", dd, lim.get("max_drawdown"))
       + limit_bar("本日の損失", loss, lim.get("daily_loss_halt"))
       + limit_bar("グロス・エクスポージャー（承認後）", gross, lim.get("max_gross"))
       + "</div>")
    md('<div class="kpis kpis3">'
       + kpi("資産", fmt_usd(risk.get("equity"))) + kpi("ピーク", fmt_usd(risk.get("peak")))
       + kpi("リスクスロットル", fmt_num(risk.get("throttle"))) + "</div>")

    rows = []
    for s in sorted(set(risk.get("current") or {}) | set(risk.get("requested") or {}) | set(approved)):
        rows.append({"銘柄": disp_sym(s), "現在": fmt_pct((risk.get("current") or {}).get(s)),
                     "要求": fmt_pct((risk.get("requested") or {}).get(s)), "承認": fmt_pct(approved.get(s))})
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        empty("対象ポジションなし（エクスポージャー 0）。", "🛡️")

    section("設定されている上限", "desk.yaml・読み取りのみ")
    lab = {"max_gross": "最大グロス", "daily_loss_halt": "日次損失停止", "max_drawdown": "最大ドローダウン",
           "max_data_age_hours": "データ鮮度上限 (時間)"}
    plab = {"vol_target": "ボラ目標", "max_strategy_weight": "戦略あたり最大ウェイト",
            "max_symbol_weight": "銘柄あたり最大ウェイト", "corr_cap": "相関上限", "allow_short": "ショート許可"}
    items = [(lab.get(k, k), v) for k, v in lim.items()] + [(plab.get(k, k), v) for k, v in pfl.items() if k in plab]
    if items:
        md('<div class="limits-grid">' + "".join(
            f'<div class="lim-item"><span>{esc(k)}</span><b>{esc(ja_bool(v))}</b></div>' for k, v in items) + "</div>")
    else:
        empty("上限設定を読み込めませんでした。")

    risk_events = [e for e in d["events"] if e.get("agent") == "risk" or e.get("kind") in ("limit", "kill", "halt")]
    section("リスク関連イベント")
    if risk_events:
        html_items = []
        for e in risk_events[::-1]:
            html_items.append(chat_html({
                "送信元": AGENT_JA.get(e.get("agent"), e.get("agent") or "?"), "宛先": "デスク記録",
                "時刻 (JST)": to_jst(e.get("at")), "種類": f"イベント: {EVENT_KIND_JA.get(e.get('kind'), e.get('kind'))}",
                "内容": ja(e.get("message")), "原文": e.get("message")}))
        md('<div class="chat">' + "".join(html_items) + "</div>")
    else:
        empty("リスク関連イベントの記録はありません。", "🗒️")


# ---------------------------------------------------------------- 試行・検証管理
if MODE == "live":
    EXPERIMENTS = APP_DIR / "data" / "experiments.json"
    FORWARD_STATE = Path("/workspace/custom-rule-test/mtf-squeeze/forward_state.json")
    SPCX_FORWARD_STATE = Path("/workspace/custom-rule-test/spcx-edge/forward_state.json")
    CRYPTO4H_FORWARD_STATE = Path("/workspace/custom-rule-test/bybit-trend-exp16/forward_state.json")
    EXP53_FORWARD_STATE = Path("/workspace/paper-forward-c2/state.json")
else:
    EXPERIMENTS = SNAPSHOT / "experiments.json"
    FORWARD_STATE = SNAPSHOT / "forward_state.json"
    SPCX_FORWARD_STATE = SNAPSHOT / "spcx_forward_state.json"
    CRYPTO4H_FORWARD_STATE = SNAPSHOT / "crypto4h_forward_state.json"
    EXP53_FORWARD_STATE = SNAPSHOT / "exp53_forward_state.json"

EXP_ACTIVE = {"進行中", "監視中"}
EXP_TONE = {"進行中": "accent", "監視中": "warn", "見送り": "neutral", "完了": "ok", "完了（次段階へ）": "ok"}


def _s(v, default: str = "—") -> str:
    if v is None:
        return default
    s = str(v).strip()
    return s if s else default


def _pct(v, digits: int = 2, signed: bool = True) -> str:
    try:
        x = float(v)
    except Exception:
        return "—"
    return f"{x:+.{digits}f}%" if signed else f"{x:.{digits}f}%"


def _num(v, digits: int = 2) -> str:
    try:
        return f"{float(v):,.{digits}f}"
    except Exception:
        return "—"


EXP_CSS = """
<style>
.exp-wrap { overflow-x:auto; -webkit-overflow-scrolling:touch; border:1px solid rgba(255,255,255,0.07); border-radius:14px; margin: 4px 0 8px; }
table.exp { border-collapse:collapse; width:100%; min-width: 860px; font-size:.76rem; }
table.exp th { text-align:left; color:#8A94AD; font-weight:600; padding:8px 10px; background: rgba(255,255,255,0.04); white-space:nowrap; }
table.exp td { padding:8px 10px; border-top:1px solid rgba(255,255,255,0.06); color:#C9D2EA; vertical-align:top; line-height:1.45; }
table.exp td.nw { white-space:nowrap; }
table.exp td.id { font-weight:700; color:#EEF2FF; white-space:nowrap; }
.fwd { border-radius:16px; padding:12px 14px; border:1px solid rgba(245,184,75,0.4);
       background: linear-gradient(180deg, rgba(245,184,75,0.08), rgba(255,255,255,0.02)); margin: 4px 0 8px; }
.fwd-top { display:flex; justify-content:space-between; gap:8px; flex-wrap:wrap; align-items:center; margin-bottom:8px; }
.fwd-title { font-weight:700; color:#FFF7E6; font-size:.92rem; }
.fwd-grid { display:grid; grid-template-columns: repeat(4, minmax(0,1fr)); gap:8px; }
.fwd-item { background: rgba(255,255,255,0.035); border:1px solid rgba(255,255,255,0.06); border-radius:12px; padding:8px 10px; min-width:0; }
.fwd-l { color:#8A94AD; font-size:.66rem; }
.fwd-v { color:#F3F6FF; font-weight:700; font-size:.9rem; margin-top:2px; font-variant-numeric: tabular-nums; overflow-wrap:anywhere; }
.fwd-s { color:#A9B3CC; font-size:.66rem; margin-top:2px; }
.fwd-note { color:#8A94AD; font-size:.68rem; margin-top:8px; line-height:1.45; }
@media (max-width: 760px) { .fwd-grid { grid-template-columns: repeat(2, minmax(0,1fr)); } }
</style>
"""


def _forward_box(fs) -> None:
    section("EXP-07 フォワード監視（ライブ）", "4h ETH 日足SMA50＋ATRスクイーズ")
    if not isinstance(fs, dict) or not fs:
        empty("フォワード監視の状態ファイル（forward_state.json）がまだありません。", "🛰️")
        return
    meta = fs.get("meta") if isinstance(fs.get("meta"), dict) else {}
    bias = meta.get("daily_bias")
    bias_ja = {"SHORT": "SHORT許可", "LONG": "LONG許可", "NONE": "なし"}.get(str(bias).upper(), _s(bias)) if bias else "—"
    sq = meta.get("squeeze_active_5bars")
    sq_ja = "あり" if sq is True else ("なし" if sq is False else "—")
    rank = meta.get("atr_pct_rank")
    try:
        rank_s = f"{float(rank) * 100:.1f}%"
    except Exception:
        rank_s = "—"
    side = fs.get("open_pos_side")
    pos_ja = "なし（ノーポジ）" if not side else str(side).upper()
    pend = {"NONE": "なし"}.get(str(fs.get("pending_action") or "").upper(), _s(fs.get("pending_action")))
    stale = fs.get("stale_hours")
    try:
        stale_s = f"データ経過 {float(stale):.1f}時間"
    except Exception:
        stale_s = ""
    n_closed = fs.get("closed_trades_count", 0)
    wins = fs.get("wins_c15")
    items = [
        ("最新確定4hバー", _s(fs.get("last_bar_jst")), f"終値 {_num(fs.get('last_close'))}"),
        ("日足SMA50判定", bias_ja, f"確定日 {_s(meta.get('last_daily_date'))} · 終値 {_num(meta.get('last_daily_close'))} / SMA50 {_num(meta.get('last_daily_sma50'))}"),
        ("ATRスクイーズ分位", rank_s, f"直近5本の発動: {sq_ja}（25%以下で発動）"),
        ("保有ポジション", pos_ja, f"待機シグナル: {pend}"),
        ("決済済み取引", f"{_s(n_closed, '0')} 回", f"勝ち（コスト1.5倍） {_s(wins, '0')} 回"),
        ("累計リターン（コスト1倍）", _pct(fs.get("total_ret_c1_pct")), ""),
        ("累計リターン（コスト1.5倍）", _pct(fs.get("total_ret_c15_pct")), ""),
        ("最大DD（コスト1.5倍）", _pct(fs.get("max_dd_c15_pct")), ""),
    ]
    cells = "".join(
        f'<div class="fwd-item"><div class="fwd-l">{esc(a)}</div><div class="fwd-v">{esc(b)}</div>'
        + (f'<div class="fwd-s">{esc(c)}</div>' if c else "") + "</div>"
        for a, b, c in items)
    md('<div class="fwd"><div class="fwd-top"><span class="fwd-title">🛰️ EXP-07 · ETH-USD 4h</span>'
       f'<span class="pills">{pill("監視中", "warn", dot=True)}{pill("期限 2027-01-15", "neutral")}</span></div>'
       f'<div class="fwd-grid">{cells}</div>'
       f'<div class="fwd-note">ルール: {esc(_s(fs.get("strategy")))}<br>'
       f'監視開始 {_s(fs.get("forward_start_jst"))} · 最終チェック {_s(fs.get("checked_at_jst"))}'
       + (f" · {esc(stale_s)}" if stale_s else "") + "</div></div>")
    trades = fs.get("trades_c15")
    if isinstance(trades, list) and trades:
        with st.expander(f"フォワードの決済済みトレード（{len(trades)}件）"):
            try:
                st.dataframe(format_symbol_col(pd.json_normalize(trades)), width="stretch", hide_index=True)
            except Exception:
                st.write(trades)


def _spcx_forward_box(fs, exp=None) -> None:
    """EXP-13: SPCX 1h RSI(14) 平均回帰のフォワード監視状態カード。"""
    exp = exp if isinstance(exp, dict) else {}
    stt = _s(exp.get("status"), "進行中")
    due = _s(exp.get("due"), _s(fs.get("end_date")) if isinstance(fs, dict) else "2027-02-12")
    section("EXP-13 フォワード監視（ライブ）", "SPCX 1h RSI(14)<30/>70 平均回帰（L+S）")
    if not isinstance(fs, dict) or not fs:
        empty("EXP-13 のフォワード監視の状態ファイル（spcx-edge/forward_state.json）がまだありません。", "🛰️")
        return

    def _money(v, signed: bool = False) -> str:
        try:
            x = float(v)
        except Exception:
            return "—"
        return f"{x:+,.2f}" if signed else f"{x:,.2f}"

    pos = str(fs.get("position") or "").strip().lower()
    pos_ja = {"flat": "なし（フラット）", "long": "ロング", "short": "ショート"}.get(pos, _s(fs.get("position")))
    op = fs.get("open_position") if isinstance(fs.get("open_position"), dict) else None
    if op and pos in ("long", "short"):
        pos_sub = (f"建値 {_num(op.get('entry_px'))} · 保有 {_s(op.get('bars_held'), '0')}本"
                   f"（残り {_s(op.get('bars_left_until_max_hold'), '—')}本） · 含み損益（コスト後） {_pct(op.get('unrealized_net_pct'))}")
    else:
        pos_sub = ""
    pend_raw = str(fs.get("pending_action") or "").strip().lower()
    pend_ja = {
        "none": "なし",
        "enter_long_next_open": "翌足始値でロング新規",
        "enter_short_next_open": "翌足始値でショート新規",
        "exit_next_open": "翌足始値で決済",
        "flip_to_long_next_open": "翌足始値でロングへドテン",
        "flip_to_short_next_open": "翌足始値でショートへドテン",
    }.get(pend_raw, _s(fs.get("pending_action")))
    try:
        rsi = float(fs.get("rsi14"))
        rsi_s = f"{rsi:.2f}"
        rsi_sub = "売られすぎ圏（<30）→ ロング候補" if rsi < 30 else ("買われすぎ圏（>70）→ ショート候補" if rsi > 70 else "中立圏（30〜70）")
    except Exception:
        rsi_s, rsi_sub = "—", "Wilder RSI(14)"
    stale = fs.get("stale_hours")
    try:
        stale_s = f"データ経過 {float(stale):.1f}時間"
    except Exception:
        stale_s = ""
    mode_ja = {"paper_forward_watch": "ペーパー監視（注文なし）"}.get(str(fs.get("mode") or ""), _s(fs.get("mode")))
    try:
        cost_s = f"片道 {float(fs.get('cost_bps_per_side')):.0f}bps"
    except Exception:
        cost_s = ""
    n_tr = fs.get("trade_count", 0)
    wins = fs.get("win_count", 0)
    items = [
        ("最新確定1h足", _s(fs.get("last_bar_jst")), f"終値 {_num(fs.get('last_close'))} · NY {_s(fs.get('last_bar_ny'))}"),
        ("RSI(14)", rsi_s, rsi_sub),
        ("保有ポジション", pos_ja, pos_sub),
        ("予定シグナル（次足）", pend_ja, "確定足の終値判定 → 次足始値で約定（ペーパー）"),
        ("フォワード本数", f"{_s(fs.get('forward_bars'), '0')} 本", f"読込 {_s(fs.get('bars_loaded'), '—')} 本 · 形成中除外 {_s(fs.get('dropped_forming_bars'), '0')} 本"),
        ("フォワード取引数", f"{_s(n_tr, '0')} 回", f"勝ち {_s(wins, '0')} 回"),
        ("資産", _money(fs.get("equity")), f"初期 {_money(fs.get('initial_equity'))}" + (f" · {cost_s}" if cost_s else "")),
        ("累計損益", _money(fs.get("total_pnl"), signed=True),
         f"リターン {_pct(fs.get('total_return_pct'))} · 実現 {_money(fs.get('realized_pnl'), signed=True)} / 含み {_money(fs.get('unrealized_pnl'), signed=True)}"),
        ("最大DD", _pct(fs.get("max_drawdown_pct")), ""),
        ("ステータス", stt, mode_ja),
    ]
    cells = "".join(
        f'<div class="fwd-item"><div class="fwd-l">{esc(a)}</div><div class="fwd-v">{esc(b)}</div>'
        + (f'<div class="fwd-s">{esc(c)}</div>' if c else "") + "</div>"
        for a, b, c in items)
    md('<div class="fwd"><div class="fwd-top"><span class="fwd-title">🛰️ EXP-13 · SPCX 1h</span>'
       f'<span class="pills">{pill(stt, EXP_TONE.get(stt, "neutral"), dot=True)}{pill(f"期限 {due}", "neutral")}</span></div>'
       f'<div class="fwd-grid">{cells}</div>'
       f'<div class="fwd-note">ルール: {esc(_s(fs.get("strategy")))}<br>'
       f'監視期間 {_s(fs.get("start_date"))} 〜 {_s(fs.get("end_date"))} · 最終チェック {_s(fs.get("checked_at_jst"))}'
       + (f" · {esc(stale_s)}" if stale_s else "") + "</div></div>")
    trades = fs.get("trades")
    if isinstance(trades, list) and trades:
        with st.expander(f"EXP-13 フォワードの決済済みトレード（{len(trades)}件）"):
            try:
                st.dataframe(format_symbol_col(pd.json_normalize(trades)), width="stretch", hide_index=True)
            except Exception:
                st.write(trades)


def _crypto4h_forward_box(fs, exp=None) -> None:
    """EXP-17: BTC / ETH 4h トレンド確認順張り（EXP-16 上位2候補）のフォワード監視状態カード。"""
    exp = exp if isinstance(exp, dict) else {}
    stt = _s(exp.get("status"), "進行中")
    due = _s(exp.get("due"), _s(fs.get("end_date")) if isinstance(fs, dict) else "2027-02-12")
    section("EXP-17 フォワード監視（ライブ）", "BTC / ETH 4h トレンド確認順張り（EXP-16 上位2候補・Exness 前提）")
    if not isinstance(fs, dict) or not fs:
        empty("EXP-17 のフォワード監視の状態ファイル（bybit-trend-exp16/forward_state.json）がまだありません。", "🛰️")
        return

    def _money(v, signed: bool = False) -> str:
        try:
            x = float(v)
        except Exception:
            return "—"
        return f"{x:+,.2f}" if signed else f"{x:,.2f}"

    def _f(v, digits: int = 2) -> str:
        try:
            return f"{float(v):,.{digits}f}"
        except Exception:
            return "—"

    pend_map = {"none": "なし", "enter_long_next_open": "翌足始値でロング新規", "exit_next_open": "翌足始値で決済"}
    pos_map = {"flat": "なし（フラット）", "long": "ロング"}
    strats = fs.get("strategies") if isinstance(fs.get("strategies"), dict) else {}
    for sym, label in (("BTCUSDT", "BTC 4h EMA50/200 LO"), ("ETHUSDT", "ETH 4h ER20>0.30＋Donchian(20/10) LO")):
        v = strats.get(sym)
        if not isinstance(v, dict) or not v:
            empty(f"EXP-17 {disp_sym(sym)} の状態がまだありません。", "🛰️")
            continue
        ind = v.get("indicators") if isinstance(v.get("indicators"), dict) else {}
        if sym == "BTCUSDT":
            ind_v = f"EMA50 {_f(ind.get('ema50'))} / EMA200 {_f(ind.get('ema200'))}"
            ok = ind.get("trend_ok")
            ind_s = ("5本前 EMA50 " + _f(ind.get("ema50_5ago")) + " · トレンド条件 " + ("成立" if ok is True else "不成立" if ok is False else "—"))
        else:
            ind_v = f"ER20 {_f(ind.get('er20'), 3)}"
            ind_s = f"Donchian20 高値 {_f(ind.get('donchian20_high_prev'))} · Donchian10 安値 {_f(ind.get('donchian10_low_prev'))}"
        pos = str(v.get("position") or "").strip().lower()
        op = v.get("open_position") if isinstance(v.get("open_position"), dict) else None
        pos_sub = ""
        if op and pos == "long":
            pos_sub = (f"建値 {_f(op.get('entry_px'))} · 保有 {_s(op.get('bars_held'), '0')}本"
                       f" · 含み損益（コスト後） {_pct(op.get('unrealized_net_pct'))}")
        pend = pend_map.get(str(v.get("pending_action") or "").strip().lower(), _s(v.get("pending_action")))
        try:
            stale_s = f"データ経過 {float(v.get('stale_hours')):.1f}時間"
        except Exception:
            stale_s = ""
        try:
            cost_s = f"片道 {float(v.get('cost_bps_per_side')):.2f}bps"
        except Exception:
            cost_s = ""
        items = [
            ("最新確定4h足（始値 JST）", _s(v.get("last_bar_open_jst")), f"確定 {_s(v.get('last_bar_close_jst'))} · 終値 {_f(v.get('last_close'))}"),
            ("指標値", ind_v, ind_s),
            ("保有ポジション", pos_map.get(pos, _s(v.get("position"))), pos_sub),
            ("予定シグナル（次足）", pend, "確定足の終値判定 → 次足始値で約定（ペーパー）"),
            ("フォワード本数", f"{_s(v.get('forward_bars'), '0')} 本", f"読込 {_s(v.get('bars_loaded'), '—')} 本"),
            ("フォワード取引数", f"{_s(v.get('trade_count'), '0')} 回", f"勝ち {_s(v.get('win_count'), '0')} 回"),
            ("資産", _money(v.get("equity")), f"初期 {_money(v.get('initial_equity'))}" + (f" · {cost_s}" if cost_s else "")),
            ("累計損益", _money(v.get("total_pnl"), signed=True),
             f"リターン {_pct(v.get('total_return_pct'))} · 実現 {_money(v.get('realized_pnl'), signed=True)} / 含み {_money(v.get('unrealized_pnl'), signed=True)}"),
            ("最大DD", _pct(v.get("max_drawdown_pct")), ""),
            ("ステータス", stt, "ペーパー監視（注文なし）"),
        ]
        cells = "".join(
            f'<div class="fwd-item"><div class="fwd-l">{esc(x)}</div><div class="fwd-v">{esc(y)}</div>'
            + (f'<div class="fwd-s">{esc(z)}</div>' if z else "") + "</div>"
            for x, y, z in items)
        md(f'<div class="fwd"><div class="fwd-top"><span class="fwd-title">🛰️ EXP-17 · {esc(label)}</span>'
           f'<span class="pills">{pill(stt, EXP_TONE.get(stt, "neutral"), dot=True)}{pill(f"期限 {due}", "neutral")}</span></div>'
           f'<div class="fwd-grid">{cells}</div>'
           f'<div class="fwd-note">ルール: {esc(_s(v.get("rule")))}<br>'
           f'監視期間 {_s(fs.get("start_date"))} 〜 {_s(fs.get("end_date"))} · 最終チェック {_s(fs.get("checked_at_jst"))}'
           + (f" · {esc(stale_s)}" if stale_s else "") + "</div></div>")
        trades = v.get("trades")
        if isinstance(trades, list) and trades:
            with st.expander(f"EXP-17 {disp_sym(sym)} フォワードの決済済みトレード（{len(trades)}件）"):
                try:
                    st.dataframe(format_symbol_col(pd.json_normalize(trades)), width="stretch", hide_index=True)
                except Exception:
                    st.write(trades)


def _exp53_forward_box(fs) -> None:
    """EXP-53: 保留戦略の前向きペーパー記録。"""
    section("EXP-53 保留戦略の前向きペーパーテスト", "C2・C4・EXP-51 BTC（ペーパー記録のみ・注文なし）")
    if not isinstance(fs, dict) or not fs:
        empty("EXP-53 の状態ファイルはまだありません。", "🛰️")
        return
    rows = []
    positions = []
    closed = []
    strategies = fs.get("strategies") or {}
    for name, v in strategies.items():
        m = v.get("metrics") or {}
        ev = v.get("first_evaluation") or {}
        current_ev = v.get("evaluation") or {}
        pf = "∞" if m.get("pf_infinite") else _num(m.get("pf"))
        base = v.get("baseline_oos") or {}
        rows.append({
            "戦略": name,
            "保有中ポジション": f'{len(v.get("open_positions") or [])}件' if v.get("open_positions") else "なし",
            "次の足の予定": f'{len(v.get("pending") or [])}件',
            "確定取引数": f'{v.get("closed_count", 0)}{v.get("unit", "取引")}',
            "累計R": f'{float(m.get("sum_r") or 0):+.3f}R',
            "平均R": _num(m.get("avg_r"), 3),
            "PF": pf,
            "バックテストOOS": f'平均 {_num(base.get("avg_r"), 3)}R / PF {_num(base.get("pf"))}',
            "判定": ev.get("verdict") or current_ev.get("status") or "記録中",
        })

        def px(t, key, xkey):
            val = t.get(key)
            if val is None:
                return "—"
            out = f"{float(val):,.2f}"
            if t.get("sym") == "XAUTUSDT":
                conv = t.get(xkey)
                out += f" (XAUUSD換算 {float(conv):,.2f})" if conv is not None else " (XAUUSD換算なし)"
            return out

        for t in v.get("open_positions") or []:
            positions.append({
                "戦略": name, "銘柄": t.get("sym"), "枠": t.get("sleeve") or "—",
                "方向": t.get("direction"), "エントリー (JST)": t.get("entry_jst"),
                "エントリー価格": px(t, "entry", "entry_xauusd"),
                "損切り価格": px(t, "stop", "stop_xauusd"),
                "数量倍率": _num(t.get("scale")),
                "含みR": _num(t.get("unrealized_r"), 3),
            })
        for t in v.get("pending") or []:
            positions.append({
                "戦略": name, "銘柄": t.get("sym"), "枠": t.get("sleeve") or "—",
                "方向": ("ロング" if t.get("dir") == 1 else "ショート")
                        + ("・次の始値でエントリー予定" if t.get("action") == "enter" else "・次の始値で決済予定"),
                "エントリー (JST)": "—", "エントリー価格": "—", "損切り価格": "—",
                "数量倍率": _num(t.get("scale")), "含みR": "—",
            })
        for t in v.get("trades") or []:
            closed.append({
                "戦略": name, "銘柄": t.get("sym"), "枠": t.get("sleeve") or "—",
                "方向": t.get("direction"), "エントリー (JST)": t.get("entry_jst"),
                "決済 (JST)": t.get("exit_jst"),
                "エントリー価格": px(t, "entry", "entry_xauusd"),
                "決済価格": px(t, "exit", "exit_xauusd"),
                "数量倍率": _num(t.get("scale")), "R（コスト込み）": round(float(t.get("r") or 0), 3),
            })
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    filters = []
    for sym, f in (fs.get("filters") or {}).items():
        close = f'{float(f["last_close"]):,.2f}'
        if sym == "XAUTUSDT":
            conv = f.get("last_close_xauusd")
            close += f" (XAUUSD換算 {float(conv):,.2f})" if conv is not None else " (XAUUSD換算なし)"
        filters.append(f'{sym}: 日足方向 {f.get("direction")} / 確定終値 {close}')
    gold = fs.get("gold") or {}
    note = f'開始 {_s(fs.get("started_at_jst"))} · 最終チェック {_s(fs.get("checked_at_jst"))} · Rはコスト込み · EXP-51はエピソード単位'
    if gold.get("offset") is not None:
        note += f' · Swissquote XAU/USD中値 − XAUTUSDT = {float(gold["offset"]):+.2f}'
        if gold.get("stale"):
            note += "（前回取得値）"
    st.caption(" ｜ ".join(filters))
    st.caption(note)
    if positions:
        st.dataframe(pd.DataFrame(positions), hide_index=True, width="stretch")
    if closed:
        with st.expander(f"EXP-53 決済済みの記録（{len(closed)}件）"):
            st.dataframe(pd.DataFrame(closed[::-1]), hide_index=True, width="stretch")


def tab_experiments() -> None:
    md(EXP_CSS)
    doc = read_json(EXPERIMENTS)
    exps = doc.get("experiments") if isinstance(doc, dict) else doc
    exps = [e for e in exps if isinstance(e, dict)] if isinstance(exps, list) else []
    fs = read_json(FORWARD_STATE)
    fs13 = read_json(SPCX_FORWARD_STATE)
    exp13 = next((e for e in exps if e.get("id") == "EXP-13"), None)
    fs17 = read_json(CRYPTO4H_FORWARD_STATE)
    exp17 = next((e for e in exps if e.get("id") == "EXP-17"), None)

    section("試行・検証管理", "定型業務以外の新しい試行をまとめて管理")
    if not exps:
        empty("試行・検証の記録はまだありません。", "🧪")
        _forward_box(fs)
        _spcx_forward_box(fs13, exp13)
        _crypto4h_forward_box(fs17, exp17)
        _exp53_forward_box(read_json(EXP53_FORWARD_STATE))
        return

    total = len(exps)
    active = sum(1 for e in exps if _s(e.get("status"), "") in EXP_ACTIVE)
    closed = total - active
    n_watch = sum(1 for e in exps if _s(e.get("status"), "") == "監視中")
    n_prog = sum(1 for e in exps if _s(e.get("status"), "") == "進行中")
    n_skip = sum(1 for e in exps if _s(e.get("status"), "") == "見送り")
    cards = [
        kpi("全件数", f"{total} 件", f"更新 {_s(doc.get('updated_at_jst')) if isinstance(doc, dict) else '—'}"),
        kpi("進行中 / 監視中", f"{active} 件", f"進行中 {n_prog} · 監視中 {n_watch}", "neutral"),
        kpi("見送り / 完了", f"{closed} 件", f"うち見送り {n_skip}"),
    ]
    md(f'<div class="kpis kpis3">{"".join(cards)}</div>')

    statuses = []
    for e in exps:
        s = _s(e.get("status"), "不明")
        if s not in statuses:
            statuses.append(s)
    choice = st.selectbox("ステータスで絞り込み", ["すべて", "進行中・監視中", "見送り・完了"] + statuses,
                          key="exp_status_filter")
    if choice == "すべて":
        shown = exps
    elif choice == "進行中・監視中":
        shown = [e for e in exps if _s(e.get("status"), "") in EXP_ACTIVE]
    elif choice == "見送り・完了":
        shown = [e for e in exps if _s(e.get("status"), "") not in EXP_ACTIVE]
    else:
        shown = [e for e in exps if _s(e.get("status"), "不明") == choice]

    if not shown:
        empty("このステータスの試行はありません。", "🔎")
    else:
        head = ["ID", "ステータス", "試行名", "対象", "開始日", "期限", "結果サマリー", "次のアクション"]
        rows = []
        for e in shown:
            stt = _s(e.get("status"), "不明")
            rows.append(
                f'<tr><td class="id">{esc(_s(e.get("id")))}</td>'
                f'<td class="nw">{pill(stt, EXP_TONE.get(stt, "neutral"))}</td>'
                f'<td>{esc(_s(e.get("name")))}</td>'
                f'<td class="nw">{esc(_s(e.get("target")))}</td>'
                f'<td class="nw">{esc(_s(e.get("start")))}</td>'
                f'<td class="nw">{esc(_s(e.get("due")))}</td>'
                f'<td>{esc(_s(e.get("summary")))}</td>'
                f'<td>{esc(_s(e.get("next_action")))}</td></tr>')
        md('<div class="exp-wrap"><table class="exp"><thead><tr>'
           + "".join(f"<th>{h}</th>" for h in head) + "</tr></thead><tbody>"
           + "".join(rows) + "</tbody></table></div>"
           '<div style="color:#5C6786;font-size:.66rem;margin:-2px 0 6px">※ 表は横にスクロールできます</div>')

    _forward_box(fs)
    _spcx_forward_box(fs13, exp13)
    _crypto4h_forward_box(fs17, exp17)
    _exp53_forward_box(read_json(EXP53_FORWARD_STATE))

    section("詳細", "各試行をタップして展開")
    for e in shown:
        stt = _s(e.get("status"), "不明")
        with st.expander(f'{_s(e.get("id"))} · {stt} · {_s(e.get("name"))}'):
            md(f'<div class="sc"><div class="sc-top"><div><div class="sc-name">{esc(_s(e.get("name")))}</div>'
               f'<div class="sc-meta">対象: {esc(_s(e.get("target")))} · 開始: {esc(_s(e.get("start")))} · 期限: {esc(_s(e.get("due")))}</div></div>'
               f'<div>{pill(stt, EXP_TONE.get(stt, "neutral"))}</div></div>'
               f'<div class="sc-reason"><b>結果サマリー:</b> {esc(_s(e.get("summary")))}</div>'
               + (f'<div class="sc-reason">{esc(e.get("details"))}</div>' if e.get("details") else "")
               + f'<div class="sc-reason"><b>次のアクション:</b> {esc(_s(e.get("next_action")))}</div>'
               + (f'<div class="sc-meta" style="margin-top:6px">参照: {esc(e.get("source"))}</div>' if e.get("source") else "")
               + "</div>")



# ---------------------------------------------------------------- 参考レジーム指標（EXP-14）
if MODE == "live":
    REGIME_SNAPSHOT = APP_DIR / "data" / "regime_snapshot.json"
else:
    REGIME_SNAPSHOT = SNAPSHOT / "regime_snapshot.json"

REGIME_CSS = """
<style>
.rgm-wrap { overflow-x:auto; -webkit-overflow-scrolling:touch; border:1px solid rgba(255,255,255,0.07); border-radius:14px; margin: 4px 0 6px; }
table.rgm { border-collapse:collapse; width:100%; min-width: 980px; font-size:.76rem; }
table.rgm th { text-align:left; color:#8A94AD; font-weight:600; padding:8px 10px; background: rgba(255,255,255,0.04); white-space:nowrap; }
table.rgm td { padding:8px 10px; border-top:1px solid rgba(255,255,255,0.06); color:#C9D2EA; vertical-align:top; line-height:1.45; }
table.rgm td.sym { font-weight:700; color:#EEF2FF; white-space:nowrap; }
table.rgm td.nw { white-space:nowrap; font-variant-numeric: tabular-nums; }
table.rgm td:last-child { min-width: 190px; }
table.rgm .sub { color:#8A94AD; font-size:.66rem; margin-top:2px; }
.rgm-note { color:#8A94AD; font-size:.68rem; margin: 2px 0 8px; line-height:1.5; }
.rgm-ref { display:inline-block; color:#F5B84B; font-size:.72rem; font-weight:600; border:1px solid rgba(245,184,75,0.4);
           border-radius:999px; padding:2px 10px; margin: 2px 0 6px; background: rgba(245,184,75,0.08); }
</style>
"""


def regime_reference_panel() -> None:
    """EXP-14 由来の参考レジーム指標（ER20 / CUSUM / Donchian）。売買ルールではない参考表示。"""
    md(REGIME_CSS)
    section("参考レジーム指標（ER20 / CUSUM / Donchian）", "EXP-14 の因果定義・日足の最新確定足")
    md('<div class="rgm-ref">※参考指標（売買ルールではありません）</div>')
    doc = read_json(REGIME_SNAPSHOT)
    rows = doc.get("symbols") if isinstance(doc, dict) else None
    if isinstance(rows, list):
        # 現行デスク銘柄以外（旧 NVDA など）の残存行は表示しない
        rows = [r for r in rows if not isinstance(r, dict) or in_current_universe(r.get("symbol"))]
    if not isinstance(rows, list) or not rows:
        empty("参考レジーム指標のスナップショット（regime_snapshot.json）がまだありません。", "🧭")
        return

    def er_tone(state):
        return {1: "accent", -1: "warn", 0: "neutral"}.get(state, "neutral")

    def dir_tone(label, up, down):
        return "ok" if label == up else ("bad" if label == down else "neutral")

    body = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = disp_sym(r.get("symbol")) if r.get("symbol") else _s(r.get("display"))
        if not r.get("ok"):
            body.append(f'<tr><td class="sym">{esc(name)}</td><td colspan="5" style="color:#F08A8A">取得エラー: {esc(_s(r.get("error")))}</td></tr>')
            continue
        er = r.get("er20") if isinstance(r.get("er20"), dict) else {}
        cu = r.get("cusum") if isinstance(r.get("cusum"), dict) else {}
        dn = r.get("donchian20") if isinstance(r.get("donchian20"), dict) else {}
        er_sub = ""
        if er.get("q30") is not None and er.get("q70") is not None:
            er_sub = f'<div class="sub">30%/70%分位 {_num(er.get("q30"), 3)} / {_num(er.get("q70"), 3)}</div>'
        cu_dir = _s(cu.get("direction_label"))
        cu_sub = ""
        if cu.get("bars_since_reversal") is not None:
            cu_sub = f'転換 {_s(cu.get("last_reversal_date"))} から {_s(cu.get("bars_since_reversal"))}本'
        if cu.get("note"):
            cu_sub += (" · " if cu_sub else "") + str(cu.get("note"))
        dn_state = _s(dn.get("state_label"))
        dn_sub = ""
        if dn.get("last_break_date"):
            dn_sub = f'直近ブレイク {_s(dn.get("last_break_date"))} {_s(dn.get("last_break_label"), "")}'
        if dn.get("structure_direction_label"):
            dn_sub += (" · " if dn_sub else "") + f'構造 {dn.get("structure_direction_label")}'
        dn_tone = "ok" if dn.get("state") == 1 else ("bad" if dn.get("state") == -1 else "neutral")
        body.append(
            f'<tr><td class="sym">{esc(name)}</td>'
            f'<td class="nw">{esc(_s(r.get("bar_date")))}<div class="sub">終値 {_num(r.get("close"))}</div></td>'
            f'<td class="nw">{_num(er.get("value"), 3)} {pill(_s(er.get("label")), er_tone(er.get("state")))}{er_sub}</td>'
            f'<td class="nw">{pill(cu_dir, dir_tone(cu_dir, "上昇", "下落"))}'
            + (f'<div class="sub">{esc(cu_sub)}</div>' if cu_sub else "") + "</td>"
            f'<td class="nw">{pill(dn_state, dn_tone)}'
            + (f'<div class="sub">{esc(dn_sub)}</div>' if dn_sub else "") + "</td>"
            f'<td>{esc(_s(r.get("comment")))}</td></tr>')
    head = ["銘柄", "最新確定日足", "ER(20)", "CUSUM 転換状態", "Donchian(20) 構造", "ひとこと（参考）"]
    md('<div class="rgm-wrap"><table class="rgm"><thead><tr>' + "".join(f"<th>{h}</th>" for h in head)
       + "</tr></thead><tbody>" + "".join(body) + "</tbody></table></div>")
    md(f'<div class="rgm-note">更新 {_s(doc.get("updated_at_jst"))} · {esc(_s(doc.get("method"), ""))}<br>'
       'ER(20): 過去250本の30%分位以下＝トレンドレス（レンジ）、70%分位以上＝トレンド傾向、その間＝中間。'
       'CUSUM: 直近イベントの向きと、直近の方向転換からの経過本数（日足）。'
       'Donchian(20): 終値が前日までの20日高値を上抜け／安値を下抜けしたか。「構造」は直近の方向転換ブレイクの向き。'
       '<br>※ 表は横にスクロールできます</div>')


# ---------------------------------------------------------------- 裁量トレード監視（15分足・参考シグナル）
if MODE == "live":
    DISC_SIGNALS = APP_DIR / "data" / "discretionary_signals.json"
    DISC_HISTORY = APP_DIR / "data" / "discretionary_signal_history.jsonl"
else:
    DISC_SIGNALS = SNAPSHOT / "discretionary_signals.json"
    DISC_HISTORY = SNAPSHOT / "discretionary_signal_history.jsonl"

DISC_CSS = """
<style>
.dz-banner { border-radius:14px; padding:10px 14px; border:1px solid rgba(108,140,255,0.35);
             background: linear-gradient(180deg, rgba(108,140,255,0.10), rgba(255,255,255,0.02)); margin: 2px 0 10px;
             color:#C9D2EA; font-size:.78rem; line-height:1.55; }
.dz-banner b { color:#EEF2FF; }
.dz-warn { border-color: rgba(245,184,75,0.55) !important; background: linear-gradient(180deg, rgba(245,184,75,0.12), rgba(255,255,255,0.02)) !important; }
.dz-card { border:1px solid rgba(255,255,255,0.08); border-radius:16px; padding:12px 14px; margin: 2px 0 8px;
           background: rgba(255,255,255,0.03); }
.dz-top { display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:8px; }
.dz-name { font-weight:700; color:#F3F6FF; font-size:1.0rem; }
.dz-badge { display:inline-block; border-radius:999px; padding:4px 12px; font-weight:700; font-size:.82rem; border:1px solid; }
.dz-long { color:#7BE0B0; border-color: rgba(52,199,138,0.55); background: rgba(52,199,138,0.14); }
.dz-short { color:#FF9AA2; border-color: rgba(255,99,112,0.55); background: rgba(255,99,112,0.14); }
.dz-watch { color:#F8D48A; border-color: rgba(245,184,75,0.55); background: rgba(245,184,75,0.14); }
.dz-wait { color:#A9B3CC; border-color: rgba(138,148,173,0.4); background: rgba(138,148,173,0.10); }
.dz-bo-long { color:#9CC4FF; border-color: rgba(108,140,255,0.7); background: rgba(108,140,255,0.20); }
.dz-bo-short { color:#F0A6FF; border-color: rgba(197,92,255,0.65); background: rgba(197,92,255,0.18); }
.dz-surge { color:#FFD27A; border-color: rgba(255,159,67,0.85); background: rgba(255,122,40,0.24); margin-left:6px; }
.dz-surge-box { border:1px solid rgba(255,159,67,0.75); background: rgba(255,122,40,0.16); color:#FFD9A6;
                border-radius:10px; padding:6px 10px; font-size:.78rem; font-weight:700; margin: 0 0 8px; }
.dz-v.surge { color:#FFB35C; }
.dz-grid { display:grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap:6px; margin-bottom:8px; }
.dz-item { background: rgba(255,255,255,0.035); border:1px solid rgba(255,255,255,0.06); border-radius:10px; padding:6px 8px; min-width:0; }
.dz-l { color:#8A94AD; font-size:.64rem; }
.dz-v { color:#F3F6FF; font-weight:700; font-size:.86rem; margin-top:1px; font-variant-numeric: tabular-nums; overflow-wrap:anywhere; }
.dz-chk { font-size:.76rem; line-height:1.7; color:#C9D2EA; }
.dz-chk .hd { color:#8A94AD; font-size:.68rem; font-weight:600; }
.dz-lv { font-size:.74rem; line-height:1.6; color:#C9D2EA; margin-top:6px; border-top:1px dashed rgba(255,255,255,0.08); padding-top:6px; }
.dz-lv b { color:#EEF2FF; }
.dz-note { color:#8A94AD; font-size:.68rem; line-height:1.5; margin-top:4px; }
@media (max-width: 760px) { .dz-grid { grid-template-columns: repeat(2, minmax(0,1fr)); } }
</style>
"""

_DZ_COND_JA = {
    "LONG": {"sweep": "直近12本安値スイープ", "rvol": "RVOL(20) ≥ 1.5", "vwap": "日次VWAPより上で確定", "trend": "EMA20 > EMA50"},
    "SHORT": {"sweep": "直近12本高値スイープ", "rvol": "RVOL(20) ≥ 1.5", "vwap": "日次VWAPより下で確定", "trend": "EMA20 < EMA50"},
}
# ブレイクアウト型（攻め仕様 2026-12-24）の条件ラベル
_DZ_BO_JA = {
    "LONG": {"break": "直近12本高値を終値で上抜け", "rvol": "RVOL(20) ≥ 1.2", "vwap": "日次VWAPより上で確定", "trend": "EMA20 > EMA50"},
    "SHORT": {"break": "直近12本安値を終値で下抜け", "rvol": "RVOL(20) ≥ 1.2", "vwap": "日次VWAPより下で確定", "trend": "EMA20 < EMA50"},
}
# ゴールド: XAUTUSDT（Bybit）。切替前スナップショットの GC=F も同じ扱いで表示する。
_DZ_GOLD = ("XAUTUSDT", "GC=F")
_DZ_STATE_SHORT = {"SIGNAL_LONG": "LONGシグナル", "SIGNAL_SHORT": "SHORTシグナル", "WATCH_LONG": "条件接近（WATCH）",
                   "WATCH_SHORT": "条件接近（WATCH）", "BREAKOUT_LONG": "ブレイクアウト LONG",
                   "BREAKOUT_SHORT": "ブレイクアウト SHORT", "WAIT": "待機（見送り）",
                   "VOL_SURGE_UP": "出来高急増（陽線）", "VOL_SURGE_DOWN": "出来高急増（陰線）"}
# 出来高急増アラート（2026-12-24 追加）。しきい値はスナップショットの vol_surge_threshold を優先し、無ければこの既定値。
_DZ_VOL_SURGE_DEFAULT = 2.0


def _dz_badge(state: str) -> str:
    cls = {"SIGNAL_LONG": "dz-long", "SIGNAL_SHORT": "dz-short", "WATCH_LONG": "dz-watch", "WATCH_SHORT": "dz-watch",
           "BREAKOUT_LONG": "dz-bo-long", "BREAKOUT_SHORT": "dz-bo-short"}.get(state, "dz-wait")
    label = _DZ_STATE_SHORT.get(state, state)
    if state == "WATCH_LONG":
        label += " LONG"
    elif state == "WATCH_SHORT":
        label += " SHORT"
    return f'<span class="dz-badge {cls}">{esc(label)}</span>'


def _dz_price(v, sym: str) -> str:
    try:
        x = float(v)
    except Exception:
        return "—"
    return f"{x:,.1f}" if sym == "BTCUSDT" else f"{x:,.2f}"


def _dz_checklist(conds: dict, side: str) -> str:
    if not conds:
        return '<div class="dz-note">指標のウォームアップ中</div>'
    lines = []
    for k in ("sweep", "rvol", "vwap", "trend"):
        ok = bool(conds.get(k))
        lines.append(f'<div>{"✅" if ok else "⬜"} {esc(_DZ_COND_JA[side][k])}</div>')
    return "".join(lines)


def _dz_bo_checklist(conds: dict, side: str) -> str:
    if not conds:
        return '<div class="dz-note">指標のウォームアップ中</div>'
    lines = []
    for k in ("break", "rvol", "vwap", "trend"):
        ok = bool(conds.get(k))
        lines.append(f'<div>{"✅" if ok else "⬜"} {esc(_DZ_BO_JA[side][k])}</div>')
    return "".join(lines)


def _dz_levels(lv: dict, sym: str) -> str:
    if not lv:
        return ""
    out = []
    for side, x in lv.items():
        ja = "ロング" if side == "LONG" else "ショート"
        cands = x.get("stop_candidates") or {}
        cand_txt = " ／ ".join(
            f'{esc(k)} {_dz_price(v.get("price"), sym)}（{_num(v.get("distance_pct"), 3)}%）' for k, v in cands.items())
        out.append(
            f'<div class="dz-lv"><b>{ja}の場合</b><br>'
            f'入り方: {esc(x.get("entry_method"))} → 基準 {_dz_price(x.get("entry_trigger"), sym)}<br>'
            f'損切り候補: {cand_txt}<br>'
            f'参考損切り: <b>{_dz_price(x.get("stop_reference"), sym)}</b>（{esc(x.get("stop_reference_basis"))}・{_num(x.get("stop_distance_pct"), 3)}%）'
            f' ／ 近い方の損切りなら 1.5R {_dz_price(x.get("tp_1_5r_near_stop"), sym)}・2R {_dz_price(x.get("tp_2r_near_stop"), sym)}<br>'
            f'利確: 1.5R <b>{_dz_price(x.get("tp_1_5r"), sym)}</b> ／ 2.0R <b>{_dz_price(x.get("tp_2r"), sym)}</b>'
            f' ／ 時間決済: {esc(x.get("time_stop_bars"))}本（{_num(x.get("time_stop_hours"), 0)}時間）</div>')
    return "".join(out)


def _dz_card(sym: str, s: dict) -> None:
    L = s.get("latest") or {}
    htf = L.get("htf") or {}
    fr = s.get("freshness") or {}
    state = L.get("state", "WAIT")
    try:
        vs_thr = float(s.get("vol_surge_threshold") or _DZ_VOL_SURGE_DEFAULT)
    except Exception:
        vs_thr = _DZ_VOL_SURGE_DEFAULT
    try:
        rv = float(L.get("rvol20"))
        surge = bool(L.get("vol_surge")) if "vol_surge" in L else rv >= vs_thr
    except Exception:
        rv, surge = None, False
    surge_badge = (f'<span class="dz-badge dz-surge">🔊 出来高急増 RVOL {_num(rv, 2)} ≥ {vs_thr:g}</span>' if surge else "")
    head = (f'<div class="dz-top"><span class="dz-name">{esc(s.get("label", sym))}</span>'
            f'<span>{_dz_badge(state)}{surge_badge}</span></div>')
    items = [
        ("最新確定15分足", f'{_s(L.get("bar_close_jst"))} JST', f'足開始 {_s(L.get("bar_open_jst"))}'),
        ("終値", _dz_price(L.get("close"), sym), f'高値 {_dz_price(L.get("high"), sym)} ／ 安値 {_dz_price(L.get("low"), sym)}'),
        ("日次VWAP (UTC区切り)", _dz_price(L.get("day_vwap"), sym), ""),
        ("RVOL(20)", _num(L.get("rvol20"), 2), f"基準 1.5 ／ 急増 {vs_thr:g}"),
        ("前足出来高比", _num(L.get("vol_prev_ratio"), 2) + "倍" if L.get("vol_prev_ratio") is not None else "—",
         f'当足 {_num(L.get("volume"), 1)} ／ 前足 {_num(L.get("prev_volume"), 1)}'),
        ("EMA20 / EMA50", f'{_dz_price(L.get("ema20"), sym)} / {_dz_price(L.get("ema50"), sym)}', ""),
        ("ATR(14)", _dz_price(L.get("atr14"), sym), ""),
        ("12本高値 / 安値", f'{_dz_price(L.get("prev12_high"), sym)} / {_dz_price(L.get("prev12_low"), sym)}', "直前12本"),
        (f'上位足 {_s(htf.get("timeframe"), "")}', _s(htf.get("bias_ja")), f'{_s(htf.get("bar_open_jst"))}'),
        ("データ鮮度", {"ok": "最新", "market_closed": "市場クローズ", "stale": "停滞"}.get(fr.get("status"), "—"),
         f'{_num(fr.get("age_minutes"), 0)}分前に確定'),
    ]
    grid = "".join(f'<div class="dz-item"><div class="dz-l">{esc(a)}</div>'
                   f'<div class="dz-v{" surge" if surge and a == "RVOL(20)" else ""}">{esc(b)}</div>'
                   + (f'<div class="dz-l">{esc(c)}</div>' if c else "") + "</div>" for a, b, c in items)
    surge_box = ""
    if surge:
        candle = "陽線" if L.get("candle", "UP" if (L.get("close") or 0) >= (L.get("open") or 0) else "DOWN") == "UP" else "陰線"
        surge_box = (f'<div class="dz-surge-box">🔊 出来高急増アラート（VOL_SURGE）: RVOL(20) {_num(rv, 2)} が '
                     f'しきい値 {vs_thr:g} 以上（{candle}・前足出来高比 {_num(L.get("vol_prev_ratio"), 2)}倍）</div>')
    note = ""
    if L.get("missing_condition_ja"):
        note = f'<div class="dz-note">⚠ {esc(L.get("missing_condition_ja"))} が未達です。</div>'
    chk = (f'<div class="dz-chk"><div class="hd">LONG条件 {esc(L.get("long_met", 0))}/4</div>{_dz_checklist(L.get("conditions_long") or {}, "LONG")}'
           f'<div class="hd" style="margin-top:4px">SHORT条件 {esc(L.get("short_met", 0))}/4</div>{_dz_checklist(L.get("conditions_short") or {}, "SHORT")}</div>')
    if "breakout_conditions_long" in L:
        chk += (f'<div class="dz-chk" style="margin-top:6px;border-top:1px dashed rgba(255,255,255,0.08);padding-top:4px">'
                f'<div class="hd">ブレイクアウト LONG条件（攻め仕様） {esc(L.get("breakout_long_met", 0))}/4</div>'
                f'{_dz_bo_checklist(L.get("breakout_conditions_long") or {}, "LONG")}'
                f'<div class="hd" style="margin-top:4px">ブレイクアウト SHORT条件（攻め仕様） {esc(L.get("breakout_short_met", 0))}/4</div>'
                f'{_dz_bo_checklist(L.get("breakout_conditions_short") or {}, "SHORT")}</div>')
    if str(state).startswith("BREAKOUT"):
        note = ('<div class="dz-note">🚀 ブレイクアウト型が成立しています（終値で直近12本高安値を抜け＋RVOL≥1.2＋VWAP＋EMA順張り）。'
                '下の参考水準（エントリー・損切り・利確1.5R/2R・20本タイムストップ）を参照してください。</div>')
    elif str(state).startswith("WATCH"):
        note += '<div class="dz-note">👀 攻め仕様では WATCH（3/4条件）も通知対象です。</div>'
    htf_txt = ""
    if htf:
        if sym == "BTCUSDT":
            htf_txt = (f'EMA50 {_dz_price(htf.get("ema50"), sym)} ／ EMA200 {_dz_price(htf.get("ema200"), sym)} ／ '
                       f'EMA50傾き {"上向き" if htf.get("ema50_slope_up") else "下向き"} ／ ER(20) {_num(htf.get("er20"), 3)} ／ '
                       f'Donchian(20)位置 {_num(htf.get("donchian20_pos"), 2)}')
        else:
            htf_txt = (f'EMA50 {_dz_price(htf.get("ema50"), sym)} ／ EMA200 {_dz_price(htf.get("ema200"), sym)} ／ '
                       f'雲 {_dz_price(htf.get("cloud_bottom"), sym)}〜{_dz_price(htf.get("cloud_top"), sym)}（{esc(_s(htf.get("cloud_position")))}） ／ '
                       f'ER(20) {_num(htf.get("er20"), 3)}')
    aux = ""
    if sym in _DZ_GOLD:
        a = L.get("aux_pinbar_signal") or {}
        sig = a.get("signal")
        aux = (f'<div class="dz-note">補助: EMA20反発ピンバー（EXP-29・参考 N=71）: '
               f'<b>{"ロング点灯" if sig == "LONG" else ("ショート点灯" if sig == "SHORT" else "なし")}</b>'
               f'（下ヒゲ比率 {_num(a.get("lower_wick_ratio"), 2)} ／ 上ヒゲ比率 {_num(a.get("upper_wick_ratio"), 2)}）</div>')
    fresh = ""
    if fr.get("status") in ("market_closed", "stale"):
        fresh = f'<div class="dz-note">⚠ {esc(fr.get("message"))}</div>'
    md(f'<div class="dz-card">{head}{surge_box}<div class="dz-grid">{grid}</div>{note}{chk}'
       f'<div class="dz-note">上位足の内訳: {htf_txt}</div>{aux}{fresh}'
       f'{_dz_levels(L.get("reference_levels") or {}, sym)}'
       f'<div class="dz-note">※ ヒゲ半値への指値は EXP-30 Track A で逆選択により悪化したため非推奨。水準は最新確定足ベースの参考値です。</div></div>')


def _dz_chart(sym: str, s: dict) -> None:
    rows = s.get("chart_48") or []
    if not rows:
        empty("チャート用データがありません。", "📉")
        return
    df = pd.DataFrame(rows)
    df["t"] = pd.to_datetime(df["t_jst"])
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=df["t"], y=df["prev12_high"], mode="lines", line=dict(color="rgba(138,148,173,0.55)", width=1, dash="dot"),
                             name="12本高値", hovertemplate="12本高値 %{y:,.2f}<extra></extra>"))
    fig.add_trace(go.Scatter(x=df["t"], y=df["prev12_low"], mode="lines", line=dict(color="rgba(138,148,173,0.55)", width=1, dash="dot"),
                             fill="tonexty", fillcolor="rgba(138,148,173,0.06)", name="12本安値",
                             hovertemplate="12本安値 %{y:,.2f}<extra></extra>"))
    fig.add_trace(go.Candlestick(x=df["t"], open=df["open"], high=df["high"], low=df["low"], close=df["close"], name="15分足",
                                 increasing_line_color="#34C78A", decreasing_line_color="#FF6370", showlegend=False))
    fig.add_trace(go.Scatter(x=df["t"], y=df["day_vwap"], mode="lines", line=dict(color="#F5B84B", width=1.8), name="日次VWAP",
                             hovertemplate="VWAP %{y:,.2f}<extra></extra>"))
    fig.add_trace(go.Scatter(x=df["t"], y=df["ema20"], mode="lines", line=dict(color=ACCENT, width=1.5), name="EMA20",
                             hovertemplate="EMA20 %{y:,.2f}<extra></extra>"))
    fig.add_trace(go.Scatter(x=df["t"], y=df["ema50"], mode="lines", line=dict(color="#C58CFF", width=1.5), name="EMA50",
                             hovertemplate="EMA50 %{y:,.2f}<extra></extra>"))
    marks = df[df["state"].isin(["SIGNAL_LONG", "SIGNAL_SHORT", "WATCH_LONG", "WATCH_SHORT", "BREAKOUT_LONG", "BREAKOUT_SHORT"])]
    for stt, color, symbol, col in (("SIGNAL_LONG", "#34C78A", "triangle-up", "low"), ("SIGNAL_SHORT", "#FF6370", "triangle-down", "high"),
                                    ("BREAKOUT_LONG", "#6C8CFF", "diamond", "low"), ("BREAKOUT_SHORT", "#C55CFF", "diamond", "high"),
                                    ("WATCH_LONG", "#F5B84B", "circle-open", "low"), ("WATCH_SHORT", "#F5B84B", "circle-open", "high")):
        m = marks[marks["state"] == stt]
        if len(m):
            fig.add_trace(go.Scatter(x=m["t"], y=m[col], mode="markers", name=_s(stt),
                                     marker=dict(color=color, size=10 if stt.startswith(("SIGNAL", "BREAKOUT")) else 7, symbol=symbol),
                                     hovertemplate=f"{stt} " + "%{x|%m/%d %H:%M}<extra></extra>"))
    if "vol_surge" in df.columns:
        vs = df[df["vol_surge"].fillna(False).astype(bool)]
        if len(vs):
            fig.add_trace(go.Scatter(x=vs["t"], y=vs["high"], mode="markers", name="VOL_SURGE（出来高急増）",
                                     marker=dict(color="#FF9F43", size=11, symbol="star"),
                                     hovertemplate="出来高急増 %{x|%m/%d %H:%M}<extra></extra>"))
    _style_fig(fig, height=340)
    fig.update_layout(showlegend=True, legend=dict(orientation="h", y=1.08, x=0, font=dict(size=10)),
                      xaxis_rangeslider_visible=False)
    fig.update_xaxes(tickformat="%m/%d %H:%M")
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False}, key=f"dz_chart_{sym}")


def tab_discretionary() -> None:
    md(DISC_CSS)
    section("🎯 裁量トレード監視", "15分足の参考シグナル（BTCUSDT / XAUTUSDT）・攻め仕様・自動発注なし")
    doc = read_json(DISC_SIGNALS)
    if not isinstance(doc, dict) or not doc.get("symbols"):
        empty("裁量シグナルのスナップショット（discretionary_signals.json）がまだありません。", "🎯")
        return
    warns = []
    for sym, s in doc["symbols"].items():
        fr = s.get("freshness") or {}
        if fr.get("status") in ("market_closed", "stale"):
            warns.append(f'{s.get("label", sym)}: {fr.get("message")}')
    for sym, e in (doc.get("errors") or {}).items():
        warns.append(f"{sym}: データ取得エラー {e}")
    banner = (f'<div class="dz-banner{" dz-warn" if warns else ""}"><b>15分足 裁量トレード参考シグナル</b> · 自動発注はしません（表示のみ） · '
              f'最終更新 <b>{esc(_s(doc.get("generated_at_jst")))} JST</b><br>'
              '<b>攻め仕様（2026-12-24〜）:</b> WATCH（3/4条件）も通知対象 ＋ ブレイクアウト型を追加。'
              '優先順位は SIGNAL ＞ BREAKOUT ＞ WATCH ＞ 待機。<br>'
              '① スイープ＋VWAP回復型: 直近12本スイープ ＋ RVOL(20)≥1.5 ＋ 日次VWAP奪還/維持 ＋ 15分足EMA20/EMA50順張り（EXP-30 Track B 系）。'
              '4条件すべて＝シグナル（SIGNAL）、3条件＝条件接近（WATCH）。<br>'
              '② ブレイクアウト型: 終値が直近12本高値を上抜け（SHORTは安値を下抜け） ＋ RVOL(20)≥1.2 ＋ 日次VWAPの上（SHORTは下） ＋ EMA20/EMA50順張り '
              '→ BREAKOUT LONG / SHORT。上位足の環境認識は参考フィルタです。<br>'
              f'③ <b>出来高急増アラート（VOL_SURGE）:</b> 確定15分足の RVOL(20)（直前20本平均出来高比）が '
              f'<b>{_num(doc.get("vol_surge_threshold") or _DZ_VOL_SURGE_DEFAULT, 1)}</b> 以上で警告。'
              '陽線なら VOL_SURGE_UP、陰線なら VOL_SURGE_DOWN。SIGNAL / BREAKOUT / WATCH とは独立した通知対象で、'
              '同じ足でそれらが新規に出ている場合は1件にまとめ「出来高急増」フラグで示します。<br>'
              '※ EXP-29/30 はデスク基準（DSR等）を満たさず「見送り」となった検証です。優位性が確認された手法ではないため、裁量判断の参考としてのみ使ってください。<br>'
              'データ: BTC = Bybit BTCUSDT ／ ゴールド = Bybit XAUTUSDT（テザーゴールド1オンス連動の無期限、24時間取引）。現物 XAUUSD とは数ドル程度の乖離があります。'
              + ("<br>⚠ " + esc(" ／ ".join(warns)) if warns else "") + "</div>")
    md(banner)

    syms = [s for s in ("BTCUSDT",) + _DZ_GOLD if s in doc["symbols"]]
    cols = st.columns(len(syms)) if syms else []
    for col, sym in zip(cols, syms):
        with col:
            _dz_card(sym, doc["symbols"][sym])

    section("直近12時間（48本）の15分足", "ローソク足＋日次VWAP＋EMA20/50＋12本高安値バンド・▲▼＝シグナル、◆＝ブレイクアウト、○＝WATCH、★＝出来高急増")
    cols = st.columns(len(syms)) if syms else []
    for col, sym in zip(cols, syms):
        with col:
            md(f'<div class="dz-note"><b>{esc(doc["symbols"][sym].get("label", sym))}</b>（横軸は足の開始時刻 JST）</div>')
            _dz_chart(sym, doc["symbols"][sym])

    section("直近72時間のシグナル履歴", "SIGNAL / BREAKOUT / WATCH・出来高急増（VOL_SURGE）とゴールド補助ピンバー")
    evs = []
    for sym in syms:
        evs += doc["symbols"][sym].get("recent_signals_72h") or []
    counts = []
    for sym in syms:
        c = doc["symbols"][sym].get("counts_72h") or {}
        counts.append(kpi(doc["symbols"][sym].get("label", sym),
                          f'SIGNAL {int(c.get("SIGNAL_LONG", 0)) + int(c.get("SIGNAL_SHORT", 0))} 件',
                          f'LONG {c.get("SIGNAL_LONG", 0)} ／ SHORT {c.get("SIGNAL_SHORT", 0)}'
                          f' ／ BREAKOUT {int(c.get("BREAKOUT_LONG", 0)) + int(c.get("BREAKOUT_SHORT", 0))}'
                          f' ／ WATCH {int(c.get("WATCH_LONG", 0)) + int(c.get("WATCH_SHORT", 0))}'
                          + (f' ／ 補助ピンバー {c.get("AUX_PINBAR", 0)}' if sym in _DZ_GOLD else "")
                          + (f' ／ 出来高急増 {int(c.get("VOL_SURGE", 0))}' if "VOL_SURGE" in c else "")))
    if counts:
        md(f'<div class="kpis kpis3">{"".join(counts)}</div>')
    fc1, fc2 = st.columns(2)
    with fc1:
        show_watch = st.checkbox("WATCH（条件接近）も表示", value=False, key="dz_show_watch")
    with fc2:
        show_surge = st.checkbox("出来高急増（VOL_SURGE）も表示", value=True, key="dz_show_surge")
    if not show_watch:
        evs = [e for e in evs if not str(e.get("state", "")).startswith("WATCH")]
    if not show_surge:
        evs = [e for e in evs if e.get("kind") != "vol_surge"]
    evs.sort(key=lambda e: (e.get("bar_open_ms", 0), e.get("symbol", "")), reverse=True)
    if not evs:
        empty("直近72時間に表示対象のシグナルはありません。", "🕒")
    else:
        head = ["確定時刻 (JST)", "銘柄", "種別", "方向", "終値", "日次VWAP", "RVOL(20)", "前足出来高比", "上位足環境", "参考損切り幅"]
        rows = []
        for e in evs:
            stt = str(e.get("state", ""))
            is_vs = e.get("kind") == "vol_surge" or stt.startswith("VOL_SURGE")
            tone = ("neutral" if is_vs else "pos" if stt.endswith("LONG") or stt == "VOL_SURGE_UP"
                    else ("neg" if stt.endswith("SHORT") else "neutral"))
            kind = ("出来高急増 VOL_SURGE" if is_vs else
                    "補助ピンバー" if e.get("kind") == "aux_pinbar" else
                    "メイン SIGNAL" if stt.startswith("SIGNAL") else
                    "ブレイクアウト" if stt.startswith("BREAKOUT") else "メイン WATCH")
            label = _s(e.get("state_ja"), stt)
            if e.get("vol_surge") and not is_vs:
                label += " ＋🔊出来高急増"
            vpr = f'{_num(e.get("vol_prev_ratio"), 2)}倍' if e.get("vol_prev_ratio") is not None else "—"
            stop = f'{_num(e.get("stop_distance_pct"), 3)}%' if e.get("stop_distance_pct") is not None else "—"
            rows.append(
                f'<tr><td class="nw">{esc(_s(e.get("bar_close_jst")))}</td>'
                f'<td class="nw">{esc(_s(e.get("symbol")))}</td>'
                f'<td class="nw">{esc(kind)}</td>'
                f'<td class="nw">{pill(label, tone)}</td>'
                f'<td class="nw">{_dz_price(e.get("close"), e.get("symbol"))}</td>'
                f'<td class="nw">{_dz_price(e.get("day_vwap"), e.get("symbol"))}</td>'
                f'<td class="nw">{_num(e.get("rvol20"), 2)}{" 🔊" if e.get("vol_surge") else ""}</td>'
                f'<td class="nw">{esc(vpr)}</td>'
                f'<td class="nw">{esc(_s(e.get("htf_bias_ja")))}</td>'
                f'<td class="nw">{esc(stop)}</td></tr>')
        md(EXP_CSS + '<div class="exp-wrap"><table class="exp"><thead><tr>' + "".join(f"<th>{h}</th>" for h in head)
           + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
           '<div style="color:#5C6786;font-size:.66rem;margin:-2px 0 6px">※ 表は横にスクロールできます。確定時刻＝シグナル足の終了時刻（JST）</div>')

    with st.expander("📌 裁量トレードの要点リマインダー"):
        md('<div class="sc"><div class="sc-reason">'
           '<ul style="margin:0;padding-left:18px;line-height:1.8">'
           '<li><b>15分足で判断する。</b>5分足・1分足はコスト負けしやすく、EXP-30 でも5mはほぼ再現しなかったため見送り。</li>'
           '<li><b>ピンバー単体は根拠にしない</b>（EXP-29 で方向エッジなし）。ゴールドの EMA20反発ピンバーは参考表示のみ（N=71）。</li>'
           '<li><b>ヒゲ半値への指値は非推奨</b>（EXP-30 Track A で逆選択により悪化）。入るならシグナル足の高値/安値ブレイクか次足成行。</li>'
           '<li><b>損切りは先に決める。</b>スイープ安値/高値の外側か 1.5×ATR のうち遠い方を基本に、近い方との差も確認。</li>'
           '<li><b>20本＝5時間で区切る。</b>利確 1.5R / 2.0R に届かなくても時間決済。</li>'
           '<li>上位足が逆方向（例: 日足が下降優位のときのロング）のときはサイズを落とすか見送る。</li>'
           '<li>このタブは参考シグナルのみ。<b>自動発注は一切しません。</b></li>'
           '</ul></div></div>')


# ---------------------------------------------------------------- main
st.set_page_config(page_title="Trading Desk ダッシュボード", page_icon="📈", layout="wide",
                   initial_sidebar_state="collapsed")
styled_password_gate()
inject_css()


@st.fragment(run_every=REFRESH_SEC)
def body() -> None:
    d = load_all()
    render_header(d)
    t1, t2, t3, t4, t5, t6 = st.tabs(["概要", "決定事項", "やり取り", "リスク", "試行・検証管理", "🎯 裁量トレード監視"])
    with t1:
        tab_overview(d)
    with t2:
        tab_decisions(d)
    with t3:
        tab_timeline(d)
    with t4:
        tab_risk(d)
    with t5:
        tab_experiments()
    with t6:
        tab_discretionary()
    c1, c2, _ = st.columns([1, 1, 3])
    if c1.button("↻ 今すぐ更新", width="stretch"):
        st.rerun(scope="fragment")
    if c2.button("ログアウト", width="stretch"):
        st.session_state["authed"] = False
        st.rerun()
    md(f'<div style="color:#5C6786;font-size:.66rem;text-align:center;margin-top:10px">表示 {datetime.now(JST).strftime("%H:%M:%S")} JST · {REFRESH_SEC}秒ごとに自動更新 · ペーパー運用のみ</div>')


body()
