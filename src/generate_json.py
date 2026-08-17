from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from jsonschema import Draft202012Validator
from openai import OpenAI

from create_schema import (
    FINAL_SCHEMA_PATH,
    MARKDOWN_ROOT,
    PROJECT_ROOT,
    atomic_write_json,
    estimate_tokens,
    find_child_dir,
    load_json,
    normalize_schema,
    schema_for_openai,
    slugify,
    smart_truncate,
)

PRODUCTS_ROOT = PROJECT_ROOT / "products"
CONTEXTS_ROOT = PROJECT_ROOT / "files" / "contexts"
PRODUCT_MANIFEST_PATH = PROJECT_ROOT / "files" / "product_manifest.json"
FAILED_PRODUCTS_PATH = PROJECT_ROOT / "files" / "failed_products.json"
PROMPTS_ROOT = PROJECT_ROOT / "prompts"

_thread_local = threading.local()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(*values: bytes) -> str:
    digest = hashlib.sha256()
    for value in values:
        digest.update(value)
        digest.update(b"\0")
    return digest.hexdigest()


def read_prompt(name: str) -> str:
    path = PROMPTS_ROOT / name
    if not path.exists():
        raise FileNotFoundError(f"No existe el prompt requerido: {path}")
    return path.read_text(encoding="utf-8").strip()


def get_client() -> OpenAI:
    client = getattr(_thread_local, "client", None)
    if client is None:
        client = OpenAI()
        _thread_local.client = client
    return client


def discover_vouchers() -> list[tuple[Path, Path]]:
    results: list[tuple[Path, Path]] = []
    if not MARKDOWN_ROOT.exists():
        return results
    for company in sorted((path for path in MARKDOWN_ROOT.iterdir() if path.is_dir()), key=lambda p: p.name.lower()):
        voucher_dir = find_child_dir(company, {"voucher", "vouchers", "condicionesparticulares"})
        if not voucher_dir:
            continue
        for voucher in sorted(voucher_dir.rglob("*.md"), key=lambda p: str(p).lower()):
            results.append((company, voucher))
    return results


def default_for_schema(schema: dict[str, Any]) -> Any:
    if "default" in schema:
        return json.loads(json.dumps(schema["default"], ensure_ascii=False))
    schema_type = schema.get("type")
    if schema_type == "object":
        return {
            name: default_for_schema(child)
            for name, child in schema.get("properties", {}).items()
        }
    if schema_type == "array":
        return [""]
    if schema_type == "string":
        return ""
    if schema_type in {"integer", "number"}:
        return 0
    if schema_type == "boolean":
        return False
    return None


def fill_defaults(value: Any, schema: dict[str, Any]) -> Any:
    schema_type = schema.get("type")
    if schema_type == "object":
        source = value if isinstance(value, dict) else {}
        return {
            name: fill_defaults(source.get(name, default_for_schema(child)), child)
            for name, child in schema.get("properties", {}).items()
        }

    if schema_type == "array":
        if not isinstance(value, list) or not value:
            return [""]
        item_schema = schema.get("items", {"type": "string"})
        max_items = int(schema.get("maxItems", len(value)))
        completed = [fill_defaults(item, item_schema) for item in value[:max_items]]
        return completed or [""]

    if schema_type == "string":
        return value if isinstance(value, str) else ""

    if schema_type == "integer":
        if isinstance(value, bool):
            return 0
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return 0

    if schema_type == "number":
        if isinstance(value, bool):
            return 0
        return value if isinstance(value, (int, float)) else 0

    if schema_type == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "yes", "si", "sí", "sim", "1"}:
                return True
            if lowered in {"false", "no", "não", "nao", "0", ""}:
                return False
        return False

    return default_for_schema(schema)


def validation_errors(data: Any, schema: dict[str, Any]) -> list[str]:
    validator = Draft202012Validator(schema)
    errors: list[str] = []
    for error in sorted(validator.iter_errors(data), key=lambda item: list(item.absolute_path)):
        path = ".".join(str(part) for part in error.absolute_path) or "$"
        errors.append(f"{path}: {error.message}")
    return errors


