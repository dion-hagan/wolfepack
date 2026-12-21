package runner

import (
	"net/url"
	"os"
	"strings"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

// IsBasaltEndpointURL reports whether raw points at the local Basalt server
// (default :8085 or the configured WOLFEPACK_BASALT_URL / BASALT_URL host:port).
func IsBasaltEndpointURL(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false
	}
	parseHostPort := func(u string) (string, string) {
		cand := strings.TrimSpace(u)
		if cand == "" {
			return "", ""
		}
		if !strings.Contains(cand, "://") {
			cand = "http://" + cand
		}
		parsed, err := url.Parse(cand)
		if err != nil {
			return "", ""
		}
		return strings.ToLower(parsed.Hostname()), parsed.Port()
	}
	host, port := parseHostPort(trimmed)
	if port == "8085" {
		return true
	}
	cfgHost, cfgPort := parseHostPort(config.BasaltBaseURL())
	if host != "" && cfgHost != "" && host == cfgHost && port != "" && port == cfgPort {
		return true
	}
	return false
}

// BasaltEndpointFromEnv returns ANTHROPIC_BASE_URL when it points at a Basalt
// endpoint (e.g. direct-Anthropic or :8085 routing), or "" otherwise.
func BasaltEndpointFromEnv() string {
	for _, key := range []string{"ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"} {
		val := strings.TrimSpace(os.Getenv(key))
		if IsBasaltEndpointURL(val) {
			return val
		}
	}
	return ""
}

// IsBasaltExecution reports whether a run targets local Basalt based on its
// requested model alias, resolved route, or provider/endpoint hint. A leaked
// Basalt endpoint URL never overrides a known non-Basalt platform.
func IsBasaltExecution(model, resolvedModel, providerOrEndpoint string) bool {
	if ModelPlatform(model) == "local-basalt" || ModelPlatform(resolvedModel) == "local-basalt" {
		return true
	}
	p := strings.ToLower(strings.TrimSpace(providerOrEndpoint))
	if p == "basalt" || p == "local-basalt" || p == "local basalt" {
		return true
	}
	if IsBasaltEndpointURL(providerOrEndpoint) {
		for _, m := range []string{model, resolvedModel} {
			switch ModelPlatform(m) {
			case "claude", "antigravity", "codex", "local-vllm", "openrouter":
				return false
			}
		}
		return true
	}
	return false
}

// isNonBasaltCloudModel reports whether a backend-reported model id is clearly
// a non-Basalt provider route or native cloud model (which must be preserved as
// a genuine model mismatch rather than rewritten to basalt/<id>).
func isNonBasaltCloudModel(trimmed string) bool {
	if strings.Contains(trimmed, "/") {
		return true
	}
	low := strings.ToLower(trimmed)
	for _, prefix := range []string{"claude-", "gemini-", "gpt-", "o1-", "o3-", "o4-"} {
		if strings.HasPrefix(low, prefix) {
			return true
		}
	}
	return false
}

// NormalizeBasaltModelID normalizes a backend-reported actual_model (or
// resolved_model) for local-basalt executions to canonical "basalt/<id>" form
// (e.g. bare "qwen4-35b-a3b" -> "basalt/qwen4-35b-a3b", preserving any custom
// model suffix served by Basalt and normalizing "Basalt/<id>" prefix casing).
// Non-Basalt runs and genuine non-Basalt cloud mismatches pass through unchanged.
func NormalizeBasaltModelID(raw, requestedModel, resolvedModel, providerOrEndpoint string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || strings.EqualFold(trimmed, "<synthetic>") {
		return ""
	}
	if len(trimmed) > len("basalt/") && strings.EqualFold(trimmed[:len("basalt/")], "basalt/") {
		suffix := strings.TrimSpace(trimmed[len("basalt/"):])
		if suffix == "" {
			return ""
		}
		return "basalt/" + suffix
	}
	if !IsBasaltExecution(requestedModel, resolvedModel, providerOrEndpoint) {
		return trimmed
	}
	if strings.EqualFold(trimmed, "local-basalt") {
		rm := strings.TrimSpace(resolvedModel)
		if len(rm) > len("basalt/") && strings.EqualFold(rm[:len("basalt/")], "basalt/") {
			if suffix := strings.TrimSpace(rm[len("basalt/"):]); suffix != "" {
				return "basalt/" + suffix
			}
		}
		return "basalt/qwen4-35b-a3b"
	}
	if isNonBasaltCloudModel(trimmed) {
		return trimmed
	}
	return "basalt/" + trimmed
}

// NormalizeBasaltResolvedModel returns the canonical resolved_model for
// meta.json when a run executes on local-basalt (e.g. normalizing bare or
// mixed-case Basalt IDs to "basalt/<id>"), leaving non-Basalt runs unchanged.
func NormalizeBasaltResolvedModel(requestedModel, resolvedModel, providerOrEndpoint string) string {
	if !IsBasaltExecution(requestedModel, resolvedModel, providerOrEndpoint) {
		return resolvedModel
	}
	rm := strings.TrimSpace(resolvedModel)
	if rm == "" {
		return "basalt/qwen4-35b-a3b"
	}
	if norm := NormalizeBasaltModelID(rm, requestedModel, resolvedModel, providerOrEndpoint); norm != "" {
		return norm
	}
	return "basalt/qwen4-35b-a3b"
}

// extractStreamEventModel returns (model, authoritative) from one parsed JSON
// stream event. Assistant message.model is authoritative runtime ground truth;
// system/init model and single-key result.modelUsage act as early/fallback hints.
func extractStreamEventModel(ev map[string]interface{}) (string, bool) {
	evType, _ := ev["type"].(string)
	switch evType {
	case "assistant":
		if msg, ok := ev["message"].(map[string]interface{}); ok {
			if m, ok := msg["model"].(string); ok {
				m = strings.TrimSpace(m)
				if m != "" && !strings.EqualFold(m, "<synthetic>") {
					return m, true
				}
			}
		}
	case "system":
		if subtype, _ := ev["subtype"].(string); subtype == "init" {
			if m, ok := ev["model"].(string); ok {
				m = strings.TrimSpace(m)
				if m != "" && !strings.EqualFold(m, "<synthetic>") {
					return m, false
				}
			}
		}
	case "result":
		if mu, ok := ev["modelUsage"].(map[string]interface{}); ok && len(mu) == 1 {
			for k := range mu {
				m := strings.TrimSpace(k)
				if m != "" && !strings.EqualFold(m, "<synthetic>") {
					return m, false
				}
			}
		}
	}
	return "", false
}
