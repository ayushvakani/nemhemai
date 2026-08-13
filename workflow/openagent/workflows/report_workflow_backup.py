import json
import traceback
import os
import glob
from datetime import datetime
from pathlib import Path

from openagent.services.db_service import get_sales_data
from openagent.services.llm_service import call_llm
from openagent.tools.emailer import send_email
from openagent.services.market_service import get_market_data
from openagent.tools.summarizer import structured_summary, llm_summary


# ── Open WebUI uploads directory (where every uploaded file is saved to disk) ──
OPENWEBUI_UPLOADS_DIR = Path(
    r"C:\Users\murta\AppData\Local\Programs\Python\Python311\Lib\site-packages\open_webui\data\uploads"
)


def find_latest_upload():
    """
    Scan the Open WebUI uploads folder and return the path of the most
    recently modified CSV or Excel file.  Returns None if none found.
    """
    if not OPENWEBUI_UPLOADS_DIR.exists():
        return None

    candidates = []
    for ext in ("*.csv", "*.xlsx", "*.xls"):
        candidates.extend(OPENWEBUI_UPLOADS_DIR.glob(ext))

    if not candidates:
        return None

    # Most recently written file wins – that is always the one the user just uploaded
    return str(max(candidates, key=lambda p: p.stat().st_mtime))


def load_dataframe(file_path: str):
    """
    Load a CSV or Excel file into a pandas DataFrame.
    - Tries multiple encodings on failure
    - Strips column name whitespace
    - Strips currency symbols (₹ $ £ €) and commas, then coerces to numeric
    - Caps to first 5000 rows so large files don't slow things down
    """
    try:
        import pandas as pd
    except ImportError:
        return None

    df = None
    try:
        if file_path.lower().endswith((".xlsx", ".xls")):
            df = pd.read_excel(file_path)
        else:
            for enc in ("utf-8", "latin1", "cp1252", "iso-8859-1"):
                try:
                    df = pd.read_csv(file_path, encoding=enc)
                    if not df.empty:
                        break
                    df = None
                except Exception:
                    continue
    except Exception as e:
        print(f"[report_workflow] load_dataframe read error: {e}")
        return None

    if df is None or df.empty:
        return None

    # Strip column name whitespace
    df.columns = df.columns.str.strip()

    # Cap rows for performance
    if len(df) > 5000:
        df = df.head(5000)

    # Coerce string columns that look numeric
    # Handles: "₹1,234.56"  "$1,234"  "1,234.56"  "1234" etc.
    import re
    currency_re = re.compile(r"[₹$£€\s]")  # symbols to strip
    for col in df.select_dtypes(include="object").columns:
        cleaned = (
            df[col].astype(str)
            .apply(lambda v: currency_re.sub("", str(v)) if pd.notna(v) else "")
            .str.replace(",", "", regex=False)
            .str.strip()
        )
        try:
            converted = pd.to_numeric(cleaned, errors="raise")
            df[col] = converted
        except Exception:
            pass  # leave non-numeric columns as-is

    print(f"[report_workflow] Loaded {len(df)} rows, columns: {df.columns.tolist()}")
    return df


