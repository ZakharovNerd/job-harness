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


FIRST_DAY = shows.groupby("user")["date"].min()  # по всем данным, не зависит от фильтра периода


def engagement_after_day1(r, s):
    """Оценено / показано, не считая первого дня каждого пользователя (первый день считается по всем данным)."""
    first = FIRST_DAY
    sr = s[s["date"] > s["user"].map(first)]
    rr = r[r["date"] > r["user"].map(first)]
    return len(rr) / len(sr) if len(sr) else None


def success(e):
    return (e["status"] == "ok").mean() if len(e) else None


J = E[E["source"] == "журнал"]
llm = J[(J["stage"] == "llm") & (J["status"] == "ok")]  # упавшие ходы не дают ни задержки ответа, ни стоимости
_msg = J[(J["trace_id"] != "-") & J["trace_id"].isin(llm["trace_id"])]  # только сообщения, на которые агент ответил
latency_p95 = (_msg.groupby("trace_id")["duration_ms"].sum().quantile(0.95) / 1000) if len(_msg) else None
cost = llm["cost_usd"].sum() if len(llm) else None
likes_in_journal = (R[R["ts"] >= J["ts"].min()]["rating"] == "like").sum() if len(J) else 0
cost_per_like = cost / likes_in_journal if len(llm) and likes_in_journal else None

vals = {
    "like_rate": like_rate(R),
    "batch_hit_rate": hit_rate(R),
    "rated_share": rated_share(R, S),
    "ndcg10": evalm.loc[evalm["variant"].str.startswith("полный пайплайн"), "ndcg10"].iloc[0] if len(evalm) else None,
    "minutes_to_first_like": minutes_to_first_like(R, S),
    "latency_p95_s": latency_p95,
    "cost_per_like_usd": cost_per_like,
    "task_success_rate": success(E),
    "engagement_after_day1": engagement_after_day1(R, S),
}
prev = {"like_rate": like_rate(Rp), "batch_hit_rate": hit_rate(Rp), "task_success_rate": success(Ep)}


def fmt(key, v):
    if v is None or pd.isna(v):
        return "нет данных"
    u = T[key]["unit"]
    if u == "%":
        return f"{v:.0%}"
    if u == "$":
        return f"${v:.2f}" if v >= 0.1 else f"${v:.3f}"
    return f"{v:.1f} {u}".replace(".0 ", " ").strip() if u else f"{v:.2f}"


STATUS = {
    "ok": ("в норме", "#1a7f37", "#dafbe1"),
    "warn": ("ниже цели", "#9a6700", "#fff8c5"),
    "bad": ("тревога", "#cf222e", "#ffebe9"),
    "na": ("нет данных", "#57606a", "#eaeef2"),
}


def level(key, v):
    if v is None or pd.isna(v):
        return "na"
    t = T[key]
    good = v >= t["target"] if t["better"] == "up" else v <= t["target"]
    bad = v < t["alert"] if t["better"] == "up" else v > t["alert"]
    return "ok" if good else ("bad" if bad else "warn")


def kpi_html(key, title, note=""):
    v = vals[key]
    t = T[key]
    lab, fg, bg = STATUS[level(key, v)]
    sign = "≥" if t["better"] == "up" else "≤"
    value = fmt(key, v) if v is not None and not pd.isna(v) else "—"
    delta = ""
    if key in prev and prev[key] is not None and v is not None and not pd.isna(v):
        d = (v - prev[key]) * 100
        delta = f'<span class="delta">{d:+.0f} п.п. к пред. периоду</span>'
    return (
        f'<div class="kpi" style="border-top:3px solid {fg}"><div class="kpi-title">{title}</div>'
        f'<div class="kpi-value">{value}</div>'
        f'<div class="kpi-meta"><span class="pill" style="color:{fg};background:{bg}">{lab}</span>'
        f"<span>цель {sign} {fmt(key, t['target'])}</span></div>{delta}"
        f'<div class="kpi-note">{note}</div></div>'
    )


