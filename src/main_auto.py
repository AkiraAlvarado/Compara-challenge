from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from convert_pdf_to_md import DEFAULT_INPUT_ROOT, run_conversion
from create_schema import PROJECT_ROOT, run_schema_build
from generate_json import run_generation
from src.validate_json import run_validation


def ensure_project_directories() -> None:
    for relative in (
        "files",
        "files/markdown",
        "files/contexts",
        "files/schema_history",
        "schemas",
        "products",
    ):
        (PROJECT_ROOT / relative).mkdir(parents=True, exist_ok=True)


def detect_input_companies(input_root: Path) -> list[Path]:
    if not input_root.exists():
        return []
    return sorted((path for path in input_root.iterdir() if path.is_dir()), key=lambda p: p.name.lower())


def validate_required_keys(step: str) -> None:
    if step in {"schema", "extract", "all"} and not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("Falta OPENAI_API_KEY en .env.")


def run_pipeline(step: str, input_root: Path, force: bool) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env")
    ensure_project_directories()
    validate_required_keys(step)

    companies = detect_input_companies(input_root)
    if step in {"prepare", "all"}:
        if not companies:
            raise FileNotFoundError(
                f"No se detectaron compañías en {input_root}. Copia allí las carpetas con CCGG/ y Vouchers/."
            )
        print(f"Compañías detectadas ({len(companies)}): {', '.join(path.name for path in companies)}")

    results: dict[str, Any] = {}
    if step in {"prepare", "all"}:
        print("\n=== FASE 1: PDF -> MARKDOWN CON MARKER ===")
        results["prepare"] = run_conversion(input_root=input_root, force=force)
        if results["prepare"].get("failed", 0) > 0:
            raise RuntimeError("Hay PDFs que Marker no pudo procesar. Revisa files/manifest.json.")

    if step in {"schema", "all"}:
        print("\n=== FASES 2 Y 3: CREACIÓN Y EXPANSIÓN DEL SCHEMA ===")
        results["schema"] = run_schema_build(force=force)

    if step in {"extract", "all"}:
        print("\n=== FASE 4: EXTRACCIÓN DE PRODUCTOS ===")
        results["extract"] = run_generation(force=force)
        if results["extract"].get("failed", 0) > 0:
            print("Aviso: algunos productos fallaron. Revisa files/failed_products.json.")

    if step in {"validate", "all"}:
        print("\n=== FASE 4.1: VALIDACIÓN FINAL ===")
        results["validate"] = run_validation()

    print("\n=== PIPELINE FINALIZADO ===")
    if "validate" in results:
        report = results["validate"]
        print(
            f"Productos válidos: {report['valid_products']}/{report['total_products']} | "
            f"Faltantes: {len([item for item in report['missing_products'] if item])} | "
            f"Inesperados: {len([item for item in report['unexpected_products'] if item])}"
        )
    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Orquestador automático del pipeline de seguros de viaje.")
    parser.add_argument(
        "--step",
        choices=["prepare", "schema", "extract", "validate", "all"],
        default="all",
        help="Fase a ejecutar. Por defecto: all.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT_ROOT,
        help="Carpeta raíz que contiene las compañías.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignora cachés y reconstruye la fase seleccionada.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    try:
        results = run_pipeline(step=args.step, input_root=args.input, force=args.force)
    except Exception as exc:  # noqa: BLE001
        print(f"\nERROR DEL PIPELINE: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    validation = results.get("validate")
    if validation and not validation.get("all_valid", False):
        raise SystemExit(1)


if __name__ == "__main__":
    main()