def detect_columns(df):
    """
    Auto-detect date, revenue, and category columns.
    - ID/index/row-number columns excluded from revenue candidates
    - Indian date formats (DD-MMM-YYYY, DD/MM/YYYY) handled
    - Category columns with only 1 unique value are skipped
    Returns (date_col, revenue_col, category_col) — each may be None.
    """
    import pandas as pd

    date_col     = None
    revenue_col  = None
    category_col = None

    date_kw     = ["date", "time", "period", "month", "year", "day", "week"]
    revenue_kw  = ["revenue", "sales", "amount", "price", "value", "profit",
                   "total", "cost", "income", "sale"]
    # Ordered by preference — category/sub-category/segment preferred over country
    category_kw = ["sub-category", "subcategory", "category", "segment",
                   "product", "department", "type", "class", "brand",
                   "region", "state", "city", "name", "country"]
    id_kw       = ["id", "row", "index", "no.", "number", "code", "zip",
                   "postal", "phone", "discount", "quantity", "qty"]

    # Date formats to try — including common Indian formats and ISO formats
    date_formats = [
        None,                  # pandas auto-detect
        "%Y-%m-%d",            # 2023-11-15
        "%Y-%m-%d %H:%M:%S",   # 2023-11-15 10:30:00
        "%d-%m-%Y",            # 15-11-2023
        "%d/%m/%Y",            # 15/11/2023
        "%d-%b-%Y",            # 15-Nov-2023
        "%d %b %Y",            # 15 Nov 2023
        "%b %d, %Y",           # Nov 15, 2023
        "%Y/%m/%d",            # 2023/11/15
        "%m/%d/%Y",            # 11/15/2023
        "%d-%B-%Y",            # 15-November-2023
    ]

    def try_parse_date(series):
        """Try multiple date formats; return parsed series or None."""
        for fmt in date_formats:
            try:
                if fmt is None:
                    parsed = pd.to_datetime(series, errors="coerce", dayfirst=True)
                else:
                    parsed = pd.to_datetime(series, format=fmt, errors="coerce")
                if parsed.notna().sum() > len(series) * 0.6:
                    return parsed
            except Exception:
                continue
        return None

    # ── Date column ───────────────────────────────────────────────────────────
    for col in df.columns:
        if any(kw in col.lower() for kw in date_kw):
            parsed = try_parse_date(df[col].astype(str))
            if parsed is not None:
                date_col = col
                break

    if not date_col:
        # Brute-force scan all string columns
        for col in df.select_dtypes(include="object").columns:
            parsed = try_parse_date(df[col].astype(str))
            if parsed is not None:
                date_col = col
                break

    # ── Revenue / amount column ───────────────────────────────────────────────
    numeric_cols = df.select_dtypes(include="number").columns.tolist()

    # 1st pass: keyword match, skip ID-like columns
    for col in df.columns:
        cl = col.lower()
        if any(kw in cl for kw in revenue_kw) and col in numeric_cols:
            if not any(ik in cl for ik in id_kw):
                revenue_col = col
                break

    # 2nd pass: highest-sum numeric that isn't ID-like
    if not revenue_col:
        eligible = [c for c in numeric_cols
                    if not any(ik in c.lower() for ik in id_kw)]
        if eligible:
            revenue_col = max(eligible, key=lambda c: df[c].sum())

    # ── Category column ───────────────────────────────────────────────────────
    str_cols = df.select_dtypes(include="object").columns.tolist()

    # keyword pass — but SKIP columns with only 1 unique value (e.g. Country=India)
    for kw in category_kw:
        for col in df.columns:
            if kw in col.lower() and col in str_cols:
                nuniq = df[col].nunique()
                if nuniq >= 2:        # must have at least 2 distinct values to be useful
                    category_col = col
                    break
        if category_col:
            break

    # fallback: first string col (not date) with 2–30 unique values
    if not category_col:
        for col in str_cols:
            if col != date_col:
                nuniq = df[col].nunique()
                if 2 <= nuniq <= 30:
                    category_col = col
                    break

    print(f"[report_workflow] Detected -> date={date_col!r}  revenue={revenue_col!r}  category={category_col!r}")
    return date_col, revenue_col, category_col