def ensure_complete_response(response: Any) -> str:
    status = getattr(response, "status", None)
    if status == "incomplete":
        details = getattr(response, "incomplete_details", None)
        reason = getattr(details, "reason", "unknown") if details else "unknown"
        raise RuntimeError(f"Respuesta incompleta de OpenAI: {reason}")
    output_text = getattr(response, "output_text", "")
    if not output_text:
        raise RuntimeError("OpenAI no devolvió contenido para el producto.")
    return output_text


def openai_structured_request(
    model: str,
    reasoning_effort: str,
    instructions: str,
    input_text: str,
    strict_schema: dict[str, Any],
) -> dict[str, Any]:
    client = get_client()
    max_retries = int(os.getenv("MAX_RETRIES", "2"))
    max_output_tokens = int(os.getenv("MAX_OUTPUT_TOKENS_EXTRACTION", "16000"))
    last_error: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            response = client.responses.create(
                model=model,
                reasoning={"effort": reasoning_effort},
                instructions=instructions,
                input=input_text,
                text={
                    "format": {
                        "type": "json_schema",
                        "name": "travel_insurance_product",
                        "schema": strict_schema,
                        "strict": True,
                    }
                },
                max_output_tokens=max_output_tokens,
            )
            output_text = ensure_complete_response(response)
            parsed = json.loads(output_text)
            if not isinstance(parsed, dict):
                raise ValueError("La respuesta del producto no es un objeto JSON.")
            return parsed
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt >= max_retries:
                break
            wait_seconds = min(30, 2 ** (attempt + 1))
            time.sleep(wait_seconds)
    raise RuntimeError(f"OpenAI falló después de {max_retries + 1} intentos: {last_error}")


def company_context_path(company: Path) -> Path:
    return CONTEXTS_ROOT / f"{slugify(company.name)}_ccgg_context.md"


def build_product_input(company: Path, voucher: Path, max_input_tokens: int) -> tuple[str, str, str]:
    voucher_text = voucher.read_text(encoding="utf-8")
    context_path = company_context_path(company)
    if not context_path.exists():
        raise FileNotFoundError(
            f"Falta el contexto CCGG de {company.name}: {context_path}. Ejecuta create_schema.py."
        )
    context_text = context_path.read_text(encoding="utf-8")

    chars_per_token = float(os.getenv("CHARS_PER_TOKEN_ESTIMATE", "3.0"))
    max_chars = int(max_input_tokens * max(chars_per_token, 1.0))
    fixed_chars = len(voucher_text) + 20000
    context_budget = max(0, max_chars - fixed_chars)
    if len(context_text) > context_budget:
        context_text = smart_truncate(context_text, context_budget) if context_budget > 0 else ""

    input_text = (
        f"COMPAÑÍA: {company.name}\n"
        f"ARCHIVO DEL VOUCHER: {voucher.name}\n\n"
        "## CONTEXTO CCGG FILTRADO\n"
        f"{context_text}\n\n"
        "## VOUCHER COMPLETO (NO RECORTADO)\n"
        f"{voucher_text}\n"
    )
    return input_text, context_text, voucher_text


