"""Дашборд метрик job-harness. Данные: обезличенный снимок dashboard/data (scripts/build_metrics.py)."""
import json
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

DATA = Path(__file__).parent / "data"
st.set_page_config(page_title="job-harness · метрики", page_icon="📊", layout="wide")

meta = json.loads((DATA / "meta.json").read_text(encoding="utf-8"))
T = meta["targets"]
ratings = pd.read_csv(DATA / "ratings.csv")
shows = pd.read_csv(DATA / "shows.csv")
events = pd.read_csv(DATA / "events.csv")
evalm = pd.read_csv(DATA / "eval.csv")
incidents = json.loads((Path(__file__).parent / "incidents.json").read_text(encoding="utf-8"))
for df in (ratings, shows, events):
    if "date" in df:
        df["date"] = pd.to_datetime(df["date"])

# ---------- фильтры ----------
st.sidebar.header("Фильтры")
dmin, dmax = shows["date"].min().date(), max(shows["date"].max(), ratings["date"].max()).date()
period = st.sidebar.date_input("Период", (dmin, dmax), min_value=dmin, max_value=dmax)
users = st.sidebar.multiselect("Пользователи", sorted(shows["user"].unique()), default=sorted(shows["user"].unique()))
if isinstance(period, tuple) and len(period) == 2:
    a, b = pd.Timestamp(period[0]), pd.Timestamp(period[1])
else:
    a, b = pd.Timestamp(dmin), pd.Timestamp(dmax)


def cut(df):
    d = df[df["user"].isin(users)]
    return d[(d["date"] >= a) & (d["date"] <= b)] if "date" in d else d


R, S, E = cut(ratings), cut(shows), cut(events)
span = (b - a).days + 1
prev_a, prev_b = a - pd.Timedelta(days=span), a - pd.Timedelta(days=1)
Rp = ratings[ratings["user"].isin(users) & (ratings["date"] >= prev_a) & (ratings["date"] <= prev_b)]
Ep = events[events["user"].isin(users) & (events["date"] >= prev_a) & (events["date"] <= prev_b)]

# ---------- расчёт ----------
def like_rate(r):
    return (r["rating"] == "like").mean() if len(r) else None


def hit_rate(r):
    g = r[r["batch"].notna() & (r["batch"] != "")].groupby("batch")["rating"].apply(lambda x: (x == "like").any())
    return g.mean() if len(g) else None


def rated_share(r, s):
    return len(r) / len(s) if len(s) else None


def minutes_to_first_like(r, s):
    out = []
    for u in r["user"].unique():
        likes = r[(r["user"] == u) & (r["rating"] == "like")]["ts"]
        first = s[s["user"] == u]["ts"]
        if len(likes) and len(first):
            out.append((likes.min() - first.min()) / 60)
    return sum(out) / len(out) if out else None


FIRST_DAY = shows.groupby("user")["date"].min()   # по всем данным, не зависит от фильтра периода


def engagement_after_day1(r, s):
    """Оценено / показано, не считая первого дня каждого пользователя (первый день считается по всем данным)."""
    first = FIRST_DAY
    sr = s[s["date"] > s["user"].map(first)]
    rr = r[r["date"] > r["user"].map(first)]
    return len(rr) / len(sr) if len(sr) else None


def success(e):
    return (e["status"] == "ok").mean() if len(e) else None


J = E[E["source"] == "журнал"]
llm = J[(J["stage"] == "llm") & (J["status"] == "ok")]   # упавшие ходы не дают ни задержки ответа, ни стоимости
_msg = J[(J["trace_id"] != "-") & J["trace_id"].isin(llm["trace_id"])]   # только сообщения, на которые агент ответил
latency_p95 = (_msg.groupby("trace_id")["duration_ms"].sum().quantile(0.95) / 1000) if len(_msg) else None
cost = llm["cost_usd"].sum() if len(llm) else None
likes_in_journal = (R[R["ts"] >= J["ts"].min()]["rating"] == "like").sum() if len(J) else 0
cost_per_like = cost / likes_in_journal if len(llm) and likes_in_journal else None

