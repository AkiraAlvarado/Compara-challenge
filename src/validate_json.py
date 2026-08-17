from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from jsonschema import Draft202012Validator

from create_schema import (
    FINAL_SCHEMA_PATH,
    MARKDOWN_ROOT,
    PROJECT_ROOT,
    atomic_write_json,
    find_child_dir,
    load_json,
    normalize_schema,
)

PRODUCTS_ROOT = PROJECT_ROOT / "products"
REPORT_PATH = PROJECT_ROOT / "files" / "validation_report.json"
PRODUCT_MANIFEST_PATH = PROJECT_ROOT / "files" / "product_manifest.json"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def discover_voucher_sources() -> list[tuple[str, Path]]:
    sources: list[tuple[str, Path]] = []
    if not MARKDOWN_ROOT.exists():
        return sources
    for company in sorted((path for path in MARKDOWN_ROOT.iterdir() if path.is_dir()), key=lambda p: p.name.lower()):
        voucher_dir = find_child_dir(company, {"voucher", "vouchers", "condicionesparticulares"})
        if not voucher_dir:
            continue
        for voucher in sorted(voucher_dir.rglob("*.md"), key=lambda p: str(p).lower()):
            sources.append((company.name, voucher))
    return sources


def semantic_checks(value: Any, path: str = "$") -> list[str]:
    errors: list[str] = []
    max_text_length = int(os.getenv("MAX_PRODUCT_TEXT_LENGTH", "800"))
    max_list_items = int(os.getenv("MAX_PRODUCT_LIST_ITEMS", "8"))

    if isinstance(value, dict):
        range_pairs = (
            ("minimum_age", "maximum_age"),
            ("min_age", "max_age"),
            ("minimum_trip_days", "maximum_trip_days"),
            ("min_trip_days", "max_trip_days"),
        )
        for minimum_key, maximum_key in range_pairs:
            minimum = value.get(minimum_key)
            maximum = value.get(maximum_key)
            if (
                isinstance(minimum, (int, float))
                and not isinstance(minimum, bool)
                and isinstance(maximum, (int, float))
                and not isinstance(maximum, bool)
                and maximum > 0
                and minimum > maximum
            ):
                errors.append(
                    f"{path}: {minimum_key} ({minimum}) no puede superar {maximum_key} ({maximum})."
                )

        included = value.get("included")
        limit_value = value.get("limit")
        if (
            included is False
            and isinstance(limit_value, (int, float))
            and not isinstance(limit_value, bool)
            and limit_value > 0
        ):
            errors.append(f"{path}: included=false es inconsistente con limit={limit_value}.")

        for key, child in value.items():
            errors.extend(semantic_checks(child, f"{path}.{key}"))
    elif isinstance(value, list):
        if len(value) > max_list_items:
            errors.append(f"{path}: lista con {len(value)} elementos; máximo {max_list_items}.")
        for index, child in enumerate(value):
            errors.extend(semantic_checks(child, f"{path}[{index}]"))
    elif isinstance(value, str):
        if len(value) > max_text_length:
            errors.append(f"{path}: texto de {len(value)} caracteres; máximo {max_text_length}.")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < 0:
            errors.append(f"{path}: valor negativo no permitido ({value}).")
    return errors


def expected_voucher_sources() -> set[str]:
    return {voucher.relative_to(PROJECT_ROOT).as_posix() for _, voucher in discover_voucher_sources()}


def run_validation() -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env")
    if not FINAL_SCHEMA_PATH.exists():
        raise FileNotFoundError("No existe schemas/schema_final.json.")

    schema = normalize_schema(load_json(FINAL_SCHEMA_PATH, {}))
    validator = Draft202012Validator(schema)
    product_files = sorted(PRODUCTS_ROOT.rglob("*.json"), key=lambda p: str(p).lower()) if PRODUCTS_ROOT.exists() else []
    max_file_bytes = int(os.getenv("MAX_PRODUCT_JSON_BYTES", "100000"))

    results: list[dict[str, Any]] = []
    valid_count = 0
    invalid_count = 0

    for product_path in product_files:
        relative_path = product_path.relative_to(PROJECT_ROOT).as_posix()
        errors: list[str] = []
        try:
            data = json.loads(product_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            data = None
            errors.append(f"JSON inválido: {exc}")

        if data is not None:
            for error in sorted(validator.iter_errors(data), key=lambda item: list(item.absolute_path)):
                field_path = ".".join(str(part) for part in error.absolute_path) or "$"
                errors.append(f"{field_path}: {error.message}")
            errors.extend(semantic_checks(data))

        file_size = product_path.stat().st_size
        if file_size > max_file_bytes:
            errors.append(f"Archivo de {file_size} bytes; máximo configurado {max_file_bytes}.")

        status = "valid" if not errors else "invalid"
        if status == "valid":
            valid_count += 1
        else:
            invalid_count += 1
        results.append(
            {
                "product": relative_path,
                "status": status,
                "size_bytes": file_size,
                "errors": errors or [""],
            }
        )

    expected_sources = expected_voucher_sources()
    product_manifest = load_json(PRODUCT_MANIFEST_PATH, {"products": {}})
    manifest_products = product_manifest.get("products", {}) if isinstance(product_manifest, dict) else {}
    missing_products: list[str] = []
    expected_output_paths: set[str] = set()
    for source in sorted(expected_sources):
        entry = manifest_products.get(source, {})
        output = entry.get("output")
        if entry.get("status") == "valid" and output:
            expected_output_paths.add(output)
        if entry.get("status") != "valid" or not output or not (PROJECT_ROOT / output).exists():
            missing_products.append(source)

    actual_output_paths = {
        product_path.relative_to(PROJECT_ROOT).as_posix() for product_path in product_files
    }
    unexpected_products = sorted(actual_output_paths - expected_output_paths)

    report = {
        "generated_at": utc_now(),
        "schema": FINAL_SCHEMA_PATH.relative_to(PROJECT_ROOT).as_posix(),
        "total_products": len(product_files),
        "valid_products": valid_count,
        "invalid_products": invalid_count,
        "expected_vouchers": len(expected_sources),
        "missing_products": missing_products or [""],
        "unexpected_products": unexpected_products or [""],
        "all_valid": invalid_count == 0 and not missing_products and not unexpected_products,
        "products": results,
    }
    atomic_write_json(REPORT_PATH, report)

    print(
        f"Validación: {valid_count} válidos, {invalid_count} inválidos, "
        f"{len(missing_products)} faltantes y {len(unexpected_products)} inesperados. "
        f"Reporte: {REPORT_PATH}"
    )
    return report


def parse_args() -> argparse.Namespace:
    return argparse.ArgumentParser(description="Valida products/ contra schema_final.json.").parse_args()


def main() -> None:
    parse_args()
    report = run_validation()
    if not report["all_valid"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