def process_product(task: dict[str, Any]) -> dict[str, Any]:
    company: Path = task["company"]
    voucher: Path = task["voucher"]
    output_path: Path = task["output_path"]
    schema: dict[str, Any] = task["schema"]
    strict_schema: dict[str, Any] = task["strict_schema"]
    model: str = task["model"]
    reasoning_effort: str = task["reasoning_effort"]
    extraction_prompt: str = task["extraction_prompt"]
    repair_prompt: str = task["repair_prompt"]
    max_input_tokens: int = task["max_input_tokens"]

    input_text, _, _ = build_product_input(company, voucher, max_input_tokens)
    max_repairs = int(os.getenv("MAX_PRODUCT_REPAIR_ATTEMPTS", "1"))
    previous_json: dict[str, Any] | None = None
    previous_errors: list[str] = []

    for repair_index in range(max_repairs + 1):
        if repair_index == 0:
            instructions = extraction_prompt
            request_input = input_text
        else:
            instructions = repair_prompt
            request_input = (
                input_text
                + "\n\n## JSON ANTERIOR INVÁLIDO\n"
                + json.dumps(previous_json, ensure_ascii=False, indent=2)
                + "\n\n## ERRORES DE VALIDACIÓN\n- "
                + "\n- ".join(previous_errors)
            )

        raw_product = openai_structured_request(
            model=model,
            reasoning_effort=reasoning_effort,
            instructions=instructions,
            input_text=request_input,
            strict_schema=strict_schema,
        )
        product = fill_defaults(raw_product, schema)
        errors = validation_errors(product, schema)
        if not errors:
            atomic_write_json(output_path, product)
            return {
                "status": "valid",
                "source": voucher.relative_to(PROJECT_ROOT).as_posix(),
                "output": output_path.relative_to(PROJECT_ROOT).as_posix(),
                "fingerprint": task["fingerprint"],
                "estimated_input_tokens": estimate_tokens(request_input),
                "repairs": repair_index,
                "processed_at": utc_now(),
            }
        previous_json = product
        previous_errors = errors

    return {
        "status": "failed",
        "source": voucher.relative_to(PROJECT_ROOT).as_posix(),
        "output": output_path.relative_to(PROJECT_ROOT).as_posix(),
        "fingerprint": task["fingerprint"],
        "errors": previous_errors,
        "processed_at": utc_now(),
    }


def remove_stale_products(manifest: dict[str, Any], active_sources: set[str]) -> int:
    products = manifest.setdefault("products", {})
    removed = 0
    for source in list(products):
        if source in active_sources:
            continue
        output = products[source].get("output")
        if output:
            (PROJECT_ROOT / output).unlink(missing_ok=True)
        del products[source]
        removed += 1
    return removed