vals = {
    "like_rate": like_rate(R), "batch_hit_rate": hit_rate(R), "rated_share": rated_share(R, S),
    "ndcg10": evalm.loc[evalm["variant"].str.startswith("полный пайплайн"), "ndcg10"].iloc[0] if len(evalm) else None,
    "minutes_to_first_like": minutes_to_first_like(R, S), "latency_p95_s": latency_p95,
    "cost_per_like_usd": cost_per_like, "task_success_rate": success(E),
    "engagement_after_day1": engagement_after_day1(R, S),
}
prev = {"like_rate": like_rate(Rp), "batch_hit_rate": hit_rate(Rp), "task_success_rate": success(Ep)}


def status(key, v):
    if v is None or pd.isna(v):
        return "⚪"
    t = T[key]
    good = v >= t["target"] if t["better"] == "up" else v <= t["target"]
    bad = v < t["alert"] if t["better"] == "up" else v > t["alert"]
    return "🟢" if good else ("🔴" if bad else "🟡")


def fmt(key, v):
    if v is None or pd.isna(v):
        return "нет данных"
    u = T[key]["unit"]
    return f"{v:.0%}" if u == "%" else (f"${v:.3f}" if u == "$" else f"{v:.2f} {u}".strip())


def card(col, key, title):
    v = vals[key]
    d = None
    if key in prev and prev[key] is not None and v is not None:
        d = f"{(v - prev[key]) * 100:+.0f} п.п. к прошлому периоду"
    t = T[key]
    sign = "≥" if t["better"] == "up" else "≤"
    col.metric(f"{status(key, v)} {title}", fmt(key, v) if v is not None and not pd.isna(v) else "—", d,
               delta_color="normal" if t["better"] == "up" else "inverse",
               help=f"Цель: {fmt(key, t['target'])}, тревога: {fmt(key, t['alert'])}")
    col.caption(f"цель {sign} {fmt(key, t['target'])}" + ("" if v is not None and not pd.isna(v) else " · нет успешных ходов LLM"))


# ---------- шапка ----------
st.title("📊 job-harness: процесс подбора вакансий")
st.caption(f"Период: {a:%d.%m.%Y} – {b:%d.%m.%Y} · данные обновлены {meta['generated_at'][:16].replace('T', ' ')} UTC · "
           f"пользователей: {len(users)} · оценок: {len(R)} · показано вакансий: {len(S)} · событий: {len(E)}")

NAMES = {"like_rate": "доля 👍", "batch_hit_rate": "подборки с 👍", "rated_share": "доля оценённых",
         "engagement_after_day1": "оценки после первого дня (человек перестал оценивать подборки)", "ndcg10": "nDCG@10",
         "minutes_to_first_like": "время до первого 👍", "latency_p95_s": "ответ p95", "cost_per_like_usd": "цена 👍",
         "task_success_rate": "успешные шаги"}
alerts = []
for k in vals:
    if status(k, vals[k]) == "🔴":
        alerts.append(f"**{NAMES.get(k, k)}** = {fmt(k, vals[k])} (граница {fmt(k, T[k]['alert'])})")
def resolved(row) -> bool:
    """Сбой закрыт, если есть инцидент того же типа и этапа, закрытый после момента сбоя.
    Сбой, случившийся позже закрытия (даже в тот же день), остаётся открытым."""
    for i in incidents:
        if i["error_type"] == row["error_type"] and i["stage"] == row["stage"] and i.get("resolved_at"):
            if pd.notna(row["ts"]) and row["ts"] <= pd.Timestamp(i["resolved_at"]).timestamp():
                return True
    return False


errs_all = E[E["status"] == "error"].copy()
errs_all["статус"] = errs_all.apply(lambda r: "✅ решён" if resolved(r) else "🔴 открыт", axis=1) if len(errs_all) else []
human = errs_all[(errs_all["needs_human"].astype(str) == "True") & (errs_all["статус"] == "🔴 открыт")]
if len(human):
    alerts.append(f"**открытых сбоев, где нужен человек: {len(human)}** (вкладка «Сбои и журнал»)")
if alerts:
    st.error("⚠️ Требует внимания: " + " · ".join(alerts))
else:
    closed = len(errs_all) - len(human)
    st.success("Открытых проблем нет" + (f" · решённых сбоев за период: {closed} (вкладка «Сбои и журнал»)" if closed else ""))

