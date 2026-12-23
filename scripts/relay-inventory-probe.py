#!/usr/bin/env python3
"""relay-inventory-probe.py — reproducible provider-inventory skeleton, validator
and summarizer for the Rented RTX 5090 Inference Pilot (wp-1j5.6, bead B1;
spec §7.1/§7.2, brg_cc9ad2298e).

One stdlib CLI, three modes (exactly one per invocation):

    --init --provider <name> --gpu <gpu> --out <path>
        Emit the complete §7.2 inventory skeleton for a provider. Every field
        becomes a field record {value, status, evidence, verified_by,
        verified_at} preset to unverified/null/empty, plus a generic
        g0_verification_plan (G0-A/G0-B/G0-C) whose items are pending.
        Refuses to overwrite an existing file unless --force.

    --validate <path>
        Schema + honesty + redaction validation, fail-closed:
          * required top-level sections exist (control_plane, data_plane,
            request_path_topology, observability, billing_attribution);
          * every leaf under those sections is an exact 5-key field record;
          * status is one of documented|observed|inferred|unverified (§7.1);
          * documented/observed require non-empty evidence (§7.1: every
            observed value must be re-observable by one documented command —
            a zero-spend hermetic pass never fabricates observations);
          * g0_verification_plan items (when present) carry id and
            status pending|done|blocked;
          * a redaction scan of the raw text rejects API keys (rpa_, sk-,
            ghp_/gho_/ghu_/ghs_/ghr_, github_pat_, xox*, glpat-, AKIA),
            bearer tokens, emails, private/loopback IPs, private hostnames
            and UUIDs. Findings print masked — the scanner never echoes a
            full secret.

    --summary <path> [--json]
        Field-record counts by status + the remaining G0-A/B/C verification
        blockers (plan items whose status is not done).

Status ladder (§7.1 + wp-1j5.6 dispatch):
    documented — pinned by an accepted contract/spec decision; evidence cites
                 the source (spec §, bead acceptance text, public doc URL).
    observed   — re-observable by one documented sanitized command; evidence
                 carries the command + output date. Phase 1 (hermetic: no
                 pods, no live API calls, no web reads) produces none.
    inferred   — reasoned from the spec's hypothesis bands (§4.1/§7.3);
                 pending G0 live verification.
    unverified — nothing citable yet.

YAML subset (block style only): mappings, lists, single/double-quoted or
plain scalars, comments. No flow collections, no block scalars, no anchors,
no tabs. Parse errors are validation errors (exit 2) — fail-closed.

Exit codes: 0 success · 2 usage/parse/validation failure · 1 unexpected error.
Stdlib only; LF, UTF-8, no BOM; safe on Windows/macOS/Linux.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

SCRIPT_VERSION = "1.0"
BEAD_REF = "wp-1j5.6"

STATUS_ENUM = ("documented", "observed", "inferred", "unverified")
RECORD_KEYS = ("value", "status", "evidence", "verified_by", "verified_at")
REQUIRED_SECTIONS = (
    "control_plane",
    "data_plane",
    "request_path_topology",
    "observability",
    "billing_attribution",
)
PLAN_ITEM_STATUSES = ("pending", "done", "blocked")
PLAN_GATE_KEYS = ("G0-A", "G0-B", "G0-C")

# §7.2 template tree. Strings are leaf hints (emitted as comments); dicts are
# groups. The emitter turns every leaf into a blank 5-key field record.
SCHEMA = {
    "control_plane": {
        "auth": {
            "mechanism": "auth mechanism(s) the provider exposes (data + control plane)",
            "key_scopes": "key scopes/split between data plane and control plane",
            "rotation_procedure": "how keys are rotated (incl. teardown rotation)",
            "service_accounts": "service-account support and its limits",
            "tenant_visible": "what the tenant can see of auth/key surface",
        },
        "provision": {
            "api_endpoint": "provisioning API endpoint(s)",
            "pod_create_params": "pod-create parameters (gpu, image, volume, network)",
            "gpu_type_query": "how GPU types/rates are queried",
            "image_templates": "template/base-image catalogue",
            "cold_start_observed_s": "measured cold-start seconds (boot/pull/model-load)",
            "region_availability": "regions and RTX 5090 availability",
        },
        "stop_terminate": {
            "stop_semantics": "what stop does to billing, disk, volume",
            "terminate_semantics": "what terminate releases",
            "billing_stop_point": "the exact point GPU billing halts",
            "data_retention_after_stop": "data kept after stop; deletion policy",
            "restart_warmth": "warm-start behaviour after stop",
        },
        "image_template": {
            "custom_template_build": "custom template build support",
            "base_images": "base images offered (CUDA generation matters)",
            "registry_push": "pushing own image/template to a registry",
            "prebaked_options": "prebaked engine/model options",
        },
        "volume_storage": {
            "pricing_per_gb_month": "volume storage $/GB-month",
            "mount_path": "mount path inside the pod",
            "size_limits": "size limits per volume",
            "persistence_across_stop": "volume persistence across stop/terminate",
            "snapshot_support": "snapshot/backup support",
        },
        "network": {
            "public_ip": "public IP/URL exposure for the pod",
            "private_networking_type": "private networking offered (type, reach)",
            "wireguard_or_tailscale_available": "WG/tailscale availability (kernel vs userspace)",
            "tcp_proxy": "TCP proxy / exposed-port forwarding",
            "exposed_ports": "exposed ports and their auth",
            "tls_termination_point": "where TLS terminates (edge vs pod)",
            "ip_allowlist": "IP allowlist support",
            "inbound_auth_options": "inbound auth options beyond the API key",
        },
        "identity": {
            "org_project_isolation": "org/project isolation model",
            "member_roles": "member roles",
            "api_key_roles": "API-key roles/scopes granularity",
            "audit_log_availability": "audit log availability for the tenant",
        },
        "api_sdk_lifecycle": {
            "rest_vs_graphql": "REST vs GraphQL surface",
            "rate_limits": "API rate limits",
            "idempotency_keys": "idempotency-key support",
            "pod_state_machine": "provider pod state machine",
            "webhooks": "webhooks support",
            "sdk_languages": "official SDK languages",
        },
        "pricing_usage": {
            "hourly_rate_community": "community-cloud hourly rate for the GPU",
            "hourly_rate_secure": "secure-cloud/attested hourly rate",
            "billing_granularity": "per-second vs per-minute billing",
            "usage_api": "usage/cost API existence and shape",
            "cost_export": "cost export (CSV/API)",
            "budget_alarm_support": "provider-side budget alarm/spend cap",
            "storage_pricing": "storage $/GB-month (duplicate of volume, keep both)",
            "egress_pricing": "egress $/GB",
            "spot_or_interruptible_options": "spot/interruptible pricing and risk",
        },
    },
    "data_plane": {
        "openai_compat_routes": {
            "chat_completions": "POST /v1/chat/completions availability + shape",
            "models": "GET /v1/models availability + shape",
            "embeddings": "embeddings route (if any)",
            "completions": "legacy completions route (if any)",
        },
        "anthropic_native": {
            "messages": "/v1/messages availability + shape",
            "count_tokens": "/v1/messages/count_tokens availability + shape",
            "parity_with_local_basalt": "parity with the local Basalt Anthropic surface",
        },
        "streaming": {
            "sse_support": "SSE streaming support",
            "cancellation_semantics": "cancel/drain slot-release semantics (G0-R5)",
            "client_disconnect_aborts": "client disconnect aborts generation?",
        },
        "error_codes": {
            "rate_limit_shape": "rate-limit error shape",
            "overload_shape": "overload error shape",
            "auth_failure": "auth-failure error shape",
            "mapping_to_harness": "how errors map onto harness spillover/queue",
        },
        "model_metadata": {
            "models_schema": "/v1/models schema fields",
            "alias_handling": "model alias handling (qwen4-35b-a3b etc.)",
            "context_window_reporting": "context-window reporting",
        },
        "limits": {
            "max_context": "max context tokens",
            "max_tokens": "max output tokens",
            "concurrency": "concurrent requests ceiling",
            "request_timeout": "request timeout",
            "payload_size": "payload size limit",
            "keepalive": "keepalive/idle timeout",
        },
        "engine_schema": {
            "basalt_flags_parity": {
                "kv_format": "KV cache format (--kv int8 parity)",
                "max_context": "engine max-context parity",
                "max_running": "engine max-running parity",
                "drafter": "dflash2 drafter availability on Linux",
                "ple_io": "ple prompt-lookup IO mode parity",
                "resident_budget": "resident memory budget parity",
            },
            "fallback_engine_deltas": "measured deltas if the fallback engine is used",
        },
    },
    "request_path_topology": {
        "client": {
            "dispatch_chain": "howl|packrun|claude_cli -> CCR -> provider edge -> pod",
        },
        "tunnel": {
            "provider_edge_to_pod_path": "provider edge -> pod path",
            "tls_hops": "TLS hops along the path",
            "userspace_wg_or_tailnet": "userspace WG/tailnet presence",
        },
        "proxy": {
            "in_pod_nginx_or_ingress": "in-pod nginx/ingress presence",
            "headers_rewritten": "headers rewritten in flight (sticky-header survival)",
        },
        "router": {
            "router_mode": "basalt v0.9.0 multi-model router vs single-model serve",
        },
        "runtime": {
            "cuda_version": "CUDA version in the pod image",
            "cublas_version": "cuBLAS version",
            "driver": "GPU driver version",
            "os_image": "OS image (Linux assumed for cloud pods)",
        },
        "gpu": {
            "model": "GPU model",
            "vram_gb": "VRAM GB",
            "sm_arch": "SM architecture (sm_120 Blackwell)",
            "measured_utilization_source": "source of measured utilization",
        },
        "cache": {
            "kv_cache_format": "KV cache format on the pod",
            "prefix_cache_behavior_observed": "prefix-cache hit behaviour (measure, do not assume)",
            "ple_io_table_location": "ple prompt-lookup table location/size",
            "cold_vs_warm_ttft": "cold vs warm TTFT",
        },
    },
    "observability": {
        "logs": {
            "console_api": "console/log API availability",
            "ssh_access": "SSH access to the pod",
            "log_persistence_across_stop": "logs persisted across stop",
            "redaction": "provider-side log redaction",
        },
        "metrics": {
            "gpu_util": "GPU utilization metrics exposure",
            "vram": "VRAM metrics exposure",
            "tokens_per_s_exposed": "tokens/s metrics exposure",
            "prometheus_or_not": "Prometheus or not",
        },
        "health": {
            "health_endpoint_parity": "/health parity with local Basalt",
            "probe_latency": "probe latency (cadence/timeout design input)",
        },
    },
    "billing_attribution": {
        "cost_fields": {
            "gpu_hours": "GPU-hours cost field",
            "storage": "storage cost field",
            "egress": "egress cost field",
            "snapshot": "snapshot cost field",
            "taxes": "taxes/fees field",
        },
        "usage_export": {
            "api_or_csv": "usage export shape (API or CSV)",
            "granularity": "export granularity",
            "lag": "billing/usage lag (drives ledger conservatism)",
        },
        "pilot_ledger_mapping": {
            "pilot_ledger_row_mapping": "provider cost fields -> rented-5090-pilot.json ledger rows",
        },
    },
}


def _blank_record() -> dict:
    return {
        "value": None,
        "status": "unverified",
        "evidence": "",
        "verified_by": "",
        "verified_at": "",
    }


def generic_plan() -> dict:
    """Placeholder G0 plan for --init; providers replace commands with exact ones."""
    return {
        "note": (
            "Gate definitions per spec §2.5: G0-A rates/storage/egress ($0, Pup/Alpha "
            "+ Dion confirm), G0-B engine parity ($0, Pup + @vesper consult), G0-C data "
            "handling (CEO). Replace every placeholder command with the provider's exact "
            "sanitized command; status pending|done|blocked; a done item requires its "
            "evidence recorded in the related field records."
        ),
        "G0-A": [
            {
                "id": "G0-A-1",
                "check": "Live community + secure-cloud hourly rates for the GPU",
                "command": "<provider pricing API or pricing-page command>",
                "owner": "Pup/Alpha web+API check, Dion confirm",
                "status": "pending",
                "note": "Record rates + URL/command + date as evidence in pricing_usage fields.",
            },
            {
                "id": "G0-A-2",
                "check": "Storage $/GB-month, egress $/GB, billing granularity, budget-alarm support",
                "command": "<provider docs/pricing-page commands>",
                "owner": "Pup/Alpha web check, Dion confirm",
                "status": "pending",
                "note": "Feeds §4.2 hours-affordable math and §3.6 enforcement lines.",
            },
        ],
        "G0-B": [
            {
                "id": "G0-B-1",
                "check": "Engine availability on Linux (Basalt build vs §3.5 fallback ladder)",
                "command": "<engine/vendor availability check>",
                "owner": "Pup + @vesper consult",
                "status": "pending",
                "note": "Local binary is windows-x64; cloud pods are Linux (spec §3.5, R1).",
            },
            {
                "id": "G0-B-2",
                "check": "Anthropic surface parity (/v1/messages, /v1/messages/count_tokens) + §5.2 canary suite",
                "command": "<parity commands vs the local baseline>",
                "owner": "Pup",
                "status": "pending",
                "note": "CCR/howl depend on the Anthropic surface; measure, do not assume.",
            },
        ],
        "G0-C": [
            {
                "id": "G0-C-1",
                "check": "Provider ToS: training-data use, retention, subprocessors, community-vs-secure trust",
                "command": "<legal-page fetch + clause grep commands>",
                "owner": "CEO",
                "status": "pending",
                "note": "Hard NO-GO if the provider refuses no-training/retention terms (§6 criterion 1).",
            },
        ],
    }# ---------------------------------------------------------------- skeleton/fill


def build_skeleton(provider: str, gpu: str, plan: dict | None = None) -> dict:
    """Complete §7.2 tree: metadata scalars + blank field records + G0 plan."""
    tree: dict = {
        "provider": provider,
        "gpu": gpu,
        "pilot_context": "wp-1j5.4 -> wp-1j5.3 Mode-1 relay stepping stone",
        "verified_by": "",
        "verified_at": "",
    }
    for section in REQUIRED_SECTIONS:
        tree[section] = _blank_tree(SCHEMA[section])
    tree["g0_verification_plan"] = plan if plan is not None else generic_plan()
    return tree


def _blank_tree(node) -> dict:
    out: dict = {}
    for key, sub in node.items():
        out[key] = _blank_record() if isinstance(sub, str) else _blank_tree(sub)
    return out


def iter_field_paths(node, prefix=()):
    """Yield (dotted path, record dict) for every field record under node."""
    if isinstance(node, dict):
        if "status" in node and set(node) == set(RECORD_KEYS):
            yield ".".join(prefix), node
            return
        for key, sub in node.items():
            yield from iter_field_paths(sub, prefix + (key,))


def count_fields(tree: dict) -> int:
    total = 0
    for section in REQUIRED_SECTIONS:
        if section in tree:
            total += sum(1 for _ in iter_field_paths(tree[section]))
    return total


def apply_fills(tree: dict, fills: dict) -> None:
    """fills: dotted path -> (value, status, evidence). Status documented/inferred
    stamp verified_by/verified_at with the phase-1 pass identity; unverified stays blank."""
    index = dict(iter_field_paths(tree))
    for path, (value, status, evidence) in fills.items():
        rec = index.get(path)
        if rec is None:
            raise KeyError(f"fill path not in schema: {path}")
        if status not in STATUS_ENUM:
            raise ValueError(f"fill status not in enum for {path}: {status}")
        rec["value"] = value
        rec["status"] = status
        rec["evidence"] = evidence
        if status in ("documented", "inferred"):
            rec["verified_by"] = "Claude (Torin wp-1j5.6 Pup) — documented pass"
            rec["verified_at"] = "2026-12-22"
        else:
            rec["verified_by"] = ""
            rec["verified_at"] = ""


# -------------------------------------------------------------------- emitter


def _emit_scalar(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value)
    if any(ord(ch) < 0x20 for ch in text):
        raise ValueError("control characters are not supported in inventory scalars")
    if "'" not in text:
        return "'" + text + "'"
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped + '"'


def _sub_section_comment(name: str, sch: dict) -> str:
    """Echo the §7.2 brace list for a group as a comment line (schema-driven)."""
    if all(isinstance(v, str) for v in sch.values()):
        return "# %s: {%s}" % (name, ", ".join(sch))
    parts = []
    for key, sub in sch.items():
        parts.append(f"{key} (group)" if isinstance(sub, dict) else key)
    return "# %s: {%s}" % (name, ", ".join(parts))


def render(tree: dict, header: list[str]) -> str:
    """Render the inventory tree as YAML-subset text (LF, no trailing blank issues)."""
    lines = list(header)
    lines.append("")
    for key in ("provider", "gpu", "pilot_context", "verified_by", "verified_at"):
        lines.append(f"{key}: {_emit_scalar(tree.get(key, ''))}")

    schema = SCHEMA
    for section in REQUIRED_SECTIONS:
        node = tree[section]
        lines.append("")
        lines.append(f"# §7.2 {section}")
        lines.append(f"{section}:")
        lines.extend(_render_group(node, schema[section], 2))

    lines.append("")
    lines.append("# g0_verification_plan — G0-A/B/C live checks (spec §2.5); all items")
    lines.append("# pending until a sanitized command runs and its output is recorded.")
    lines.extend(_render_plan(tree["g0_verification_plan"]))
    return "\n".join(lines) + "\n"


def _render_group(node: dict, schema_node: dict, indent: int) -> list[str]:
    """Emit one group level. Group-vs-leaf is decided by the SCHEMA (a str hint
    marks a leaf field record); tree records are dicts too, so the node type
    alone cannot tell them apart."""
    lines = []
    pad = " " * indent
    for key, sub in node.items():
        sch = schema_node.get(key)
        if isinstance(sch, dict):
            lines.append(pad + _sub_section_comment(key, sch))
            lines.append(f"{pad}{key}:")
            lines.extend(_render_group(sub, sch, indent + 2))
        else:
            if isinstance(sch, str) and sch:
                lines.append(f"{pad}# {sch}")
            lines.append(f"{pad}{key}:")
            for rkey in RECORD_KEYS:
                lines.append(f"{pad}  {rkey}: {_emit_scalar(sub[rkey])}")
    return lines


def _render_plan(plan: dict) -> list[str]:
    lines = ["g0_verification_plan:"]
    if "note" in plan:
        lines.append(f"  note: {_emit_scalar(plan['note'])}")
    for gate in PLAN_GATE_KEYS:
        items = plan.get(gate, [])
        lines.append(f"  {gate}:")
        for item in items:
            first = True
            for key in ("id", "check", "command", "owner", "status", "note"):
                if key not in item:
                    continue
                value = _emit_scalar(item[key])
                if first:
                    lines.append(f"    - {key}: {value}")
                    first = False
                else:
                    lines.append(f"      {key}: {value}")
    return lines# ---------------------------------------------------------------- YAML subset

ITEM_MARK = "\x00item"  # sentinel content marking a list-element start


class YamlSubsetError(Exception):
    def __init__(self, message: str, line_no: int | None = None):
        self.line_no = line_no
        where = f" (line {line_no})" if line_no else ""
        super().__init__(f"{message}{where}")


def _scan_line(line: str):
    """Yield (index, char, in_single, in_double) walking the line, tracking quote
    state. Single quotes escape by doubling (''); double quotes by backslash."""
    in_s = in_d = False
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if in_s:
            if c == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 1
                else:
                    in_s = False
        elif in_d:
            if c == "\\":
                i += 1
            elif c == '"':
                in_d = False
        else:
            if c == "'":
                in_s = True
            elif c == '"':
                in_d = True
        yield i, c, in_s, in_d
        i += 1


def _strip_comment(line: str) -> str:
    for i, c, in_s, in_d in _scan_line(line):
        if c == "#" and not in_s and not in_d and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _find_key_colon(content: str):
    """Index of the ':' that ends a mapping key (outside quotes, followed by space
    or end-of-line), else None."""
    n = len(content)
    for i, c, in_s, in_d in _scan_line(content):
        if c == ":" and not in_s and not in_d:
            if i + 1 >= n or content[i + 1] == " ":
                return i
    return None


def _tokenize(text: str):
    out = []
    for lineno, raw in enumerate(text.split("\n"), 1):
        line = raw.rstrip("\r")
        if not line.strip():
            continue
        stripped = _strip_comment(line)
        if not stripped.strip():
            continue
        lead = stripped[: len(stripped) - len(stripped.lstrip(" \t"))]
        if "\t" in lead:
            raise YamlSubsetError("tab indentation is not supported", lineno)
        indent = len(stripped) - len(stripped.lstrip(" "))
        content = stripped.strip()
        if content == "-" or content.startswith("- "):
            rest = content[1:].lstrip(" ")
            out.append((indent, ITEM_MARK, lineno))
            if rest:
                out.append((indent + 2, rest, lineno))
        else:
            out.append((indent, content, lineno))
    return out


def parse_yaml_subset(text: str):
    lines = _tokenize(text)
    if not lines:
        raise YamlSubsetError("empty document")
    value, idx = _parse_node(lines, 0, lines[0][0])
    if idx != len(lines):
        raise YamlSubsetError(
            f"unexpected content at line {lines[idx][2]}", lines[idx][2]
        )
    return value


def _parse_node(lines, idx, indent):
    if idx < len(lines) and lines[idx][1] == ITEM_MARK and lines[idx][0] == indent:
        return _parse_list(lines, idx, indent)
    return _parse_map(lines, idx, indent)


def _parse_list(lines, idx, indent):
    items = []
    while idx < len(lines) and lines[idx][0] == indent and lines[idx][1] == ITEM_MARK:
        idx += 1
        if idx < len(lines) and lines[idx][0] > indent:
            cind, ccontent, _ = lines[idx]
            if _find_key_colon(ccontent) is not None:
                child, idx = _parse_map(lines, idx, cind)
            else:
                child, idx = _parse_scalar_item(lines, idx, cind)
            items.append(child)
        else:
            items.append(None)
    return items, idx


def _parse_scalar_item(lines, idx, indent):
    """A list element that is a bare scalar (no 'key:' split)."""
    content = lines[idx][1]
    value = _parse_scalar(content, lines[idx][2])
    return value, idx + 1


def _parse_map(lines, idx, indent):
    result: dict = {}
    while idx < len(lines):
        ind, content, lineno = lines[idx]
        if ind < indent:
            break
        if ind > indent:
            raise YamlSubsetError(f"unexpected indent", lineno)
        if content == ITEM_MARK:
            raise YamlSubsetError(
                "list items must be indented under their key", lineno
            )
        colon = _find_key_colon(content)
        if colon is None:
            raise YamlSubsetError(
                f"expected 'key: value' at line {lineno}", lineno
            )
        key = _parse_scalar(content[:colon].strip(), lineno)
        if not isinstance(key, (str, int, float)) or key == "":
            raise YamlSubsetError(f"invalid mapping key at line {lineno}", lineno)
        rest = content[colon + 1 :].strip()
        idx += 1
        if rest == "":
            if idx < len(lines) and lines[idx][0] > indent:
                result[key], idx = _parse_node(lines, idx, lines[idx][0])
            else:
                result[key] = None
        else:
            result[key] = _parse_scalar(rest, lineno)
    return result, idx


_INT_RE = re.compile(r"[+-]?\d+$")
_FLOAT_RE = re.compile(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")


def _parse_scalar(text: str, lineno: int):
    t = text.strip()
    if t == "":
        return None
    if t.startswith("'"):
        inner, end = _scan_single_quoted(t, lineno)
        if end != len(t) - 1:
            raise YamlSubsetError("trailing content after quoted scalar", lineno)
        return inner.replace("''", "'")
    if t.startswith('"'):
        inner, end = _scan_double_quoted(t, lineno)
        if end != len(t) - 1:
            raise YamlSubsetError("trailing content after quoted scalar", lineno)
        return _unescape_double(inner, lineno)
    if t in ("null", "~", "Null", "NULL"):
        return None
    if t in ("true", "True", "TRUE"):
        return True
    if t in ("false", "False", "FALSE"):
        return False
    if _INT_RE.fullmatch(t):
        return int(t)
    if _FLOAT_RE.fullmatch(t):
        return float(t)
    if t[0] in "[{":
        raise YamlSubsetError(
            "flow collections are not supported by this subset; use block style",
            lineno,
        )
    return t


def _scan_single_quoted(t: str, lineno: int):
    """Return (inner, close_index) for a single-quoted scalar."""
    i = 1
    n = len(t)
    while i < n:
        if t[i] == "'":
            if i + 1 < n and t[i + 1] == "'":
                i += 2
                continue
            return t[1:i], i
        i += 1
    raise YamlSubsetError("unterminated single-quoted scalar", lineno)


def _scan_double_quoted(t: str, lineno: int):
    i = 1
    n = len(t)
    while i < n:
        if t[i] == "\\":
            i += 2
            continue
        if t[i] == '"':
            return t[1:i], i
        i += 1
    raise YamlSubsetError("unterminated double-quoted scalar", lineno)


def _unescape_double(inner: str, lineno: int) -> str:
    out = []
    i = 0
    n = len(inner)
    while i < n:
        c = inner[i]
        if c == "\\":
            if i + 1 >= n:
                raise YamlSubsetError("dangling backslash escape", lineno)
            nxt = inner[i + 1]
            mapping = {"\\": "\\", '"': '"', "n": "\n", "t": "\t", "r": "\r"}
            if nxt not in mapping:
                raise YamlSubsetError(
                    f"unsupported escape \\{nxt} (subset: \\\\, \\\", \\n, \\t, \\r)",
                    lineno,
                )
            out.append(mapping[nxt])
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)# ------------------------------------------------------------- redaction scan

# Fail-closed secret/tenant-ID scan (§7.1: zero secrets, zero tenant identifiers,
# sanitized outputs only). Findings are reported masked — the full match is never
# echoed. Env-var/angle-bracket placeholders (e.g. $RUNPOD_API_KEY, <legal-url>)
# are not secrets and are allowed.
_SECRET_PREFIX_RE = re.compile(
    r"(?i)^(rpa_|sk-|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|xox|glpat-|akia|eyJ)"
)
_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:\$\{?[A-Za-z_]|[<(]|YOUR|ENV|REDACTED|EXAMPLE|PLACEHOLDER|INSERT|MASKED|SET-ME|CHANGEME|XXX)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+([^\s'\"]+)")

REDACTION_RULES = (
    ("api-key:runpod", re.compile(r"\brpa_[A-Za-z0-9_\-]{5,}")),
    ("api-key:sk-style", re.compile(r"\bsk-[A-Za-z0-9_\-]{5,}")),
    (
        "api-key:github",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{5,}|github_pat_[A-Za-z0-9_]{5,})"),
    ),
    ("api-key:slack", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{5,}")),
    ("api-key:gitlab", re.compile(r"\bglpat-[A-Za-z0-9_\-]{5,}")),
    ("api-key:aws", re.compile(r"\bAKIA[0-9A-Z]{12,}")),
    (
        "email",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"),
    ),
    (
        "private-ip",
        re.compile(
            r"\b(?:127\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            r"|192\.168\.\d{1,3}\.\d{1,3}"
            r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r"|169\.254\.\d{1,3}\.\d{1,3}"
            r"|0\.0\.0\.0"
            r"|::1\b|f[cd][0-9a-f]{2}:[0-9a-f:]{2,}|fe80:[0-9a-f:]*)\b"
        ),
    ),
    (
        "private-hostname",
        re.compile(
            r"(?i)\b(?:localhost|host\.docker\.internal"
            r"|[\w-]+(?:\.[\w-]+)*\.(?:internal|local|lan|corp|intranet|home|localdomain))\b"
        ),
    ),
    (
        "uuid",
        re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
    ),
)


def _mask(text: str) -> str:
    head = text[:4]
    return f"{head}***({len(text)} chars)"


def _mask_email(text: str) -> str:
    local, _, domain = text.partition("@")
    return f"{local[:1]}***@***.{domain.rsplit('.', 1)[-1]}"


def redaction_scan(text: str) -> list[str]:
    """Return masked findings (one per violation) for the raw inventory text."""
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for name, rx in REDACTION_RULES:
            for m in rx.finditer(line):
                masked = _mask_email(m.group(0)) if name == "email" else _mask(m.group(0))
                findings.append(f"line {lineno}: {name} — masked: {masked}")
        for m in _BEARER_RE.finditer(line):
            tok = m.group(1)
            if _PLACEHOLDER_RE.match(tok):
                continue
            if _SECRET_PREFIX_RE.match(tok) or len(tok) >= 8:
                findings.append(f"line {lineno}: bearer-token — masked: {_mask(tok)}")
    # de-duplicate identical (line, rule) findings, keep order
    seen = set()
    out = []
    for f in findings:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


# ------------------------------------------------------------------ validation


def _check_section(section_name: str, node, errors: list[str]) -> None:
    if not isinstance(node, dict):
        errors.append(f"section '{section_name}' must be a mapping")
        return
    if not node:
        errors.append(f"section '{section_name}' is empty")
        return
    _check_group([section_name], node, errors)


def _check_group(path: list[str], node: dict, errors: list[str]) -> None:
    where = ".".join(path)
    if not node:
        errors.append(f"group '{where}' is empty")
        return
    for key, sub in node.items():
        sub_path = path + [key]
        sub_where = ".".join(sub_path)
        if isinstance(sub, dict) and "status" in sub:
            missing = [k for k in RECORD_KEYS if k not in sub]
            extra = [k for k in sub if k not in RECORD_KEYS]
            if missing:
                errors.append(f"field record '{sub_where}' missing keys: {missing}")
                continue
            if extra:
                errors.append(f"field record '{sub_where}' has unknown keys: {extra}")
            status = sub.get("status")
            if status not in STATUS_ENUM:
                errors.append(
                    f"field record '{sub_where}' has invalid status {status!r} "
                    f"(allowed: {'|'.join(STATUS_ENUM)})"
                )
            elif status in ("documented", "observed"):
                evidence = sub.get("evidence")
                if not isinstance(evidence, str) or not evidence.strip():
                    errors.append(
                        f"field record '{sub_where}' has status '{status}' "
                        "but empty evidence (§7.1 requires a source citation or "
                        "the exact sanitized command + output date)"
                    )
            value = sub.get("value")
            if isinstance(value, dict) or (
                isinstance(value, list)
                and any(isinstance(v, (dict, list)) for v in value)
            ):
                errors.append(f"field record '{sub_where}' value must be a scalar or scalar list")
        elif isinstance(sub, dict):
            _check_group(sub_path, sub, errors)
        else:
            errors.append(
                f"leaf '{sub_where}' must be a 5-key field record "
                f"(value/status/evidence/verified_by/verified_at), got {sub!r}"
            )


def _check_plan(plan, errors: list[str]) -> None:
    if not isinstance(plan, dict):
        errors.append("g0_verification_plan must be a mapping")
        return
    for gate, items in plan.items():
        if gate == "note":
            if not isinstance(items, str):
                errors.append("g0_verification_plan note must be a string")
            continue
        if not isinstance(items, list):
            errors.append(f"plan gate '{gate}' must be a list of check items")
            continue
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                errors.append(f"plan item {gate}[{i}] must be a mapping")
                continue
            if not isinstance(item.get("id"), str) or not item.get("id", "").strip():
                errors.append(f"plan item {gate}[{i}] missing 'id'")
            status = item.get("status")
            if status not in PLAN_ITEM_STATUSES:
                errors.append(
                    f"plan item {gate}[{i}] ({item.get('id', '?')}) has invalid status "
                    f"{status!r} (allowed: {'|'.join(PLAN_ITEM_STATUSES)})"
                )


def validate_document(doc, raw_text: str) -> list[str]:
    """Return every schema/honesty/redaction violation found (empty = valid)."""
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["top level must be a mapping"]
    for key in ("provider", "gpu"):
        value = doc.get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"top-level '{key}' must be a non-empty string")
    for section in REQUIRED_SECTIONS:
        if section not in doc:
            errors.append(f"missing required top-level section '{section}'")
        else:
            _check_section(section, doc[section], errors)
    if "g0_verification_plan" in doc:
        _check_plan(doc["g0_verification_plan"], errors)
    errors.extend(redaction_scan(raw_text))
    return errors


def load_and_validate(path: pathlib.Path):
    raw = path.read_text(encoding="utf-8")
    doc = parse_yaml_subset(raw)
    return doc, raw, validate_document(doc, raw)


# --------------------------------------------------------------------- summary


def summarize(doc) -> dict:
    counts = {status: 0 for status in STATUS_ENUM}
    for section in REQUIRED_SECTIONS:
        node = doc.get(section) if isinstance(doc, dict) else None
        if isinstance(node, dict):
            for _, rec in iter_field_paths(node):
                status = rec.get("status")
                if status in counts:
                    counts[status] += 1
    blockers = []
    plan = doc.get("g0_verification_plan") if isinstance(doc, dict) else None
    if isinstance(plan, dict):
        for gate in PLAN_GATE_KEYS:
            items = plan.get(gate, [])
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and item.get("status") != "done":
                    blockers.append(
                        {
                            "gate": gate,
                            "id": str(item.get("id", "?")),
                            "check": str(item.get("check", "")),
                            "status": str(item.get("status", "pending")),
                        }
                    )
    return {
        "total_fields": sum(counts.values()),
        "counts": counts,
        "blocker_count": len(blockers),
        "blockers": blockers,
        "has_plan": isinstance(plan, dict),
    }


def _render_summary_text(summary: dict, path: str) -> str:
    lines = [
        f"Inventory summary: {path}",
        f"Field records (required §7.2 sections): {summary['total_fields']}",
    ]
    for status in STATUS_ENUM:
        lines.append(f"  {status + ':':<12} {summary['counts'][status]}")
    if not summary["has_plan"]:
        lines.append("g0_verification_plan: absent — blockers cannot be enumerated")
        return "\n".join(lines)
    lines.append(f"G0 verification blockers: {summary['blocker_count']}")
    for b in summary["blockers"]:
        check = b["check"]
        if len(check) > 90:
            check = check[:87] + "..."
        lines.append(f"  [{b['gate']}] {b['id']} ({b['status']}): {check}")
    return "\n".join(lines)


# ------------------------------------------------------------------------- CLI


class UsageError(Exception):
    pass


def _cmd_init(args) -> int:
    if not args.provider or not args.gpu or not args.out:
        raise UsageError("--init requires --provider, --gpu and --out")
    out = pathlib.Path(args.out)
    if out.exists() and not args.force:
        raise UsageError(f"refusing to overwrite existing file {out} (use --force)")
    tree = build_skeleton(args.provider, args.gpu)
    header = [
        f"# docs/specs/inventory/{out.stem}.yaml",
        "# Reproducible tenant-visible interface inventory (spec §7, brg_cc9ad2298e).",
        f"# Generated by scripts/relay-inventory-probe.py --init ({SCRIPT_VERSION}), {BEAD_REF}.",
        "# All field records start unverified; fill via the §7.4 execution protocol",
        "# (documented pass -> observed pass -> diff vs local Basalt §1.1/§3.5).",
        "# Status ladder: documented | observed | inferred | unverified (§7.1).",
        "# Zero secrets, zero tenant identifiers, sanitized outputs only — validated",
        "# fail-closed by `relay-inventory-probe.py --validate` on every edit.",
    ]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(tree, header), encoding="utf-8", newline="\n")
    print(
        f"wrote {out} — {count_fields(tree)} field records (all unverified) "
        f"+ g0_verification_plan skeleton"
    )
    return 0


def _cmd_validate(args) -> int:
    path = pathlib.Path(args.validate)
    if not path.exists():
        raise UsageError(f"no such file: {path}")
    try:
        doc, raw, errors = load_and_validate(path)
    except YamlSubsetError as exc:
        print(f"FAIL: YAML parse error: {exc}", file=sys.stderr)
        return 2
    if errors:
        print(f"FAIL: {path} — {len(errors)} validation finding(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 2
    summary = summarize(doc)
    counts = ", ".join(f"{s}={summary['counts'][s]}" for s in STATUS_ENUM)
    print(
        f"OK: {path} — {summary['total_fields']} field records ({counts}); "
        f"{summary['blocker_count']} G0 blocker(s) pending; 0 redaction findings"
    )
    return 0


def _cmd_summary(args) -> int:
    path = pathlib.Path(args.summary)
    if not path.exists():
        raise UsageError(f"no such file: {path}")
    try:
        doc = parse_yaml_subset(path.read_text(encoding="utf-8"))
    except YamlSubsetError as exc:
        print(f"FAIL: YAML parse error: {exc}", file=sys.stderr)
        return 2
    summary = summarize(doc)
    if args.json:
        payload = {"path": str(path), "generated_by": f"relay-inventory-probe {SCRIPT_VERSION}"}
        payload.update(summary)
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(_render_summary_text(summary, str(path)))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="relay-inventory-probe.py",
        description="Provider inventory skeleton/validator/summarizer for the "
        "rented-5090 inference pilot (wp-1j5.6, spec §7).",
    )
    parser.add_argument("--init", action="store_true", help="emit a §7.2 skeleton")
    parser.add_argument("--provider", help="provider name for --init (e.g. runpod)")
    parser.add_argument("--gpu", help="GPU descriptor for --init")
    parser.add_argument("--out", help="output path for --init")
    parser.add_argument("--force", action="store_true", help="allow --init overwrite")
    parser.add_argument("--validate", metavar="PATH", help="validate an inventory file")
    parser.add_argument("--summary", metavar="PATH", help="summarize an inventory file")
    parser.add_argument("--json", action="store_true", help="machine-readable --summary")
    args = parser.parse_args(argv)

    modes = [bool(args.init), bool(args.validate), bool(args.summary)]
    if sum(modes) != 1:
        print(
            "error: exactly one of --init / --validate / --summary is required",
            file=sys.stderr,
        )
        return 2
    try:
        if args.init:
            return _cmd_init(args)
        if args.validate:
            return _cmd_validate(args)
        return _cmd_summary(args)
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — unexpected errors exit 1 with a trace
        print(f"unexpected error: {exc}", file=sys.stderr)
        raise