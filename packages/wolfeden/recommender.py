"""WolfeDen hardware- and budget-aware model catalog & pack recommender.

Stdlib-only module (no third-party dependencies). Combines hardware detection,
dynamic CCR / OpenRouter model catalogs, a curated frontier + local library,
and role-based pack optimization across Alpha, Beta, Pup, Reviewer, and Scout.
"""

import ctypes
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

SLOT_ROLES = ("alpha", "beta", "pup", "reviewer", "scout")
VALID_WORKLOADS = ("light", "medium", "heavy", "swarm")
VALID_BUDGET_PERIODS = ("weekly", "monthly")
VALID_PREFERRED_CLOUDS = ("auto", "claude", "antigravity", "codex", "openrouter", "local_only")

WEEKS_PER_MONTH = 52.0 / 12.0
_LOCAL_PROBE_TIMEOUT_S = 0.4
_REMOTE_FETCH_TIMEOUT_S = 5.0
_CACHE_TTL_SECONDS = 86400.0
_CREATE_NO_WINDOW = 0x08000000

_VLLM_MODELS_URL = "http://127.0.0.1:8100/v1/models"
_BASALT_DEFAULT_URL = "http://127.0.0.1:8085"
_BASALT_MODELS_URL = f"{_BASALT_DEFAULT_URL}/v1/models"


def _get_basalt_models_url():
    """Return the Basalt models endpoint (env override wins over the default)."""
    base = (
        os.environ.get("WOLFEPACK_BASALT_URL")
        or os.environ.get("BASALT_URL")
        or _BASALT_DEFAULT_URL
    ).strip()
    base = base.rstrip("/")
    if base.lower().endswith("/v1"):
        base = base[:-3]
    return f"{base or _BASALT_DEFAULT_URL}/v1/models"
_OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_DEFAULT_CACHE_PATH = pathlib.Path.home() / ".claude" / "wolfeden-openrouter-cache.json"

_TOP_CLOUD_PROVIDERS = frozenset({
    "anthropic",
    "openai",
    "google",
    "deepseek",
    "z-ai",
    "qwen",
    "alibaba",
    "x-ai",
    "moonshotai",
    "minimax",
    "mistralai",
    "mistral",
    "meta-llama",
})

_PROVIDER_PREFIX_ALIASES = {
    "alibaba": "qwen",
    "mistral": "mistralai",
}

# Maps canonical model IDs to built-in Wolfepack route_key aliases.
_WOLFEPACK_ROUTE_ALIASES = {
    "anthropic/claude-opus-5.5": "claude-opus",
    "anthropic/claude-sonnet-5.5": "claude-sonnet",
    "google/gemini-4-neon": "antigravity-pro",
    "google/gemini-4-argon": "antigravity-flash",
    "google/gemini-4-hydrogen": "antigravity-flash-lite",
    "openai/gpt-6.2-sol": "codex-gpt",
    "openai/gpt-6-luna": "codex-mini",
    "qwen/qwen4-35b-a3b": "qwen4",
    "deepseek/deepseek-v4.1-flash": "deepseek",
    "z-ai/glm-5.3-flash": "glm",
    "z-ai/glm-5.4": "glm-pro",
    "vllm/qwen4-35b-a3b": "local-vllm",
    "basalt/qwen4-35b-a3b": "local-basalt",
}

# Weekly M-token usage estimates per role: (input_m, output_m, cache_read_m).
WORKLOAD_TOKEN_PROFILES = {
    "light": {
        "alpha": (0.5, 0.15, 1.0),
        "beta": (1.0, 0.30, 2.0),
        "pup": (2.0, 0.60, 3.0),
        "reviewer": (0.6, 0.20, 1.0),
        "scout": (1.5, 0.30, 1.0),
    },
    "medium": {
        "alpha": (1.5, 0.45, 4.0),
        "beta": (3.0, 0.90, 6.0),
        "pup": (6.0, 1.80, 8.0),
        "reviewer": (2.0, 0.60, 4.0),
        "scout": (4.5, 0.90, 3.0),
    },
    "heavy": {
        "alpha": (3.5, 1.00, 10.0),
        "beta": (7.0, 2.00, 14.0),
        "pup": (16.0, 4.50, 20.0),
        "reviewer": (5.0, 1.50, 10.0),
        "scout": (12.0, 2.50, 8.0),
    },
    "swarm": {
        "alpha": (6.0, 1.80, 18.0),
        "beta": (14.0, 4.00, 28.0),
        "pup": (40.0, 12.0, 50.0),
        "reviewer": (12.0, 3.50, 24.0),
        "scout": (30.0, 6.00, 20.0),
    },
}

WORKLOAD_PARALLEL_AGENTS = {
    "light": {"alpha": 1, "beta": 1, "pup": 1, "reviewer": 1, "scout": 1},
    "medium": {"alpha": 1, "beta": 2, "pup": 3, "reviewer": 1, "scout": 2},
    "heavy": {"alpha": 1, "beta": 4, "pup": 6, "reviewer": 2, "scout": 3},
    "swarm": {"alpha": 1, "beta": 6, "pup": 12, "reviewer": 4, "scout": 6},
}

_CCR_CACHE_LOCK = threading.Lock()
_CCR_FILE_CACHE = {}  # (path_str, mtime_ns) -> list[dict]


def _normalize_provider_family(raw_provider, model_id=""):
    tok = str(raw_provider or "").strip().lower()
    if (not tok or tok == "openrouter") and "/" in str(model_id or ""):
        tok = str(model_id).split("/", 1)[0].strip().lower()
    return _PROVIDER_PREFIX_ALIASES.get(tok, tok or "unknown")


def _normalize_openrouter_id(raw_id, offer_model=None):
    cand = str(offer_model or raw_id or "").strip()
    if not cand or cand.startswith("~") or cand.endswith(":batch"):
        return None
    if cand.lower().startswith("openrouter/"):
        cand = cand[len("openrouter/"):]
    if "/" in cand:
        prefix, rest = cand.split("/", 1)
        norm_prefix = _PROVIDER_PREFIX_ALIASES.get(prefix.lower(), prefix.lower())
        cand = f"{norm_prefix}/{rest}"
    return cand


def _resolve_route_key(model_id, is_local=False, local_runtime=None):
    if model_id in _WOLFEPACK_ROUTE_ALIASES:
        return _WOLFEPACK_ROUTE_ALIASES[model_id]
    if is_local:
        if local_runtime == "vllm":
            return f"vLLM/{model_id.split('/', 1)[-1]}"
        # Basalt is the default (and only remaining non-vLLM) local runtime.
        return f"basalt/{model_id.split('/', 1)[-1]}"
    return f"OpenRouter/{model_id}"


