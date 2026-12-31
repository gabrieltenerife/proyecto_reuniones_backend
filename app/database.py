from dotenv import load_dotenv
from pathlib import Path
from typing import Any
from supabase import create_client
import os


ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY")
TABLE_NAME = "Docs"
THEMES_TABLE = "themes"
DOC_THEMES_TABLE = "doc_themes"

if not SUPABASE_URL or not SUPABASE_SECRET_KEY:
    raise ValueError("Faltan SUPABASE_URL o SUPABASE_SECRET_KEY en el archivo .env")

supabase = create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)

PAGE_SIZE = 1000


def all_rows(table: str, columns: str, order: str, **equals: Any) -> list[dict[str, Any]]:
    """Todas las filas que cumplen `equals`: Supabase devuelve como mucho 1000 por consulta."""
    rows: list[dict[str, Any]] = []
    while True:
        query = supabase.table(table).select(columns)
        for column, value in equals.items():
            query = query.eq(column, value)
        page = query.order(order).range(len(rows), len(rows) + PAGE_SIZE - 1).execute().data
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