def kpi_group(name, items):
    cards = "".join(kpi_html(*it) for it in items)
    st.markdown(f'<div class="group-label">{name}</div><div class="kpi-grid">{cards}</div>', unsafe_allow_html=True)


st.markdown(
    """<style>
.block-container {padding-top: 2rem; max-width: 1300px;}
.group-label {font-size: .78rem; font-weight: 600; letter-spacing: .06em; text-transform: uppercase;
  color: #57606a; margin: 1.1rem 0 .45rem;}
.kpi-grid {display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px;}
.kpi {background: #fff; border: 1px solid #d0d7de; border-radius: 10px; padding: 14px 16px 12px;
  box-shadow: 0 1px 2px rgba(31,35,40,.06);}
.kpi-title {font-size: .85rem; color: #57606a; font-weight: 500;}
.kpi-value {font-size: 1.9rem; font-weight: 650; color: #1f2328; line-height: 1.25; margin: 4px 0 8px;
  font-variant-numeric: tabular-nums;}
.kpi-meta {display: flex; gap: 8px; align-items: center; font-size: .78rem; color: #57606a; flex-wrap: wrap;}
.pill {border-radius: 999px; padding: 1px 8px; font-weight: 600; font-size: .72rem;}
.delta {display: block; font-size: .75rem; color: #57606a; margin-top: 6px;}
.kpi-note {font-size: .72rem; color: #8c959f; margin-top: 6px; min-height: 1em;}
.meta-row {display: flex; gap: 8px; flex-wrap: wrap; margin: -.4rem 0 1rem;}
.chip {border: 1px solid #d0d7de; border-radius: 6px; padding: 3px 10px; font-size: .8rem; color: #1f2328; background: #f6f8fa;}
.chip b {font-weight: 600;}
h3 {margin-top: .4rem !important;}
</style>""",
    unsafe_allow_html=True,
)

# ---------- шапка ----------
st.markdown("## job-harness · процесс подбора вакансий")
chips = [
    ("Период", f"{a:%d.%m.%Y} – {b:%d.%m.%Y}"),
    ("Обновлено", meta["generated_at"][:16].replace("T", " ") + " UTC"),
    ("Пользователи", len(users)),
    ("Показано", len(S)),
    ("Оценено", len(R)),
    ("Событий", len(E)),
]
st.markdown(
    '<div class="meta-row">' + "".join(f'<span class="chip">{k}: <b>{v}</b></span>' for k, v in chips) + "</div>",
    unsafe_allow_html=True,
)

NAMES = {
    "like_rate": "Доля 👍",
    "batch_hit_rate": "Подборки с 👍",
    "rated_share": "Доля оценённых",
    "engagement_after_day1": "Оценки после 1-го дня",
    "ndcg10": "nDCG@10",
    "minutes_to_first_like": "Время до первого 👍",
    "latency_p95_s": "Ответ p95",
    "cost_per_like_usd": "Цена 👍",
    "task_success_rate": "Успешные шаги",
}
alerts = []
for k in vals:
    if level(k, vals[k]) == "bad":
        alerts.append(f"{NAMES.get(k, k)}: {fmt(k, vals[k])} при границе {fmt(k, T[k]['alert'])}")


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
    alerts.append(f"Открытые сбои, где нужен человек: {len(human)} (вкладка «Сбои и журнал»)")
if alerts:
    st.error("**Требует внимания**\n\n" + "\n".join(f"- {x}" for x in alerts))
else:
    closed = len(errs_all) - len(human)
    st.success("Открытых проблем нет" + (f". Решённых сбоев за период: {closed}" if closed else ""))

