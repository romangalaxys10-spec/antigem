package agentshub

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// Provider is one custom AI endpoint in the hub registry. Kind is "openai"
// (chat/completions, also Codex) or "anthropic" (messages, also Claude Code).
type Provider struct {
	ID            string   `json:"id"`
	Name          string   `json:"name"`
	Kind          string   `json:"kind"`
	BaseURL       string   `json:"base_url"`
	APIKey        string   `json:"api_key,omitempty"`
	Models        []string `json:"models"`
	DefaultModel  string   `json:"default_model,omitempty"`
	ClaudePrimary bool     `json:"claude_primary,omitempty"`
	Source        string   `json:"source,omitempty"` // opencode | claude | codex | hub
}

type opencodeCustomProvider struct {
	ID      string   `json:"id"`
	Name    string   `json:"name"`
	Kind    string   `json:"kind"`
	BaseURL string   `json:"base_url"`
	APIKey  string   `json:"api_key,omitempty"`
	Headers map[string]string `json:"headers,omitempty"`
	Models  []struct {
		ID            string `json:"id"`
		Name          string `json:"name,omitempty"`
		ContextLength int64  `json:"context_length,omitempty"`
		MaxOutput     int64  `json:"max_output_tokens,omitempty"`
		Reasoning     bool   `json:"reasoning,omitempty"`
		NoTools       bool   `json:"no_tools,omitempty"`
		Images        bool   `json:"images,omitempty"`
	} `json:"models"`
}

type claudeProviderFile struct {
	Providers []struct {
		ID        string `json:"id"`
		Name      string `json:"name"`
		BaseURL   string `json:"base_url"`
		APIKey    string `json:"api_key,omitempty"`
		ModelsURL string `json:"models_url,omitempty"`
		SmallModel string `json:"small_model,omitempty"`
		AuthMode  string `json:"auth_mode,omitempty"`
		Models    []struct {
			ID   string `json:"id"`
			Name string `json:"name,omitempty"`
		} `json:"models"`
	} `json:"providers"`
	Sessions map[string]string `json:"sessions,omitempty"`
}

