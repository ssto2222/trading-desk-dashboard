"""Trading Desk ダッシュボード (Streamlit)

.desk/ のファイルとエンジンDB(読み取り専用)だけを読み、数値はそこにあるものだけを表示する。
APIキー等の秘密情報は一切読まない(.env や secrets は開かない)。

動作モード:
- ボックス上 (ライブ): /workspace/grok-bot-trader/.desk を直接読む。
- Streamlit Community Cloud: リポジトリ内の snapshot/ を読む (DATA_DIR 環境変数でも指定可)。
"""
from __future__ import annotations

import hmac
import json
import re
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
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

SYMBOLS = ["SPY", "QQQ", "NVDA", "BTC-USD", "ETH-USD", "SOL-USD", "GC=F"]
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
def tab_overview(d: dict) -> None:
    risk, acct, exe = d["risk"], d["account"], d["execution"]
    equity = risk.get("equity", exe.get("equity"))
    if equity is None:
        hist = acct.get("equity_history") or []
        equity = hist[-1]["equity"] if hist else acct.get("cash")
    start = acct.get("starting_cash")
    c1, c2 = st.columns(2)
    c1.metric("資産", fmt_usd(equity),
              None if (equity is None or not start) else f"{(equity / start - 1):+.2%} 開始時比")
    c2.metric("ドローダウン", fmt_pct(risk.get("drawdown")))
    c3, c4 = st.columns(2)
    c3.metric("本日損益", fmt_pct(risk.get("day_pnl"), 2, signed=True))
    c4.metric("リスクスロットル", fmt_num(risk.get("throttle")))

    killed = bool(d["kill"]) or bool(risk.get("killed"))
    flags = risk.get("flags") or []
    halted = any(str(f).startswith("HALT") for f in flags)
    sup = d["supervisor"]
    alive = pid_alive(sup.get("pid"))
    s1, s2 = st.columns(2)
    with s1:
        if killed:
            st.error(f"🛑 キルスイッチ: 作動中\n\n{ja(d['kill']) if d['kill'] else ''}")
        else:
            st.success("✅ キルスイッチ: オフ")
    with s2:
        if halted:
            st.error("⛔ 日次損失による停止 (HALT)")
        else:
            st.success("✅ 日次損失停止: なし")
    if MODE == "snapshot":
        st.info(f"デスクプロセス: スナップショット時点の記録 (pid {sup.get('pid')}, 最終更新 {to_jst(sup.get('at'))} JST)")
    elif alive is True:
        st.info(f"デスクプロセス: 稼働中 (pid {sup.get('pid')}, 最終更新 {to_jst(sup.get('at'))} JST)")
    elif alive is False:
        st.warning(f"デスクプロセス: 停止している可能性 (pid {sup.get('pid')} が見つかりません)")
    else:
        st.warning("デスクプロセス: 状態不明")

    st.subheader("ポジション")
    positions = exe.get("positions") or acct.get("positions") or {}
    if positions:
        rows = []
        for sym, p in positions.items():
            if isinstance(p, dict):
                rows.append({"銘柄": sym, **{FIELD_JA.get(k, k): (SIDE_JA.get(v, v) if k == "side" else v) for k, v in p.items()}})
            else:
                rows.append({"銘柄": sym, "数量": p})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("オープンポジションはありません。")

    hist = acct.get("equity_history") or []
    if len(hist) >= 2:
        df = pd.DataFrame(hist)
        df["時刻 (JST)"] = pd.to_datetime(df["at"], utc=True).dt.tz_convert("Asia/Tokyo").dt.tz_localize(None)
        ch = df.set_index("時刻 (JST)")[["equity"]].rename(columns={"equity": "資産"})
        try:
            import altair as alt
            cdf = ch.reset_index()
            chart = alt.Chart(cdf).mark_line().encode(
                x=alt.X("時刻 (JST):T", title="時刻 (JST)", axis=alt.Axis(format="%H:%M")),
                y=alt.Y("資産:Q", title="資産", scale=alt.Scale(zero=False)),
            )
            st.altair_chart(chart, width="stretch")
        except Exception:
            st.line_chart(ch)

    st.subheader("銘柄別レジーム (Market Scout)")
    scout = d["scout"]
    markets = {m.get("symbol"): m for m in (scout.get("markets") or [])}
    rows = []
    for sym in SYMBOLS:
        m = markets.get(sym)
        if not m:
            rows.append({"銘柄": sym, "トレンド": "データなし"})
            continue
        rows.append({
            "銘柄": sym,
            "トレンド": TREND_JA.get(m.get("trend"), ja(m.get("trend")) if m.get("trend") else "—"),
            "ボラ": VOL_JA.get(m.get("vol_regime"), ja(m.get("vol_regime")) if m.get("vol_regime") else "—"),
            "価格": fmt_num(m.get("price")),
            "RSI14": fmt_num(m.get("rsi_14"), 1),
            "Hurst": fmt_num(m.get("hurst"), 3),
            "1週": fmt_pct(m.get("ret_1w"), 1, True),
            "1ヶ月": fmt_pct(m.get("ret_1m"), 1, True),
            "性質": CHAR_JA.get(m.get("character"), ja(m.get("character"))) if m.get("character") else "—",
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    changes = scout.get("changes") or []
    st.caption(f"Market Scout 最終更新: {to_jst(scout.get('at'))} JST ／ レジーム変化: {len(changes)} 件")
    if changes:
        ch_rows = [{"変化": ja(c)} if not isinstance(c, dict) else {FIELD_JA.get(k, k): ja(v) if isinstance(v, str) else v for k, v in c.items()} for c in changes]
        st.dataframe(pd.DataFrame(ch_rows), hide_index=True, width="stretch")
    if any(markets.get(s, {}).get("price") is None for s in ("SPY", "QQQ", "NVDA") if s in markets):
        st.caption("※ SPY / QQQ / NVDA は価格・RSI が空欄です（株式データ修正は保留中）。")

    st.subheader("チーム状況")
    hb = d["heartbeats"]
    rows = []
    for k in ("chief", "scout", "research", "validate", "portfolio", "risk", "execute"):
        h = hb.get(k)
        if not h:
            continue
        rows.append({"担当": AGENT_JA.get(k, k), "状態": ja_status(h.get("status")),
                     "最終実行 (JST)": to_jst(h.get("at")), "要約": ja(h.get("summary"))})
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("ハートビートの記録がありません。")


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
            "判定": verdict, "ID": it.get("id"), "銘柄": it.get("symbol"), "戦略": it.get("name"),
            "OOS Sharpe": fmt_num(oos), "DSR": fmt_num(dsr, 3),
            "理由": "; ".join(ja(x) for x in (it.get("reasons") or [])) or ("全チェック通過" if verdict == "承認" else "—"),
        })
    return rows