# Curated Frontier + Local Open-Weights Library (always merged so offline/fresh installs have rich coverage).
def _build_curated_records():
    # (id, display_name, family, ctx, in_m, out_m, cache_m, reasoning, open_w, min_vram, runtime, quality, roles_fit, strengths)
    specs = [
        # Anthropic (Fable / Opus / Sonnet / Haiku)
        ("anthropic/claude-fable-5.2", "Claude Fable 5.2", "anthropic", 1_000_000, 8.0, 40.0, 0.2, True, False, 0, None, 99, ["alpha", "beta", "reviewer"], "Highest-depth Anthropic reasoning for critical architecture & security"),
        ("anthropic/claude-opus-5.5", "Claude Opus 5.5", "anthropic", 1_000_000, 4.0, 20.0, 0.2, True, False, 0, None, 97, ["alpha", "beta", "reviewer"], "Premier architecture, complex debugging, and plan review"),
        ("anthropic/claude-sonnet-5.5", "Claude Sonnet 5.5", "anthropic", 1_000_000, 2.0, 10.0, 0.1, True, False, 0, None, 93, ["alpha", "beta", "reviewer"], "Balanced frontier coding speed and reasoning"),
        ("anthropic/claude-haiku-5.5", "Claude Haiku 5.5", "anthropic", 1_000_000, 0.1, 0.5, 0.01, True, False, 0, None, 84, ["pup", "scout"], "Ultra-fast 1M-context Claude tier for subagents"),
        # OpenAI / Codex (Astra / Sol / Terra / Luna)
        ("openai/gpt-6.2-astra", "GPT-6.2 Astra", "openai", 1_050_000, 8.0, 40.0, 0.4, True, False, 0, None, 99, ["alpha", "beta", "reviewer"], "Flagship OpenAI Astra reasoning for hard systems architecture"),
        ("openai/gpt-6.2-sol", "GPT-6.2 Sol", "openai", 1_050_000, 2.0, 10.0, 0.1, True, False, 0, None, 96, ["alpha", "beta", "reviewer"], "High-discipline 1M-context Codex Sol model at strong value"),
        ("openai/gpt-6.1-terra", "GPT-6.1 Terra", "openai", 1_050_000, 1.0, 5.0, 0.05, True, False, 0, None, 92, ["beta", "pup", "reviewer"], "Fast 1M-context Codex Terra workhorse for multi-file PRs"),
        ("openai/gpt-6-luna", "GPT-6 Luna", "openai", 1_050_000, 0.1, 0.5, 0.01, True, False, 0, None, 87, ["pup", "scout"], "Ultra-fast 1M-context Codex Luna builder & scout"),
        ("openai/gpt-5.6-sol", "GPT-5.6 Sol", "openai", 1_050_000, 4.0, 20.0, 0.4, True, False, 0, None, 86, ["alpha", "beta", "reviewer"], "Previous-gen OpenAI Sol fallback"),
        ("openai/gpt-5.4", "GPT-5.4 (Legacy)", "openai", 1_050_000, 2.5, 15.0, 0.25, True, False, 0, None, 82, ["alpha", "beta"], "Previous-gen Codex fallback"),
        ("openai/gpt-5.3-codex", "GPT-5.3 Codex (Legacy)", "openai", 400_000, 1.75, 14.0, 0.175, True, False, 0, None, 78, ["beta", "pup"], "Previous-gen specialized patch coder"),
        ("openai/gpt-5.4-mini", "GPT-5.4 Mini (Legacy)", "openai", 409_600, 0.75, 4.5, 0.075, True, False, 0, None, 77, ["pup", "scout"], "Legacy compact OpenAI worker"),
        # Google / Gemini (Neon / Carbon / Argon / Hydrogen)
        ("google/gemini-4-neon", "Gemini 4 Neon", "google", 1_048_576, 3.0, 15.0, 0.15, True, False, 0, None, 97, ["alpha", "beta", "reviewer"], "Flagship Gemini 4 Neon reasoning & architecture"),
        ("google/gemini-4-carbon", "Gemini 4 Carbon", "google", 1_048_576, 2.0, 10.0, 0.10, True, False, 0, None, 94, ["alpha", "beta", "reviewer"], "High-capacity Gemini 4 Carbon for planning and code review"),
        ("google/gemini-4-argon", "Gemini 4 Argon", "google", 1_048_576, 2.0, 10.0, 0.10, True, False, 0, None, 92, ["beta", "pup", "reviewer"], "High-throughput 1M-context Gemini 4 Argon coding engine"),
        ("google/gemini-4-hydrogen", "Gemini 4 Hydrogen", "google", 1_048_576, 1.5, 7.5, 0.075, True, False, 0, None, 88, ["pup", "scout", "beta"], "Fast 1M-context Gemini 4 Hydrogen for parallel workers"),
        ("google/gemini-3.8-flash", "Gemini 3.8 Flash", "google", 1_048_576, 0.75, 3.75, 0.075, True, False, 0, None, 84, ["pup", "scout"], "Lower-cost 1M-context Gemini Flash alternative"),
        ("google/gemini-3.5-flash-lite", "Gemini 3.5 Flash Lite", "google", 1_048_576, 0.30, 2.50, 0.03, True, False, 0, None, 80, ["pup", "scout"], "Budget 1M-context Gemini Flash Lite"),
        ("google/gemini-2.5-pro", "Gemini 2.5 Pro (Legacy)", "google", 1_000_000, 1.25, 10.0, 0.31, True, False, 0, None, 78, ["beta"], "Legacy Gemini 2.5 Pro fallback"),
        ("google/gemini-2.5-flash", "Gemini 2.5 Flash (Legacy)", "google", 1_000_000, 0.30, 2.50, 0.075, True, False, 0, None, 74, ["pup"], "Legacy Gemini 2.5 Flash fallback"),
        ("google/gemini-2.5-flash-lite", "Gemini 2.5 Flash Lite (Legacy)", "google", 1_000_000, 0.10, 0.40, 0.025, False, False, 0, None, 70, ["scout"], "Legacy budget Gemini Lite fallback"),
        ("google/gemma-4-31b-it:free", "Gemma 4 31B IT (Free)", "google", 262_144, 0.0, 0.0, 0.0, True, True, 0, None, 75, ["pup", "scout"], "Free-tier open-weights reasoning and code model"),
        ("google/gemma-4-26b-a4b-it:free", "Gemma 4 26B-A4B IT (Free)", "google", 262_144, 0.0, 0.0, 0.0, True, True, 0, None, 73, ["pup", "scout"], "Free-tier MoE model with fast tool calling"),
        # DeepSeek
        ("deepseek/deepseek-v4-pro", "DeepSeek V4 Pro", "deepseek", 1_050_000, 0.9, 1.5, 0.2, True, True, 0, None, 94, ["alpha", "beta", "reviewer"], "Exceptional reasoning-per-dollar frontier open-weights model"),
        ("deepseek/deepseek-v4.1-flash", "DeepSeek V4.1 Flash", "deepseek", 1_050_000, 0.0498, 0.1992, 0.000996, True, True, 0, None, 91, ["pup", "beta", "scout"], "Ultra-cheap 1M-context frontier coding workhorse"),
        ("deepseek/deepseek-v4-flash-latest", "DeepSeek V4 Flash", "deepseek", 1_048_576, 0.044, 0.132, 0.0014, True, True, 0, None, 83, ["pup", "scout"], "High-throughput low-cost coding and scout agent"),
        # Zhipu (GLM)
        ("z-ai/glm-5.4", "GLM-5.4 Pro", "z-ai", 200_000, 1.4, 4.4, 0.26, True, False, 0, None, 93, ["reviewer", "alpha", "beta"], "Sharp strict code reviewer and plan auditor"),
        ("z-ai/glm-5.3-prime", "GLM-5.3 Prime", "z-ai", 1_048_576, 1.68, 5.28, 0.336, True, False, 0, None, 90, ["alpha", "beta", "reviewer"], "1M-context GLM flagship for deep architecture review"),
        ("z-ai/glm-5.3", "GLM-5.3", "z-ai", 1_310_720, 0.0699, 1.4, 0.0689, True, True, 0, None, 89, ["beta", "reviewer", "pup"], "1.3M-context high-value coding & review model"),
        ("z-ai/glm-5.3-flash", "GLM-5.3 Flash", "z-ai", 1_310_720, 0.0399, 0.0784, 0.03, True, True, 0, None, 86, ["pup", "scout", "reviewer"], "1.3M-context ultra-low-cost GLM fallback & scout"),
        # Alibaba (Qwen)
        ("qwen/qwen4-35b-a3b", "Qwen4 35B-A3B (OpenRouter)", "qwen", 262_144, 0.02, 0.15, 0.005, True, True, 0, None, 92, ["pup", "scout", "beta"], "Same Qwen4-35B-A3B MoE via OpenRouter ($0.02/$0.15 per 1M) — default cloud fallback before DeepSeek/GLM"),
        ("qwen/qwen4-max", "Qwen4 Max", "qwen", 1_000_000, 1.425, 4.275, 0.07125, True, False, 0, None, 93, ["alpha", "beta", "reviewer"], "1M-context flagship Qwen4 with strong code reasoning"),
        ("qwen/qwen3-coder-next", "Qwen3 Coder Next (Legacy)", "qwen", 262_144, 0.12, 0.80, 0.07, True, True, 0, None, 77, ["pup", "scout"], "Legacy Qwen3 agentic coder for tight budget fallback"),
        ("qwen/qwen3-coder-flash", "Qwen3 Coder Flash (Legacy)", "qwen", 1_000_000, 0.195, 0.975, 0.039, True, False, 0, None, 74, ["pup", "scout"], "Legacy Qwen3 fast coder"),
        ("qwen/qwen3.5-397b-a17b", "Qwen3.5 397B-A17B (Legacy)", "qwen", 262_144, 0.45, 3.0, 0.22, True, True, 0, None, 78, ["beta", "reviewer"], "Legacy large sparse MoE"),
        ("qwen/qwen3.5-35b-a3b", "Qwen3.5 35B-A3B (Legacy)", "qwen", 262_144, 0.14, 1.0, 0.05, True, True, 0, None, 73, ["pup", "scout"], "Legacy active-3B MoE"),
        # Moonshot
        ("moonshotai/kimi-k3.1-pro", "Kimi K3.1 Pro", "moonshotai", 1_113_088, 0.253, 8.8, 0.18, True, True, 0, None, 91, ["alpha", "reviewer"], "1.1M-context deep reasoning and repo comprehension"),
        ("moonshotai/kimi-k2.7-code", "Kimi K2.7 Code", "moonshotai", 271_360, 0.60, 3.0, 0.12, True, True, 0, None, 87, ["beta", "pup", "reviewer"], "Coding-tuned Kimi with reliable tool calls"),
        # MiniMax
        ("minimax/minimax-m3", "MiniMax M3", "minimax", 1_048_576, 0.30, 1.2, 0.06, True, True, 0, None, 86, ["beta", "pup", "reviewer"], "1M-context balanced agentic coding model"),
        ("minimax/minimax-m3.1-flash", "MiniMax M3.1 Flash", "minimax", 1_048_576, 0.15, 0.60, 0.015, True, True, 0, None, 82, ["pup", "scout"], "Fast 1M-context budget worker"),
        # xAI
        ("x-ai/grok-4.7", "Grok 4.7", "x-ai", 524_288, 2.0, 6.0, 0.5, True, False, 0, None, 93, ["alpha", "beta", "reviewer"], "High-speed frontier reasoning with 512k context"),
        ("x-ai/grok-4.5", "Grok 4.5", "x-ai", 2_000_000, 2.0, 6.0, 0.3, True, False, 0, None, 91, ["alpha", "reviewer"], "2M-context massive-repo synthesis and review"),
        ("x-ai/grok-4.3", "Grok 4.3", "x-ai", 1_000_000, 1.25, 2.5, 0.2, True, False, 0, None, 87, ["beta", "reviewer", "pup"], "1M-context cost-effective Grok coder"),
        # Mistral
        ("mistralai/mistral-large-4-0", "Mistral Large 4.0", "mistralai", 1_048_576, 0.70, 2.1, 0.07, True, False, 0, None, 89, ["alpha", "beta", "reviewer"], "1M-context frontier reasoning & coding"),
        ("mistralai/devstral-2512", "Devstral 2512 (Legacy)", "mistralai", 262_144, 0.40, 2.0, 0.04, False, True, 0, None, 76, ["beta", "pup"], "Legacy software-engineering model"),
        ("mistralai/codestral-2508", "Codestral 2508 (Legacy)", "mistralai", 256_000, 0.30, 0.90, 0.03, False, False, 0, None, 74, ["pup", "scout"], "Legacy code completion model"),
        # Meta
        ("meta-llama/llama-4-maverick", "Llama 4 Maverick", "meta-llama", 1_048_576, 0.35, 1.0, 0.17, False, True, 0, None, 85, ["beta", "pup", "reviewer"], "1M-context open-weights MoE general coder"),
        ("meta-llama/llama-4-scout", "Llama 4 Scout", "meta-llama", 1_310_720, 0.10, 0.30, 0.05, False, True, 0, None, 80, ["scout", "pup"], "1.3M-context ultra-wide repo exploration & search"),
        # Local Open-Weights
        ("basalt/qwen4-35b-a3b", "Local Basalt (Qwen4 35B-A3B)", "qwen", 262_144, 0.0, 0.0, 0.0, True, True, 24, "basalt", 88, ["scout", "pup", "beta"], "Zero-cost Blackwell Basalt NVFP4 MoE with DFlash2 speculative decoding and 262k context"),
        ("vllm/qwen4-35b-a3b", "Local vLLM (Qwen4 35B-A3B)", "qwen", 65_536, 0.0, 0.0, 0.0, True, True, 24, "vllm", 86, ["scout", "pup", "beta"], "Zero-cost workstation vLLM MoE for fast local scout/pup runs"),
    ]

    records = []
    for (
        mid,
        name,
        fam,
        ctx,
        in_m,
        out_m,
        cache_m,
        reasoning,
        open_w,
        min_vram,
        runtime,
        quality,
        roles_fit,
        strengths,
    ) in specs:
        is_local = runtime is not None
        is_free = is_local or (in_m == 0.0 and out_m == 0.0)
        records.append({
            "id": mid,
            "route_key": _resolve_route_key(mid, is_local=is_local, local_runtime=runtime),
            "openrouter_model": None if is_local else mid,
            "display_name": name,
            "provider_family": fam,
            "context_tokens": int(ctx),
            "input_per_m": float(in_m),
            "output_per_m": float(out_m),
            "cache_read_per_m": float(cache_m),
            "reasoning": bool(reasoning),
            "open_weights": bool(open_w),
            "min_vram_gb": int(min_vram),
            "local_runtime": runtime,
            "is_local": is_local,
            "is_free": is_free,
            "source": "curated",
            "quality_score": int(quality),
            "roles_fit": list(roles_fit),
            "strengths": strengths,
        })
    return records