# ---------- KPI ----------
kpi_group(
    "Результативность",
    [
        ("like_rate", "Доля 👍 среди оценённых"),
        ("batch_hit_rate", "Подборки хотя бы с одним 👍"),
        ("rated_share", "Оценено из показанного"),
        ("engagement_after_day1", "Оценено после 1-го дня", "без онбординга"),
    ],
)
kpi_group(
    "Качество и эффективность",
    [
        ("ndcg10", "nDCG@10", "офлайн, золотой набор"),
        ("minutes_to_first_like", "Время до первого 👍"),
        ("latency_p95_s", "Время ответа, p95", "по журналу с 11.12"),
        ("cost_per_like_usd", "Стоимость одного 👍", "по журналу с 11.12"),
    ],
)
kpi_group("Надёжность", [("task_success_rate", "Успешные шаги агента")])
st.write("")

BLUE, GREY, RED, GREEN, AMBER = "#0969da", "#8c959f", "#cf222e", "#1a7f37", "#bf8700"


def panel(title, note=None):
    c = st.container(border=True)
    c.markdown(f"**{title}**")
    if note:
        c.caption(note)
    return c


def plot(c, ch, h=240):
    c.altair_chart(
        ch.properties(height=h)
        .configure_legend(orient="bottom", title=None, labelFontSize=11, symbolSize=80)
        .configure_axis(
            gridColor="#eaeef2",
            domainColor="#d0d7de",
            tickColor="#d0d7de",
            labelColor="#57606a",
            titleColor="#57606a",
            labelFontSize=11,
            titleFontSize=11,
            titleFontWeight="normal",
        )
        .configure_view(strokeWidth=0),
        width="stretch",
    )


def ref_line(y, color, label):
    d = pd.DataFrame({"y": [y], "t": [label]})
    return alt.Chart(d).mark_rule(strokeDash=[4, 4], color=color).encode(y="y:Q") + alt.Chart(d).mark_text(
        align="left", dx=4, dy=-6, fontSize=10, color=color
    ).encode(y="y:Q", text="t:N", x=alt.value(0))


DAY = alt.X("yearmonthdate(date):T", title=None, axis=alt.Axis(format="%d.%m", labelAngle=0))

tab1, tab2, tab3, tab4 = st.tabs(["Результативность и качество", "Эффективность", "Сбои и журнал", "О данных"])