# ---------- KPI ----------
st.subheader("Ключевые показатели")
c = st.columns(5)
card(c[0], "like_rate", "Доля 👍")
card(c[1], "batch_hit_rate", "Подборки с 👍")
card(c[2], "rated_share", "Оценено")
card(c[3], "engagement_after_day1", "После 1-го дня")
card(c[4], "ndcg10", "nDCG@10")
c = st.columns(4)
card(c[0], "minutes_to_first_like", "До первого 👍")
card(c[1], "latency_p95_s", "Ответ, p95")
card(c[2], "cost_per_like_usd", "Цена 👍")
card(c[3], "task_success_rate", "Успешные шаги")
st.caption("🟢 цель достигнута · 🟡 между целью и границей тревоги · 🔴 за границей · ⚪ данных нет. "
           "«После 1-го дня»: оценено из показанного после первого дня пользователя. nDCG@10: офлайн на золотом наборе. "
           "Изменение к прошлому периоду показывается, когда выбран период короче всего срока данных.")

tab1, tab2, tab3, tab4 = st.tabs(["Результативность и качество", "Эффективность", "Сбои и журнал", "О данных"])

with tab1:
    left, r = st.columns(2)
    if len(R):
        by = R.groupby(R["date"].dt.date).agg(likes=("rating", lambda x: (x == "like").sum()), total=("rating", "size"))
        by["доля 👍"] = by["likes"] / by["total"]
        by = by.reset_index().rename(columns={"date": "дата"})
        base = alt.Chart(by).encode(x=alt.X("дата:T", title="Дата"))
        band = alt.Chart(pd.DataFrame({"y": [T["like_rate"]["alert"]], "y2": [T["like_rate"]["target"]]})).mark_rect(
            opacity=0.12, color="orange").encode(y="y:Q", y2="y2:Q")
        by["выборка"] = by["total"].map(lambda n: "n ≥ 5" if n >= 5 else "n < 5 (ненадёжно)")
        yenc = alt.Y("доля 👍:Q", axis=alt.Axis(format="%"), scale=alt.Scale(domain=[0, 1.1]), title="Доля 👍")
        line = base.mark_line(color="#888").encode(y=yenc) + base.mark_point(size=90, filled=True).encode(
            y=yenc, color=alt.Color("выборка:N", scale=alt.Scale(domain=["n ≥ 5", "n < 5 (ненадёжно)"], range=["#1f77b4", "#cccccc"])),
            tooltip=["дата:T", alt.Tooltip("доля 👍:Q", format=".0%"), alt.Tooltip("total:Q", title="оценок")]) + \
            base.mark_text(dy=-12, fontSize=11).encode(y=yenc, text=alt.Text("total:Q", format="d"))
        target = alt.Chart(pd.DataFrame({"y": [T["like_rate"]["target"]]})).mark_rule(strokeDash=[4, 4], color="green").encode(y="y:Q")
        left.markdown("**Доля 👍 по дням** · над точкой число оценок; серые точки (n < 5) не показательны · пунктир: цель 40%")
        left.altair_chart(band + line + target, width="stretch")

        reasons = R[R["rating"] == "dislike"]["reason_category"].value_counts().rename_axis("причина").reset_index(name="кол-во")
        r.markdown("**Причины 👎** (что исправлять в подборе)")
        r.altair_chart(alt.Chart(reasons).mark_bar().encode(x=alt.X("кол-во:Q", title="Число дизлайков"),
                                                             y=alt.Y("причина:N", sort="-x", title=None), tooltip=["причина", "кол-во"]),
                       width="stretch")

        l2, r2 = st.columns(2)
        funnel = pd.DataFrame({"этап": ["показано", "оценено", "👍"],
                               "кол-во": [len(S), len(R), int((R["rating"] == "like").sum())]})
        l2.markdown("**Воронка за период**")
        l2.altair_chart(alt.Chart(funnel).mark_bar().encode(x=alt.X("кол-во:Q", title="Вакансий"),
                                                             y=alt.Y("этап:N", sort=None, title=None), tooltip=["этап", "кол-во"]),
                        width="stretch")
        R2 = R.sort_values("ts").copy()
        R2["половина"] = R2.groupby("user")["n"].transform(lambda x: (x > x.median()).map({False: "первые оценки", True: "последние оценки"}))
        learn = R2.groupby(["user", "половина"])["rating"].agg(lambda x: (x == "like").mean()).reset_index(name="доля 👍")
        r2.markdown("**Эффект обучения по пользователям:** доля 👍 в первой и второй половине оценок. "
                    "Тренды разнонаправленные, общий вывод по ним не делается")
        r2.altair_chart(alt.Chart(learn).mark_bar().encode(x=alt.X("половина:N", title=None, sort=["первые оценки", "последние оценки"]),
                                                           xOffset=alt.XOffset("user:N"), color=alt.Color("user:N", title="Пользователь"),
                                                           y=alt.Y("доля 👍:Q", axis=alt.Axis(format="%"), scale=alt.Scale(domain=[0, 1])),
                                                           tooltip=["user", alt.Tooltip("доля 👍:Q", format=".0%")]),
                        width="stretch")
    st.markdown("**Активность: показы и оценки по дням** · видно, вовлекается ли человек после первого дня")
    act = pd.concat([S.assign(что="показано").groupby(["date", "user", "что"]).size(),
                     R.assign(что="оценено").groupby(["date", "user", "что"]).size()]).reset_index(name="кол-во")
    st.altair_chart(alt.Chart(act).mark_bar().encode(x=alt.X("yearmonthdate(date):O", title="Дата"), y=alt.Y("кол-во:Q", title="Вакансий"),
                                                     color=alt.Color("что:N", title=None), xOffset="что:N",
                                                     tooltip=["date:T", "user", "что", "кол-во"]), width="stretch")
    st.markdown("**Качество ранжирования на золотом наборе** (37 размеченных вакансий, офлайн, эмбеддер указан в таблице)")
    st.dataframe(evalm.rename(columns={"variant": "вариант", "ndcg10": "nDCG@10", "p5": "P@5", "mrr": "MRR", "auc": "ROC-AUC",
                                       "embedder": "эмбеддер"}), hide_index=True, width="stretch")