def build_chart_data(df, date_col, revenue_col, category_col):
    """
    Build the four chart data arrays.
    - Time series capped to last 24 months
    - Top categories limited to 10
    - Pie limited to top 6 + Others
    """
    import pandas as pd

    # ── Charts 1 & 4: Time series ─────────────────────────────────────────────
    if date_col and revenue_col:
        try:
            ts = df[[date_col, revenue_col]].copy()
            ts[date_col] = pd.to_datetime(ts[date_col], errors="coerce")
            ts = ts.dropna(subset=[date_col])
            ts["_period"] = ts[date_col].dt.to_period("M").astype(str)
            grouped = (
                ts.groupby("_period")
                .agg(_revenue=(revenue_col, "sum"), _count=(revenue_col, "count"))
                .reset_index()
                .sort_values("_period")
                .tail(24)          # last 24 months max so the chart isn't crowded
            )
            time_labels = grouped["_period"].tolist()
            time_values = [round(float(v), 2) for v in grouped["_revenue"]]
            vol_labels  = time_labels
            vol_values  = grouped["_count"].tolist()
            print(f"[report_workflow] Time series: {len(time_labels)} periods, values sample: {time_values[:3]}")
        except Exception as e:
            print(f"[report_workflow] Time series build error: {e}")
            time_labels, time_values, vol_labels, vol_values = [], [], [], []
    else:
        time_labels, time_values, vol_labels, vol_values = [], [], [], []

    # ── Charts 2 & 3: Category breakdown ─────────────────────────────────────
    if category_col and revenue_col:
        try:
            cat = (
                df.groupby(category_col)[revenue_col]
                .sum()
                .reset_index()
                .sort_values(revenue_col, ascending=False)
                .head(10)
            )
            top_labels = cat[category_col].astype(str).tolist()
            top_values = [round(float(v), 2) for v in cat[revenue_col]]
            print(f"[report_workflow] Top categories: {top_labels}")

            # Pie: top 6 + Others
            all_cat = (
                df.groupby(category_col)[revenue_col]
                .sum()
                .reset_index()
                .sort_values(revenue_col, ascending=False)
            )
            if len(all_cat) > 6:
                top6       = all_cat.head(6)
                others_val = float(all_cat.iloc[6:][revenue_col].sum())
                pie_labels = top6[category_col].astype(str).tolist() + ["Others"]
                pie_values = [round(float(v), 2) for v in top6[revenue_col]] + [round(others_val, 2)]
            else:
                pie_labels = all_cat[category_col].astype(str).tolist()
                pie_values = [round(float(v), 2) for v in all_cat[revenue_col]]
        except Exception as e:
            print(f"[report_workflow] Category build error: {e}")
            top_labels, top_values, pie_labels, pie_values = [], [], [], []
    else:
        top_labels, top_values, pie_labels, pie_values = [], [], [], []

    return dict(
        time_labels=time_labels, time_values=time_values,
        top_labels=top_labels,   top_values=top_values,
        pie_labels=pie_labels,   pie_values=pie_values,
        vol_labels=vol_labels,   vol_values=vol_values,
    )


def safe_parse(text: str) -> dict:
    """Safely parse JSON from LLM output — strips markdown fences if present."""
    try:
        clean = text.strip()
        if clean.startswith("```"):
            clean = clean.split("```")[1]
            if clean.startswith("json"):
                clean = clean[4:]
        return json.loads(clean.strip())
    except Exception:
        return {}