with tab1:
    if len(R):
        c1, c2 = st.columns(2)
        by = (
            R.groupby(R["date"].dt.date)
            .agg(likes=("rating", lambda x: (x == "like").sum()), total=("rating", "size"))
            .reset_index()
        )
        by["share"] = by["likes"] / by["total"]
        by["date"] = pd.to_datetime(by["date"])
        by["reliable"] = by["total"] >= 5
        y = alt.Y("share:Q", axis=alt.Axis(format="%"), scale=alt.Scale(domain=[0, 1.1]), title=None)
        base = alt.Chart(by).encode(x=DAY)
        ch = (
            base.mark_line(color=GREY, strokeWidth=1.5).encode(y=y)
            + base.mark_circle(size=110, opacity=1).encode(
                y=y,
                color=alt.condition("datum.reliable", alt.value(BLUE), alt.value("#d0d7de")),
                tooltip=[
                    alt.Tooltip("date:T", title="Дата", format="%d.%m.%Y"),
                    alt.Tooltip("share:Q", title="Доля 👍", format=".0%"),
                    alt.Tooltip("total:Q", title="Оценок"),
                ],
            )
            + base.mark_text(dy=-13, fontSize=10, color="#57606a").encode(y=y, text=alt.Text("total:Q", format="d"))
            + ref_line(T["like_rate"]["target"], GREEN, "цель 40%")
        )
        with c1:
            plot(
                panel("Доля 👍 по дням", "Число над точкой — количество оценок. Серые точки: меньше 5 оценок, не показательны."),
                ch,
            )

        reasons = R[R["rating"] == "dislike"]["reason_category"].value_counts().rename_axis("reason").reset_index(name="n")
        with c2:
            plot(
                panel("Причины 👎", "Что исправлять в подборе"),
                alt.Chart(reasons)
                .mark_bar(color=RED, cornerRadiusEnd=3)
                .encode(
                    x=alt.X("n:Q", title="Дизлайков", axis=alt.Axis(tickMinStep=1)),
                    y=alt.Y("reason:N", sort="-x", title=None, axis=alt.Axis(labelLimit=200)),
                    tooltip=[alt.Tooltip("reason:N", title="Причина"), alt.Tooltip("n:Q", title="Дизлайков")],
                ),
            )

    a1, a2 = st.columns(2)
    with a1:
        funnel = pd.DataFrame({"stage": ["Показано", "Оценено", "👍"], "n": [len(S), len(R), int((R["rating"] == "like").sum())]})
        plot(
            panel("Воронка за период"),
            alt.Chart(funnel)
            .mark_bar(color=BLUE, cornerRadiusEnd=3)
            .encode(
                x=alt.X("n:Q", title="Вакансий"),
                y=alt.Y("stage:N", sort=None, title=None),
                tooltip=[alt.Tooltip("stage:N", title="Этап"), alt.Tooltip("n:Q", title="Вакансий")],
            )
            + alt.Chart(funnel)
            .mark_text(align="left", dx=4, fontSize=11)
            .encode(x="n:Q", y=alt.Y("stage:N", sort=None), text="n:Q"),
            h=160,
        )
    with a2:
        R2 = R.sort_values("ts").copy()
        R2["half"] = R2.groupby("user")["n"].transform(
            lambda x: (x > x.median()).map({False: "Первая половина", True: "Вторая половина"})
        )
        learn = R2.groupby(["user", "half"])["rating"].agg(lambda x: (x == "like").mean()).reset_index(name="share")
        plot(
            panel("Эффект обучения", "Доля 👍 в первой и второй половине оценок каждого пользователя"),
            alt.Chart(learn)
            .mark_bar(cornerRadiusEnd=3)
            .encode(
                x=alt.X("user:N", title=None),
                xOffset=alt.XOffset("half:N", sort=["Первая половина", "Вторая половина"]),
                color=alt.Color("half:N", sort=["Первая половина", "Вторая половина"], scale=alt.Scale(range=["#9ecbff", BLUE])),
                y=alt.Y("share:Q", axis=alt.Axis(format="%"), scale=alt.Scale(domain=[0, 1]), title=None),
                tooltip=[
                    alt.Tooltip("user:N", title="Пользователь"),
                    alt.Tooltip("half:N", title="Оценки"),
                    alt.Tooltip("share:Q", title="Доля 👍", format=".0%"),
                ],
            ),
            h=160,
        )

    act = pd.concat(
        [S.assign(kind="Показано").groupby(["date", "kind"]).size(), R.assign(kind="Оценено").groupby(["date", "kind"]).size()]
    ).reset_index(name="n")
    plot(
        panel("Активность по дням", "Показы и оценки: продолжает ли человек оценивать после первого дня"),
        alt.Chart(act)
        .mark_bar(cornerRadiusEnd=2)
        .encode(
            x=alt.X("yearmonthdate(date):O", title=None, axis=alt.Axis(labelAngle=0, format="%d.%m")),
            xOffset=alt.XOffset("kind:N", sort=["Показано", "Оценено"]),
            y=alt.Y("n:Q", title="Вакансий"),
            color=alt.Color("kind:N", sort=["Показано", "Оценено"], scale=alt.Scale(range=["#d0d7de", BLUE])),
            tooltip=[
                alt.Tooltip("date:T", title="Дата", format="%d.%m.%Y"),
                alt.Tooltip("kind:N", title="Что"),
                alt.Tooltip("n:Q", title="Вакансий"),
            ],
        ),
        h=220,
    )

    g = panel("Качество ранжирования на золотом наборе", "37 размеченных вакансий, замер офлайн")
    g.dataframe(
        evalm.rename(
            columns={
                "variant": "Вариант",
                "ndcg10": "nDCG@10",
                "p5": "P@5",
                "mrr": "MRR",
                "auc": "ROC-AUC",
                "embedder": "Эмбеддер",
            }
        ),
        hide_index=True,
        width="stretch",
    )