with tab2:
    if len(_msg):
        tr = _msg.groupby(["trace_id", "date"]).agg(сек=("duration_ms", lambda x: x.sum() / 1000), шагов=("stage", "size")).reset_index()
        q = tr.groupby("date")["сек"].quantile([0.5, 0.95]).unstack().reset_index().rename(columns={0.5: "p50", 0.95: "p95"})
        q = q.melt("date", var_name="перцентиль", value_name="секунды")
        st.markdown("**Время ответа бота на сообщение, с** · пунктир: цель p95 ≤ 30 с")
        st.altair_chart(alt.Chart(q).mark_line(point=True).encode(x=alt.X("date:T", title="Дата"), y="секунды:Q", color="перцентиль:N")
                        + alt.Chart(pd.DataFrame({"y": [30]})).mark_rule(strokeDash=[4, 4], color="green").encode(y="y:Q"),
                        width="stretch")
        stg = J.groupby("stage")["duration_ms"].mean().div(1000).reset_index(name="сек, среднее")
        st.markdown("**Где тратится время** (среднее по этапу)")
        st.altair_chart(alt.Chart(stg).mark_bar().encode(x="сек, среднее:Q", y=alt.Y("stage:N", sort="-x", title="Этап")),
                        width="stretch")
        c1, c2 = st.columns(2)
        c1.metric("Токены Anthropic за период", f"{int(llm['tokens_in'].sum()):,} вх · {int(llm['tokens_out'].sum()):,} вых".replace(",", " "))
        c2.metric("Стоимость LLM за период", f"${cost:.3f}" if cost is not None else "нет данных")
    else:
        st.info("Задержки и стоимость пишутся в журнал событий с 11.12.2026. За выбранный период журнала нет: "
                "раньше бот их не записывал.")

