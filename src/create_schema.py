from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from dotenv import load_dotenv
from jsonschema import Draft202012Validator
from openai import OpenAI

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MARKDOWN_ROOT = PROJECT_ROOT / "files" / "markdown"
CONTEXTS_ROOT = PROJECT_ROOT / "files" / "contexts"
HISTORY_ROOT = PROJECT_ROOT / "files" / "schema_history"
STATE_PATH = HISTORY_ROOT / "index.json"
SCHEMAS_ROOT = PROJECT_ROOT / "schemas"
INITIAL_SCHEMA_PATH = SCHEMAS_ROOT / "schema_initial.json"
FINAL_SCHEMA_PATH = SCHEMAS_ROOT / "schema_final.json"
PROMPTS_ROOT = PROJECT_ROOT / "prompts"

SCHEMA_RULES_VERSION = "1.0"
PROPERTY_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class SchemaRuleError(ValueError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(path)


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def read_prompt(name: str) -> str:
    path = PROMPTS_ROOT / name
    if not path.exists():
        raise FileNotFoundError(f"No existe el prompt requerido: {path}")
    return path.read_text(encoding="utf-8").strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_paths(paths: Iterable[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths, key=lambda p: str(p).lower()):
        digest.update(path.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def natural_key(value: str) -> list[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value)]


def slugify(value: str) -> str:
    value = value.lower().strip()
    value = re.sub(r"[^a-z0-9áéíóúüñç]+", "_", value, flags=re.IGNORECASE)
    return value.strip("_") or "company"


def normalized_dir_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def find_child_dir(parent: Path, accepted: set[str]) -> Path | None:
    for path in parent.iterdir() if parent.exists() else []:
        if path.is_dir() and normalized_dir_name(path.name) in accepted:
            return path
    return None


def discover_companies(markdown_root: Path = MARKDOWN_ROOT) -> list[Path]:
    if not markdown_root.exists():
        return []
    companies = [
        path
        for path in markdown_root.iterdir()
        if path.is_dir() and any(candidate.is_file() and candidate.suffix.lower() == ".md" for candidate in path.rglob("*"))
    ]
    return sorted(companies, key=lambda p: natural_key(p.name))


def get_company_documents(company_path: Path) -> tuple[list[Path], list[Path]]:
    ccgg_dir = find_child_dir(company_path, {"ccgg"})
    voucher_dir = find_child_dir(company_path, {"voucher", "vouchers", "condicionesparticulares"})
    ccgg_files = sorted(ccgg_dir.rglob("*.md"), key=lambda p: str(p).lower()) if ccgg_dir else []
    voucher_files = sorted(voucher_dir.rglob("*.md"), key=lambda p: str(p).lower()) if voucher_dir else []
    return ccgg_files, voucher_files


def estimate_tokens(text: str) -> int:
    chars_per_token = float(os.getenv("CHARS_PER_TOKEN_ESTIMATE", "3.0"))
    return math.ceil(len(text) / max(chars_per_token, 1.0))


def chars_for_token_budget(env_name: str, default_tokens: int) -> int:
    tokens = int(os.getenv(env_name, str(default_tokens)))
    model_context = int(os.getenv("OPENAI_MODEL_CONTEXT_TOKENS", "1050000"))
    safe_tokens = min(tokens, int(model_context * 0.75))
    chars_per_token = float(os.getenv("CHARS_PER_TOKEN_ESTIMATE", "3.0"))
    return int(safe_tokens * max(chars_per_token, 1.0))


def smart_truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    candidate = text[:max_chars]
    paragraph_break = candidate.rfind("\n\n")
    if paragraph_break > max_chars * 0.75:
        candidate = candidate[:paragraph_break]
    return candidate.rstrip() + "\n\n[CONTEXTO RECORTADO POR PRESUPUESTO DE TOKENS]\n"


def split_large_piece(piece: str, max_chars: int) -> list[str]:
    if len(piece) <= max_chars:
        return [piece]
    paragraphs = re.split(r"(?<=\n\n)", piece)
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(paragraph), max_chars):
                chunks.append(paragraph[start : start + max_chars])
            continue
        if current and len(current) + len(paragraph) > max_chars:
            chunks.append(current)
            current = paragraph
        else:
            current += paragraph
    if current:
        chunks.append(current)
    return chunks


def chunk_markdown(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    sections = re.split(r"(?=^#{1,3}\s+)", text, flags=re.MULTILINE)
    pieces: list[str] = []
    for section in sections:
        if not section:
            continue
        pieces.extend(split_large_piece(section, max_chars))

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) > max_chars:
            chunks.append(current)
            current = piece
        else:
            current += piece
    if current:
        chunks.append(current)
    return chunks


def ensure_complete_response(response: Any) -> str:
    status = getattr(response, "status", None)
    if status == "incomplete":
        details = getattr(response, "incomplete_details", None)
        reason = getattr(details, "reason", "unknown") if details else "unknown"
        raise RuntimeError(f"Respuesta incompleta de OpenAI: {reason}")
    output_text = getattr(response, "output_text", "")
    if not output_text:
        raise RuntimeError("OpenAI no devolvió contenido de texto.")
    return output_text


def call_openai_text(
    client: OpenAI,
    model: str,
    instructions: str,
    input_text: str,
    reasoning_effort: str,
    max_output_tokens: int,
) -> str:
    max_retries = int(os.getenv("MAX_RETRIES", "2"))
    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            response = client.responses.create(
                model=model,
                reasoning={"effort": reasoning_effort},
                instructions=instructions,
                input=input_text,
                max_output_tokens=max_output_tokens,
            )
            return ensure_complete_response(response)
        except Exception as exc:  # noqa: BLE001 - API errors vary by SDK version
            last_error = exc
            if attempt >= max_retries:
                break
            wait_seconds = min(30, 2 ** (attempt + 1))
            print(f"  OpenAI falló ({exc}); reintento en {wait_seconds}s...")
            time.sleep(wait_seconds)
    raise RuntimeError(f"OpenAI falló después de {max_retries + 1} intentos: {last_error}")


def call_openai_json(
    client: OpenAI,
    model: str,
    instructions: str,
    input_text: str,
    reasoning_effort: str,
    max_output_tokens: int,
) -> dict[str, Any]:
    max_retries = int(os.getenv("MAX_RETRIES", "2"))
    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            response = client.responses.create(
                model=model,
                reasoning={"effort": reasoning_effort},
                instructions=instructions,
                input="Devuelve exclusivamente un objeto JSON válido.\n\n" + input_text,
                text={"format": {"type": "json_object"}},
                max_output_tokens=max_output_tokens,
            )
            output_text = ensure_complete_response(response)
            parsed = json.loads(output_text)
            if not isinstance(parsed, dict):
                raise ValueError("La respuesta JSON no es un objeto.")
            return parsed
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt >= max_retries:
                break
            wait_seconds = min(30, 2 ** (attempt + 1))
            print(f"  OpenAI/JSON falló ({exc}); reintento en {wait_seconds}s...")
            time.sleep(wait_seconds)
    raise RuntimeError(f"OpenAI no devolvió JSON válido: {last_error}")


def clean_description(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"\s+", " ", value).strip()
    return cleaned[:600] if cleaned else None


def normalize_schema_node(node: Any, path: str = "$", depth: int = 0) -> dict[str, Any]:
    max_depth = int(os.getenv("MAX_SCHEMA_DEPTH", "6"))
    max_list_items = int(os.getenv("MAX_SCHEMA_LIST_ITEMS", "8"))
    if depth > max_depth:
        raise SchemaRuleError(f"El schema supera la profundidad máxima en {path}.")
    if not isinstance(node, dict):
        raise SchemaRuleError(f"El nodo {path} no es un objeto JSON Schema.")

    forbidden = {"anyOf", "oneOf", "allOf", "$ref", "$defs", "not", "if", "then", "else"}
    used_forbidden = forbidden.intersection(node)
    if used_forbidden:
        raise SchemaRuleError(f"{path} usa construcciones no permitidas: {sorted(used_forbidden)}")

    node_type = node.get("type")
    if node_type is None:
        if "properties" in node:
            node_type = "object"
        elif "items" in node:
            node_type = "array"
    if isinstance(node_type, list):
        raise SchemaRuleError(f"{path} no puede usar tipos union ni null.")
    if node_type not in {"object", "string", "number", "integer", "boolean", "array"}:
        raise SchemaRuleError(f"Tipo no permitido en {path}: {node_type!r}")

    normalized: dict[str, Any] = {"type": node_type}
    description = clean_description(node.get("description"))
    if description:
        normalized["description"] = description

    if node_type == "object":
        properties = node.get("properties")
        if not isinstance(properties, dict) or not properties:
            raise SchemaRuleError(f"El objeto {path} debe tener properties no vacío.")
        normalized_properties: dict[str, Any] = {}
        for property_name, property_schema in properties.items():
            if not isinstance(property_name, str) or not PROPERTY_NAME_RE.match(property_name):
                raise SchemaRuleError(
                    f"La propiedad {path}.{property_name} debe estar en inglés y snake_case."
                )
            normalized_properties[property_name] = normalize_schema_node(
                property_schema,
                path=f"{path}.{property_name}",
                depth=depth + 1,
            )
        normalized["properties"] = normalized_properties
        normalized["required"] = list(normalized_properties.keys())
        normalized["additionalProperties"] = False
        return normalized

    if node_type == "array":
        items = node.get("items", {"type": "string"})
        item_type = items.get("type") if isinstance(items, dict) else None
        if item_type != "string":
            raise SchemaRuleError(f"{path} debe ser una lista de strings; no se permiten listas de objetos.")
        normalized["items"] = normalize_schema_node(items, path=f"{path}[]", depth=depth + 1)
        normalized["minItems"] = 1
        requested_max = node.get("maxItems", max_list_items)
        try:
            requested_max = int(requested_max)
        except (TypeError, ValueError):
            requested_max = max_list_items
        normalized["maxItems"] = max(1, min(requested_max, max_list_items))
        normalized["default"] = [""]
        return normalized

    if node_type == "string":
        # Enum/pattern/format constraints are intentionally omitted. Values such as
        # currencies, territories and labels can grow when a new company is added,
        # and the required empty-string default must always remain valid.
        normalized["default"] = ""
        return normalized

    if node_type in {"number", "integer"}:
        # Insurance amounts, ages and durations are non-negative. We intentionally
        # avoid observed maxima so a later company can introduce a larger value.
        normalized["minimum"] = 0
        normalized["default"] = 0
        return normalized

    normalized["default"] = False
    return normalized


def count_properties(schema: dict[str, Any]) -> int:
    if schema.get("type") != "object":
        return 0
    properties = schema.get("properties", {})
    return len(properties) + sum(
        count_properties(child) for child in properties.values() if isinstance(child, dict)
    )


def normalize_schema(raw_schema: Any) -> dict[str, Any]:
    normalized = normalize_schema_node(raw_schema)
    if normalized.get("type") != "object":
        raise SchemaRuleError("La raíz del schema debe ser type=object.")
    max_fields = int(os.getenv("MAX_SCHEMA_FIELDS", "450"))
    total_fields = count_properties(normalized)
    if total_fields > max_fields:
        raise SchemaRuleError(f"El schema tiene {total_fields} campos; el máximo configurado es {max_fields}.")
    Draft202012Validator.check_schema(normalized)
    return normalized


def merge_additive(old: dict[str, Any], proposed: dict[str, Any], path: str = "$") -> tuple[dict[str, Any], list[str]]:
    rejected: list[str] = []
    old_type = old.get("type")
    new_type = proposed.get("type")
    if old_type != new_type:
        return copy.deepcopy(old), [f"{path}: se rechazó cambio de tipo {old_type} -> {new_type}"]

    if old_type != "object":
        merged = copy.deepcopy(old)
        if isinstance(old.get("enum"), list) or isinstance(proposed.get("enum"), list):
            combined = list(dict.fromkeys((old.get("enum") or []) + (proposed.get("enum") or [])))
            if combined:
                merged["enum"] = combined
        return merged, rejected

    merged = copy.deepcopy(old)
    merged_properties = merged.setdefault("properties", {})
    proposed_properties = proposed.get("properties", {})
    for name, new_child in proposed_properties.items():
        child_path = f"{path}.{name}"
        if name not in merged_properties:
            merged_properties[name] = copy.deepcopy(new_child)
            continue
        merged_child, child_rejected = merge_additive(merged_properties[name], new_child, child_path)
        merged_properties[name] = merged_child
        rejected.extend(child_rejected)

    merged["required"] = list(merged_properties.keys())
    merged["additionalProperties"] = False
    return merged, rejected


def added_field_paths(old: dict[str, Any] | None, new: dict[str, Any], path: str = "") -> list[str]:
    if old is None:
        return sorted(new.get("properties", {}).keys())
    if old.get("type") != "object" or new.get("type") != "object":
        return []
    additions: list[str] = []
    old_props = old.get("properties", {})
    new_props = new.get("properties", {})
    for name, new_child in new_props.items():
        current_path = f"{path}.{name}" if path else name
        if name not in old_props:
            additions.append(current_path)
        else:
            additions.extend(added_field_paths(old_props[name], new_child, current_path))
    return additions


def schema_for_openai(schema: dict[str, Any]) -> dict[str, Any]:
    """Remove annotation keywords unsupported by strict Structured Outputs."""
    allowed = {
        "type",
        "description",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "pattern",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
    }

    def clean(node: Any) -> Any:
        if isinstance(node, list):
            return [clean(item) for item in node]
        if not isinstance(node, dict):
            return node
        cleaned: dict[str, Any] = {}
        for key, value in node.items():
            if key not in allowed:
                continue
            if key == "properties" and isinstance(value, dict):
                cleaned[key] = {name: clean(child) for name, child in value.items()}
            else:
                cleaned[key] = clean(value)
        return cleaned

    return clean(schema)


def consolidate_context(
    client: OpenAI,
    model: str,
    reasoning_effort: str,
    text: str,
    max_input_chars: int,
    target_chars: int,
    force: bool = False,
) -> str:
    consolidate_prompt = read_prompt("consolidate_ccgg.md")
    max_output_tokens = int(os.getenv("MAX_OUTPUT_TOKENS_CCGG", "24000"))
    if len(text) <= target_chars and not force:
        return text.strip() + "\n"

    chunks = chunk_markdown(text, max_input_chars)
    consolidated_parts: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        input_text = (
            f"BLOQUE {index}/{len(chunks)} DE CONTENIDO YA FILTRADO:\n\n{chunk}\n\n"
            "Devuelve únicamente Markdown consolidado."
        )
        consolidated_parts.append(
            call_openai_text(
                client=client,
                model=model,
                instructions=consolidate_prompt,
                input_text=input_text,
                reasoning_effort=reasoning_effort,
                max_output_tokens=max_output_tokens,
            )
        )

    combined = "\n\n".join(consolidated_parts)
    if len(combined) > target_chars:
        combined = smart_truncate(combined, target_chars)
    return combined.strip() + "\n"


def build_ccgg_context(
    client: OpenAI,
    company_path: Path,
    ccgg_files: list[Path],
    model: str,
    reasoning_effort: str,
    force: bool,
) -> Path:
    CONTEXTS_ROOT.mkdir(parents=True, exist_ok=True)
    slug = slugify(company_path.name)
    context_path = CONTEXTS_ROOT / f"{slug}_ccgg_context.md"
    meta_path = CONTEXTS_ROOT / f"{slug}_ccgg_context.meta.json"
    clean_prompt = read_prompt("clean_ccgg.md")
    consolidate_prompt = read_prompt("consolidate_ccgg.md")
    source_hash = hash_paths(ccgg_files) if ccgg_files else sha256_text("")
    prompt_hash = sha256_text(clean_prompt)
    context_config_hash = sha256_text(
        json.dumps(
            {
                "clean_prompt": clean_prompt,
                "consolidate_prompt": consolidate_prompt,
                "model": model,
                "reasoning_effort": reasoning_effort,
                "max_ccgg_input_tokens": int(os.getenv("MAX_CCGG_INPUT_TOKENS", "250000")),
                "target_context_chars": int(os.getenv("TARGET_CCGG_CONTEXT_CHARS", "180000")),
                "max_output_tokens": int(os.getenv("MAX_OUTPUT_TOKENS_CCGG", "24000")),
                "rules_version": SCHEMA_RULES_VERSION,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    meta = load_json(meta_path, {})

    if (
        not force
        and context_path.exists()
        and meta.get("source_hash") == source_hash
        and meta.get("config_hash") == context_config_hash
    ):
        return context_path

    if not ccgg_files:
        atomic_write_text(context_path, "")
        atomic_write_json(
            meta_path,
            {
                "company": company_path.name,
                "source_hash": source_hash,
                "prompt_hash": prompt_hash,
                "config_hash": context_config_hash,
                "model": model,
                "reasoning_effort": reasoning_effort,
                "rules_version": SCHEMA_RULES_VERSION,
                "updated_at": utc_now(),
                "note": "No se encontraron archivos CCGG.",
            },
        )
        return context_path

    combined_parts: list[str] = []
    for path in ccgg_files:
        relative_name = path.relative_to(company_path).as_posix()
        combined_parts.append(f"# Documento: {relative_name}\n\n{path.read_text(encoding='utf-8')}")
    combined = "\n\n---\n\n".join(combined_parts)

    max_input_chars = chars_for_token_budget("MAX_CCGG_INPUT_TOKENS", 250000)
    target_chars = int(os.getenv("TARGET_CCGG_CONTEXT_CHARS", "180000"))
    max_output_tokens = int(os.getenv("MAX_OUTPUT_TOKENS_CCGG", "24000"))
    chunks = chunk_markdown(combined, max_input_chars)
    filtered_parts: list[str] = []

    print(f"[CCGG] Limpiando contexto de {company_path.name} en {len(chunks)} bloque(s)...")
    for index, chunk in enumerate(chunks, start=1):
        input_text = (
            f"COMPAÑÍA: {company_path.name}\n"
            f"BLOQUE CCGG: {index}/{len(chunks)}\n"
            f"TOKENS ESTIMADOS DEL BLOQUE: {estimate_tokens(chunk)}\n\n"
            f"{chunk}\n\n"
            "Devuelve únicamente el Markdown filtrado."
        )
        filtered_parts.append(
            call_openai_text(
                client=client,
                model=model,
                instructions=clean_prompt,
                input_text=input_text,
                reasoning_effort=reasoning_effort,
                max_output_tokens=max_output_tokens,
            )
        )

    filtered = "\n\n".join(filtered_parts)
    filtered = consolidate_context(
        client=client,
        model=model,
        reasoning_effort=reasoning_effort,
        text=filtered,
        max_input_chars=max_input_chars,
        target_chars=target_chars,
        force=len(filtered_parts) > 1,
    )
    atomic_write_text(context_path, filtered)
    atomic_write_json(
        meta_path,
        {
            "company": company_path.name,
            "source_hash": source_hash,
            "prompt_hash": prompt_hash,
            "config_hash": context_config_hash,
            "model": model,
            "reasoning_effort": reasoning_effort,
            "rules_version": SCHEMA_RULES_VERSION,
            "source_files": [path.relative_to(PROJECT_ROOT).as_posix() for path in ccgg_files],
            "source_characters": len(combined),
            "context_characters": len(filtered),
            "updated_at": utc_now(),
        },
    )
    return context_path


def voucher_blocks(voucher_files: list[Path]) -> list[tuple[Path, str]]:
    blocks: list[tuple[Path, str]] = []
    for path in voucher_files:
        text = path.read_text(encoding="utf-8")
        block = f"# Voucher completo: {path.name}\n\n{text}\n"
        blocks.append((path, block))
    return blocks


def batch_complete_vouchers(blocks: list[tuple[Path, str]], max_chars: int) -> list[list[tuple[Path, str]]]:
    if not blocks:
        return [[]]
    batches: list[list[tuple[Path, str]]] = []
    current: list[tuple[Path, str]] = []
    current_size = 0
    for item in blocks:
        item_size = len(item[1])
        if current and current_size + item_size > max_chars:
            batches.append(current)
            current = [item]
            current_size = item_size
        else:
            current.append(item)
            current_size += item_size
    if current:
        batches.append(current)
    return batches


def request_schema_proposal(
    client: OpenAI,
    model: str,
    reasoning_effort: str,
    system_prompt: str,
    user_input: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    max_schema_attempts = int(os.getenv("MAX_SCHEMA_REPAIR_ATTEMPTS", "2")) + 1
    max_output_tokens = int(os.getenv("MAX_OUTPUT_TOKENS_SCHEMA", "40000"))
    correction = ""
    last_error: Exception | None = None

    for attempt in range(max_schema_attempts):
        response = call_openai_json(
            client=client,
            model=model,
            instructions=system_prompt,
            input_text=user_input + correction,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
        )
        raw_schema = response.get("schema", response)
        changes = response.get("changes", {})
        if not isinstance(changes, dict):
            changes = {"model_changes": changes}
        try:
            normalized = normalize_schema(raw_schema)
            return normalized, changes, response
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt + 1 >= max_schema_attempts:
                break
            correction = (
                "\n\nCORRECCIÓN OBLIGATORIA: el JSON anterior produjo este error de schema:\n"
                f"{exc}\n"
                "Genera nuevamente el objeto JSON completo cumpliendo todas las reglas."
            )
            print(f"  Schema inválido ({exc}); solicitando corrección...")
    raise SchemaRuleError(f"No fue posible obtener un schema válido: {last_error}")


def clear_schema_iterations(last_iteration_to_keep: int = 0) -> None:
    HISTORY_ROOT.mkdir(parents=True, exist_ok=True)
    for path in HISTORY_ROOT.glob("iteration_*"):
        match = re.match(r"iteration_(\d+)_", path.name)
        number = int(match.group(1)) if match else 0
        if number > last_iteration_to_keep:
            shutil.rmtree(path)


def prompt_configuration_hash(model: str) -> str:
    schema_settings = json.dumps(
        {
            "model": model,
            "reasoning_effort": os.getenv("OPENAI_SCHEMA_REASONING", "high"),
            "max_schema_fields": int(os.getenv("MAX_SCHEMA_FIELDS", "450")),
            "max_schema_depth": int(os.getenv("MAX_SCHEMA_DEPTH", "6")),
            "max_schema_list_items": int(os.getenv("MAX_SCHEMA_LIST_ITEMS", "8")),
            "max_schema_input_tokens": int(os.getenv("MAX_SCHEMA_INPUT_TOKENS", "300000")),
            "max_output_tokens_schema": int(os.getenv("MAX_OUTPUT_TOKENS_SCHEMA", "40000")),
            "rules_version": SCHEMA_RULES_VERSION,
        },
        sort_keys=True,
    )
    content = "\n\n".join(
        [
            read_prompt("clean_ccgg.md"),
            read_prompt("consolidate_ccgg.md"),
            read_prompt("schema_initial.md"),
            read_prompt("schema_expand.md"),
            schema_settings,
        ]
    )
    return sha256_text(content)


def company_schema_fingerprint(context_path: Path, voucher_files: list[Path]) -> str:
    digest = hashlib.sha256()
    digest.update(context_path.read_bytes())
    for path in sorted(voucher_files, key=lambda p: str(p).lower()):
        digest.update(path.as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def run_schema_build(force: bool = False) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env")
    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("Falta OPENAI_API_KEY en el archivo .env.")

    model = os.getenv("OPENAI_SCHEMA_MODEL", "gpt-5.6-terra")
    reasoning_effort = os.getenv("OPENAI_SCHEMA_REASONING", "high")
    companies = discover_companies()
    if not companies:
        raise FileNotFoundError(
            f"No hay compañías convertidas en {MARKDOWN_ROOT}. Ejecuta primero convert_pdf_to_md.py."
        )

    SCHEMAS_ROOT.mkdir(parents=True, exist_ok=True)
    HISTORY_ROOT.mkdir(parents=True, exist_ok=True)
    CONTEXTS_ROOT.mkdir(parents=True, exist_ok=True)
    client = OpenAI()

    company_data: list[dict[str, Any]] = []
    for company in companies:
        ccgg_files, vouchers = get_company_documents(company)
        if not vouchers:
            raise FileNotFoundError(
                f"La compañía {company.name} no tiene vouchers Markdown. "
                "Verifica su carpeta Vouchers/ y la conversión de Marker."
            )
        context_path = build_ccgg_context(
            client=client,
            company_path=company,
            ccgg_files=ccgg_files,
            model=model,
            reasoning_effort=reasoning_effort,
            force=force,
        )
        company_data.append(
            {
                "path": company,
                "ccgg": ccgg_files,
                "vouchers": vouchers,
                "context_path": context_path,
                "fingerprint": company_schema_fingerprint(context_path, vouchers),
            }
        )

    config_hash = prompt_configuration_hash(model)
    old_state = load_json(STATE_PATH, {})
    old_companies = old_state.get("companies", []) if isinstance(old_state, dict) else []
    current_records = [
        {"name": item["path"].name, "fingerprint": item["fingerprint"]} for item in company_data
    ]

    rebuild = force or not FINAL_SCHEMA_PATH.exists() or not isinstance(old_state, dict)
    if old_state.get("config_hash") != config_hash:
        rebuild = True

    prefix = 0
    if not rebuild:
        for old, current in zip(old_companies, current_records):
            if old.get("name") == current["name"] and old.get("fingerprint") == current["fingerprint"]:
                prefix += 1
            else:
                break
        if prefix != len(old_companies):
            rebuild = True

    if rebuild:
        print("[SCHEMA] Reconstrucción completa del historial.")
        clear_schema_iterations(0)
        STATE_PATH.unlink(missing_ok=True)
        INITIAL_SCHEMA_PATH.unlink(missing_ok=True)
        FINAL_SCHEMA_PATH.unlink(missing_ok=True)
        current_schema: dict[str, Any] | None = None
        start_company = 0
        last_iteration = 0
        processed_records: list[dict[str, str]] = []
    else:
        start_company = len(old_companies)
        current_schema = load_json(FINAL_SCHEMA_PATH, None)
        if not isinstance(current_schema, dict):
            raise RuntimeError("schema_final.json no es válido; usa --force para reconstruir.")
        current_schema = normalize_schema(current_schema)
        last_iteration = int(old_state.get("last_iteration", 0))
        processed_records = list(old_companies)
        clear_schema_iterations(last_iteration)
        if start_company >= len(company_data):
            print("[SCHEMA] No hay compañías nuevas ni documentos modificados.")
            return {
                "companies": len(company_data),
                "processed_companies": 0,
                "schema_fields": count_properties(current_schema),
                "mode": "no_changes",
            }
        print(f"[SCHEMA] Continuando desde la compañía {start_company + 1}.")

    initial_prompt = read_prompt("schema_initial.md")
    expand_prompt = read_prompt("schema_expand.md")
    max_request_chars = chars_for_token_budget("MAX_SCHEMA_INPUT_TOKENS", 300000)
    processed_now = 0

    for company_index in range(start_company, len(company_data)):
        item = company_data[company_index]
        company: Path = item["path"]
        context = item["context_path"].read_text(encoding="utf-8")
        voucher_items = voucher_blocks(item["vouchers"])

        schema_size = len(json.dumps(current_schema, ensure_ascii=False)) if current_schema else 0
        fixed_size = len(context) + schema_size + 30000
        if fixed_size > max_request_chars:
            context_budget = max(50000, max_request_chars - schema_size - 50000)
            context = smart_truncate(context, context_budget)
            fixed_size = len(context) + schema_size + 30000
        voucher_budget = max(50000, max_request_chars - fixed_size)
        batches = batch_complete_vouchers(voucher_items, voucher_budget)

        print(
            f"[SCHEMA] {company.name}: {len(item['vouchers'])} voucher(s), "
            f"{len(batches)} lote(s), contexto CCGG {estimate_tokens(context)} tokens estimados."
        )

        for batch_index, batch in enumerate(batches, start=1):
            vouchers_text = "\n\n---\n\n".join(block for _, block in batch)
            if current_schema is None:
                system_prompt = initial_prompt
                user_input = (
                    f"COMPAÑÍA INICIAL: {company.name}\n\n"
                    f"## CONTEXTO CCGG FILTRADO\n{context}\n\n"
                    f"## VOUCHERS COMPLETOS DEL LOTE {batch_index}/{len(batches)}\n{vouchers_text}\n"
                )
            else:
                system_prompt = expand_prompt
                current_schema_json = json.dumps(current_schema, ensure_ascii=False, indent=2)
                user_input = (
                    f"COMPAÑÍA ANALIZADA: {company.name}\n\n"
                    f"## SCHEMA VIGENTE\n{current_schema_json}\n\n"
                    f"## CONTEXTO CCGG FILTRADO\n{context}\n\n"
                    f"## VOUCHERS COMPLETOS DEL LOTE {batch_index}/{len(batches)}\n{vouchers_text}\n"
                )

            if estimate_tokens(user_input) > int(os.getenv("MAX_SCHEMA_INPUT_TOKENS", "300000")):
                print("  Aviso: la estimación supera el presupuesto configurado; los vouchers no se recortarán.")

            old_schema = copy.deepcopy(current_schema)
            proposed_schema, model_changes, raw_response = request_schema_proposal(
                client=client,
                model=model,
                reasoning_effort=reasoning_effort,
                system_prompt=system_prompt,
                user_input=user_input,
            )

            rejected_changes: list[str] = []
            if current_schema is None:
                current_schema = proposed_schema
            else:
                current_schema, rejected_changes = merge_additive(current_schema, proposed_schema)
                current_schema = normalize_schema(current_schema)

            accepted_fields = added_field_paths(old_schema, current_schema)
            last_iteration += 1
            iteration_dir = HISTORY_ROOT / (
                f"iteration_{last_iteration:03d}_{slugify(company.name)}_batch_{batch_index:02d}"
            )
            iteration_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                iteration_dir / "prompt.txt",
                "=== SYSTEM PROMPT ===\n"
                + system_prompt
                + "\n\n=== USER INPUT ===\n"
                + user_input,
            )
            atomic_write_json(iteration_dir / "raw_response.json", raw_response)
            atomic_write_json(iteration_dir / "schema.json", current_schema)
            atomic_write_json(
                iteration_dir / "changes.json",
                {
                    "company": company.name,
                    "batch": batch_index,
                    "model_changes": model_changes,
                    "accepted_added_fields": accepted_fields or [""],
                    "rejected_breaking_changes": rejected_changes or [""],
                    "schema_field_count": count_properties(current_schema),
                    "created_at": utc_now(),
                },
            )
            print(
                f"  Iteración {last_iteration:03d}: {len(accepted_fields)} campo(s) nuevo(s), "
                f"{len(rejected_changes)} cambio(s) incompatible(s) rechazado(s)."
            )

        if company_index == 0:
            atomic_write_json(INITIAL_SCHEMA_PATH, current_schema)
        atomic_write_json(FINAL_SCHEMA_PATH, current_schema)
        processed_records.append(current_records[company_index])
        atomic_write_json(
            STATE_PATH,
            {
                "version": 1,
                "rules_version": SCHEMA_RULES_VERSION,
                "model": model,
                "config_hash": config_hash,
                "companies": processed_records,
                "last_iteration": last_iteration,
                "schema_hash": sha256_text(json.dumps(current_schema, ensure_ascii=False, sort_keys=True)),
                "updated_at": utc_now(),
            },
        )
        processed_now += 1

    if current_schema is None:
        raise RuntimeError("No se pudo generar ningún schema.")
    # Verify that the strict API version can be generated before extraction.
    strict_schema = schema_for_openai(current_schema)
    if strict_schema.get("type") != "object":
        raise RuntimeError("El schema final no es compatible con Structured Outputs.")

    summary = {
        "companies": len(company_data),
        "processed_companies": processed_now,
        "schema_fields": count_properties(current_schema),
        "iterations": last_iteration,
        "model": model,
        "mode": "rebuild" if rebuild else "incremental",
    }
    print(
        f"Schema final listo: {summary['schema_fields']} campos, "
        f"{summary['companies']} compañías, {summary['iterations']} iteraciones."
    )
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Crea y expande el JSON Schema compañía por compañía.")
    parser.add_argument("--force", action="store_true", help="Reconstruye contextos e historial desde cero.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_schema_build(force=args.force)


if __name__ == "__main__":
    main()
