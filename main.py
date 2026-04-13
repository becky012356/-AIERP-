import os
import re
from contextlib import asynccontextmanager

import anthropic
import pandas as pd
import pymssql
from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from io import BytesIO

load_dotenv()

# ── DB configuration ──────────────────────────────────────────────────────────
DB_SERVER   = os.getenv("DB_SERVER",   "163.17.141.61")
DB_PORT     = int(os.getenv("DB_PORT", "8000"))
DB_DATABASE = os.getenv("DB_DATABASE", "gemio")
DB_USER     = os.getenv("DB_USER",     "drcas")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")

schema_cache: dict[str, list[str]] = {}


def get_conn():
    return pymssql.connect(
        server=DB_SERVER,
        port=DB_PORT,
        database=DB_DATABASE,
        user=DB_USER,
        password=DB_PASSWORD,
        charset="UTF-8",
    )


def load_schema() -> None:
    global schema_cache
    try:
        conn = get_conn()
        cursor = conn.cursor(as_dict=True)
        cursor.execute(
            """
            SELECT
                t.name  AS table_name,
                c.name  AS column_name,
                tp.name AS data_type
            FROM sys.tables  t
            JOIN sys.columns c  ON t.object_id = c.object_id
            JOIN sys.types   tp ON c.user_type_id = tp.user_type_id
            ORDER BY t.name, c.column_id
            """
        )
        schema: dict[str, list[str]] = {}
        for row in cursor.fetchall():
            tn = row["table_name"]
            schema.setdefault(tn, []).append(f"{row['column_name']}({row['data_type']})")
        conn.close()
        schema_cache = schema
        print(f"[schema] loaded {len(schema)} tables")
    except Exception as exc:
        print(f"[schema] load failed: {exc}")
        schema_cache = {}


# ── FastAPI app ───────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    load_schema()
    yield


app = FastAPI(lifespan=lifespan)
templates = Jinja2Templates(directory="templates")
ai = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))


# ── NL → SQL ──────────────────────────────────────────────────────────────────

def build_schema_context() -> str:
    lines = [f"Database: {DB_DATABASE}\n\nAvailable tables:\n"]
    for table, cols in schema_cache.items():
        lines.append(f"  [{table}]: {', '.join(cols)}")
    return "\n".join(lines)


def nl_to_sql(question: str) -> str:
    system = f"""\
You are a Microsoft SQL Server (T-SQL) expert.
Convert the user's question into a valid T-SQL SELECT query.

{build_schema_context()}

Rules:
- Return ONLY the SQL query — no markdown fences, no explanation.
- Use T-SQL syntax: TOP instead of LIMIT.
- Default to TOP 1000 unless the user specifies a different limit.
- Column and table names may be in Chinese.
- Do not use semicolons at the end.
"""
    resp = ai.messages.create(
        model="claude-opus-4-6",
        max_tokens=2048,
        system=system,
        messages=[{"role": "user", "content": question}],
    )
    sql = resp.content[0].text.strip()
    # Strip markdown code fences if the model added them
    sql = re.sub(r"^```(?:sql)?\s*", "", sql, flags=re.IGNORECASE | re.MULTILINE)
    sql = re.sub(r"```\s*$", "", sql, flags=re.MULTILINE)
    return sql.strip()


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        "index.html",
        {"request": request, "tables": list(schema_cache.keys())},
    )


@app.post("/query", response_class=HTMLResponse)
async def query(request: Request, question: str = Form(...)):
    sql = ""
    error = None
    columns: list = []
    rows: list = []
    totals: dict = {}
    numeric_cols: list = []

    try:
        sql = nl_to_sql(question)
        conn = get_conn()
        df = pd.read_sql(sql, conn)
        conn.close()
        columns = df.columns.tolist()
        rows = df.values.tolist()
        numeric_cols = df.select_dtypes(include="number").columns.tolist()
        for col in numeric_cols:
            val = df[col].sum()
            totals[col] = round(float(val), 4)
    except Exception as exc:
        error = str(exc)

    return templates.TemplateResponse(
        "partials/results.html",
        {
            "request": request,
            "columns": columns,
            "rows": rows,
            "totals": totals,
            "numeric_cols": numeric_cols,
            "sql": sql,
            "row_count": len(rows),
            "error": error,
        },
    )


@app.get("/export")
async def export_excel(sql: str):
    try:
        conn = get_conn()
        df = pd.read_sql(sql, conn)
        conn.close()
        buf = BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="查詢結果")
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=query_result.xlsx"},
        )
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/refresh-schema")
async def refresh_schema():
    load_schema()
    return {"tables": len(schema_cache)}