with tab2:
    if len(_msg):
        tr = _msg.groupby(["trace_id", "date"]).agg(sec=("duration_ms", lambda x: x.sum() / 1000)).reset_index()
        q = tr.groupby("date")["sec"].quantile([0.5, 0.95]).unstack().reset_index().rename(columns={0.5: "p50", 0.95: "p95"})
        q = q.melt("date", var_name="pct", value_name="sec")
        plot(
            panel("Время ответа на сообщение, с"),
            alt.Chart(q)
            .mark_line(point=True)
            .encode(x=DAY, y=alt.Y("sec:Q", title="Секунды"), color=alt.Color("pct:N", scale=alt.Scale(range=[GREY, BLUE])))
            + ref_line(30, GREEN, "цель p95 ≤ 30 с"),
        )
        stg = J[J["status"] == "ok"].groupby("stage")["duration_ms"].mean().div(1000).reset_index(name="sec")
        plot(
            panel("Где тратится время", "Среднее по этапу, с"),
            alt.Chart(stg)
            .mark_bar(color=BLUE, cornerRadiusEnd=3)
            .encode(x=alt.X("sec:Q", title="Секунды"), y=alt.Y("stage:N", sort="-x", title=None)),
        )
        k1, k2 = st.columns(2)
        k1.container(border=True).metric(
            "Токены за период",
            f"{int(llm['tokens_in'].sum()):,} / {int(llm['tokens_out'].sum()):,}".replace(",", " "),
            help="входные / выходные",
        )
        k2.container(border=True).metric("Стоимость LLM за период", f"${cost:.3f}")
    else:
        st.info(
            "Нет успешных ответов агента в журнале за период. Журнал ведётся с 11.12.2026; "
            "единственный ход LLM в нём завершился ошибкой оплаты API (см. «Сбои и журнал»)."
        )