// Providers returns the merged registry, keys never in the JSON the app gets.
func (m *Manager) Providers() []map[string]interface{} {
	m.SyncProviders()
	reg := m.loadRegistry()
	out := make([]map[string]interface{}, 0, len(reg))
	ids := make([]string, 0, len(reg))
	for id := range reg {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	for _, id := range ids {
		p := reg[id]
		out = append(out, map[string]interface{}{
			"id":             p.ID,
			"name":           p.Name,
			"kind":           p.Kind,
			"baseURL":        p.BaseURL,
			"has_api_key":    p.APIKey != "",
			"api_key_hint":   keyHint(p.APIKey),
			"models":         p.Models,
			"defaultModel":   p.DefaultModel,
			"claude_primary": p.ClaudePrimary,
			"source":         p.Source,
		})
	}
	return out
}

func keyHint(key string) string {
	if key == "" {
		return ""
	}
	if len(key) <= 8 {
		return "set"
	}
	return key[:6] + "…" + key[len(key)-4:]
}

func (m *Manager) registryPath() string {
	return filepath.Join(m.root(), "providers.json")
}

func (m *Manager) loadRegistry() map[string]Provider {
	var out map[string]Provider
	raw, err := os.ReadFile(m.registryPath())
	if err == nil {
		_ = json.Unmarshal(raw, &out)
	}
	if out == nil {
		out = map[string]Provider{}
	}
	return out
}

func (m *Manager) saveRegistry(reg map[string]Provider) {
	path := m.registryPath()
	_ = os.MkdirAll(filepath.Dir(path), 0o700)
	b, err := json.MarshalIndent(reg, "", "  ")
	if err != nil {
		return
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return
	}
	_ = os.Rename(tmp, path)
}

// UpsertProvider saves p and writes it into every agent that can use this kind.
func (m *Manager) UpsertProvider(p Provider) (Provider, error) {
	p.ID = cleanProviderID(p.ID)
	if p.ID == "" {
		return p, fmt.Errorf("id required")
	}
	p.Name = strings.TrimSpace(p.Name)
	if p.Name == "" {
		p.Name = p.ID
	}
	p.Kind = strings.TrimSpace(strings.ToLower(p.Kind))
	if p.Kind == "" {
		p.Kind = "openai"
	}
	if p.Kind != "openai" && p.Kind != "anthropic" {
		return p, fmt.Errorf(`kind must be "openai" or "anthropic"`)
	}
	p.BaseURL = strings.TrimRight(strings.TrimSpace(p.BaseURL), "/")
	if !strings.HasPrefix(p.BaseURL, "http://") && !strings.HasPrefix(p.BaseURL, "https://") {
		return p, fmt.Errorf("base URL must start with http:// or https://")
	}
	if len(p.Models) == 0 {
		return p, fmt.Errorf("add at least one model")
	}
	// a blank key keeps the saved one
	reg := m.loadRegistry()
	if old, ok := reg[p.ID]; ok && p.APIKey == "" {
		p.APIKey = old.APIKey
	}
	p.Source = "hub"
	reg[p.ID] = p
	m.saveRegistry(reg)
	m.writeThrough(p)
	return p, nil
}

// DeleteProvider removes it from the registry and from the agent files the hub wrote.
func (m *Manager) DeleteProvider(id string) (map[string]interface{}, error) {
	reg := m.loadRegistry()
	_, had := reg[id]
	delete(reg, id)
	m.saveRegistry(reg)
	removedOC := m.deleteOpenCodeProvider(id)
	removedCl := m.deleteClaudeProvider(id)
	removedCx := m.deleteCodexProvider(id)
	return map[string]interface{}{
		"ok":                true,
		"removed_registry":  had,
		"removed_opencode":  removedOC,
		"removed_claude":    removedCl,
		"removed_codex":     removedCx,
	}, nil
}

func cleanProviderID(s string) string {
	s = strings.ToLower(strings.TrimSpace(s))
	var b strings.Builder
	for _, r := range s {
		switch {
		case r >= 'a' && r <= 'z', r >= '0' && r <= '9', r == '-', r == '_':
			b.WriteRune(r)
		}
	}
	out := b.String()
	if len(out) > 40 {
		out = out[:40]
	}
	return out
}

// SyncProviders absorbs providers the user added in an agent's own UI, then
// writes the union back so a provider added in one place appears in the others.
func (m *Manager) SyncProviders() map[string]interface{} {
	oc := m.readOpenCodeProviders()
	cl := m.readClaudeProviders()
	cx := m.readCodexProviders()
	reg := m.loadRegistry()

	absorb := func(p Provider) {
		if p.ID == "" {
			return
		}
		old, ok := reg[p.ID]
		if !ok {
			reg[p.ID] = p
			return
		}
		if p.APIKey != "" {
			old.APIKey = p.APIKey
		}
		if p.BaseURL != "" {
			old.BaseURL = p.BaseURL
		}
		if len(p.Models) > 0 {
			old.Models = p.Models
		}
		if old.Name == "" {
			old.Name = p.Name
		}
		old.Source = p.Source
		reg[p.ID] = old
	}
	for _, p := range oc {
		absorb(p)
	}
	for _, p := range cl {
		absorb(p)
	}
	for _, p := range cx {
		absorb(p)
	}
	m.saveRegistry(reg)

	pushed := []string{}
	for _, p := range reg {
		if p.BaseURL == "" {
			continue
		}
		m.writeThrough(p)
		pushed = append(pushed, p.ID)
	}
	sort.Strings(pushed)
	return map[string]interface{}{
		"ok":     true,
		"count":  len(reg),
		"pushed": pushed,
	}
}

func (m *Manager) writeThrough(p Provider) {
	m.writeOpenCodeProvider(p)
	if p.Kind == "anthropic" {
		m.writeClaudeProvider(p)
	}
	if p.Kind == "openai" {
		m.writeCodexProvider(p)
	}
}

// ----- OpenCode custom_providers.json (same file the OpenCode manager owns) -----

func (m *Manager) ocProvidersPath() string {
	return filepath.Join(m.HomeDir, ".antigem_bridge", "opencode", "custom_providers.json")
}

func (m *Manager) readOpenCodeProviders() []Provider {
	raw, err := os.ReadFile(m.ocProvidersPath())
	if err != nil {
		return nil
	}
	var list []opencodeCustomProvider
	if json.Unmarshal(raw, &list) != nil {
		return nil
	}
	out := make([]Provider, 0, len(list))
	for _, p := range list {
		models := make([]string, 0, len(p.Models))
		for _, md := range p.Models {
			models = append(models, md.ID)
		}
		kind := p.Kind
		if kind == "openai-responses" {
			kind = "openai"
		}
		out = append(out, Provider{
			ID:      p.ID,
			Name:    p.Name,
			Kind:    kind,
			BaseURL: p.BaseURL,
			APIKey:  p.APIKey,
			Models:  models,
			Source:  "opencode",
		})
	}
	return out
}

func (m *Manager) writeOpenCodeProvider(p Provider) {
	var list []opencodeCustomProvider
	if raw, err := os.ReadFile(m.ocProvidersPath()); err == nil {
		_ = json.Unmarshal(raw, &list)
	}
	kind := p.Kind
	if kind == "anthropic" {
		kind = "anthropic"
	}
	entry := opencodeCustomProvider{
		ID:      p.ID,
		Name:    p.Name,
		Kind:    kind,
		BaseURL: p.BaseURL,
		APIKey:  p.APIKey,
	}
	if entry.APIKey == "" {
		// OpenCode's SDK wants a key even for a local server
		entry.APIKey = "none"
	}
	for _, mid := range p.Models {
		entry.Models = append(entry.Models, struct {
			ID            string `json:"id"`
			Name          string `json:"name,omitempty"`
			ContextLength int64  `json:"context_length,omitempty"`
			MaxOutput     int64  `json:"max_output_tokens,omitempty"`
			Reasoning     bool   `json:"reasoning,omitempty"`
			NoTools       bool   `json:"no_tools,omitempty"`
			Images        bool   `json:"images,omitempty"`
		}{ID: mid, Name: mid})
	}
	replaced := false
	for i, existing := range list {
		if existing.ID == p.ID {
			list[i] = entry
			replaced = true
			break
		}
	}
	if !replaced {
		list = append(list, entry)
	}
	_ = writeJSONFile(m.ocProvidersPath(), list)
	// the OpenCode manager rewrites its config when these files change, on its next Ensure;
	// nudge a running server if the CLI is there
	_, _ = m.ocExec("api", "post", "/api/location/reload")
}

func (m *Manager) deleteOpenCodeProvider(id string) bool {
	var list []opencodeCustomProvider
	raw, err := os.ReadFile(m.ocProvidersPath())
	if err != nil {
		return false
	}
	if json.Unmarshal(raw, &list) != nil {
		return false
	}
	kept := list[:0]
	found := false
	for _, p := range list {
		if p.ID == id {
			found = true
			continue
		}
		kept = append(kept, p)
	}
	if !found {
		return false
	}
	_ = writeJSONFile(m.ocProvidersPath(), kept)
	return true
}

// ----- Claude agy_providers.json (Anthropic-compatible only) -----

func (m *Manager) claudeProvidersPath() string {
	return filepath.Join(m.HomeDir, ".claude", "agy_providers.json")
}

func (m *Manager) readClaudeProviders() []Provider {
	raw, err := os.ReadFile(m.claudeProvidersPath())
	if err != nil {
		return nil
	}
	var f claudeProviderFile
	if json.Unmarshal(raw, &f) != nil {
		return nil
	}
	out := make([]Provider, 0, len(f.Providers))
	for _, p := range f.Providers {
		models := make([]string, 0, len(p.Models))
		for _, md := range p.Models {
			models = append(models, md.ID)
		}
		out = append(out, Provider{
			ID:      p.ID,
			Name:    p.Name,
			Kind:    "anthropic",
			BaseURL: p.BaseURL,
			APIKey:  p.APIKey,
			Models:  models,
			Source:  "claude",
		})
	}
	return out
}

func (m *Manager) writeClaudeProvider(p Provider) {
	var f claudeProviderFile
	if raw, err := os.ReadFile(m.claudeProvidersPath()); err == nil {
		_ = json.Unmarshal(raw, &f)
	}
	if f.Sessions == nil {
		f.Sessions = map[string]string{}
	}
	entry := struct {
		ID        string `json:"id"`
		Name      string `json:"name"`
		BaseURL   string `json:"base_url"`
		APIKey    string `json:"api_key,omitempty"`
		ModelsURL string `json:"models_url,omitempty"`
		SmallModel string `json:"small_model,omitempty"`
		AuthMode  string `json:"auth_mode,omitempty"`
		Models    []struct {
			ID   string `json:"id"`
			Name string `json:"name,omitempty"`
		} `json:"models"`
	}{
		ID:      p.ID,
		Name:    p.Name,
		BaseURL: p.BaseURL,
		APIKey:  p.APIKey,
	}
	for _, mid := range p.Models {
		entry.Models = append(entry.Models, struct {
			ID   string `json:"id"`
			Name string `json:"name,omitempty"`
		}{ID: mid, Name: mid})
	}
	if p.DefaultModel != "" {
		entry.SmallModel = p.DefaultModel
	}
	replaced := false
	for i, existing := range f.Providers {
		if existing.ID == p.ID {
			f.Providers[i] = entry
			replaced = true
			break
		}
	}
	if !replaced {
		f.Providers = append(f.Providers, entry)
	}
	_ = writeJSONFile(m.claudeProvidersPath(), f)
}

func (m *Manager) deleteClaudeProvider(id string) bool {
	var f claudeProviderFile
	raw, err := os.ReadFile(m.claudeProvidersPath())
	if err != nil {
		return false
	}
	if json.Unmarshal(raw, &f) != nil {
		return false
	}
	kept := f.Providers[:0]
	found := false
	for _, p := range f.Providers {
		if p.ID == id {
			found = true
			continue
		}
		kept = append(kept, p)
	}
	if !found {
		return false
	}
	f.Providers = kept
	_ = writeJSONFile(m.claudeProvidersPath(), f)
	return true
}

// ----- Codex config.toml model_providers (OpenAI-compatible) -----

func (m *Manager) codexDir() string {
	return filepath.Join(m.HomeDir, ".codex")
}

func (m *Manager) readCodexProviders() []Provider {
	path := filepath.Join(m.codexDir(), "config.toml")
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var out []Provider
	lines := strings.Split(string(data), "\n")
	var cur *Provider
	for _, line := range lines {
		trimmed := strings.TrimSpace(line)
		if strings.HasPrefix(trimmed, "[model_providers.") {
			id := strings.TrimSuffix(strings.TrimPrefix(trimmed, "[model_providers."), "]")
			out = append(out, Provider{ID: id, Kind: "openai", Source: "codex"})
			cur = &out[len(out)-1]
			continue
		}
		if cur == nil {
			continue
		}
		switch {
		case strings.HasPrefix(trimmed, "name = "):
			cur.Name = tomlString(trimmed)
		case strings.HasPrefix(trimmed, "base_url = "):
			cur.BaseURL = tomlString(trimmed)
		case strings.HasPrefix(trimmed, "env_key = "):
			cur.APIKey = os.Getenv(tomlString(trimmed))
		}
	}
	return out
}

func tomlString(line string) string {
	i := strings.Index(line, `"`)
	if i < 0 {
		return ""
	}
	rest := line[i+1:]
	j := strings.Index(rest, `"`)
	if j < 0 {
		return rest
	}
	return rest[:j]
}

func (m *Manager) writeCodexProvider(p Provider) {
	dir := m.codexDir()
	_ = os.MkdirAll(dir, 0o700)
	path := filepath.Join(dir, "config.toml")
	text := ""
	if data, err := os.ReadFile(path); err == nil {
		text = string(data)
	}
	begin := "# >>> agent-hub " + p.ID + " >>>"
	end := "# <<< agent-hub " + p.ID + " <<<"
	block := fmt.Sprintf(
		"%s\n[model_providers.%s]\nname = %q\nbase_url = %q\nenv_key = %q\nwire_api = \"chat\"\n%s\n",
		begin, p.ID, p.Name, p.BaseURL, p.APIKeyEnv(), end,
	)
	start := strings.Index(text, begin)
	stop := strings.Index(text, end)
	if start >= 0 && stop >= 0 {
		text = text[:start] + block + text[stop+len(end):]
	} else {
		text = strings.TrimRight(text, "\n") + "\n\n" + block
	}
	_ = os.WriteFile(path, []byte(text), 0o600)
	// keys: Codex reads env_key from the process; keep a JSON the app / a shell can source
	auth := map[string]string{}
	if raw, err := os.ReadFile(filepath.Join(dir, "auth.json")); err == nil {
		_ = json.Unmarshal(raw, &auth)
	}
	if p.APIKey != "" {
		auth[p.APIKeyEnv()] = p.APIKey
		_ = writeJSONFile(filepath.Join(dir, "auth.json"), auth)
	}
}

func (m *Manager) deleteCodexProvider(id string) bool {
	path := filepath.Join(m.codexDir(), "config.toml")
	data, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	begin := "# >>> agent-hub " + id + " >>>"
	end := "# <<< agent-hub " + id + " <<<"
	text := string(data)
	start := strings.Index(text, begin)
	stop := strings.Index(text, end)
	if start < 0 || stop < 0 {
		return false
	}
	text = text[:start] + text[stop+len(end):]
	_ = os.WriteFile(path, []byte(text), 0o600)
	return true
}

// APIKeyEnv is the environment variable Codex reads for this provider.
func (p Provider) APIKeyEnv() string {
	env := strings.ToUpper(p.ID)
	env = strings.ReplaceAll(env, "-", "_")
	env = strings.ReplaceAll(env, ".", "_")
	return env + "_API_KEY"
}