with tab3:
    if len(E):
        d = E.groupby(E["date"].dt.date).agg(всего=("status", "size"), сбоев=("status", lambda x: (x == "error").sum())).reset_index()
        d["доля сбоев"] = d["сбоев"] / d["всего"]
        left, r = st.columns(2)
        left.markdown("**Доля неуспешных шагов по дням** · граница тревоги 15%")
        left.altair_chart(alt.Chart(d).mark_bar(color="#d62728").encode(
            x=alt.X("date:T", title="Дата"), y=alt.Y("доля сбоев:Q", axis=alt.Axis(format="%"), title="Доля сбоев"),
            tooltip=["date:T", "всего", "сбоев", alt.Tooltip("доля сбоев:Q", format=".0%")])
            + alt.Chart(pd.DataFrame({"y": [0.15]})).mark_rule(strokeDash=[4, 4], color="red").encode(y="y:Q"), width="stretch")
        traces = J[J["trace_id"] != "-"].groupby("trace_id")["status"].apply(lambda x: (x == "ok").all())
        m1, m2, m3 = st.columns(3)
        m1.metric("Шагов со сбоем", f"{int((E['status'] == 'error').sum())} из {len(E)}")
        m2.metric("Сообщений без сбоя (по журналу)", f"{traces.mean():.0%} из {len(traces)}" if len(traces) else "— (журнал с 11.12)")
        m3.metric("Открытых сбоев, где нужен человек", len(human))
        errs = errs_all
        r.markdown("**Повторяющиеся ошибки** (тип × этап)")
        if len(errs):
            grp = errs.groupby(["error_type", "stage"]).agg(раз=("status", "size"), первый=("date", "min"), последний=("date", "max"),
                                                            человек=("needs_human", "first"), статус=("статус", "last")).reset_index()
            grp["нужен человек"] = grp["человек"].astype(str).map({"True": "🔴 да", "False": "нет"})
            r.dataframe(grp.drop(columns="человек").sort_values("раз", ascending=False), hide_index=True, width="stretch")
        else:
            r.success("Сбоев за период нет")
        st.markdown("**Журнал сбоев** (выбери строку, чтобы увидеть все шаги этого сообщения)")
        cols = ["date", "статус", "user", "trace_id", "task", "stage", "error_type", "needs_human", "error", "source"]
        sel = st.dataframe(errs[cols].sort_values("date", ascending=False), hide_index=True, width="stretch",
                           on_select="rerun", selection_mode="single-row")
        rows = sel.selection.rows if sel and hasattr(sel, "selection") else []
        if rows:
            row = errs[cols].sort_values("date", ascending=False).iloc[rows[0]]
            same = E[(E["trace_id"] == row["trace_id"]) & (E["trace_id"] != "-")] if row["trace_id"] != "-" else \
                E[(E["user"] == row["user"]) & (E["date"] == row["date"])]
            st.markdown(f"Шаги вокруг сбоя ({'trace ' + row['trace_id'] if row['trace_id'] != '-' else 'та же сессия: журнал восстановлен из истории'}):")
            st.dataframe(same[["stage", "status", "duration_ms", "n_results", "error"]], hide_index=True, width="stretch")
        st.markdown("**Инциденты** (разбор и статус; правится в `dashboard/incidents.json`)")
        st.dataframe(pd.DataFrame(incidents), hide_index=True, width="stretch")
        by_src = E.groupby(["source", "status"]).size().unstack(fill_value=0)
        st.caption("Источник событий: " + "; ".join(f"{s}: {int(r.get('ok', 0))} успешных, {int(r.get('error', 0))} сбоев"
                                                  for s, r in by_src.iterrows()))

with tab4:
    st.markdown(f"""
- **Источник:** реальные данные Telegram-бота (оценки, показы, журнал шагов), обезличенные: пользователи `u1`, `u2`, причины сведены к категориям, пути и id из текстов ошибок удалены.
- **Расчёт:** `python scripts/build_metrics.py` пересчитывает всё из сырых файлов; описание метрик и формул — в `docs/metrics.md` репозитория.
- **Ограничения выборки:** {meta['users']} пользователя, {meta['ratings']} оценок, {meta['shown']} показов. Доли на таких объёмах шумные (±15–20 п.п.), это пилот, а не статистический вывод.
- **До 11.12.2026** журнала шагов не было: события восстановлены из истории диалога (без длительностей и токенов, время с точностью до сессии).
- **Пропуски:** {meta['skipped']}.
- **Цели и границы** стартовые, калибруются после месяца данных.
""")
    st.json(T, expanded=False)