with tab3:
    if len(E):
        traces = J[J["trace_id"] != "-"].groupby("trace_id")["status"].apply(lambda x: (x == "ok").all())
        m1, m2, m3 = st.columns(3)
        m1.container(border=True).metric("Шагов со сбоем", f"{int((E['status'] == 'error').sum())} из {len(E)}")
        m2.container(border=True).metric(
            "Сообщений без сбоя",
            f"{traces.mean():.0%} из {len(traces)}" if len(traces) else "—",
            help="По журналу: сообщения, в которых все шаги успешны",
        )
        m3.container(border=True).metric("Открытых сбоев, нужен человек", len(human))

        d = (
            E.groupby(E["date"].dt.date)
            .agg(total=("status", "size"), err=("status", lambda x: (x == "error").sum()))
            .reset_index()
        )
        d["share"] = d["err"] / d["total"]
        d["date"] = pd.to_datetime(d["date"])
        f1, f2 = st.columns(2)
        with f1:
            plot(
                panel("Доля неуспешных шагов по дням"),
                alt.Chart(d)
                .mark_bar(color=RED, cornerRadiusEnd=3, size=28)
                .encode(
                    x=DAY,
                    y=alt.Y("share:Q", axis=alt.Axis(format="%"), title="Доля сбоев", scale=alt.Scale(domain=[0, 1])),
                    tooltip=[
                        alt.Tooltip("date:T", title="Дата", format="%d.%m.%Y"),
                        alt.Tooltip("total:Q", title="Шагов"),
                        alt.Tooltip("err:Q", title="Сбоев"),
                        alt.Tooltip("share:Q", title="Доля", format=".0%"),
                    ],
                )
                + ref_line(0.15, RED, "граница 15%"),
                h=220,
            )
        with f2:
            p2 = panel("Повторяющиеся ошибки", "Тип × этап")
            if len(errs_all):
                grp = (
                    errs_all.groupby(["error_type", "stage"])
                    .agg(n=("status", "size"), last=("date", "max"), human=("needs_human", "first"), st_=("статус", "last"))
                    .reset_index()
                )
                grp["human"] = grp["human"].astype(str).map({"True": "да", "False": "нет"})
                grp["last"] = grp["last"].dt.strftime("%d.%m.%Y")
                p2.dataframe(
                    grp.rename(
                        columns={
                            "error_type": "Тип",
                            "stage": "Этап",
                            "n": "Раз",
                            "last": "Последний",
                            "human": "Нужен человек",
                            "st_": "Статус",
                        }
                    ),
                    hide_index=True,
                    width="stretch",
                )
            else:
                p2.success("Сбоев за период нет")

        p3 = panel("Журнал сбоев", "Выбери строку, чтобы увидеть все шаги этого сообщения")
        view = errs_all.sort_values("ts", ascending=False)
        show = view.assign(Дата=view["date"].dt.strftime("%d.%m.%Y")).rename(
            columns={
                "статус": "Статус",
                "user": "Пользователь",
                "trace_id": "Trace",
                "task": "Задача",
                "stage": "Этап",
                "error_type": "Тип",
                "error": "Ошибка",
                "source": "Источник",
            }
        )
        cols = ["Дата", "Статус", "Пользователь", "Trace", "Задача", "Этап", "Тип", "Ошибка", "Источник"]
        sel = p3.dataframe(show[cols], hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row")
        rows = sel.selection.rows if sel and hasattr(sel, "selection") else []
        if rows:
            row = view.iloc[rows[0]]
            same = (
                E[E["trace_id"] == row["trace_id"]]
                if row["trace_id"] != "-"
                else E[(E["user"] == row["user"]) & (E["date"] == row["date"])]
            )
            p3.caption(f"Trace {row['trace_id']}" if row["trace_id"] != "-" else "Восстановлено из истории: показана вся сессия")
            p3.dataframe(
                same[["stage", "status", "duration_ms", "n_results", "error"]].rename(
                    columns={
                        "stage": "Этап",
                        "status": "Статус",
                        "duration_ms": "мс",
                        "n_results": "Результатов",
                        "error": "Ошибка",
                    }
                ),
                hide_index=True,
                width="stretch",
            )

        p4 = panel("Инциденты", "Причина, исправление и статус; ведутся в dashboard/incidents.json")
        inc = pd.DataFrame(incidents)
        inc["Статус"] = inc["resolved_at"].map(lambda x: "решён" if x else "открыт")
        p4.dataframe(
            inc[["Статус", "error_type", "stage", "opened", "cause", "fix", "verified"]].rename(
                columns={
                    "error_type": "Тип",
                    "stage": "Этап",
                    "opened": "Открыт",
                    "cause": "Причина",
                    "fix": "Исправление",
                    "verified": "Проверка",
                }
            ),
            hide_index=True,
            width="stretch",
        )

with tab4:
    st.markdown(f"""
- **Источник:** реальные данные Telegram-бота (оценки, показы, журнал шагов), обезличенные: пользователи `u1`, `u2`, причины сведены к категориям, пути и id из текстов ошибок удалены.
- **Расчёт:** `python scripts/build_metrics.py` пересчитывает всё из сырых файлов; описание метрик и формул — в `docs/metrics.md` репозитория.
- **Ограничения выборки:** {meta["users"]} пользователя, {meta["ratings"]} оценок, {meta["shown"]} показов. Доли на таких объёмах шумные (±15–20 п.п.), это пилот, а не статистический вывод.
- **До 11.12.2026** журнала шагов не было: события восстановлены из истории диалога (без длительностей и токенов, время с точностью до сессии).
- **Пропуски:** {meta["skipped"]}.
- **Цели и границы** стартовые, калибруются после месяца данных.
""")
    st.json(T, expanded=False)