def _run_quick_cmd(cmd, timeout=2.0):
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    try:
        proc = subprocess.run(cmd, **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return 1, "", ""


def _detect_ram_gb(system_name):
    if system_name == "Windows":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(stat.ullTotalPhys / (1024 ** 3), 2)
        except Exception:
            pass
        return 0.0

    if system_name == "Linux":
        try:
            text = pathlib.Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace")
            m = re.search(r"^MemTotal:\s*(\d+)\s*kB", text, re.MULTILINE)
            if m:
                return round(int(m.group(1)) / (1024 ** 2), 2)
        except OSError:
            pass
        return 0.0

    if system_name == "Darwin":
        rc, out, _ = _run_quick_cmd(["sysctl", "-n", "hw.memsize"], timeout=1.5)
        if rc == 0 and out.strip().isdigit():
            return round(int(out.strip()) / (1024 ** 3), 2)
        return 0.0

    return 0.0


def _parse_nvidia_smi():
    if not shutil.which("nvidia-smi"):
        return []
    rc, out, _ = _run_quick_cmd(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
        timeout=2.0,
    )
    if rc != 0 or not out.strip():
        return []
    gpus = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        name = parts[0]
        try:
            vram_mb = float(parts[1])
        except ValueError:
            continue
        gpus.append({"name": name, "vram_gb": round(vram_mb / 1024.0, 2)})
    return gpus


def _detect_gpus(system_name, arch_name, ram_gb):
    unified_memory = False
    gpus = []

    if system_name in ("Windows", "Linux"):
        gpus = _parse_nvidia_smi()

    if not gpus and system_name == "Windows":
        # Quick PowerShell fallback only when nvidia-smi is absent.
        if shutil.which("powershell"):
            ps_cmd = (
                "Get-CimInstance Win32_VideoController | "
                "Select-Object Name,AdapterRAM | ConvertTo-Json -Compress"
            )
            rc, out, _ = _run_quick_cmd(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                timeout=2.5,
            )
            if rc == 0 and out.strip():
                try:
                    parsed = json.loads(out)
                    rows = parsed if isinstance(parsed, list) else [parsed]
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        name = str(row.get("Name") or "").strip()
                        if not name or "microsoft basic" in name.lower():
                            continue
                        raw_ram = row.get("AdapterRAM") or 0
                        try:
                            vram_gb = round(float(raw_ram) / (1024 ** 3), 2)
                        except (TypeError, ValueError):
                            vram_gb = 0.0
                        gpus.append({"name": name, "vram_gb": vram_gb})
                except ValueError:
                    pass

    elif not gpus and system_name == "Linux" and shutil.which("rocm-smi"):
        rc, out, _ = _run_quick_cmd(["rocm-smi", "--showmeminfo", "vram", "--json"], timeout=2.0)
        if rc == 0 and out.strip():
            try:
                parsed = json.loads(out)
                if isinstance(parsed, dict):
                    for key, val in parsed.items():
                        if isinstance(val, dict):
                            total_b = val.get("VRAM Total Memory (B)") or val.get("vram_total") or 0
                            try:
                                vram_gb = round(float(total_b) / (1024 ** 3), 2)
                            except (TypeError, ValueError):
                                vram_gb = 0.0
                            gpus.append({"name": str(key), "vram_gb": vram_gb})
            except ValueError:
                pass

    elif system_name == "Darwin":
        if shutil.which("system_profiler"):
            rc, out, _ = _run_quick_cmd(
                ["system_profiler", "SPDisplaysDataType", "-json"],
                timeout=2.5,
            )
            if rc == 0 and out.strip():
                try:
                    parsed = json.loads(out)
                    items = parsed.get("SPDisplaysDataType") or []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        name = str(item.get("sppci_model") or item.get("_name") or "Apple GPU").strip()
                        vram_raw = str(item.get("spdisplays_vram") or "")
                        vram_gb = 0.0
                        m = re.search(r"(\d+(?:\.\d+)?)\s*(GB|MB)", vram_raw, re.IGNORECASE)
                        if m:
                            num = float(m.group(1))
                            vram_gb = round(num if m.group(2).upper() == "GB" else num / 1024.0, 2)
                        if "apple" in name.lower():
                            unified_memory = True
                        gpus.append({"name": name, "vram_gb": vram_gb})
                except ValueError:
                    pass
        if arch_name.lower() in ("arm64", "aarch64"):
            unified_memory = True
            if not gpus:
                gpus.append({"name": "Apple Silicon Unified GPU", "vram_gb": 0.0})

    if gpus:
        best = max(gpus, key=lambda g: g.get("vram_gb", 0.0))
        gpu_name = best["name"]
        vram_gb = float(best.get("vram_gb") or 0.0)
    else:
        gpu_name = "None"
        vram_gb = 0.0

    return gpu_name, vram_gb, unified_memory, gpus


def _probe_local_runtime(url, timeout=_LOCAL_PROBE_TIMEOUT_S):
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read(65536).decode("utf-8", errors="replace")
            if status < 200 or status >= 300:
                return {"available": False, "url": url, "models": [], "detail": f"HTTP {status}"}
            parsed = json.loads(body) if body.strip() else {}
            raw_items = []
            if isinstance(parsed, dict):
                raw_items = parsed.get("data") if isinstance(parsed.get("data"), list) else (
                    parsed.get("models") if isinstance(parsed.get("models"), list) else []
                )
            names = []
            for item in raw_items:
                if isinstance(item, dict):
                    nm = item.get("id") or item.get("name") or item.get("model")
                    if nm:
                        names.append(str(nm))
            detail = f"Listening ({len(names)} models)" if names else "Listening"
            return {"available": True, "url": url, "models": names, "detail": detail}
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        return {"available": False, "url": url, "models": [], "detail": str(exc)}


def _classify_hardware_tier(vram_gb, ram_gb, unified_memory=False):
    if vram_gb >= 24 or (unified_memory and ram_gb >= 48):
        return "workstation"
    if vram_gb >= 16 or (unified_memory and ram_gb >= 32):
        return "high_vram"
    if vram_gb >= 8 or (unified_memory and ram_gb >= 16):
        return "mid_vram"
    if vram_gb >= 4:
        return "low_vram"
    return "cpu_only"


def _normalize_runtime_entry(raw, default_url):
    if isinstance(raw, bool):
        return {
            "available": raw,
            "url": default_url,
            "models": [],
            "detail": "Overridden available" if raw else "Overridden unavailable",
        }
    if isinstance(raw, dict):
        avail = bool(raw.get("available", False))
        return {
            "available": avail,
            "url": str(raw.get("url") or default_url),
            "models": list(raw.get("models") or []),
            "detail": str(raw.get("detail") or ("Listening" if avail else "Unavailable")),
        }
    return {"available": False, "url": default_url, "models": [], "detail": "Unavailable"}


def detect_hardware(hardware_override=None):
    """Detect CPU, RAM, GPU/VRAM, tier classification, and local vLLM/Basalt runtimes."""
    override = dict(hardware_override) if isinstance(hardware_override, dict) else {}

    system_name = str(override.get("os") or platform.system() or "Unknown")
    arch_name = str(override.get("arch") or platform.machine() or "unknown")
    cpu_cores = override.get("cpu_cores")
    if cpu_cores is None:
        cpu_cores = os.cpu_count() or 1
    cpu_cores = max(1, int(cpu_cores))

    ram_gb = override.get("ram_gb")
    if ram_gb is None:
        ram_gb = _detect_ram_gb(system_name)
    ram_gb = round(float(ram_gb), 2)

    if any(k in override for k in ("gpu_name", "vram_gb", "unified_memory")):
        gpu_name = str(override.get("gpu_name") or ("Unified GPU" if override.get("unified_memory") else "Override GPU"))
        vram_gb = round(float(override.get("vram_gb") or 0.0), 2)
        unified_memory = bool(override.get("unified_memory", False))
        gpus = list(override.get("gpus") or ([{"name": gpu_name, "vram_gb": vram_gb}] if vram_gb > 0 or unified_memory else []))
    else:
        gpu_name, vram_gb, unified_memory, gpus = _detect_gpus(system_name, arch_name, ram_gb)

    if "local_runtimes" in override and isinstance(override["local_runtimes"], dict):
        lr_in = override["local_runtimes"]
        local_runtimes = {
            "vllm": _normalize_runtime_entry(lr_in.get("vllm"), _VLLM_MODELS_URL),
            "basalt": _normalize_runtime_entry(lr_in.get("basalt"), _get_basalt_models_url()),
        }
    elif override.get("probe_local") is False or (hardware_override is not None and "vram_gb" in override):
        # Skip live local probes when hardware is explicitly mocked for deterministic testing.
        local_runtimes = {
            "vllm": {"available": False, "url": _VLLM_MODELS_URL, "models": [], "detail": "Local probe skipped"},
            "basalt": {"available": False, "url": _get_basalt_models_url(), "models": [], "detail": "Local probe skipped"},
        }
    else:
        local_runtimes = {
            "vllm": _probe_local_runtime(_VLLM_MODELS_URL),
            "basalt": _probe_local_runtime(_get_basalt_models_url()),
        }

    tier = override.get("tier") or _classify_hardware_tier(vram_gb, ram_gb, unified_memory=unified_memory)
    effective_vram = round(max(vram_gb, ram_gb * 0.75 if unified_memory else 0.0), 2)

    return {
        "os": system_name,
        "arch": arch_name,
        "cpu_cores": cpu_cores,
        "ram_gb": ram_gb,
        "gpu_name": gpu_name,
        "vram_gb": vram_gb,
        "unified_memory": unified_memory,
        "effective_vram_gb": effective_vram,
        "gpus": gpus,
        "tier": tier,
        "local_runtimes": local_runtimes,
    }


def _default_ccr_paths():
    paths = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        paths.append(pathlib.Path(appdata) / "claude-code-router" / "models.json")
    home = pathlib.Path.home()
    paths.append(home / ".config" / "claude-code-router" / "models.json")
    paths.append(home / "Library" / "Application Support" / "claude-code-router" / "models.json")
    paths.append(home / ".codex" / "ccr-model-catalog.json")
    return paths


def _extract_ccr_pricing(raw_entry):
    pricing = raw_entry.get("pricing")
    if not isinstance(pricing, dict):
        return None
    offers = pricing.get("offers")
    if not isinstance(offers, list) or not offers:
        return None

    chosen = None
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        if offer.get("source") == "openrouter" and isinstance(offer.get("per1MTokens"), dict):
            chosen = offer
            break
    if chosen is None:
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            if offer.get("provider") == "openrouter" and isinstance(offer.get("per1MTokens"), dict):
                chosen = offer
                break
    if chosen is None:
        for offer in offers:
            if isinstance(offer, dict) and isinstance(offer.get("per1MTokens"), dict):
                chosen = offer
                break
    if chosen is None:
        return None

    per1m = chosen.get("per1MTokens") or {}
    in_p = per1m.get("input")
    out_p = per1m.get("output")
    cache_p = per1m.get("cacheRead", 0.0)
    if in_p is None and out_p is None:
        return None
    try:
        return (
            round(float(in_p or 0.0), 6),
            round(float(out_p or 0.0), 6),
            round(float(cache_p or 0.0), 6),
            chosen.get("model") if chosen.get("source") == "openrouter" or chosen.get("provider") == "openrouter" else None,
        )
    except (TypeError, ValueError):
        return None


_NOISY_VARIANT_RE = re.compile(
    r"(?:uncensored|abliterated|heretic|-law$|-cyber|-tts$|-live|-transcribe|-image|-fp4$|-flex$|-spot$|-marathon$|-fast$|-ultrafast$|-economy$|-speed$|-original$|-disc$|-decisions$|-contributor$|-2026-|-260\d{3})",
    re.I,
)


def _heuristic_profile(model_id, family, ctx, in_m, out_m, reasoning, open_w):
    low = model_id.lower()
    score = 72
    if any(k in low for k in ("fable-5", "gpt-6.2-astra", "gpt-6-astra", "gpt-6.2-pro")):
        score = 97
    elif any(k in low for k in ("opus-5.5", "gpt-6.2-sol", "gpt-6-sol", "gemini-4-neon", "grok-4.7", "qwen4-max")):
        score = 95
    elif any(k in low for k in ("gemini-4-carbon", "gemini-4-argon", "gpt-6.1-terra", "deepseek-v4-pro", "glm-5.4", "glm-5.3-prime", "kimi-k3", "sonnet-5.5")):
        score = 91
    elif any(k in low for k in ("gemini-4-hydrogen", "gpt-6-luna", "deepseek-v4.1-flash", "glm-5.3", "large-4", "grok-4.5")):
        score = 87
    elif any(k in low for k in ("gpt-5.6-sol", "gpt-5.5", "gemini-3.1-pro", "gemini-3.8-flash", "kimi-k2", "minimax-m3", "maverick")):
        score = 83
    elif any(k in low for k in ("flash", "mini", "luna", "haiku", "coder")):
        score = 79
    elif any(k in low for k in ("nano", "lite", "scout", "8b", "7b")):
        score = 74
    elif ":free" in low:
        score = 72

    # Legacy generation penalty so older releases (Qwen3, Gemini 2.x, GPT-5.3/5.4, Claude 3/4) fall back behind current frontier.
    if any(k in low for k in ("qwen3", "qwen2", "gemini-2.", "gemini-1.", "gpt-5.3", "gpt-5.4", "gpt-4", "claude-3", "claude-4", "deepseek-v3", "glm-4", "llama-3", "devstral-25", "codestral-25")):
        score = max(55, score - 10)

    # Non-coding or noisy variant endpoints should not win coding roles.
    if any(k in low for k in ("-search-", "audio", "realtime", "image", "tts", "transcribe", "moderation")) or _NOISY_VARIANT_RE.search(low):
        score = min(score, 50)

    if reasoning:
        score = min(98, score + 1)
    if ctx >= 1_000_000:
        score = min(98, score + 1)
    if in_m is not None and in_m == 0.0 and out_m == 0.0:
        # OpenRouter :free endpoints are rate-limited; reserve them for ultra-tight/$0 budgets.
        score = min(score, 72)

    is_lightweight = any(k in low for k in ("flash", "mini", "nano", "lite", "haiku", "luna", "hydrogen", "scout", "8b", "7b", ":free"))
    roles = []
    if score >= 88 and not is_lightweight and (reasoning or "pro" in low or "opus" in low or "fable" in low or "astra" in low or "sol" in low or "neon" in low or "carbon" in low or "max" in low):
        roles.append("alpha")
    if score >= 85 and not is_lightweight:
        roles.append("beta")
    if (in_m is not None and in_m <= 2.2) or any(k in low for k in ("flash", "mini", "nano", "lite", "coder", "haiku", "luna", "terra", "argon", "hydrogen", ":free")):
        roles.append("pup")
    if score >= 85 and not is_lightweight and (reasoning or "pro" in low or "glm" in low or "astra" in low or "sol" in low or "neon" in low or "carbon" in low):
        roles.append("reviewer")
    if (in_m is not None and in_m <= 1.6) or ctx >= 500_000 or is_lightweight:
        roles.append("scout")
    if not roles:
        roles = ["beta", "pup"]

    parts = []
    if ctx >= 1_000_000:
        parts.append("1M+ ctx")
    elif ctx >= 200_000:
        parts.append(f"{ctx // 1000}k ctx")
    if reasoning:
        parts.append("reasoning")
    if open_w:
        parts.append("open-weights")
    if in_m == 0.0 and out_m == 0.0:
        parts.append("free tier")
    elif in_m is not None and in_m <= 0.25:
        parts.append("budget-friendly")
    strengths = f"{family} catalog model ({', '.join(parts)})" if parts else f"{family} catalog model"
    return score, roles, strengths


def _normalize_ccr_entry(raw):
    if not isinstance(raw, dict):
        return None
    raw_id = str(raw.get("id") or raw.get("model") or "").strip()
    if not raw_id or raw_id.endswith(":batch") or raw_id.startswith("~"):
        return None

    caps = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
    tool_calling = caps.get("toolCalling") if "toolCalling" in caps else raw.get("toolCalling")
    # Codex catalog format uses supported_in_api / supports_parallel_tool_calls.
    if tool_calling is None and "supported_in_api" in raw:
        tool_calling = bool(raw.get("supported_in_api"))
    if tool_calling is not True:
        return None

    sources = [str(s).lower() for s in (raw.get("sources") or []) if isinstance(s, str)]
    providers_list = [str(p).lower() for p in (raw.get("providers") or []) if isinstance(p, str)]
    raw_provider = str(raw.get("provider") or "").strip().lower()
    if not raw_provider and "/" in raw_id:
        head = raw_id.split("/", 1)[0].lower()
        raw_provider = raw_id.split("/")[1].lower() if head == "openrouter" and raw_id.count("/") >= 2 else head

    has_openrouter = (
        "openrouter" in sources
        or "openrouter" in providers_list
        or raw_id.lower().startswith("openrouter/")
    )
    if not has_openrouter:
        if raw_provider not in _TOP_CLOUD_PROVIDERS:
            return None
        # Exclude third-party reseller variants (e.g. unorouter/infer) posing under a top provider.
        if ":" in raw_id or (providers_list and raw_provider not in providers_list):
            return None

    pricing_info = _extract_ccr_pricing(raw)
    offer_or_model = pricing_info[3] if pricing_info else None
    norm_id = _normalize_openrouter_id(raw_id, offer_model=offer_or_model)
    if not norm_id or _NOISY_VARIANT_RE.search(norm_id) or "@" in norm_id:
        return None
    if "/" not in norm_id and raw_provider:
        norm_id = f"{_normalize_provider_family(raw_provider)}/{norm_id}"
    if "/" not in norm_id:
        return None

    family = _normalize_provider_family(raw_provider, norm_id)
    limits = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}
    ctx = limits.get("contextTokens") or raw.get("context_window") or raw.get("max_context_window") or 128_000
    try:
        ctx = int(ctx)
    except (TypeError, ValueError):
        ctx = 128_000

    if pricing_info:
        in_m, out_m, cache_m, _ = pricing_info
    elif ":free" in norm_id.lower():
        in_m, out_m, cache_m = 0.0, 0.0, 0.0
    else:
        in_m, out_m, cache_m = None, None, 0.0

    reasoning = bool(caps.get("reasoning", raw.get("supports_reasoning_summaries", False)))
    open_w = bool(caps.get("openWeights", False))
    display_name = str(raw.get("displayName") or raw.get("display_name") or norm_id).strip()
    if display_name.lower().startswith("openrouter/"):
        display_name = display_name[len("openrouter/"):]

    score, roles, strengths = _heuristic_profile(norm_id, family, ctx, in_m, out_m, reasoning, open_w)
    is_free = in_m == 0.0 and out_m == 0.0

    return {
        "id": norm_id,
        "route_key": _resolve_route_key(norm_id, is_local=False),
        "openrouter_model": norm_id,
        "display_name": display_name,
        "provider_family": family,
        "context_tokens": ctx,
        "input_per_m": in_m,
        "output_per_m": out_m,
        "cache_read_per_m": cache_m,
        "reasoning": reasoning,
        "open_weights": open_w,
        "min_vram_gb": 0,
        "local_runtime": None,
        "is_local": False,
        "is_free": is_free,
        "source": "ccr",
        "quality_score": score,
        "roles_fit": roles,
        "strengths": strengths,
    }