def run_generation(force: bool = False) -> dict[str, int]:
    load_dotenv(PROJECT_ROOT / ".env")
    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("Falta OPENAI_API_KEY en el archivo .env.")
    if not FINAL_SCHEMA_PATH.exists():
        raise FileNotFoundError("No existe schemas/schema_final.json. Ejecuta create_schema.py.")

    schema = normalize_schema(load_json(FINAL_SCHEMA_PATH, {}))
    strict_schema = schema_for_openai(schema)
    Draft202012Validator.check_schema(schema)

    model = os.getenv("OPENAI_EXTRACTION_MODEL", "gpt-5.6-luna")
    reasoning_effort = os.getenv("OPENAI_EXTRACTION_REASONING", "low")
    max_workers = max(1, min(5, int(os.getenv("MAX_WORKERS", "5"))))
    max_input_tokens = int(os.getenv("MAX_PRODUCT_INPUT_TOKENS", "300000"))
    extraction_prompt = read_prompt("extract_product.md")
    repair_prompt = read_prompt("repair_product.md")

    vouchers = discover_vouchers()
    if not vouchers:
        raise FileNotFoundError(f"No se encontraron vouchers Markdown bajo {MARKDOWN_ROOT}.")

    PRODUCTS_ROOT.mkdir(parents=True, exist_ok=True)
    PRODUCT_MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    manifest = load_json(PRODUCT_MANIFEST_PATH, {"version": 1, "products": {}})
    manifest.setdefault("version", 1)
    manifest_products = manifest.setdefault("products", {})

    active_sources = {voucher.relative_to(PROJECT_ROOT).as_posix() for _, voucher in vouchers}
    stale_removed = remove_stale_products(manifest, active_sources)

    schema_bytes = FINAL_SCHEMA_PATH.read_bytes()
    extraction_config = json.dumps(
        {
            "model": model,
            "reasoning_effort": reasoning_effort,
            "max_input_tokens": max_input_tokens,
            "max_output_tokens": int(os.getenv("MAX_OUTPUT_TOKENS_EXTRACTION", "16000")),
            "max_product_repair_attempts": int(os.getenv("MAX_PRODUCT_REPAIR_ATTEMPTS", "1")),
        },
        sort_keys=True,
    )
    prompt_bytes = (extraction_prompt + "\n" + repair_prompt + "\n" + extraction_config).encode("utf-8")
    tasks: list[dict[str, Any]] = []
    summary = {
        "found": len(vouchers),
        "processed": 0,
        "skipped": 0,
        "failed": 0,
        "stale_removed": stale_removed,
    }

    used_outputs: set[Path] = set()
    for company, voucher in vouchers:
        context_path = company_context_path(company)
        if not context_path.exists():
            raise FileNotFoundError(f"No existe {context_path}; ejecuta create_schema.py.")
        source = voucher.relative_to(PROJECT_ROOT).as_posix()
        fingerprint = sha256_bytes(
            voucher.read_bytes(),
            context_path.read_bytes(),
            schema_bytes,
            prompt_bytes,
        )
        company_output = PRODUCTS_ROOT / company.name
        base_name = slugify(voucher.stem)
        output_path = company_output / f"{base_name}.json"
        if output_path in used_outputs:
            suffix = hashlib.sha256(source.encode("utf-8")).hexdigest()[:8]
            output_path = company_output / f"{base_name}_{suffix}.json"
        used_outputs.add(output_path)

        previous = manifest_products.get(source, {})
        previous_output = previous.get("output")
        current_output = output_path.relative_to(PROJECT_ROOT).as_posix()
        if previous_output and previous_output != current_output:
            # A duplicate filename or a folder reorganization can change the
            # deterministic destination. Remove the obsolete JSON so products/
            # never accumulates orphan files.
            (PROJECT_ROOT / previous_output).unlink(missing_ok=True)

        if (
            not force
            and previous.get("fingerprint") == fingerprint
            and previous.get("status") == "valid"
            and output_path.exists()
        ):
            print(f"[SKIP] {source}")
            summary["skipped"] += 1
            continue

        output_path.unlink(missing_ok=True)
        tasks.append(
            {
                "company": company,
                "voucher": voucher,
                "output_path": output_path,
                "schema": schema,
                "strict_schema": strict_schema,
                "model": model,
                "reasoning_effort": reasoning_effort,
                "extraction_prompt": extraction_prompt,
                "repair_prompt": repair_prompt,
                "max_input_tokens": max_input_tokens,
                "fingerprint": fingerprint,
            }
        )

    failures: list[dict[str, Any]] = []
    print(f"[EXTRACCIÓN] {len(tasks)} producto(s) pendientes con {max_workers} hilo(s).")
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_task = {executor.submit(process_product, task): task for task in tasks}
        for future in as_completed(future_to_task):
            task = future_to_task[future]
            source = task["voucher"].relative_to(PROJECT_ROOT).as_posix()
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001
                result = {
                    "status": "failed",
                    "source": source,
                    "output": task["output_path"].relative_to(PROJECT_ROOT).as_posix(),
                    "fingerprint": task["fingerprint"],
                    "errors": [str(exc)],
                    "processed_at": utc_now(),
                }

            manifest_products[source] = result
            if result["status"] == "valid":
                summary["processed"] += 1
                print(f"[OK] {source} -> {result['output']}")
            else:
                summary["failed"] += 1
                failures.append(result)
                print(f"[ERROR] {source}: {'; '.join(result.get('errors', []))}")
            manifest["updated_at"] = utc_now()
            atomic_write_json(PRODUCT_MANIFEST_PATH, manifest)

    atomic_write_json(
        FAILED_PRODUCTS_PATH,
        {
            "generated_at": utc_now(),
            "total_failed": len(failures),
            "failures": failures,
        },
    )
    manifest["updated_at"] = utc_now()
    manifest["model"] = model
    atomic_write_json(PRODUCT_MANIFEST_PATH, manifest)

    print(
        "Extracción terminada: "
        f"{summary['processed']} nuevos, {summary['skipped']} omitidos, {summary['failed']} fallidos."
    )
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Genera un JSON válido por voucher usando OpenAI.")
    parser.add_argument("--force", action="store_true", help="Regenera todos los productos.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_generation(force=args.force)


if __name__ == "__main__":
    main()