def tab_decisions(d: dict) -> None:
    st.subheader("リサーチ (Strategy Researcher)")
    res = d["research"]
    runs = d["runs"]
    if runs:
        df = pd.DataFrame(runs, columns=["実行", "開始", "終了", "テスト数", "合格数", "状態"])
        df["開始"] = df["開始"].map(to_jst)
        df["終了"] = df["終了"].map(to_jst)
        df["状態"] = df["状態"].map(ja_status)
        c1, c2, c3 = st.columns(3)
        c1.metric("リサーチ実行回数", len(runs))
        c2.metric("累計テスト数", int(df["テスト数"].fillna(0).sum()))
        c3.metric("累計合格数", int(df["合格数"].fillna(0).sum()))
        st.dataframe(df, hide_index=True, width="stretch")
        st.caption("時刻は JST")
    elif res:
        st.write(f"実行 #{res.get('run_id')}: {res.get('tested')} 件テスト、{res.get('winners')} 件合格")
    else:
        st.caption("リサーチ結果はまだありません。")
    if res:
        st.caption(f"最新の実行 #{res.get('run_id')} ({to_jst(res.get('at'))} JST): "
                   f"{res.get('tested')} 件テスト / {res.get('winners')} 件ゲート通過 / "
                   f"候補 {len(res.get('candidates') or [])} 件")
        cands = res.get("candidates") or []
        if cands:
            st.dataframe(ja_columns(pd.DataFrame([{k: v for k, v in c.items() if k not in ("spec",)} for c in cands])),
                         hide_index=True, width="stretch")
    report = res.get("report")
    if report:
        rp = (SNAPSHOT / report.replace(".desk/", "", 1)) if MODE == "snapshot" else (DESK_ROOT / report)
        if rp.exists():
            show_report(rp, d["ja_summaries"], "最新リサーチレポート (惜しい戦略と不採用理由を含む)")

    st.subheader("検証 (Validator)")
    val = d["validated"]
    if val:
        appr, rej = val.get("approved") or [], val.get("rejected") or []
        st.write(f"リサーチ実行 #{val.get('research_run')} に対して: 承認 **{len(appr)}** 件 / 却下 **{len(rej)}** 件 "
                 f"({to_jst(val.get('at'))} JST)")
        rows = verdict_rows(appr, "承認") + verdict_rows(rej, "却下")
        if rows:
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        else:
            st.caption("検証対象の候補はありませんでした。")
    else:
        appr = []
        st.caption("検証結果はまだありません。")

    st.subheader("チャンピオン候補")
    champ = champion_of(appr)
    if champ:
        st.success(f"🏆 {champ.get('id')} — {champ.get('name')} ({champ.get('symbol')}), "
                   f"OOS Sharpe {fmt_num(champ.get('sharpe_oos'))}")
    else:
        st.info("承認済み戦略がまだないため、チャンピオン候補はありません。")
    st.caption("選定基準: 承認済み戦略のうち out-of-sample Sharpe が最大のもの（同点は DSR、次にドローダウン）。")

    st.subheader("ポートフォリオ目標 (Portfolio Manager)")
    pf = d["portfolio"]
    targets = pf.get("targets") or {}
    risk = d["risk"]
    if targets:
        syms = sorted(set(targets) | set(risk.get("approved") or {}) | set(risk.get("current") or {}))
        rows = [{"銘柄": s, "要求": fmt_pct(targets.get(s)), "承認 (Risk Officer)": fmt_pct((risk.get("approved") or {}).get(s)),
                 "現在": fmt_pct((risk.get("current") or {}).get(s))} for s in syms]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption(f"目標ウェイトはありません（すべてフラット）。更新 {to_jst(pf.get('at'))} JST")
    if pf.get("strategies"):
        st.dataframe(ja_columns(pd.DataFrame(pf["strategies"])), hide_index=True, width="stretch")

    st.subheader("約定 / ジャーナル (Execution Trader)")
    j = d["journal"]
    fills = (d["execution"] or {}).get("fills") or []
    if not j.empty:
        jj = j.copy()
        if "time" in jj.columns:
            jj["time"] = jj["time"].map(to_jst)
        if "side" in jj.columns:
            jj["side"] = jj["side"].map(lambda v: SIDE_JA.get(v, v))
        if "reason" in jj.columns:
            jj["reason"] = jj["reason"].map(ja)
        jj = jj.rename(columns=JOURNAL_COLS_JA)
        st.dataframe(jj.iloc[::-1], hide_index=True, width="stretch")
        st.caption(f"ジャーナル {len(j)} 件（時刻は JST）")
    elif fills:
        st.dataframe(ja_columns(pd.DataFrame(fills)).rename(columns=JOURNAL_COLS_JA), hide_index=True, width="stretch")
    else:
        st.caption("約定はまだありません（ジャーナルなし、約定 0 件）。")
    breaks = (d["execution"] or {}).get("reconcile_breaks") or []
    if breaks:
        st.warning(f"照合の不一致: {breaks}")

    decisions = (d["chief"] or {}).get("decisions") or []
    st.subheader("Chief of Staff の判断待ち")
    if decisions:
        for x in decisions:
            st.write(f"• {ja(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False))}")
    else:
        st.caption("判断待ちの項目はありません。")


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
    jp = MESSAGES
    if d["messages"]:
        mt = datetime.fromtimestamp(jp.stat().st_mtime, JST).strftime("%m/%d %H:%M")
        st.caption(f"エージェント間メッセージ {len(d['messages'])} 件（書き出し {mt} JST）＋ デスクのイベントログ {len(d['events'])} 件。"
                   "Trading Desk グループの投稿はまだありません。メッセージの時刻は分単位です。")
    else:
        st.caption("エージェントのメッセージ書き出しがないため、デスクのイベントログを表示しています。")
    if not items:
        st.info("表示できるやり取りがありません。")
        return
    agents = sorted({x["送信元"] for x in items} | {x["宛先"] for x in items if x["宛先"] != "デスク記録"})
    kinds = sorted({x["種類"].split(":")[0] for x in items})
    f1, f2 = st.columns(2)
    sel = f1.multiselect("エージェントで絞り込み", agents, default=[])
    ksel = f2.multiselect("種類で絞り込み", kinds, default=[])
    q = st.text_input("キーワード検索", "")
    if sel:
        items = [x for x in items if x["送信元"] in sel or x["宛先"] in sel]
    if ksel:
        items = [x for x in items if x["種類"].split(":")[0] in ksel]
    if q:
        items = [x for x in items if q.lower() in str(x["内容"]).lower() or q.lower() in str(x.get("原文") or "").lower()]
    items.sort(key=lambda x: x["ts"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    st.caption(f"{len(items)} 件表示（新しい順）")
    df = pd.DataFrame(items).drop(columns=["ts", "原文"])
    st.dataframe(df, hide_index=True, width="stretch",
                 column_config={"内容": st.column_config.TextColumn(width="large")})
    st.markdown("#### タイムライン")
    for x in items[:60]:
        with st.container(border=True):
            st.markdown(f"**{x['時刻 (JST)']}** · {x['送信元']} → {x['宛先']} · _{x['種類']}_")
            st.markdown(x["内容"])
            if x.get("原文") and x["原文"] != x["内容"]:
                with st.expander("原文"):
                    st.text(x["原文"])
    if len(items) > 60:
        st.caption(f"タイムラインは新しい順に 60 件まで表示しています（全 {len(items)} 件は上の表を参照）。")


def usage_bar(label: str, used: float | None, limit: float | None, note: str = "") -> None:
    if used is None or not limit:
        st.write(f"{label}: —")
        return
    ratio = max(0.0, min(1.0, used / limit))
    st.write(f"{label}: {used:.2%} / 上限 {limit:.0%}（使用率 {ratio:.0%}）{note}")
    st.progress(ratio)


def tab_risk(d: dict) -> None:
    risk = d["risk"]
    lim = (d["limits"] or {}).get("risk") or {}
    pfl = (d["limits"] or {}).get("portfolio") or {}
    st.caption(f"Risk Officer 最終更新: {to_jst(risk.get('at'))} JST")

    st.subheader("リスクフラグ")
    flags = risk.get("flags") or []
    if d["kill"]:
        st.error(f"🛑 キルスイッチ作動中: {ja(d['kill'])}")
    if flags:
        for f in flags:
            st.warning(ja(f))
    elif not d["kill"]:
        st.success(f"フラグなし（{len(flags)} 件）")

    st.subheader("上限の使用状況")
    c1, c2 = st.columns(2)
    c1.metric("資産", fmt_usd(risk.get("equity")))
    c2.metric("ピーク", fmt_usd(risk.get("peak")))
    usage_bar("ドローダウン", risk.get("drawdown"), lim.get("max_drawdown"))
    dp = risk.get("day_pnl")
    usage_bar("本日の損失", max(0.0, -dp) if dp is not None else None, lim.get("daily_loss_halt"))
    approved = risk.get("approved") or {}
    gross = sum(abs(v) for v in approved.values()) if isinstance(approved, dict) else None
    usage_bar("グロス・エクスポージャー（承認後）", gross, lim.get("max_gross"))
    st.write(f"リスクスロットル: {fmt_num(risk.get('throttle'))}")

    rows = []
    for s in sorted(set(risk.get("current") or {}) | set(risk.get("requested") or {}) | set(approved)):
        rows.append({"銘柄": s, "現在": fmt_pct((risk.get("current") or {}).get(s)),
                     "要求": fmt_pct((risk.get("requested") or {}).get(s)), "承認": fmt_pct(approved.get(s))})
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("対象ポジションなし（エクスポージャー 0）。")

    st.subheader("設定されている上限 (desk.yaml・読み取りのみ)")
    lab = {"max_gross": "最大グロス", "daily_loss_halt": "日次損失停止", "max_drawdown": "最大ドローダウン",
           "max_data_age_hours": "データ鮮度上限 (時間)"}
    lrows = [{"項目": lab.get(k, k), "値": ja_bool(v)} for k, v in lim.items()]
    plab = {"vol_target": "ボラ目標", "max_strategy_weight": "戦略あたり最大ウェイト",
            "max_symbol_weight": "銘柄あたり最大ウェイト", "corr_cap": "相関上限", "allow_short": "ショート許可"}
    lrows += [{"項目": plab.get(k, k), "値": ja_bool(v)} for k, v in pfl.items() if k in plab]
    if lrows:
        st.dataframe(pd.DataFrame(lrows).astype(str), hide_index=True, width="stretch")
    else:
        st.caption("上限設定を読み込めませんでした。")

    risk_events = [e for e in d["events"] if e.get("agent") == "risk" or e.get("kind") in ("limit", "kill", "halt")]
    st.subheader("リスク関連イベント")
    if risk_events:
        st.dataframe(pd.DataFrame([{"時刻 (JST)": to_jst(e.get("at")), "種類": EVENT_KIND_JA.get(e.get("kind"), e.get("kind")),
                                    "内容": ja(e.get("message"))} for e in risk_events][::-1]), hide_index=True, width="stretch")
    else:
        st.caption("リスク関連イベントの記録はありません。")


# ---------------------------------------------------------------- main
password_gate()

st.markdown(
    """<style>
    .block-container {padding-top: 1.2rem; padding-left: 0.8rem; padding-right: 0.8rem;}
    [data-testid="stMetricValue"] {font-size: 1.5rem;}
    @media (max-width: 640px) {
      [data-testid="stMetricValue"] {font-size: 1.25rem;}
      .block-container {padding-left: 0.5rem; padding-right: 0.5rem;}
    }
    </style>""",
    unsafe_allow_html=True,
)


@st.fragment(run_every=REFRESH_SEC)
def body() -> None:
    d = load_all()
    top1, top2 = st.columns([3, 1])
    top1.markdown("### 📊 Trading Desk（ペーパー運用）")
    if MODE == "snapshot":
        snap_at = (d.get("meta") or {}).get("snapshot_at")
        top1.caption(f"📸 スナップショット: {to_jst(snap_at)} JST 時点（約5分ごとに更新）" if snap_at
                     else "📸 スナップショット: 時刻不明")
    else:
        top1.caption("🟢 ライブデータ（ボックス上の .desk を直接表示）")
    top2.caption(f"表示 {datetime.now(JST).strftime('%H:%M:%S')} JST\n\n{REFRESH_SEC}秒ごとに自動更新")
    if top2.button("今すぐ更新", width="stretch"):
        st.rerun(scope="fragment")
    t1, t2, t3, t4 = st.tabs(["概要", "決定事項", "やり取り", "リスク"])
    with t1:
        tab_overview(d)
    with t2:
        tab_decisions(d)
    with t3:
        tab_timeline(d)
    with t4:
        tab_risk(d)
    if st.button("ログアウト"):
        st.session_state["authed"] = False
        st.rerun()


body()