def _load_ccr_file(path_obj):
    try:
        st = path_obj.stat()
    except OSError:
        return []
    cache_key = (str(path_obj), st.st_mtime_ns)
    with _CCR_CACHE_LOCK:
        cached = _CCR_FILE_CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        raw_text = path_obj.read_text(encoding="utf-8", errors="replace")
        parsed = json.loads(raw_text) if raw_text.strip() else None
    except (OSError, ValueError):
        return []

    raw_models = parsed.get("models") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
    if not isinstance(raw_models, list):
        return []

    records = []
    for item in raw_models:
        norm = _normalize_ccr_entry(item)
        if norm is not None:
            records.append(norm)

    with _CCR_CACHE_LOCK:
        _CCR_FILE_CACHE[cache_key] = records
    return records


def _parse_openrouter_api_models(raw_list):
    records = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or "").strip()
        if not raw_id or raw_id.endswith(":batch") or raw_id.startswith("~"):
            continue
        supported = item.get("supported_parameters")
        if isinstance(supported, list) and "tools" not in supported:
            continue
        norm_id = _normalize_openrouter_id(raw_id)
        if not norm_id or "/" not in norm_id:
            continue
        family = _normalize_provider_family("", norm_id)
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        try:
            in_m = round(float(pricing.get("prompt") or 0.0) * 1_000_000.0, 6)
            out_m = round(float(pricing.get("completion") or 0.0) * 1_000_000.0, 6)
            cache_m = round(float(pricing.get("input_cache_read") or 0.0) * 1_000_000.0, 6)
        except (TypeError, ValueError):
            in_m, out_m, cache_m = None, None, 0.0
        if in_m is not None and (in_m < 0 or out_m < 0):
            continue
        ctx = int(item.get("context_length") or 128_000)
        reasoning = isinstance(supported, list) and ("reasoning" in supported or "include_reasoning" in supported)
        display_name = str(item.get("name") or norm_id).strip()
        score, roles, strengths = _heuristic_profile(norm_id, family, ctx, in_m, out_m, reasoning, False)
        records.append({
            "id": norm_id,
            "route_key": _resolve_route_key(norm_id, is_local=False),
            "openrouter_model": norm_id,
            "display_name": display_name,
            "provider_family": family,
            "context_tokens": ctx,
            "input_per_m": in_m,
            "output_per_m": out_m,
            "cache_read_per_m": cache_m,
            "reasoning": reasoning,
            "open_weights": False,
            "min_vram_gb": 0,
            "local_runtime": None,
            "is_local": False,
            "is_free": bool(in_m == 0.0 and out_m == 0.0),
            "source": "openrouter_api",
            "quality_score": score,
            "roles_fit": roles,
            "strengths": strengths,
        })
    return records


