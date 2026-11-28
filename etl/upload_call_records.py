"""Load RingCentral "Call Records" exports into Supabase.

The Call Records report has one row per call leg, so it can tell who really
answered a call. The old Users_Dashboard report counted every ring as an
inbound call (a queue call rings 8-9 agents at once) and counted internal
calls between employees as outbound.

Per agent we store:
  inbound  = inbound calls the agent answered (Call Response = Answered)
  outbound = outbound calls the agent made to outside numbers
  total    = inbound + outbound

Files (data/raw):
  Call_Records_Dashboard.xlsx -> month to date  -> table "calls"
                                  and one day at a time -> daily tables
  Call_Records_daily.xlsx     -> one day        -> daily tables
"""

import os
import re

import pandas as pd

from supabase_client import supabase


MONTH_FILE = r"data/raw/Call_Records_Dashboard.xlsx"
DAILY_FILE = r"data/raw/Call_Records_daily.xlsx"

# Menus, queues and phone trees are not people.
SYSTEM_NAMES = {
    "main menu",
    "leasing",
    "resident services",
    "resident services department",
    "weekend - open business hours",
    "r&m",
    "vendor management",
    "after hours menu",
    "after hour emergencies",
}
SYSTEM_PATTERN = re.compile(r"\bmenu\b|\bivr\b|after hour|weekend", re.IGNORECASE)


def _clean_name(value) -> str:
    if value is None or pd.isna(value):
        return ""
    return re.sub(r"\s+", " ", str(value).replace("\xa0", " ")).strip()


def _is_agent(name: str) -> bool:
    if not name or name.lower() == "nan":
        return False
    if name.lower() in SYSTEM_NAMES:
        return False
    return not SYSTEM_PATTERN.search(name)


def _seconds(value) -> float:
    if value is None or pd.isna(value):
        return 0.0
    if isinstance(value, pd.Timedelta):
        return value.total_seconds()
    if hasattr(value, "total_seconds"):
        return float(value.total_seconds())
    td = pd.to_timedelta(str(value), errors="coerce")
    return 0.0 if pd.isna(td) else td.total_seconds()


