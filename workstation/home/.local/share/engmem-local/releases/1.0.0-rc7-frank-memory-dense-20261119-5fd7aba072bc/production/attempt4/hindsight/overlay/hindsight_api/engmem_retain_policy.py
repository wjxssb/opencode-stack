"""Explicit bounded text retain policy; disabled retains upstream behavior."""
from __future__ import annotations

import ipaddress
import json
import math
import os
from urllib.parse import urlsplit

MODE = "job-gate-v1"
MAX_CHARS = 26000
OUTPUT_TOKENS = 3200


def enabled() -> bool:
    mode = os.environ.get("ENGMEM_RETAIN_BUDGET_MODE", "")
    if mode and mode != MODE:
        raise ValueError("engmem_retain_budget_mode_unknown")
    return mode == MODE


def validate_chunks(chunk_size: int, structured_size: int | None) -> None:
    for value in (chunk_size, structured_size if structured_size is not None else chunk_size):
        if type(value) is not int or not 0 < value <= MAX_CHARS:
            raise ValueError("engmem_retain_character_budget_invalid")


def validate_configuration(provider: str, completion: int, chunk_size: int,
                           retain_provider: str | None = None) -> None:
    validate_chunks(chunk_size, None)
    if provider != "openai" or retain_provider not in (None, "openai") or type(completion) is not int or completion != OUTPUT_TOKENS:
        raise ValueError("engmem_retain_openai_exact_output_budget_required")
    expected = {
        "ENGMEM_REQUIRE_JOBS": "true",
        "HINDSIGHT_API_LLM_PROVIDER": "openai",
        "HINDSIGHT_API_LLM_MAX_RETRIES": "0",
        "HINDSIGHT_API_RETAIN_LLM_MAX_RETRIES": "0",
        "HINDSIGHT_API_WORKER_MAX_RETRIES": "0",
        "HINDSIGHT_API_LLM_MAX_CONCURRENT": "1",
        "HINDSIGHT_API_RETAIN_LLM_MAX_CONCURRENT": "1",
        "HINDSIGHT_API_WORKER_MAX_SLOTS": "1",
        "HINDSIGHT_API_ENABLE_AUTO_CONSOLIDATION": "false",
        "HINDSIGHT_API_RETAIN_MAX_COMPLETION_TOKENS": str(OUTPUT_TOKENS),
    }
    if any(os.environ.get(key) != value for key, value in expected.items()):
        raise ValueError("engmem_retain_controlled_job_policy_required")
    gate = os.environ.get("ENGMEM_JOB_GATE_URL", "")
    endpoint = urlsplit(gate)
    try:
        address = ipaddress.ip_address(endpoint.hostname or "")
        valid = (endpoint.scheme == "http" and address.version == 4 and address.is_private
                 and not address.is_link_local and not address.is_unspecified
                 and not address.is_multicast and not address.is_reserved and endpoint.port is not None
                 and 1024 <= endpoint.port <= 65535 and endpoint.username is None
                 and endpoint.password is None and endpoint.path == ""
                 and not endpoint.query and not endpoint.fragment)
    except ValueError:
        valid = False
    base = gate + "/v1"
    if not valid or os.environ.get("HINDSIGHT_API_LLM_BASE_URL") != base:
        raise ValueError("engmem_retain_private_job_gate_required")
    for key, required in (("HINDSIGHT_API_RETAIN_LLM_PROVIDER", "openai"),
                          ("HINDSIGHT_API_RETAIN_LLM_BASE_URL", base)):
        if key in os.environ and os.environ[key] != required:
            raise ValueError("engmem_retain_role_transport_override_rejected")
    if os.environ.get("ENGMEM_JOB_LEDGER_ROOT") != "/job-state" or os.environ.get("ENGMEM_JOB_LEDGER_PATH") != "/job-state/jobs.db":
        raise ValueError("engmem_retain_bound_job_ledger_required")