async def run_workflow(user_input: str) -> str:
    """
    Dynamic sales-report workflow.

    Triggered automatically whenever the Stats / Insights toggle is ON —
    the user's exact wording does not matter.

    Stages:
      1. Find the most recently uploaded file from Open WebUI uploads dir
      2. Load it with pandas & auto-detect columns
      3. Compute KPI metrics
      4. Build 4 chart data arrays
      5. Generate LLM insights (with fallback)
      6. Render HTML dashboard with 4 ApexCharts
    """
    run_start = datetime.now()
    logs: list[str] = []

    def log(msg: str):
        elapsed = (datetime.now() - run_start).total_seconds()
        entry = f"[{elapsed:06.2f}s] {msg}"
        logs.append(entry)
        print(f"*** REPORT | {entry.encode('ascii', 'replace').decode('ascii')}")

    log("START")

    # ── STAGE 1: Find uploaded file ──────────────────────────────────────────
    log("Stage 1: scanning Open WebUI uploads for latest CSV/Excel")
    csv_path = find_latest_upload()
    use_real_data = False
    df = None
    date_col = revenue_col = category_col = None
    file_label = "Internal database"

    if csv_path:
        log(f"Stage 1 OK: found {os.path.basename(csv_path)}")
        df = load_dataframe(csv_path)
        if df is not None and not df.empty:
            date_col, revenue_col, category_col = detect_columns(df)
            use_real_data = True
            file_label = os.path.basename(csv_path).split("_", 1)[-1]  # strip uuid prefix
            log(f"Stage 1 OK: {len(df)} rows | date={date_col} revenue={revenue_col} category={category_col}")
        else:
            log("Stage 1 WARN: file could not be parsed, falling back to DB")
    else:
        log("Stage 1 WARN: no CSV found in uploads, falling back to DB")

    # ── STAGE 2: Compute metrics ──────────────────────────────────────────────
    log("Stage 2: computing metrics")
    start_date = end_date = None

    if use_real_data:
        import pandas as pd

        total_revenue = float(df[revenue_col].sum()) if revenue_col else 0.0
        total_orders  = len(df)
        avg_order_value = total_revenue / total_orders if total_orders else 0.0

        if date_col:
            dates = pd.to_datetime(df[date_col], errors="coerce").dropna()
            if not dates.empty:
                start_date = str(dates.min().date())
                end_date   = str(dates.max().date())

        metrics = {
            "total_revenue":    total_revenue,
            "total_orders":     total_orders,
            "avg_order_value":  avg_order_value,
        }
        log(f"Stage 2 OK (real data): {metrics}")

    else:
        # Fallback: read from internal DB
        try:
            sales = await get_sales_data(limit=100)
            total_revenue   = sum(float(x.get("revenue", 0)) for x in sales)
            total_orders    = len(sales)
            avg_order_value = total_revenue / total_orders if total_orders else 0.0
            start_date = sales[0].get("period", "N/A") if sales else "N/A"
            end_date   = sales[-1].get("period", "N/A") if sales else "N/A"
            metrics = {
                "total_revenue":   total_revenue,
                "total_orders":    total_orders,
                "avg_order_value": avg_order_value,
            }
            log(f"Stage 2 OK (DB fallback): {metrics}")
        except Exception:
            log(f"Stage 2 ERROR: {traceback.format_exc(limit=2)}")
            metrics = {"total_revenue": 0, "total_orders": 0, "avg_order_value": 0}

    # ── STAGE 3: Build chart data ─────────────────────────────────────────────
    log("Stage 3: building chart data")
    cd = {}  # chart data dict

    if use_real_data and df is not None:
        cd = build_chart_data(df, date_col, revenue_col, category_col)
        log(f"Stage 3 OK: {len(cd['time_labels'])} time points, {len(cd['top_labels'])} categories")
    else:
        # DB fallback chart data (original logic)
        try:
            sales = await get_sales_data(limit=100)
            sorted_sales = sorted(sales, key=lambda x: str(x.get("period", "")))
            cd = dict(
                time_labels=[str(s.get("period", "")) for s in sorted_sales],
                time_values=[float(s.get("revenue", 0)) for s in sorted_sales],
                top_labels=[str(s.get("period", "")) for s in sorted_sales],
                top_values=[float(s.get("revenue", 0)) for s in sorted_sales],
                pie_labels=[str(s.get("period", "")) for s in sorted_sales],
                pie_values=[float(s.get("revenue", 0)) for s in sorted_sales],
                vol_labels=[str(s.get("period", "")) for s in sorted_sales],
                vol_values=[1] * len(sorted_sales),
            )
            log(f"Stage 3 OK (DB fallback): {len(cd['time_labels'])} points")
        except Exception:
            log(f"Stage 3 ERROR: {traceback.format_exc(limit=2)}")
            cd = dict(time_labels=[], time_values=[], top_labels=[], top_values=[],
                      pie_labels=[], pie_values=[], vol_labels=[], vol_values=[])

    # ── STAGE 4: LLM insights ─────────────────────────────────────────────────
    FALLBACK_INSIGHTS = "AI insights unavailable (LLM timed out). Review the metrics above."
    insights = FALLBACK_INSIGHTS
    try:
        log("Stage 4: generating LLM insights")
        summary_lines = [
            f"Dataset: {file_label}",
            f"Total Revenue: ${metrics['total_revenue']:,.2f}",
            f"Total Orders/Records: {metrics['total_orders']}",
            f"Avg Order Value: ${metrics['avg_order_value']:,.2f}",
        ]
        if cd["top_labels"]:
            top_pairs = list(zip(cd["top_labels"][:5], cd["top_values"][:5]))
            summary_lines.append(f"Top 5 categories by revenue: {top_pairs}")

        llm_insights = await call_llm(
            "\n".join(summary_lines) + "\n\n"
            "Write ONLY:\n"
            "- 3 key insights (bullet points)\n"
            "- 1 anomaly or trend detected\n"
            "- 1 actionable recommendation\n"
            "Be concise. Max 150 words. No markdown bold (**) formatting."
        )
        insights = llm_insights
        log(f"Stage 4 OK: {len(insights)} chars")
    except Exception:
        log(f"Stage 4 WARN (fallback): {traceback.format_exc(limit=2)}")

    # ── STAGE 5: Render HTML ──────────────────────────────────────────────────
    log("Stage 5: rendering HTML")
    log_text = "\n".join(logs)

    insights_html = insights.replace("**", "").replace("\n", "<br>")
    insights_html = insights_html.replace("<br>* ", "<br>&bull; ")

    date_range_label = f"{start_date} → {end_date}" if start_date and end_date else "Full dataset"
    revenue_label    = revenue_col  if revenue_col  else "Value"
    category_label   = category_col if category_col else "Category"

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Sales Intelligence Dashboard</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdn.jsdelivr.net/npm/apexcharts"></script>
    <style>
        body {{ background-color: #0f172a; color: #f8fafc; font-family: 'Inter', sans-serif; }}
        .card {{ background: rgba(30,41,59,0.6); border: 1px solid #334155; backdrop-filter: blur(8px); border-radius: 1rem; }}
    </style>
</head>
<body class="p-6">
<div class="max-w-6xl mx-auto">

    <!-- Header -->
    <div class="flex justify-between items-center mb-8">
        <div>
            <h1 class="text-3xl font-bold bg-gradient-to-r from-emerald-400 to-cyan-400 bg-clip-text text-transparent">
                Sales Intelligence Dashboard
            </h1>
            <p class="text-slate-400 mt-1">Automated report &mdash; {datetime.now().strftime('%Y-%m-%d %H:%M')}</p>
            <p class="text-slate-500 text-xs mt-0.5 font-mono">{file_label}</p>
        </div>
        <div class="text-right">
            <div class="text-xs text-emerald-400 font-mono uppercase tracking-wider">Live Status: Active</div>
            <div class="text-xs text-slate-500 font-mono mt-1">{date_range_label}</div>
        </div>
    </div>

    <!-- KPI Cards -->
    <div class="grid grid-cols-1 md:grid-cols-3 gap-6 mb-8">
        <div class="card p-6">
            <div class="text-slate-400 text-xs uppercase tracking-wider mb-1">Total {revenue_label}</div>
            <div class="text-3xl font-bold text-white">${metrics['total_revenue']:,.2f}</div>
            <div class="text-emerald-400 text-xs mt-2">{date_range_label}</div>
        </div>
        <div class="card p-6">
            <div class="text-slate-400 text-xs uppercase tracking-wider mb-1">Total Records</div>
            <div class="text-3xl font-bold text-white">{metrics['total_orders']:,}</div>
            <div class="text-emerald-400 text-xs mt-2">Rows in dataset</div>
        </div>
        <div class="card p-6">
            <div class="text-slate-400 text-xs uppercase tracking-wider mb-1">Avg {revenue_label}</div>
            <div class="text-3xl font-bold text-white">${metrics['avg_order_value']:,.2f}</div>
            <div class="text-slate-500 text-xs mt-2">Calculated live</div>
        </div>
    </div>

    <!-- Charts Row 1: Revenue Over Time + Top Categories -->
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6">
        <div class="card p-6">
            <h3 class="text-base font-semibold mb-4 text-slate-200">{revenue_label} Over Time</h3>
            <div id="chart-timeline"></div>
        </div>
        <div class="card p-6">
            <h3 class="text-base font-semibold mb-4 text-slate-200">Top 10 by {revenue_label} — {category_label}</h3>
            <div id="chart-top"></div>
        </div>
    </div>

    <!-- Charts Row 2: Distribution Pie + Order Volume -->
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-8">
        <div class="card p-6">
            <h3 class="text-base font-semibold mb-4 text-slate-200">{revenue_label} Share by {category_label}</h3>
            <div id="chart-pie"></div>
        </div>
        <div class="card p-6">
            <h3 class="text-base font-semibold mb-4 text-slate-200">Order Volume Over Time</h3>
            <div id="chart-volume"></div>
        </div>
    </div>

    <!-- AI Insights -->
    <div class="card p-6 border-emerald-500/30 bg-emerald-500/5 mb-6">
        <div class="flex items-center gap-2 mb-4">
            <span class="text-emerald-400 text-lg">&#9650;</span>
            <h3 class="text-base font-semibold text-emerald-400">AI Financial Insights</h3>
        </div>
        <div class="text-slate-300 text-sm leading-relaxed">{insights_html}</div>
    </div>

</div>

<script>
const dark = {{ theme: {{ mode: 'dark' }}, chart: {{ background: 'transparent', toolbar: {{ show: false }}, animations: {{ enabled: true, speed: 500 }} }}, grid: {{ borderColor: '#1e293b' }}, tooltip: {{ theme: 'dark' }}, dataLabels: {{ enabled: false }} }};

/* Chart 1 — Revenue Over Time (area) */
new ApexCharts(document.querySelector('#chart-timeline'), {{
    ...dark,
    series: [{{ name: '{revenue_label}', data: {json.dumps(cd['time_values'])} }}],
    chart: {{ ...dark.chart, type: 'area', height: 280 }},
    colors: ['#10b981'],
    stroke: {{ curve: 'smooth', width: 2 }},
    fill: {{ type: 'gradient', gradient: {{ opacityFrom: 0.45, opacityTo: 0.02 }} }},
    xaxis: {{ categories: {json.dumps(cd['time_labels'])}, labels: {{ style: {{ colors: '#94a3b8', fontSize: '10px' }}, rotate: -30 }}, axisBorder: {{ show: false }}, axisTicks: {{ show: false }} }},
    yaxis: {{ labels: {{ style: {{ colors: '#94a3b8' }}, formatter: v => '$' + (v >= 1000 ? (v/1000).toFixed(1)+'k' : v.toFixed(0)) }} }},
}}).render();

/* Chart 2 — Top Categories (horizontal bar) */
new ApexCharts(document.querySelector('#chart-top'), {{
    ...dark,
    series: [{{ name: '{revenue_label}', data: {json.dumps(cd['top_values'])} }}],
    chart: {{ ...dark.chart, type: 'bar', height: 280 }},
    colors: ['#3b82f6'],
    plotOptions: {{ bar: {{ horizontal: true, borderRadius: 4, barHeight: '60%' }} }},
    xaxis: {{ categories: {json.dumps(cd['top_labels'])}, labels: {{ style: {{ colors: '#94a3b8', fontSize: '10px' }}, formatter: v => '$' + (v >= 1000 ? (v/1000).toFixed(1)+'k' : v) }} }},
    yaxis: {{ labels: {{ style: {{ colors: '#94a3b8', fontSize: '10px' }} }} }},
}}).render();

/* Chart 3 — Revenue Share (donut pie) */
new ApexCharts(document.querySelector('#chart-pie'), {{
    ...dark,
    series: {json.dumps(cd['pie_values'])},
    chart: {{ ...dark.chart, type: 'donut', height: 280 }},
    labels: {json.dumps(cd['pie_labels'])},
    colors: ['#10b981','#3b82f6','#f59e0b','#ec4899','#8b5cf6','#06b6d4','#64748b'],
    legend: {{ position: 'bottom', labels: {{ colors: '#94a3b8' }} }},
    plotOptions: {{ pie: {{ donut: {{ size: '60%' }} }} }},
}}).render();

/* Chart 4 — Order Volume (column bar) */
new ApexCharts(document.querySelector('#chart-volume'), {{
    ...dark,
    series: [{{ name: 'Orders', data: {json.dumps(cd['vol_values'])} }}],
    chart: {{ ...dark.chart, type: 'bar', height: 280 }},
    colors: ['#f59e0b'],
    plotOptions: {{ bar: {{ borderRadius: 4, columnWidth: '55%' }} }},
    xaxis: {{ categories: {json.dumps(cd['vol_labels'])}, labels: {{ style: {{ colors: '#94a3b8', fontSize: '10px' }}, rotate: -30 }}, axisBorder: {{ show: false }}, axisTicks: {{ show: false }} }},
    yaxis: {{ labels: {{ style: {{ colors: '#94a3b8' }} }} }},
}}).render();
</script>
</body>
</html>"""

    result = f"```html\n{html_content}\n```"
    log(f"Stage 5 OK: {len(result)} chars total")
    print(f"*** REPORT COMPLETE in {(datetime.now() - run_start).total_seconds():.2f}s")
    return result


def _error_html(title: str, message: str) -> str:
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8"><title>Report Error</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <style>body {{ background: #0f172a; color: #f8fafc; font-family: sans-serif; }}</style>
</head>
<body class="p-8 flex items-center justify-center min-h-screen">
    <div class="max-w-xl w-full bg-red-950/40 border border-red-800 rounded-2xl p-8">
        <h1 class="text-xl font-bold text-red-400 mb-4">{title}</h1>
        <div class="text-slate-300 text-sm leading-relaxed">{message}</div>
    </div>
</body>
</html>"""
    return f"```html\n{html}\n```"