def read_call_records(xlsx_file: str):
    """Returns (calls dataframe, period_start, period_end)."""
    raw = pd.read_excel(xlsx_file, header=None)

    def _row_of(label):
        for idx, row in raw.iterrows():
            if str(row.iloc[0]).strip() == label:
                return idx
        raise ValueError(f"'{label}' not found in {xlsx_file}")

    # Period: the row under the "Widget Name / Start Date / End Date" header.
    info_header = _row_of("Widget Name")
    period_start = period_end = None
    for idx in range(info_header + 1, min(info_header + 6, len(raw))):
        start = pd.to_datetime(raw.iat[idx, 1], errors="coerce")
        end = pd.to_datetime(raw.iat[idx, 2], errors="coerce")
        if not pd.isna(start) and not pd.isna(end):
            period_start, period_end = start, end
            break

    header = _row_of("From Name")
    df = raw.iloc[header + 1:].copy()
    df.columns = [str(c).strip() for c in raw.iloc[header]]
    df = df.dropna(how="all")

    required = {"From Name", "To Name", "Date-Time", "Length", "Direction", "Call Response"}
    missing = required.difference(df.columns)
    if missing:
        raise ValueError(f"Missing columns in {xlsx_file}: {', '.join(sorted(missing))}")

    df["From Name"] = df["From Name"].map(_clean_name)
    df["To Name"] = df["To Name"].map(_clean_name)
    df["Direction"] = df["Direction"].astype(str).str.strip()
    df["Call Response"] = df["Call Response"].astype(str).str.strip()
    df["To Number"] = df.get("To Number", pd.Series(index=df.index, dtype=str)).astype(str).str.strip()
    df["dt"] = pd.to_datetime(df["Date-Time"], format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    df["seconds"] = df["Length"].map(_seconds)
    df = df[df["dt"].notna()].copy()
    df["call_date"] = df["dt"].dt.strftime("%Y-%m-%d")

    if period_start is None:
        period_start, period_end = df["dt"].min(), df["dt"].max()

    return df, period_start.normalize(), period_end.normalize()


def agent_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Per-agent inbound answered, outbound made, total and handle seconds."""
    inbound = df[
        (df["Direction"] == "Inbound")
        & (df["Call Response"] == "Answered")
        & df["To Name"].map(_is_agent)
    ]
    outbound = df[(df["Direction"] == "Outbound") & df["From Name"].map(_is_agent)]

    out = pd.DataFrame({
        "inbound": inbound.groupby("To Name").size(),
        "outbound": outbound.groupby("From Name").size(),
    }).fillna(0).astype(int)
    out["total_calls"] = out["inbound"] + out["outbound"]

    handled = pd.concat([
        inbound[["To Name", "seconds"]].rename(columns={"To Name": "name"}),
        outbound.loc[outbound["Call Response"] == "Connected", ["From Name", "seconds"]]
        .rename(columns={"From Name": "name"}),
    ])
    out["handle_seconds"] = handled.groupby("name")["seconds"].sum().reindex(out.index).fillna(0)

    # Extension: queue legs show the agent's extension as "To Number".
    ext_rows = df[df["To Number"].str.fullmatch(r"\d{2,5}") & df["To Name"].map(_is_agent)]
    ext = ext_rows.groupby("To Name")["To Number"].agg(lambda s: s.mode().iat[0])
    out["ext"] = ext.reindex(out.index)
    # daily_calls_users uses (call_date, ext) as key: fall back to the name.
    out["ext"] = out["ext"].fillna(pd.Series(out.index, index=out.index))

    out.index.name = "name"
    out = out.reset_index()
    out = out[out["total_calls"] > 0]
    return out.sort_values("total_calls", ascending=False).reset_index(drop=True)


def upload_calls_month(snapshot_date: str, xlsx_file: str = MONTH_FILE):
    """Month-to-date per-agent totals -> table calls (one snapshot)."""
    if not os.path.exists(xlsx_file):
        print(f"No calls file found ({xlsx_file})")
        return None

    df, period_start, period_end = read_call_records(xlsx_file)
    agents = agent_summary(df)
    if agents.empty:
        raise ValueError(f"{xlsx_file} has no agent calls. Supabase not changed.")

    days = max((period_end - period_start).days + 1, 1)
    records = [
        {
            "snapshot_date": snapshot_date,
            "name": row["name"],
            "ext": str(row["ext"]),
            "total_calls": int(row["total_calls"]),
            "avg_daily": int(round(row["total_calls"] / days)),
            "inbound": int(row["inbound"]),
            "outbound": int(row["outbound"]),
            "missed_with_vm": 0,
            "missed_vm_pct": 0,
            "period_start": period_start.strftime("%Y-%m-%d"),
            "period_end": period_end.strftime("%Y-%m-%d"),
        }
        for _, row in agents.iterrows()
    ]

    supabase.table("calls").delete().eq("snapshot_date", snapshot_date).execute()
    supabase.table("calls").insert(records).execute()
    print(
        f"Uploaded calls: {len(records)} agents for {snapshot_date} "
        f"({period_start.date()} to {period_end.date()}) | "
        f"Inbound answered={int(agents['inbound'].sum())} | "
        f"Outbound={int(agents['outbound'].sum())}"
    )
    return df


def upload_calls_days(df: pd.DataFrame):
    """One row per day -> daily_calls_summary, per agent -> daily_calls_users."""
    for call_date, day in df.groupby("call_date"):
        agents = agent_summary(day)
        if agents.empty:
            continue

        handled_calls = int(agents["inbound"].sum()) + int(
            ((day["Direction"] == "Outbound") & (day["Call Response"] == "Connected")
             & day["From Name"].map(_is_agent)).sum()
        )
        avg_seconds = round(float(agents["handle_seconds"].sum()) / handled_calls, 3) if handled_calls else 0.0

        summary = {
            "call_date": call_date,
            "total_calls": int(agents["total_calls"].sum()),
            "inbound": int(agents["inbound"].sum()),
            "outbound": int(agents["outbound"].sum()),
            "missed": 0,
            "answered": int(agents["inbound"].sum()),
            "avg_duration_seconds": avg_seconds,
        }
        users = [
            {
                "call_date": call_date,
                "name": row["name"],
                "ext": str(row["ext"]),
                "total_calls": int(row["total_calls"]),
                "inbound": int(row["inbound"]),
                "outbound": int(row["outbound"]),
                "missed_vm": 0,
                "avg_daily": float(row["total_calls"]),
            }
            for _, row in agents.iterrows()
        ]

        supabase.table("daily_calls_summary").delete().eq("call_date", call_date).execute()
        supabase.table("daily_calls_summary").insert(summary).execute()
        supabase.table("daily_calls_users").delete().eq("call_date", call_date).execute()
        supabase.table("daily_calls_users").insert(users).execute()
        print(
            f"Uploaded daily calls {call_date}: {len(users)} agents | "
            f"Inbound answered={summary['inbound']} | Outbound={summary['outbound']}"
        )


def upload_call_records(snapshot_date: str):
    month_df = upload_calls_month(snapshot_date)
    if month_df is not None:
        upload_calls_days(month_df)

    # The daily file covers one day; it also fills the day when the monthly
    # email did not arrive.
    if os.path.exists(DAILY_FILE):
        day_df, _, _ = read_call_records(DAILY_FILE)
        upload_calls_days(day_df)
    else:
        print(f"No daily calls file found ({DAILY_FILE})")
