"""Review and approve size measurements for the existing catalog advisor."""
import csv
import hashlib
import io
import re
import zipfile
from decimal import Decimal
from pathlib import Path
from time import time

HEADERS = ("horma", "referencia", "talla", "ancho_plano", "unidad")
CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
NUMBER = re.compile(r"[0-9]{1,4}(?:[.,][0-9]{1,3})?")
MAX_BYTES = 2_000_000
FIT_QUESTION = re.compile(r"\b(referencia|horma) ([a-z0-9][a-z0-9_.-]{0,79})(?=\s|[?!,]|$)")


def number(value):
    raw = str(value).strip()
    if not NUMBER.fullmatch(raw):
        raise ValueError("Medida inválida")
    return Decimal(raw.replace(",", "."))


def excel_rows(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 200 or sum(entry.file_size for entry in entries) > 16_000_000:
            raise ValueError("Archivo Excel demasiado grande")
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise ValueError("Para leer XLSX instalá openpyxl o exportá como CSV UTF-8") from exc
    workbook = load_workbook(io.BytesIO(raw), read_only=True, keep_links=False)
    try:
        if "Tallas" not in workbook.sheetnames:
            raise ValueError("El Excel debe contener la hoja Tallas")
        sheet = workbook["Tallas"]
        if sheet.max_column is not None and sheet.max_column != len(HEADERS):
            raise ValueError("La hoja Tallas debe tener las cinco columnas de la plantilla")
        for row in sheet.iter_rows(max_col=len(HEADERS) + 1):
            if row[-1].value is not None or any(cell.data_type == "f" for cell in row):
                raise ValueError("La hoja Tallas debe contener solo las cinco columnas y valores sin fórmulas")
            yield [cell.value for cell in row[:-1]]
    finally:
        workbook.close()


def read_table(path, tolerance):
    tolerance = number(tolerance)
    if not 0 < tolerance <= 10:
        raise ValueError("La tolerancia en cm debe ser mayor que cero y como máximo 10")
    path = Path(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Archivo de tallas demasiado grande")
    if path.suffix.lower() == ".csv":
        content = raw.decode("utf-8-sig")
        first = content.split("\n", 1)[0]
        rows = csv.reader(io.StringIO(content), delimiter=";" if ";" in first else ",", strict=True)
    elif path.suffix.lower() == ".xlsx":
        rows = excel_rows(raw)
    else:
        raise ValueError("Usá CSV o XLSX")
    tables = {}
    refs = {}
    try:
        header = tuple(str(cell or "").strip().lower() for cell in next(rows, []))
        if header != HEADERS:
            raise ValueError("Columnas esperadas: " + ", ".join(HEADERS))
        for index, row in enumerate(rows, 2):
            if index > 5001:
                raise ValueError("La tabla admite como máximo 5.000 filas")
            if not any(cell is not None and str(cell).strip() for cell in row):
                continue
            if len(row) != 5:
                raise ValueError(f"Fila {index}: se requieren cinco columnas")
            fit, ref, size = (str(cell or "").strip().lower() for cell in row[:3])
            if not CODE.fullmatch(fit) or not CODE.fullmatch(size) or (ref and not CODE.fullmatch(ref)):
                raise ValueError(f"Fila {index}: horma, referencia o talla inválida")
            unit = str(row[4]).strip().lower()
            if unit not in {"cm", "mm"}:
                raise ValueError(f"Fila {index}: indicá cm o mm")
            width = number(row[3]) / (10 if unit == "mm" else 1)
            if not 5 <= width <= 150:
                raise ValueError(f"Fila {index}: el ancho en plano está fuera de rango")
            if ref and refs.setdefault(ref, fit) != fit:
                raise ValueError("Una referencia no puede pertenecer a dos hormas")
            sizes = tables.setdefault((fit, ref), {})
            if size in sizes:
                raise ValueError("Talla duplicada dentro de la horma o referencia")
            sizes[size] = width
    except (csv.Error, zipfile.BadZipFile, KeyError) as exc:
        raise ValueError("No se pudo leer el archivo de tallas") from exc
    if not tables:
        raise ValueError("El archivo no contiene medidas")
    for (fit, ref), sizes in tables.items():
        base = tables.get((fit, ""))
        if not base:
            raise ValueError("La excepción por referencia requiere una tabla base")
        merged = {**base, **sizes}
        if len(set(merged.values())) != len(merged):
            raise ValueError("Hay tallas con el mismo ancho en una tabla")
    raw_hash = hashlib.sha256(raw).hexdigest()
    approval = hashlib.sha256(f"{raw_hash}:{tolerance.normalize()}".encode()).hexdigest()
    return tables, tolerance, raw_hash, approval, raw


def approve_table(db, tenant, data):
    tables, tolerance, raw_hash, approval, raw = data
    db.execute("DELETE FROM approved_fit_sizes WHERE tenant=?", (tenant,))
    db.executemany("INSERT INTO approved_fit_sizes VALUES(?,?,?,?,?)", [
        (tenant, fit, ref, size, str(width)) for (fit, ref), sizes in tables.items()
        for size, width in sizes.items()
    ])
    db.execute("""
        INSERT INTO approved_fit_source VALUES(?,?,?,?,?,?)
        ON CONFLICT(tenant) DO UPDATE SET file_sha256=excluded.file_sha256,
          approval=excluded.approval,tolerance=excluded.tolerance,
          approved_at=excluded.approved_at,original=excluded.original
    """, (tenant, raw_hash, approval, str(tolerance), int(time()), raw))


def fit_reply(db, tenant, selection, measurement):
    if selection.startswith("ref:"):
        reference = selection[4:]
        row = db.execute("SELECT fit FROM approved_fit_sizes WHERE tenant=? AND reference=? LIMIT 1",
                         (tenant, reference)).fetchone()
        if not row:
            return "El equipo puede ayudarte a revisar la tabla de medidas de esa referencia."
        category = row["fit"]
    else:
        category, reference = selection, ""
    rows = db.execute("""
        SELECT size,width,reference FROM approved_fit_sizes
        WHERE tenant=? AND fit=? AND reference IN ('',?) ORDER BY reference
    """, (tenant, category, reference)).fetchall()
    if not rows:
        return None
    if measurement is None:
        return "Decime el ancho de una prenda similar, en plano de axila a axila, en cm o mm."
    unit = measurement[2] or "cm"
    width = number(measurement[1]) / (10 if unit == "mm" else 1)
    tolerance = Decimal(db.execute("SELECT tolerance FROM approved_fit_source WHERE tenant=?",
                                   (tenant,)).fetchone()[0])
    widths = {row["size"]: Decimal(row["width"]) for row in rows}
    matches = sorted((abs(width-measured), size) for size, measured in widths.items()
                     if abs(width-measured) <= tolerance)
    if not matches or (len(matches) > 1 and matches[0][0] == matches[1][0]):
        return "Con esa medida no puedo sugerirte una talla con seguridad. El equipo puede ayudarte."
    return f"Según la tabla de prueba aprobada, podrías revisar la talla {matches[0][1].upper()}. El ajuste puede variar."