def _load_or_refresh_openrouter_cache(refresh_remote, cache_path):
    target = pathlib.Path(cache_path) if cache_path is not None else _DEFAULT_CACHE_PATH
    if refresh_remote:
        req = urllib.request.Request(
            _OPENROUTER_MODELS_URL,
            method="GET",
            headers={"Accept": "application/json", "User-Agent": "WolfeDen-Recommender/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=_REMOTE_FETCH_TIMEOUT_S) as resp:
                body = resp.read(8 * 1024 * 1024).decode("utf-8", errors="replace")
                parsed = json.loads(body) if body.strip() else {}
                raw_data = parsed.get("data") if isinstance(parsed, dict) else []
                if isinstance(raw_data, list) and raw_data:
                    normalized = _parse_openrouter_api_models(raw_data)
                    if normalized:
                        try:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
                            payload = json.dumps(
                                {"fetched_at": time.time(), "models": normalized},
                                indent=2,
                                ensure_ascii=False,
                            ) + "\n"
                            tmp.write_text(payload, encoding="utf-8", newline="\n")
                            tmp.replace(target)
                        except OSError:
                            pass
                        return normalized, "openrouter_api"
        except (urllib.error.URLError, OSError, ValueError, TimeoutError):
            pass

    if target.is_file():
        try:
            st = target.stat()
            parsed = json.loads(target.read_text(encoding="utf-8", errors="replace"))
            fetched_at = float(parsed.get("fetched_at") or st.st_mtime) if isinstance(parsed, dict) else st.st_mtime
            if refresh_remote or (time.time() - fetched_at) < _CACHE_TTL_SECONDS:
                models = parsed.get("models") if isinstance(parsed, dict) else None
                if isinstance(models, list) and models:
                    return models, "openrouter_cache"
        except (OSError, ValueError, TypeError):
            pass

    return [], None


def _merge_record(base, incoming, prefer_incoming_pricing=True):
    merged = dict(base)
    if prefer_incoming_pricing and incoming.get("input_per_m") is not None and incoming.get("output_per_m") is not None:
        merged["input_per_m"] = float(incoming["input_per_m"])
        merged["output_per_m"] = float(incoming["output_per_m"])
        merged["cache_read_per_m"] = float(incoming.get("cache_read_per_m") or 0.0)
        merged["is_free"] = merged["input_per_m"] == 0.0 and merged["output_per_m"] == 0.0
    if incoming.get("context_tokens", 0) > merged.get("context_tokens", 0):
        merged["context_tokens"] = int(incoming["context_tokens"])
    if incoming.get("source") == "curated":
        # Curated entries carry authoritative role fits, quality scores, route aliases, and strengths.
        merged["quality_score"] = incoming["quality_score"]
        merged["roles_fit"] = list(incoming["roles_fit"])
        merged["strengths"] = incoming["strengths"]
        merged["route_key"] = incoming["route_key"]
        merged["display_name"] = incoming["display_name"]
        merged["min_vram_gb"] = incoming["min_vram_gb"]
        merged["local_runtime"] = incoming["local_runtime"]
        merged["is_local"] = incoming["is_local"]
        if merged.get("input_per_m") is None:
            merged["input_per_m"] = incoming["input_per_m"]
            merged["output_per_m"] = incoming["output_per_m"]
            merged["cache_read_per_m"] = incoming["cache_read_per_m"]
            merged["is_free"] = incoming["is_free"]
        merged["source"] = f"{base['source']}+curated" if base.get("source") != "curated" else "curated"
    return merged


def load_model_catalog(refresh_remote=False, ccr_paths=None, cache_path=None):
    """Merge CCR catalog, optional OpenRouter API cache, and curated frontier/local library."""
    by_id = {}
    sources_used = []

    scan_paths = [pathlib.Path(p) for p in ccr_paths] if ccr_paths is not None else _default_ccr_paths()
    ccr_loaded = False
    for path_obj in scan_paths:
        entries = _load_ccr_file(path_obj)
        if entries:
            ccr_loaded = True
        for rec in entries:
            mid = rec["id"]
            if mid not in by_id:
                by_id[mid] = rec
            else:
                by_id[mid] = _merge_record(by_id[mid], rec, prefer_incoming_pricing=(by_id[mid].get("input_per_m") is None))
    if ccr_loaded:
        sources_used.append("ccr")

    remote_records, remote_src = _load_or_refresh_openrouter_cache(refresh_remote=refresh_remote, cache_path=cache_path)
    if remote_records:
        if remote_src:
            sources_used.append(remote_src)
        for rec in remote_records:
            mid = rec["id"]
            if mid not in by_id:
                by_id[mid] = rec
            else:
                by_id[mid] = _merge_record(by_id[mid], rec, prefer_incoming_pricing=True)

    curated = _build_curated_records()
    sources_used.append("curated")
    for rec in curated:
        mid = rec["id"]
        if mid not in by_id:
            by_id[mid] = rec
        else:
            by_id[mid] = _merge_record(by_id[mid], rec, prefer_incoming_pricing=False)

    models = []
    for rec in by_id.values():
        # Skip dynamic CCR entries that lack any usable pricing and are not local/free.
        if rec.get("input_per_m") is None or rec.get("output_per_m") is None:
            continue
        models.append(rec)

    models.sort(key=lambda m: (-m["quality_score"], m["input_per_m"], m["id"]))

    openrouter_count = sum(1 for m in models if not m["is_local"] and m["openrouter_model"])
    local_count = sum(1 for m in models if m["is_local"])

    return {
        "models": models,
        "stats": {
            "total_models": len(models),
            "openrouter_count": openrouter_count,
            "local_count": local_count,
            "sources_used": sources_used,
        },
    }


def _weekly_role_cost(model, role_tokens):
    if model.get("is_local") or model.get("is_free"):
        return 0.0
    in_m, out_m, cache_m = role_tokens
    in_p = float(model.get("input_per_m") or 0.0)
    out_p = float(model.get("output_per_m") or 0.0)
    cache_p = float(model.get("cache_read_per_m") or 0.0)
    return (in_m * in_p) + (out_m * out_p) + (cache_m * cache_p)


def _suggest_vllm_ctx(effective_vram_gb):
    if effective_vram_gb >= 24:
        return 65536
    if effective_vram_gb >= 16:
        return 32768
    if effective_vram_gb >= 8:
        return 16384
    if effective_vram_gb >= 4:
        return 8192
    return 4096


def _choose_local_runtime(hardware, preferred_cloud):
    lr = hardware.get("local_runtimes") or {}
    basalt_up = bool((lr.get("basalt") or {}).get("available"))
    vllm_up = bool((lr.get("vllm") or {}).get("available"))
    eff_vram = float(hardware.get("effective_vram_gb") or 0.0)

    if basalt_up:
        return "basalt"
    if vllm_up:
        return "vllm"
    if eff_vram >= 20 or preferred_cloud == "local_only":
        return "basalt"
    return "none"


_EXCLUDED_FAMILIES_BY_CLOUD = {
    "antigravity": frozenset({"openai", "anthropic"}),
    "codex": frozenset({"google", "anthropic"}),
    "claude": frozenset({"openai", "google"}),
}

_PRIMARY_FAMILY_BY_CLOUD = {
    "claude": "anthropic",
    "antigravity": "google",
    "codex": "openai",
}


def _score_candidate(model, role, workload_tokens, preferred_cloud, hardware, preferred_runtime, weekly_budget):
    eff_vram = float(hardware.get("effective_vram_gb") or 0.0)
    fam = model.get("provider_family")
    if model["is_local"]:
        if model["min_vram_gb"] > eff_vram:
            return None
        if preferred_cloud != "local_only" and role in ("alpha", "beta", "reviewer"):
            return None
    elif fam in _EXCLUDED_FAMILIES_BY_CLOUD.get(preferred_cloud, ()):
        return None

    if preferred_cloud == "local_only" and not model["is_local"]:
        return None

    score = float(model["quality_score"])
    roles_fit = model.get("roles_fit") or []
    if role in roles_fit:
        score += 14.0
    if roles_fit and roles_fit[0] == role:
        score += 5.0

    ctx = int(model.get("context_tokens") or 0)
    if role in ("alpha", "beta", "reviewer", "scout"):
        if ctx >= 1_000_000:
            score += 5.0
        elif ctx >= 256_000:
            score += 2.5

    if role in ("alpha", "beta", "reviewer") and model.get("reasoning"):
        score += 6.0

    rk = model.get("route_key", "")
    if preferred_cloud == "claude":
        if fam == "anthropic":
            score += 24.0 if role in ("alpha", "beta", "reviewer") else 6.0
    elif preferred_cloud == "antigravity":
        if fam == "google" and not model["is_local"]:
            score += 28.0 if role in ("alpha", "beta", "reviewer", "pup") else 8.0
    elif preferred_cloud == "codex":
        if fam == "openai":
            score += 28.0 if role in ("alpha", "beta", "reviewer", "pup") else 10.0
    elif preferred_cloud == "openrouter":
        if rk.startswith("OpenRouter/") or rk in ("qwen4", "deepseek", "glm", "glm-pro"):
            score += 10.0
        elif rk in ("claude-opus", "claude-sonnet"):
            score -= 10.0

    # Default cloud fallback preference: without a 24GB+ local GPU, qwen4 fronts
    # the high-volume worker roles ahead of deepseek/glm.
    if (
        rk == "qwen4"
        and not model["is_local"]
        and preferred_cloud in ("auto", "claude", "openrouter")
        and eff_vram < 20
    ):
        if role == "scout":
            score += 4.0
        elif role == "pup":
            score += 2.0

    # Local runtime bonus for scout when hardware comfortably fits it; keep pup cloud-first unless budget forces local.
    if model["is_local"]:
        lr = hardware.get("local_runtimes") or {}
        rt_up = bool((lr.get(model.get("local_runtime") or "") or {}).get("available"))
        if role == "scout":
            score += 22.0 if rt_up else 14.0
            if model.get("local_runtime") == preferred_runtime:
                score += 4.0
        elif role == "pup" and preferred_cloud != "local_only":
            score -= 6.0
        elif preferred_cloud == "local_only":
            score += 15.0

    # Prefer reliable production frontier models over rate-limited :free endpoints whenever budget allows.
    if weekly_budget >= 2.0 and preferred_cloud != "local_only" and model.get("is_free") and not model["is_local"]:
        score -= 20.0

    # Normalize cost against budget so high-budget users keep flagship quality while tight budgets favor value.
    cost = _weekly_role_cost(model, workload_tokens[role])
    budget_scale = max(5.0, weekly_budget)
    role_share = {"alpha": 0.30, "beta": 0.32, "reviewer": 0.35, "pup": 0.70, "scout": 0.90}[role]
    cost_ratio = cost / budget_scale
    score -= cost_ratio * 12.0 * role_share
    return score


def _explain_pick(model, role, preferred_cloud):
    if model["is_local"]:
        if model["min_vram_gb"] == 0:
            return "Zero-cost CPU-capable local model"
        return f"Zero-cost local {model['local_runtime']} model ({model['min_vram_gb']}GB+ VRAM)"
    if model["is_free"]:
        return f"Free-tier {model['provider_family']} model ({model['context_tokens'] // 1000}k ctx)"
    if role == "alpha":
        return f"Top {model['provider_family']} reasoning & architecture ({model['strengths']})"
    if role == "reviewer":
        return f"High-rigor review & plan verification ({model['strengths']})"
    if role == "beta":
        return f"Strong coding balance (${model['input_per_m']:.2f}/${model['output_per_m']:.2f} per 1M)"
    if role == "pup":
        return f"High-throughput low-cost builder (${model['input_per_m']:.3g}/${model['output_per_m']:.3g} per 1M)"
    return f"Fast long-context scout (${model['input_per_m']:.3g}/${model['output_per_m']:.3g} per 1M)"


def _build_diverse_alternatives(ranked, chosen_id, role, workload_tokens, preferred_cloud, limit=4):
    selected = []
    seen_ids = {chosen_id}
    seen_families = set()
    primary_fam = _PRIMARY_FAMILY_BY_CLOUD.get(preferred_cloud)

    # Pass 0: for dedicated cloud ecosystems (Gemini / Codex / Claude), surface same-family tiers first.
    if primary_fam and role != "scout":
        for _, model in ranked:
            if model["id"] in seen_ids or model["is_local"]:
                continue
            if model.get("provider_family") != primary_fam:
                continue
            selected.append(model)
            seen_ids.add(model["id"])
            if len(selected) >= limit:
                break

    # Pass 1: pick highest-scored model from distinct provider families.
    if len(selected) < limit:
        for _, model in ranked:
            if model["id"] in seen_ids:
                continue
            fam = model["provider_family"]
            if fam in seen_families:
                continue
            selected.append(model)
            seen_ids.add(model["id"])
            seen_families.add(fam)
            if len(selected) >= limit:
                break

    # Pass 2: fill remaining slots with next highest-scored candidates.
    if len(selected) < limit:
        for _, model in ranked:
            if model["id"] in seen_ids:
                continue
            selected.append(model)
            seen_ids.add(model["id"])
            if len(selected) >= limit:
                break

    out = []
    for model in selected:
        alt_weekly = round(_weekly_role_cost(model, workload_tokens[role]), 2)
        out.append({
            "route_key": model["route_key"],
            "model_id": model["id"],
            "display_name": model["display_name"],
            "provider_family": model["provider_family"],
            "is_local": bool(model.get("is_local")),
            "input_per_m": model["input_per_m"],
            "output_per_m": model["output_per_m"],
            "context_tokens": model["context_tokens"],
            "weekly_cost_usd": alt_weekly,
            "monthly_cost_usd": round(alt_weekly * WEEKS_PER_MONTH, 2),
            "why": _explain_pick(model, role, preferred_cloud),
        })
    return out


def recommend_pack_config(
    workload="medium",
    budget_amount=50.0,
    budget_period="monthly",
    preferred_cloud="auto",
    hardware=None,
    refresh_remote=False,
    ccr_paths=None,
):
    """Recommend a 5-role Wolfepack profile, alternatives, and cost estimate."""
    w_key = str(workload or "medium").strip().lower()
    if w_key not in VALID_WORKLOADS:
        raise ValueError(f"Invalid workload '{workload}'; expected one of {VALID_WORKLOADS}")

    p_key = str(budget_period or "monthly").strip().lower()
    if p_key not in VALID_BUDGET_PERIODS:
        raise ValueError(f"Invalid budget_period '{budget_period}'; expected one of {VALID_BUDGET_PERIODS}")

    c_key = str(preferred_cloud or "auto").strip().lower()
    if c_key not in VALID_PREFERRED_CLOUDS:
        raise ValueError(f"Invalid preferred_cloud '{preferred_cloud}'; expected one of {VALID_PREFERRED_CLOUDS}")

    budget_val = max(0.0, float(budget_amount or 0.0))
    weekly_budget = budget_val if p_key == "weekly" else (budget_val / WEEKS_PER_MONTH)
    monthly_budget = (budget_val * WEEKS_PER_MONTH) if p_key == "weekly" else budget_val

    if isinstance(hardware, dict) and "tier" in hardware and "effective_vram_gb" in hardware:
        hw = hardware
    else:
        hw = detect_hardware(hardware_override=hardware)

    catalog = load_model_catalog(refresh_remote=refresh_remote, ccr_paths=ccr_paths)
    models = catalog["models"]
    workload_tokens = WORKLOAD_TOKEN_PROFILES[w_key]
    preferred_runtime = _choose_local_runtime(hw, c_key)
    suggested_ctx = _suggest_vllm_ctx(hw["effective_vram_gb"])

    ranked_by_role = {}
    picks = {}
    for role in SLOT_ROLES:
        scored = []
        for model in models:
            sc = _score_candidate(model, role, workload_tokens, c_key, hw, preferred_runtime, weekly_budget)
            if sc is not None:
                scored.append((sc, model))
        scored.sort(key=lambda pair: (-pair[0], _weekly_role_cost(pair[1], workload_tokens[role])))
        if not scored:
            # Ultimate safety fallback to CPU-safe local model.
            fallback_m = next((m for m in models if m["is_local"] and m["min_vram_gb"] == 0), models[0])
            scored = [(0.0, fallback_m)]
        ranked_by_role[role] = scored
        picks[role] = scored[0][1]

    # Budget-aware greedy downgrade from highest-volume/lowest-leverage roles first.
    def _total_weekly(current_picks):
        return sum(_weekly_role_cost(current_picks[r], workload_tokens[r]) for r in SLOT_ROLES)

    if _total_weekly(picks) > weekly_budget:
        # Downgrade high-volume roles first; protect Alpha & Director-level Betas ahead of Reviewers.
        stage_groups = (
            ("scout", "pup"),
            ("scout", "pup", "reviewer"),
            ("scout", "pup", "reviewer", "beta"),
            ("scout", "pup", "reviewer", "beta", "alpha"),
        )
        for active_roles in stage_groups:
            for _ in range(30):
                cur_total = _total_weekly(picks)
                if cur_total <= weekly_budget:
                    break
                gap = cur_total - weekly_budget
                best_swap = None
                best_metric = None
                for role in active_roles:
                    cur_m = picks[role]
                    cur_cost = _weekly_role_cost(cur_m, workload_tokens[role])
                    if cur_cost <= 0.0:
                        continue
                    cur_sc = next(
                        (s for s, m in ranked_by_role[role] if m["id"] == cur_m["id"]),
                        cur_m["quality_score"],
                    )
                    for sc, cand in ranked_by_role[role]:
                        cand_cost = _weekly_role_cost(cand, workload_tokens[role])
                        if cand_cost >= cur_cost - 1e-6:
                            continue
                        if (
                            weekly_budget >= 2.0
                            and cand.get("is_free")
                            and not cand.get("is_local")
                            and active_roles != stage_groups[-1]
                        ):
                            continue
                        savings = cur_cost - cand_cost
                        # Prefer stepping down gracefully one tier rather than jumping to $0 unless needed.
                        useful_savings = min(savings, gap)
                        penalty = max(0.25, cur_sc - sc)
                        if (
                            role in ("alpha", "beta", "reviewer", "pup")
                            and c_key in ("claude", "antigravity", "codex")
                            and cur_m["provider_family"] != cand["provider_family"]
                        ):
                            penalty += 14.0
                        if (
                            weekly_budget >= 2.0
                            and c_key != "local_only"
                            and cand.get("is_free")
                            and not cand.get("is_local")
                        ):
                            penalty += 30.0
                        metric = penalty / max(0.05, useful_savings)
                        if best_metric is None or metric < best_metric:
                            best_metric = metric
                            best_swap = (role, cand)
                if best_swap is None:
                    break
                picks[best_swap[0]] = best_swap[1]
            if _total_weekly(picks) <= weekly_budget:
                break

    # Refill pass: after shedding excess spend, upgrade high-leverage roles cleanly within remaining budget.
    if weekly_budget > 0.0 and preferred_cloud != "local_only":
        for _ in range(2):
            improved = False
            for role in ("pup", "scout", "alpha", "beta", "reviewer"):
                cur_m = picks[role]
                cur_sc = next(
                    (s for s, m in ranked_by_role[role] if m["id"] == cur_m["id"]),
                    float(cur_m.get("quality_score") or 0.0),
                )
                others_cost = _total_weekly(picks) - _weekly_role_cost(cur_m, workload_tokens[role])
                for sc, cand in ranked_by_role[role]:
                    if cand["id"] == cur_m["id"]:
                        break
                    if sc <= cur_sc + 0.5:
                        continue
                    cand_total = others_cost + _weekly_role_cost(cand, workload_tokens[role])
                    if cand_total <= weekly_budget:
                        picks[role] = cand
                        improved = True
                        break
            if not improved:
                break

    weekly_usd = round(_total_weekly(picks), 2)
    monthly_usd = round(weekly_usd * WEEKS_PER_MONTH, 2)

    if weekly_budget <= 0.0:
        budget_fit = "under" if weekly_usd == 0.0 else "over"
    elif weekly_usd <= weekly_budget * 0.90:
        budget_fit = "under"
    elif weekly_usd <= weekly_budget * 1.10:
        budget_fit = "tight"
    else:
        budget_fit = "over"

    # Baseline all-flagship comparison using top flagship pricing ($4 in / $20 out / $0.20 cache).
    flagship_baseline = {
        "input_per_m": 4.0,
        "output_per_m": 20.0,
        "cache_read_per_m": 0.2,
        "is_local": False,
        "is_free": False,
    }
    flagship_weekly = sum(_weekly_role_cost(flagship_baseline, workload_tokens[r]) for r in SLOT_ROLES)
    if flagship_weekly > 0:
        savings_pct = round(max(0.0, (1.0 - (weekly_usd / flagship_weekly)) * 100.0), 1)
    else:
        savings_pct = 0.0

    parallel_map = WORKLOAD_PARALLEL_AGENTS[w_key]
    total_parallel = sum(parallel_map.values())
    role_breakdown = {}
    for role in SLOT_ROLES:
        chosen = picks[role]
        role_weekly = round(_weekly_role_cost(chosen, workload_tokens[role]), 2)
        role_breakdown[role] = {
            "route_key": chosen["route_key"],
            "model_id": chosen["id"],
            "display_name": chosen["display_name"],
            "provider_family": chosen["provider_family"],
            "is_local": bool(chosen.get("is_local")),
            "input_per_m": chosen["input_per_m"],
            "output_per_m": chosen["output_per_m"],
            "context_tokens": chosen["context_tokens"],
            "weekly_cost_usd": role_weekly,
            "monthly_cost_usd": round(role_weekly * WEEKS_PER_MONTH, 2),
            "parallel_agents": parallel_map[role],
            "weekly_tokens_m": {
                "input": workload_tokens[role][0],
                "output": workload_tokens[role][1],
                "cache_read": workload_tokens[role][2],
            },
            "why": _explain_pick(chosen, role, c_key),
            "alternatives": _build_diverse_alternatives(
                ranked_by_role[role],
                chosen["id"],
                role,
                workload_tokens,
                c_key,
                limit=4,
            ),
        }

    icon_map = {
        "auto": ("layers", "#b494ef"),
        "claude": ("wolf", "#e89c52"),
        "antigravity": ("spark", "#5bc0eb"),
        "codex": ("bolt", "#6bc48c"),
        "openrouter": ("layers", "#e89c52"),
        "local_only": ("layers", "#6bc48c"),
    }
    icon, color = icon_map[c_key]
    failover = "swap_neon" if c_key == "codex" else ("swap_codex" if c_key == "antigravity" else "low_spend")
    budget_label = f"${int(budget_val)}/{'wk' if p_key == 'weekly' else 'mo'}"

    recommended_profile = {
        "id": f"rec-{c_key}-{w_key}",
        "name": f"Recommended · {c_key.replace('_', ' ').title()} ({w_key.title()}, {budget_label})",
        "icon": icon,
        "color": color,
        "slots": {role: role_breakdown[role]["route_key"] for role in SLOT_ROLES},
        "failover": failover,
        "isolated": c_key in ("antigravity", "codex"),
    }

    warnings = []
    setup_tips = []

    if budget_fit == "over":
        warnings.append(
            f"Estimated spend (${monthly_usd:.2f}/mo) exceeds your ${monthly_budget:.2f}/mo target at {w_key} volume."
        )
    if c_key == "local_only" and hw["tier"] == "cpu_only":
        warnings.append(
            "CPU-only hardware limits local execution to small models (e.g. qwen3:4b); expect slower responses and 8k context."
        )
        setup_tips.append(
            "Consider OpenRouter free-tier models (gemma-4-31b-it:free) if you have internet access, "
            "or qwen4 (OpenRouter/qwen/qwen4-35b-a3b, $0.02/$0.15 per 1M) as the default cloud "
            "fallback before deepseek / glm."
        )
    if c_key == "claude" and any(picks[r]["provider_family"] == "anthropic" for r in ("alpha", "beta")):
        setup_tips.append("If using a Claude Pro/Max subscription, native claude-opus/claude-sonnet usage avoids per-token API fees.")

    lr = hw.get("local_runtimes") or {}
    if hw["effective_vram_gb"] >= 8 and preferred_runtime != "none":
        if not (lr.get(preferred_runtime) or {}).get("available"):
            if preferred_runtime == "basalt":
                setup_tips.append(
                    "Start local Basalt on :8085 (scripts/start-basalt.ps1) to offload scout/pup tasks at $0."
                )
            elif preferred_runtime == "vllm":
                setup_tips.append(
                    f"Start local vLLM on :8100 with --max-model-len {suggested_ctx} to offload scout tasks at $0."
                )
            else:
                setup_tips.append(
                    f"Start Basalt on :8085 or vLLM on :8100 (context {suggested_ctx}) to run local scout/pup models at $0."
                )
    if hw["effective_vram_gb"] < 20 and c_key != "local_only":
        setup_tips.append(
            "Without a 24GB+ local GPU, Pups/Scouts default to qwen4 "
            "(OpenRouter/qwen/qwen4-35b-a3b, ~$0.02/$0.15 per 1M), falling back to deepseek and glm."
        )
    if any(
        role_breakdown[r]["route_key"].startswith("OpenRouter/")
        or role_breakdown[r]["route_key"] in ("qwen4", "deepseek", "glm", "glm-pro")
        for r in SLOT_ROLES
    ):
        setup_tips.append("Ensure OPENROUTER_API_KEY is configured in your CCR config for OpenRouter/* routes.")

    return {
        "hardware": hw,
        "catalog_stats": catalog["stats"],
        "workload": w_key,
        "parallel_agents": dict(parallel_map),
        "total_parallel_agents": total_parallel,
        "budget": {
            "amount": round(budget_val, 2),
            "period": p_key,
            "weekly_usd": round(weekly_budget, 2),
            "monthly_usd": round(monthly_budget, 2),
        },
        "preferred_cloud": c_key,
        "suggested_vllm_ctx": suggested_ctx,
        "local_runtime": preferred_runtime,
        "cloud_fallback_chain": ["qwen4", "deepseek", "glm"],
        "recommended_profile": recommended_profile,
        "role_breakdown": role_breakdown,
        "estimated_cost": {
            "weekly_usd": weekly_usd,
            "monthly_usd": monthly_usd,
            "budget_fit": budget_fit,
            "savings_vs_all_flagship_pct": savings_pct,
            "flagship_baseline_weekly_usd": round(flagship_weekly, 2),
        },
        "warnings": warnings,
        "setup_tips": setup_tips,
    }


__all__ = [
    "SLOT_ROLES",
    "VALID_BUDGET_PERIODS",
    "VALID_PREFERRED_CLOUDS",
    "VALID_WORKLOADS",
    "WORKLOAD_PARALLEL_AGENTS",
    "WORKLOAD_TOKEN_PROFILES",
    "detect_hardware",
    "load_model_catalog",
    "recommend_pack_config",
]
