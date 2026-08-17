from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT_ROOT = PROJECT_ROOT / "AI_Challenge"
DEFAULT_MARKDOWN_ROOT = PROJECT_ROOT / "files" / "markdown"
DEFAULT_MANIFEST_PATH = PROJECT_ROOT / "files" / "manifest.json"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(path)


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalized_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def classify_document(pdf_path: Path, company_path: Path) -> str | None:
    parent_names = [normalized_name(part) for part in pdf_path.relative_to(company_path).parts[:-1]]
    if "ccgg" in parent_names:
        return "CCGG"
    if any(name in {"voucher", "vouchers", "condicionesparticulares"} for name in parent_names):
        return "Vouchers"
    return None


def discover_pdfs(input_root: Path) -> list[tuple[Path, Path, str]]:
    discovered: list[tuple[Path, Path, str]] = []
    if not input_root.exists():
        return discovered

    for company_path in sorted(
        (path for path in input_root.iterdir() if path.is_dir()),
        key=lambda p: p.name.lower(),
    ):
        pdf_candidates = (
            path for path in company_path.rglob("*") if path.is_file() and path.suffix.lower() == ".pdf"
        )
        for pdf_path in sorted(pdf_candidates, key=lambda p: str(p).lower()):
            document_type = classify_document(pdf_path, company_path)
            if document_type:
                discovered.append((company_path, pdf_path, document_type))
    return discovered


def remove_table_of_contents(markdown: str) -> str:
    """Elimina un índice claramente identificado usando reglas conservadoras."""
    lines = markdown.splitlines()
    output: list[str] = []
    index_heading = re.compile(
        r"^\s*(?:#{1,4}\s*)?(?:índice|indice|contenido|tabla de contenidos|sumario|sumário|contents)\s*$",
        re.IGNORECASE,
    )
    heading = re.compile(r"^\s*#{1,4}\s+\S")
    toc_line = re.compile(r"^.{1,180}(?:\.{2,}|\s{3,})\s*\d+\s*$")

    i = 0
    while i < len(lines):
        if not index_heading.match(lines[i]):
            output.append(lines[i])
            i += 1
            continue

        start = i
        i += 1
        removed = 0
        while i < len(lines) and removed < 250:
            line = lines[i]
            if heading.match(line) and not index_heading.match(line) and removed >= 3:
                break
            if line.strip() == "" or toc_line.match(line) or line.strip().startswith("["):
                i += 1
                removed += 1
                continue
            if removed < 3:
                output.extend(lines[start:i])
            break
        else:
            continue

    return "\n".join(output)


def clean_markdown(markdown: str) -> str:
    markdown = markdown.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    markdown = remove_table_of_contents(markdown)

    cleaned_lines: list[str] = []
    standalone_page = re.compile(
        r"^\s*(?:p(?:á|a)g(?:ina)?\.?\s*)?(?:[-–—]\s*)?\d+(?:\s*(?:de|/|of)\s*\d+)?(?:\s*[-–—])?\s*$",
        re.IGNORECASE,
    )
    image_line = re.compile(r"^\s*!\[[^\]]*\]\([^)]*\)\s*$")

    for line in markdown.splitlines():
        if standalone_page.match(line):
            continue
        if image_line.match(line):
            continue
        cleaned_lines.append(line.rstrip())

    cleaned = "\n".join(cleaned_lines)
    cleaned = re.sub(r"\n{4,}", "\n\n\n", cleaned)
    return cleaned.strip() + "\n"


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def build_marker_converter():
    """Carga Marker una sola vez y devuelve un PdfConverter reutilizable."""
    try:
        from marker.config.parser import ConfigParser
        from marker.converters.pdf import PdfConverter
        from marker.models import create_model_dict
    except ImportError as exc:
        raise RuntimeError(
            "Marker local no está instalado. Ejecuta: pip install marker-pdf"
        ) from exc

    config = {
        "output_format": "markdown",
        "force_ocr": False,
        "disable_ocr": True,
    }
    config_parser = ConfigParser(config)

    print("Cargando modelos de Marker local...")
    return PdfConverter(
        config=config_parser.generate_config_dict(),
        artifact_dict=create_model_dict(),
        processor_list=config_parser.get_processors(),
        renderer=config_parser.get_renderer(),
        llm_service=config_parser.get_llm_service(),
    )


def marker_convert(pdf_path: Path, converter: Any) -> dict[str, Any]:
    """Convierte un PDF localmente con Marker y devuelve Markdown + metadatos básicos."""
    try:
        from marker.output import text_from_rendered
    except ImportError as exc:
        raise RuntimeError(
            "Marker local no está instalado. Ejecuta: pip install marker-pdf"
        ) from exc

    rendered = converter(str(pdf_path))
    text, metadata, _images = text_from_rendered(rendered)

    if not isinstance(text, str) or not text.strip():
        raise RuntimeError(f"Marker no devolvió Markdown para {pdf_path.name}")

    page_count = 0
    if isinstance(metadata, dict):
        for key in ("page_count", "pages"):
            value = metadata.get(key)
            if isinstance(value, int):
                page_count = value
                break
            if isinstance(value, list):
                page_count = len(value)
                break

    return {
        "markdown": text,
        "page_count": page_count,
        "metadata": metadata if isinstance(metadata, dict) else {},
    }


