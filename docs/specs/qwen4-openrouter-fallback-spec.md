# Spec: Qwen4 via OpenRouter (`qwen4`) + Default Fallback Chain + Wiki Update

- **Requested by:** Dion (CEO), coordinated via Den Lead Sara (`#den`) -> Torin (`#wolfepack-neon`)
- **Worktree:** `C:\code\wolfepack-wt\qwen4-openrouter-fallback` (branch `sara/qwen4-openrouter-fallback`, cut from `ab0ad2b`)
- **Verified Live OpenRouter Slug:**
  - `qwen/qwen4-35b-a3b` (`Qwen: Qwen4 35B A3B`) — live pricing on OpenRouter: **`$0.02 / 1M` input**, **`$0.15 / 1M` output**.
  - Short alias across WolfePack: **`qwen4`** -> **`OpenRouter/qwen/qwen4-35b-a3b`**.

---

## Requirements

1. **Add `qwen4` (`OpenRouter/qwen/qwen4-35b-a3b`) everywhere Pup/OpenRouter models are registered:**
   - `packages/wolfeden/providers.py`:
     - Register `"qwen4"` in `PROVIDER_MODELS` (`provider_id: "openrouter"`, `openrouter_model: "OpenRouter/qwen/qwen4-35b-a3b"`, `label: "Qwen4 35B-A3B (OpenRouter)"`, pricing `$0.02 / $0.15` per 1M tokens, `is_local: False`).
     - Set **Qwen4 via OpenRouter (`qwen4` / `OpenRouter/qwen/qwen4-35b-a3b`) as the default cloud fallback first**, followed by **`deepseek`** (`OpenRouter/deepseek/deepseek-v4.1-flash`) and then **`glm`** (`OpenRouter/z-ai/glm-5.3-flash` / `glm-5.4`) if Qwen4 fails.
     - Update `DEFAULT_ROUTING_POLICY["closest_model_order"]`, `DEFAULT_FAILOVER_POLICY` / `low_spend` fallback defaults, and any fallback helper chains in `providers.py` accordingly.
   - `packages/wolfeden/ccr_manager.py`:
     - Include `qwen/qwen4-35b-a3b` in CCR OpenRouter schema/model routing defaults so CCR routes `OpenRouter/qwen/qwen4-35b-a3b` out of the box.
   - `packages/wolfeden/recommender.py`:
     - Update `howl setup --recommend` / Smart Pack Advisor so no-GPU / laptop setups (and local-GPU fallbacks) recommend **`qwen4` (OpenRouter)** first, falling back to `deepseek` / `glm`.
   - `packages/howl/internal/config/config.go` & `packages/howl/cmd/run.go` & `packages/howl/internal/runner/`:
     - Add `"qwen4": "OpenRouter/qwen/qwen4-35b-a3b"` to `BuiltinRouteKeys`.
     - Update `howl run --help` / `--help-models` and any Pup fallback/low-spend chain (`qwen4` -> `deepseek` -> `glm`).
     - Run `go test ./...` in `packages/howl` and rebuild/install `howl` binary if applicable.
   - `packages/packrun/packrun.ps1`:
     - Add `qwen4` to the `[ValidatePattern]` regex, the route map (`"qwen4" = "OpenRouter/qwen/qwen4-35b-a3b"`), and Low-Spend Mode / default fallback routing (`qwen4` -> `deepseek` -> `glm`).
   - `skills/delegate-worker/SKILL.md`:
     - Document `qwen4` (OpenRouter `qwen/qwen4-35b-a3b`) as an OpenRouter Pup option and default fallback before `deepseek` and `glm`, then run `python C:/code/wolfepack/scripts/sync-skills.py` and `--check` (Standing Rule #3).

2. **Update Documentation & Publish GitHub Wiki:**
   - Update `docs/wiki/Near-100-Uptime-at-Low-Cost.md` (especially **#dont-have-an-rtx-5090-yet-no-problem**, **Pack Failover / 3-Stage Routing**, and the Pack Profiles/fallback mentions) so users without an RTX 5090 know they can run the exact same **Qwen4-35B-A3B** via OpenRouter (`qwen4` / `qwen/qwen4-35b-a3b`, ~$0.02/1M in, $0.15/1M out) as the default fallback, automatically falling through to **DeepSeek V4.1 Flash** or **GLM-5.3 Flash / GLM-5.4** if Qwen4 fails.
   - Publish the updated wiki page to `https://github.com/dion-hagan/wolfepack/wiki/Near-100-Uptime-at-Low-Cost` (using the repo's wiki publish script, e.g. `scripts/publish-wiki.py`).

3. **Verification & Landing:**
   - Add targeted unit tests (`tests/test_qwen4_openrouter_fallback.py`) covering `qwen4` model resolution, CCR schema inclusion, recommender no-GPU recommendation, and default fallback ordering (`qwen4` -> `deepseek` -> `glm`).
   - Run `CI_COMMAND`, all affected pytest suites (zero regressions), and `go test ./...` in `packages/howl`.
   - Merge to `main`, push, publish wiki, and reply to `#den` with commit SHA + test summary + live wiki URL confirmation.
