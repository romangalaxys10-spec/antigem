package agentshub

import (
	"fmt"
	"net/http"
	"path/filepath"
	"strings"
)

// ServeHTTP is the hub's own HTTP API on 127.0.0.1:8795. It has no framed token:
// a mini app cannot know the IDE server's secret, and the listener is loopback only.
//
//	GET    /api/health
//	GET    /api/chats?agent=all&q=
//	GET    /api/chat/{agent}/{id}
//	PATCH  /api/chat/{agent}/{id}          {"title"}
//	DELETE /api/chat/{agent}/{id}
//	POST   /api/chat/{agent}/{id}/to-opencode
//	GET    /api/search?q=
//	GET    /api/shared
//	POST   /api/shared                     {"title"}
//	GET    /api/shared/{id}
//	POST   /api/shared/{id}/messages       {"agent","role","text"}
//	DELETE /api/shared/{id}
//	GET    /api/providers
//	POST   /api/providers
//	DELETE /api/providers/{id}
//	POST   /api/providers/sync
//	POST   /api/relay                      {"agent","text","chat_id"}
//	POST   /mcp                            MCP streamable HTTP (JSON-RPC)
func (m *Manager) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	path := r.URL.Path
	switch {
	case r.Method == http.MethodOptions:
		w.Header().Set("Access-Control-Allow-Origin", "*")
		w.Header().Set("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
		w.Header().Set("Access-Control-Allow-Headers", "Content-Type, Authorization, *")
		w.WriteHeader(http.StatusOK)
	case path == "/" || path == "/api/health":
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"ok":                true,
			"service":           "agent-hub",
			"port":              DefaultPort,
			"opencode_sessions": len(m.opencodeChats()),
			"antigravity_chats": len(m.agyChats()),
			"claude_chats":      len(m.claudeChats()),
			"providers":         len(m.Providers()),
		})
	case path == "/api/status":
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"ok":                true,
			"opencode_sessions": len(m.opencodeChats()),
			"antigravity_chats": len(m.agyChats()),
			"claude_chats":      len(m.claudeChats()),
			"providers":         len(m.Providers()),
			"shared_threads":    len(m.Shared()),
		})
	case path == "/api/chats":
		q := r.URL.Query()
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"chats": m.Chats(q.Get("agent"), q.Get("q"), atoiDefault(q.Get("limit"), 150)),
		})
	case path == "/api/search":
		q := r.URL.Query()
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"hits": m.Search(q.Get("q"), q.Get("agent"), 50),
		})
	case path == "/api/shared":
		httpJSON(w, http.StatusOK, map[string]interface{}{"threads": m.Shared()})
	case path == "/api/providers":
		httpJSON(w, http.StatusOK, map[string]interface{}{"providers": m.Providers()})
	case path == "/api/providers/sync":
		httpJSON(w, http.StatusOK, m.SyncProviders())
	case path == "/api/relay":
		var body struct {
			Agent  string `json:"agent"`
			Text   string `json:"text"`
			ChatID string `json:"chat_id"`
		}
		if err := readBodyJSON(r, &body); err != nil {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": err.Error()})
			return
		}
		if body.Agent == "" {
			body.Agent = "opencode"
		}
		httpJSON(w, http.StatusOK, m.relay(body.Agent, body.Text, body.ChatID))
	case strings.HasPrefix(path, "/api/chat/"):
		m.serveChat(w, r, strings.TrimPrefix(path, "/api/chat/"))
	case strings.HasPrefix(path, "/api/shared/"):
		m.serveShared(w, r, strings.TrimPrefix(path, "/api/shared/"))
	case strings.HasPrefix(path, "/api/providers/"):
		id := strings.TrimPrefix(path, "/api/providers/")
		if r.Method != http.MethodDelete {
			httpJSON(w, http.StatusMethodNotAllowed, map[string]interface{}{"error": "method not allowed"})
			return
		}
		res, err := m.DeleteProvider(id)
		if err != nil {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": err.Error()})
			return
		}
		httpJSON(w, http.StatusOK, res)
	case path == "/mcp":
		m.serveMCP(w, r)
	default:
		httpJSON(w, http.StatusNotFound, map[string]interface{}{"error": "not found"})
	}
}