def run_conversion(
    input_root: Path = DEFAULT_INPUT_ROOT,
    markdown_root: Path = DEFAULT_MARKDOWN_ROOT,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    force: bool = False,
) -> dict[str, int]:
    load_dotenv(PROJECT_ROOT / ".env")

    files = discover_pdfs(input_root)
    if not files:
        raise FileNotFoundError(
            f"No se encontraron PDFs bajo {input_root}. Verifica la estructura Compañía/CCGG y Compañía/Vouchers."
        )

    manifest = load_json(manifest_path, {"version": 1, "documents": {}})
    manifest.setdefault("version", 1)
    documents = manifest.setdefault("documents", {})

    active_sources = {pdf_path.relative_to(input_root).as_posix() for _, pdf_path, _ in files}
    stale_removed = 0
    for source in list(documents):
        if source in active_sources:
            continue
        markdown_path = documents[source].get("markdown")
        if markdown_path:
            (PROJECT_ROOT / markdown_path).unlink(missing_ok=True)
        del documents[source]
        stale_removed += 1

    summary = {
        "found": len(files),
        "processed": 0,
        "skipped": 0,
        "failed": 0,
        "stale_removed": stale_removed,
    }

    pending: list[tuple[Path, Path, str, Path, str, str]] = []

    for company_path, pdf_path, document_type in files:
        relative_pdf = pdf_path.relative_to(input_root).as_posix()
        relative_inside_type = pdf_path.relative_to(company_path)
        parts = list(relative_inside_type.parts)
        type_index = next(
            i
            for i, part in enumerate(parts)
            if normalized_name(part) in {"ccgg", "voucher", "vouchers", "condicionesparticulares"}
        )
        tail = Path(*parts[type_index + 1 :]).with_suffix(".md")
        output_path = markdown_root / company_path.name / document_type / tail
        file_hash = sha256_file(pdf_path)
        previous = documents.get(relative_pdf, {})

        if (
            not force
            and previous.get("sha256") == file_hash
            and previous.get("status") == "processed"
            and output_path.exists()
        ):
            print(f"[SKIP] {relative_pdf}")
            summary["skipped"] += 1
            continue

        pending.append((company_path, pdf_path, document_type, output_path, file_hash, relative_pdf))

    if not pending:
        print(
            "Conversión terminada: "
            f"0 procesados, {summary['skipped']} omitidos, 0 fallidos y "
            f"{summary['stale_removed']} obsoletos eliminados."
        )
        return summary

    # Importante: cargar los modelos una sola vez para todos los PDFs.
    converter = build_marker_converter()

    for _company_path, pdf_path, document_type, output_path, file_hash, relative_pdf in pending:
        print(f"[MARKER LOCAL] {relative_pdf}")
        output_path.unlink(missing_ok=True)

        try:
            result = marker_convert(pdf_path, converter)
            markdown = clean_markdown(result["markdown"])
            atomic_write_text(output_path, markdown)

            documents[relative_pdf] = {
                "sha256": file_hash,
                "document_type": document_type,
                "markdown": output_path.relative_to(PROJECT_ROOT).as_posix(),
                "status": "processed",
                "page_count": result.get("page_count", 0),
                "engine": "marker-local",
                "processed_at": utc_now(),
            }
            summary["processed"] += 1

        except Exception as exc:  # noqa: BLE001 - conservar progreso por archivo
            documents[relative_pdf] = {
                "sha256": file_hash,
                "document_type": document_type,
                "markdown": output_path.relative_to(PROJECT_ROOT).as_posix(),
                "status": "failed",
                "engine": "marker-local",
                "error": str(exc),
                "processed_at": utc_now(),
            }
            summary["failed"] += 1
            print(f"[ERROR] {relative_pdf}: {exc}")

        finally:
            manifest["updated_at"] = utc_now()
            atomic_write_json(manifest_path, manifest)

    print(
        "Conversión terminada: "
        f"{summary['processed']} procesados, {summary['skipped']} omitidos, "
        f"{summary['failed']} fallidos y {summary['stale_removed']} obsoletos eliminados."
    )
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convierte PDFs de seguros a Markdown con Marker local.")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT_ROOT, help="Carpeta raíz AI_Challenge.")
    parser.add_argument("--output", type=Path, default=DEFAULT_MARKDOWN_ROOT, help="Carpeta de Markdown.")
    parser.add_argument("--force", action="store_true", help="Reprocesa PDFs aunque no hayan cambiado.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_conversion(input_root=args.input, markdown_root=args.output, force=args.force)


if __name__ == "__main__":
    main()