def validate_chunk(chunk: str, retries: int, completion: int, has_attachments: bool) -> None:
    if type(chunk) is not str or len(chunk) > MAX_CHARS or not chunk:
        raise ValueError("engmem_retain_actual_chunk_budget_rejected")
    if type(retries) is not int or retries != 0 or type(completion) is not int or completion != OUTPUT_TOKENS or has_attachments:
        raise ValueError("engmem_retain_text_single_attempt_required")


def _field(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("engmem_retain_duplicate_json_key")
        result[key] = value
    return result


def _invalid_constant(value: str):
    raise ValueError("engmem_retain_nonfinite_json_number")


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("engmem_retain_nonfinite_json_number")
    return result


def _declared_fields(value, shape: dict, definitions: dict, depth: int = 0) -> None:
    if depth > 64:
        raise ValueError("engmem_retain_schema_depth_rejected")
    reference = shape.get("$ref")
    if reference:
        if not reference.startswith("#/$defs/") or reference[8:] not in definitions:
            raise ValueError("engmem_retain_external_schema_reference_rejected")
        return _declared_fields(value, definitions[reference[8:]], definitions, depth + 1)
    alternatives = shape.get("anyOf") or shape.get("oneOf")
    if alternatives:
        candidates = [item for item in alternatives if "$ref" in item or
                      (isinstance(value, dict) and item.get("type") == "object") or
                      (isinstance(value, list) and item.get("type") == "array")]
        for candidate in candidates:
            _declared_fields(value, candidate, definitions, depth + 1)
        return
    if isinstance(value, dict):
        properties = shape.get("properties", {})
        if not set(value) <= set(properties):
            raise ValueError("engmem_retain_unrecognized_schema_field")
        for key, child in value.items():
            _declared_fields(child, properties[key], definitions, depth + 1)
    elif isinstance(value, list):
        item = shape.get("items", {})
        for child in value:
            _declared_fields(child, item, definitions, depth + 1)


def validate_response(response, schema) -> dict:
    choices = _field(response, "choices")
    if not isinstance(choices, (list, tuple)) or len(choices) != 1:
        raise ValueError("engmem_retain_single_choice_required")
    choice = choices[0]
    message = _field(choice, "message")
    if _field(choice, "finish_reason") != "stop" or message is None or _field(message, "role") != "assistant":
        raise ValueError("engmem_retain_complete_stop_required")
    content = _field(message, "content")
    if type(content) is not str or not content.strip() or _field(message, "tool_calls") or _field(message, "refusal") or _field(message, "function_call") is not None:
        raise ValueError("engmem_retain_plain_complete_json_required")
    document = json.loads(content, object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant, parse_float=_finite_float)
    if not isinstance(document, dict) or not isinstance(document.get("facts"), list) or not callable(getattr(schema, "model_validate", None)):
        raise ValueError("engmem_retain_full_fact_schema_required")
    declared = schema.model_json_schema()
    _declared_fields(document, declared, declared.get("$defs", {}))
    for fact in document["facts"]:
        if not isinstance(fact, dict):
            raise ValueError("engmem_retain_raw_fact_object_required")
        if "entities" in fact and (not isinstance(fact["entities"], list) or
                                  any(type(item) is not str for item in fact["entities"])):
            raise ValueError("engmem_retain_uncoerced_entity_strings_required")
        if "what" in fact and (type(fact["what"]) is not str or not fact["what"].strip() or fact["what"].strip().upper() == "N/A"):
            raise ValueError("engmem_retain_nonempty_fact_required")
    validated = schema.model_validate(document, strict=True)
    if len(validated.facts) != len(document["facts"]):
        raise ValueError("engmem_retain_fact_loss_rejected")
    return document


def validate_fact_count(malformed: bool, raw_facts: list, parsed_facts: list) -> None:
    if malformed or len(parsed_facts) != len(raw_facts):
        raise ValueError("engmem_retain_partial_fact_extraction_rejected")