func (m *Manager) serveChat(w http.ResponseWriter, r *http.Request, rest string) {
	parts := strings.Split(strings.Trim(rest, "/"), "/")
	if len(parts) < 2 || parts[0] == "" || parts[1] == "" {
		httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": "agent/id required"})
		return
	}
	agent, id := parts[0], parts[1]
	action := ""
	if len(parts) >= 3 {
		action = parts[2]
	}
	switch {
	case action == "" && r.Method == http.MethodGet:
		data, err := m.Read(agent, id)
		if err != nil {
			httpJSON(w, http.StatusNotFound, map[string]interface{}{"error": err.Error()})
			return
		}
		httpJSON(w, http.StatusOK, data)
	case action == "" && (r.Method == http.MethodPatch || r.Method == http.MethodPost):
		var body struct {
			Title string `json:"title"`
		}
		if err := readBodyJSON(r, &body); err != nil {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": err.Error()})
			return
		}
		out, err := m.Rename(agent, id, body.Title)
		if err != nil {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": err.Error()})
			return
		}
		httpJSON(w, http.StatusOK, out)
	case action == "" && r.Method == http.MethodDelete:
		out, err := m.Delete(agent, id)
		if err != nil {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": err.Error()})
			return
		}
		httpJSON(w, http.StatusOK, out)
	case action == "to-opencode" && r.Method == http.MethodPost:
		var body struct {
			Title string `json:"title"`
		}
		_ = readBodyJSON(r, &body)
		res, err := m.ImportToOpenCode(agent, id, body.Title)
		if err != nil {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": err.Error()})
			return
		}
		httpJSON(w, http.StatusOK, res)
	default:
		httpJSON(w, http.StatusMethodNotAllowed, map[string]interface{}{"error": "method not allowed"})
	}
}

func (m *Manager) serveShared(w http.ResponseWriter, r *http.Request, rest string) {
	switch {
	case r.Method == http.MethodPost && rest == "":
		var body struct {
			Title string `json:"title"`
		}
		if err := readBodyJSON(r, &body); err != nil || strings.TrimSpace(body.Title) == "" {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": "title required"})
			return
		}
		httpJSON(w, http.StatusOK, m.SharedNew(body.Title))
	case r.Method == http.MethodGet && rest == "":
		httpJSON(w, http.StatusOK, map[string]interface{}{"threads": m.Shared()})
	case r.Method == http.MethodDelete && rest != "":
		m.SharedDelete(rest)
		httpJSON(w, http.StatusOK, map[string]interface{}{"ok": true})
	case r.Method == http.MethodGet && rest != "":
		msgs, err := m.SharedMessages(rest)
		if err != nil {
			httpJSON(w, http.StatusNotFound, map[string]interface{}{"error": err.Error()})
			return
		}
		title := rest
		for _, t := range m.Shared() {
			if t.ID == rest {
				title = t.Title
			}
		}
		httpJSON(w, http.StatusOK, map[string]interface{}{
			"info":     map[string]interface{}{"id": rest, "title": title},
			"messages": msgs,
		})
	case r.Method == http.MethodPost && strings.Contains(rest, "/"):
		parts := strings.SplitN(rest, "/", 2)
		if len(parts) != 2 || parts[1] != "messages" {
			httpJSON(w, http.StatusNotFound, map[string]interface{}{"error": "not found"})
			return
		}
		var body struct {
			Agent string `json:"agent"`
			Role  string `json:"role"`
			Text  string `json:"text"`
		}
		if err := readBodyJSON(r, &body); err != nil {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": err.Error()})
			return
		}
		if body.Agent == "" {
			body.Agent = "user"
		}
		if body.Role == "" {
			body.Role = "user"
		}
		msg, err := m.SharedPost(parts[0], body.Agent, body.Role, body.Text)
		if err != nil {
			httpJSON(w, http.StatusBadRequest, map[string]interface{}{"error": err.Error()})
			return
		}
		httpJSON(w, http.StatusOK, map[string]interface{}{"ok": true, "id": msg.ID})
	default:
		httpJSON(w, http.StatusNotFound, map[string]interface{}{"error": "not found"})
	}
}

func (m *Manager) relay(agent, text, chatID string) map[string]interface{} {
	if strings.TrimSpace(text) == "" {
		return map[string]interface{}{"ok": false, "error": "empty text"}
	}
	switch agent {
	case "opencode":
		args := []string{"run"}
		if chatID != "" {
			args = append(args, "--session", chatID)
		}
		args = append(args, text)
		out, err := m.runCmd(filepath.Join(m.HomeDir, ".opencode", "bin", "opencode"), args...)
		resp := map[string]interface{}{"ok": err == nil, "stdout": lastRunes(out, 4000)}
		if err != nil {
			resp["error"] = err.Error()
		}
		return resp
	case "antigravity":
		agy := expandTilde(m.HomeDir, "~/.local/bin/agy")
		args := []string{agy, "-p", text}
		if chatID != "" {
			args = append(args, "--conversation", chatID)
		}
		out, err := m.runCmd(args[0], args[1:]...)
		resp := map[string]interface{}{"ok": err == nil, "stdout": lastRunes(out, 4000)}
		if err != nil {
			resp["error"] = err.Error()
		}
		return resp
	case "claude":
		out, err := m.runCmd("claude", "-p", text)
		resp := map[string]interface{}{"ok": err == nil, "stdout": lastRunes(out, 4000)}
		if err != nil {
			resp["error"] = err.Error()
		}
		return resp
	}
	return map[string]interface{}{"ok": false, "error": fmt.Sprintf("unknown agent %q", agent)}
}

func atoiDefault(s string, def int) int {
	if s == "" {
		return def
	}
	n := 0
	for _, ch := range s {
		if ch < '0' || ch > '9' {
			return def
		}
		n = n*10 + int(ch-'0')
	}
	if n == 0 {
		return def
	}
	return n
}
