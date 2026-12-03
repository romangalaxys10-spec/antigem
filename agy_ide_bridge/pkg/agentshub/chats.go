package agentshub

import (
	"bufio"
	"crypto/sha1"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// Chat is one row in the unified list. Agent is "opencode", "antigravity",
// "claude", "codex" or "shared".
type Chat struct {
	Agent     string          `json:"agent"`
	ID        string          `json:"id"`
	Title     string          `json:"title"`
	Preview   string          `json:"preview,omitempty"`
	Slug      string          `json:"slug,omitempty"`
	Directory string          `json:"directory,omitempty"`
	CreatedAt int64           `json:"created_at"`
	UpdatedAt int64           `json:"updated_at"`
	Steps     int64           `json:"steps,omitempty"`
	Model     json.RawMessage `json:"model,omitempty"`
}

// TranscriptMessage is one parsed turn. Tool calls are summarised, not replayed.
type TranscriptMessage struct {
	ID        string          `json:"id"`
	Role      string          `json:"role"`
	Text      string          `json:"text"`
	Agent     string          `json:"agent,omitempty"`
	CreatedAt int64           `json:"created_at,omitempty"`
	ToolCalls []ToolCall      `json:"tool_calls,omitempty"`
	Reasoning string          `json:"reasoning,omitempty"`
	Model     json.RawMessage `json:"model,omitempty"`
}

type ToolCall struct {
	Name  string `json:"name"`
	Brief string `json:"brief,omitempty"`
}

// Chats returns the unified list, newest first.
func (m *Manager) Chats(agent, q string, limit int) []Chat {
	if limit <= 0 || limit > 500 {
		limit = 150
	}
	var out []Chat
	if agent == "" || agent == "all" || agent == "opencode" {
		out = append(out, m.opencodeChats()...)
	}
	if agent == "" || agent == "all" || agent == "antigravity" {
		out = append(out, m.agyChats()...)
	}
	if agent == "" || agent == "all" || agent == "claude" {
		out = append(out, m.claudeChats()...)
	}
	if agent == "" || agent == "all" || agent == "shared" {
		db, err := m.openDB()
		if err == nil {
			for _, t := range db.threads() {
				out = append(out, Chat{
					Agent:     "shared",
					ID:        t.ID,
					Title:     t.Title,
					Preview:   fmt.Sprintf("%d messages", t.Messages),
					CreatedAt: t.CreatedAt,
					UpdatedAt: t.UpdatedAt,
					Steps:     t.Messages,
				})
			}
		}
	}
	q = strings.ToLower(strings.TrimSpace(q))
	if q != "" {
		kept := out[:0]
		for _, c := range out {
			hay := strings.ToLower(c.Title + " " + c.Preview + " " + c.Slug + " " + c.ID + " " + c.Directory)
			if strings.Contains(hay, q) {
				kept = append(kept, c)
			}
		}
		out = kept
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].UpdatedAt > out[j].UpdatedAt })
	if len(out) > limit {
		out = out[:limit]
	}
	return out
}

// Read returns a chat's transcript. Unknown agent is an error.
func (m *Manager) Read(agent, id string) (map[string]interface{}, error) {
	switch agent {
	case "opencode":
		info, ok := m.opencodeInfo(id)
		if !ok {
			return nil, fmt.Errorf("session not found")
		}
		return map[string]interface{}{
			"agent":    "opencode",
			"info":     info,
			"messages": m.opencodeMessages(id),
		}, nil
	case "antigravity":
		msgs := m.agyMessages(id)
		var info Chat
		for _, c := range m.agyChats() {
			if c.ID == id {
				info = c
				break
			}
		}
		if info.ID == "" {
			info = Chat{Agent: "antigravity", ID: id, Title: id}
		}
		return map[string]interface{}{
			"agent":    "antigravity",
			"info":     info,
			"messages": msgs,
		}, nil
	case "claude":
		msgs, info, ok := m.claudeMessages(id)
		if !ok {
			return nil, fmt.Errorf("session not found")
		}
		return map[string]interface{}{
			"agent":    "claude",
			"info":     info,
			"messages": msgs,
		}, nil
	case "shared":
		db, err := m.openDB()
		if err != nil {
			return nil, err
		}
		var thread *Thread
		for _, t := range db.threads() {
			if t.ID == id {
				thread = &t
				break
			}
		}
		if thread == nil {
			return nil, fmt.Errorf("thread not found")
		}
		return map[string]interface{}{
			"agent":    "shared",
			"info":     *thread,
			"messages": db.threadMessages(id),
		}, nil
	}
	return nil, fmt.Errorf("unknown agent %q", agent)
}

// SharedDelete removes a shared thread.
func (m *Manager) SharedDelete(id string) {
	db, err := m.openDB()
	if err != nil {
		return
	}
	db.deleteThread(id)
}

// Delete removes a chat. The live OpenCode session is refused: the app is using it.
func (m *Manager) Delete(agent, id string) (map[string]interface{}, error) {
	switch agent {
	case "opencode":
		if id == os.Getenv("OPENCODE_SESSION_ID") {
			return nil, fmt.Errorf("refusing to delete the live session")
		}
		if _, err := m.ocExec("session", "delete", id); err != nil {
			return nil, err
		}
		return map[string]interface{}{"ok": true}, nil
	case "antigravity":
		return m.agyDelete(id)
	case "claude":
		path := m.claudeTranscript(id)
		if path == "" {
			return nil, fmt.Errorf("transcript not found")
		}
		if err := os.Remove(path); err != nil {
			return nil, err
		}
		return map[string]interface{}{"ok": true}, nil
	case "shared":
		db, err := m.openDB()
		if err != nil {
			return nil, err
		}
		db.deleteThread(id)
		return map[string]interface{}{"ok": true}, nil
	}
	return nil, fmt.Errorf("unknown agent %q", agent)
}

// Rename updates a chat's title.
func (m *Manager) Rename(agent, id, title string) (map[string]interface{}, error) {
	title = strings.TrimSpace(title)
	if title == "" {
		return nil, fmt.Errorf("empty title")
	}
	switch agent {
	case "opencode":
		if _, err := m.ocExec("api", "patch", "/api/session/"+id, "--data", mustJSON(map[string]string{"title": title})); err != nil {
			// the live server may not accept the hub's request; fall back to the store
			if err := m.ocSQL(
				`UPDATE session_v2 SET title=?, time_updated=? WHERE id=?`,
				title, nowMillis(), id,
			); err != nil {
				return nil, err
			}
			return map[string]interface{}{"ok": true, "via": "sqlite"}, nil
		}
		return map[string]interface{}{"ok": true}, nil
	case "antigravity":
		return m.agyRename(id, title)
	case "claude":
		path := m.claudeTranscript(id)
		if path == "" {
			return nil, fmt.Errorf("transcript not found")
		}
		// Claude Code stores the title on a transcript line; a sidecar is enough for the hub list
		side := strings.TrimSuffix(path, ".jsonl") + ".hubtitle"
		if err := os.WriteFile(side, []byte(title), 0o600); err != nil {
			return nil, err
		}
		return map[string]interface{}{"ok": true}, nil
	case "shared":
		db, err := m.openDB()
		if err != nil {
			return nil, err
		}
		db.renameThread(id, title)
		return map[string]interface{}{"ok": true}, nil
	}
	return nil, fmt.Errorf("unknown agent %q", agent)
}

// ImportToOpenCode copies an Antigravity / Claude / shared chat into a new OpenCode session.
func (m *Manager) ImportToOpenCode(agent, id, title string) (map[string]interface{}, error) {
	var msgs []TranscriptMessage
	switch agent {
	case "opencode":
		return nil, fmt.Errorf("already an OpenCode session")
	case "antigravity":
		msgs = m.agyMessages(id)
		if title == "" {
			for _, c := range m.agyChats() {
				if c.ID == id {
					title = c.Title
					break
				}
			}
		}
	case "claude":
		var ok bool
		msgs, _, ok = m.claudeMessages(id)
		if !ok {
			return nil, fmt.Errorf("claude session not found")
		}
	case "shared":
		db, err := m.openDB()
		if err != nil {
			return nil, err
		}
		for _, m := range db.threadMessages(id) {
			role := m.Role
			if role == "" {
				if m.Agent == "user" {
					role = "user"
				} else {
					role = "assistant"
				}
			}
			msgs = append(msgs, TranscriptMessage{Role: role, Text: m.Text, CreatedAt: m.CreatedAt})
		}
		if title == "" {
			for _, t := range db.threads() {
				if t.ID == id {
					title = t.Title
					break
				}
			}
		}
	default:
		return nil, fmt.Errorf("unknown agent %q", agent)
	}
	if title == "" {
		title = "Imported from " + agent
	}
	if len(msgs) == 0 {
		return nil, fmt.Errorf("nothing to import")
	}
	projectID, directory := m.opencodeHome()
	model := map[string]interface{}{
		"id": "glm-5.3-flashx-legal", "providerID": "zai-coding-plan", "variant": "default",
	}
	snapshot := map[string]interface{}{
		"start": "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
		"end":   "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
		"files": []interface{}{},
	}
	permissions := []map[string]interface{}{
		{"action": "*", "resource": "*", "effect": "allow"},
	}
	payload := map[string]interface{}{
		"info": map[string]interface{}{
			"id":        "ses_" + shortHash("agy"+id),
			"projectID": projectID,
			"model":     model,
			"cost":      0,
			"tokens": map[string]interface{}{
				"input": 0, "output": 0, "reasoning": 0,
				"cache": map[string]int{"read": 0, "write": 0},
			},
			"outcome":     "succeeded",
			"time":        map[string]interface{}{"created": nowMillis(), "updated": nowMillis()},
			"title":       title,
			"permissions": permissions,
			"location":    map[string]interface{}{"directory": directory},
		},
		"messages": []map[string]interface{}{},
	}
	ms := payload["messages"].([]map[string]interface{})
	for i, msg := range msgs {
		created := msg.CreatedAt
		if created == 0 {
			created = nowMillis() - int64(len(msgs)-i)*1000
		}
		mid := "msg_agy_" + shortHash(fmt.Sprint(i, id))
		if msg.Role == "user" {
			ms = append(ms, map[string]interface{}{
				"id": mid, "time": map[string]int64{"created": created},
				"text": msg.Text, "files": []interface{}{}, "type": "user",
			})
		} else {
			ms = append(ms, map[string]interface{}{
				"id": mid,
				"time": map[string]interface{}{
					"created": created, "firstToken": created, "streamed": created, "completed": created,
				},
				"type": "assistant", "agent": "build", "model": model,
				"content": []map[string]interface{}{{"type": "text", "text": msg.Text}},
				"snapshot": snapshot,
				"finish":  "stop", "rawFinish": "stop", "cost": 0,
				"tokens": map[string]interface{}{
					"input": 0, "output": 0, "reasoning": 0,
					"cache": map[string]int{"read": 0, "write": 0},
				},
			})
		}
	}
	ms = append(ms, map[string]interface{}{
		"id": "msg_agy_idle_" + shortHash(id),
		"time": map[string]interface{}{"created": nowMillis()},
		"type": "idle", "outcome": "succeeded",
	})
	payload["messages"] = ms
	tmp := filepath.Join(m.root(), fmt.Sprintf("import-%s.json", shortHash(id)))
	if err := writeJSONFile(tmp, payload); err != nil {
		return nil, err
	}
	out, err := m.ocExec("session", "import", tmp)
	if err != nil {
		return map[string]interface{}{"ok": false, "error": err.Error(), "payload": tmp}, nil
	}
	return map[string]interface{}{"ok": true, "body": lastRunes(out, 500)}, nil
}

// Shared lists shared threads.
func (m *Manager) Shared() []Thread {
	db, err := m.openDB()
	if err != nil {
		return nil
	}
	return db.threads()
}

// SharedMessages lists one shared thread's messages.
func (m *Manager) SharedMessages(id string) ([]Message, error) {
	db, err := m.openDB()
	if err != nil {
		return nil, err
	}
	return db.threadMessages(id), nil
}

// SharedNew creates a shared thread.
func (m *Manager) SharedNew(title string) Thread {
	db, err := m.openDB()
	if err != nil {
		return Thread{}
	}
	return db.newThread(title)
}

// SharedPost appends to a shared thread.
func (m *Manager) SharedPost(threadID, agent, role, text string) (Message, error) {
	db, err := m.openDB()
	if err != nil {
		return Message{}, err
	}
	return db.post(threadID, agent, role, text)
}

// Search looks for a phrase in parsed transcripts of every listed chat.
func (m *Manager) Search(q, agent string, limit int) []map[string]interface{} {
	q = strings.ToLower(strings.TrimSpace(q))
	if q == "" {
		return nil
	}
	if limit <= 0 || limit > 200 {
		limit = 50
	}
	var hits []map[string]interface{}
	for _, c := range m.Chats(agent, "", 80) {
		var msgs []TranscriptMessage
		switch c.Agent {
		case "opencode":
			msgs = m.opencodeMessages(c.ID)
		case "antigravity":
			msgs = m.agyMessages(c.ID)
		case "claude":
			msgs, _, _ = m.claudeMessages(c.ID)
		case "shared":
			db, err := m.openDB()
			if err != nil {
				continue
			}
			for _, sm := range db.threadMessages(c.ID) {
				if strings.Contains(strings.ToLower(sm.Text), q) {
					hits = append(hits, map[string]interface{}{
						"agent": "shared", "id": c.ID, "title": c.Title,
						"role": sm.Role, "snippet": lastRunes(sm.Text, 220),
					})
				}
			}
			continue
		}
		for _, msg := range msgs {
			if strings.Contains(strings.ToLower(msg.Text), q) {
				hits = append(hits, map[string]interface{}{
					"agent": c.Agent, "id": c.ID, "title": c.Title,
					"role": msg.Role, "snippet": lastRunes(msg.Text, 220),
				})
				break
			}
		}
		if len(hits) >= limit {
			break
		}
	}
	return hits
}

// ----- OpenCode (sqlite: the live server may not be up) -----

func (m *Manager) ocDBPath() string {
	return filepath.Join(m.HomeDir, ".local", "share", "opencode", "opencode.db")
}

func (m *Manager) ocConnectRO() (*sql.DB, error) {
	path := m.ocDBPath()
	if !fileExists(path) {
		return nil, fmt.Errorf("opencode database not found")
	}
	db, err := sql.Open("sqlite", fmt.Sprintf("file:%s?mode=ro", path))
	if err != nil {
		return nil, err
	}
	if _, err := db.Exec("PRAGMA busy_timeout=3000"); err != nil {
		db.Close()
		return nil, err
	}
	return db, nil
}

func (m *Manager) ocExec(args ...string) (string, error) {
	bin := filepath.Join(m.HomeDir, ".opencode", "bin", "opencode")
	if !fileExists(bin) {
		return "", fmt.Errorf("opencode binary not found")
	}
	return m.runCmd(bin, args...)
}

func (m *Manager) ocSQL(query string, args ...any) error {
	db, err := sql.Open("sqlite", m.ocDBPath())
	if err != nil {
		return err
	}
	defer db.Close()
	_, err = db.Exec(query, args...)
	return err
}

func (m *Manager) opencodeHome() (projectID, directory string) {
	directory = filepath.Join(m.HomeDir, "projects", "dazzling-faraday")
	projectID = "436c3ffa1c50b3cba369fe68ec227058458384d2"
	db, err := m.ocConnectRO()
	if err != nil {
		return projectID, directory
	}
	defer db.Close()
	row := db.QueryRow(
		`SELECT project_id, directory FROM session_v2 ORDER BY time_created DESC LIMIT 1`,
	)
	_ = row.Scan(&projectID, &directory)
	return projectID, directory
}

func (m *Manager) opencodeChats() []Chat {
	db, err := m.ocConnectRO()
	if err != nil {
		return nil
	}
	defer db.Close()
	rows, err := db.Query(
		`SELECT id, slug, title, directory, time_created, time_updated, tokens_input, tokens_output, model
		 FROM session_v2 ORDER BY time_updated DESC`,
	)
	if err != nil {
		return nil
	}
	defer rows.Close()
	var out []Chat
	for rows.Next() {
		var (
			id, slug, directory          string
			title, model                 sql.NullString
			tc, tu, ti, to               int64
		)
		if err := rows.Scan(&id, &slug, &title, &directory, &tc, &tu, &ti, &to, &model); err != nil {
			continue
		}
		c := Chat{
			Agent:     "opencode",
			ID:        id,
			Slug:      slug,
			Title:     title.String,
			Directory: directory,
			CreatedAt: tc,
			UpdatedAt: tu,
			Model:     json.RawMessage(model.String),
		}
		if c.Title == "" {
			c.Title = slug
		}
		if c.Title == "" {
			c.Title = id
		}
		out = append(out, c)
	}
	return out
}

func (m *Manager) opencodeInfo(id string) (Chat, bool) {
	for _, c := range m.opencodeChats() {
		if c.ID == id {
			return c, true
		}
	}
	return Chat{}, false
}

func (m *Manager) opencodeMessages(id string) []TranscriptMessage {
	db, err := m.ocConnectRO()
	if err != nil {
		return nil
	}
	defer db.Close()
	type partRow struct {
		ordinal int
		ptype   string
		data    string
	}
	parts := map[string][]partRow{}
	prows, err := db.Query(
		`SELECT message_id, ordinal, type, data FROM session_part WHERE session_id=? ORDER BY ordinal`,
		id,
	)
	if err == nil {
		for prows.Next() {
			var mid, ptype, data string
			var ordinal int
			if err := prows.Scan(&mid, &ordinal, &ptype, &data); err == nil {
				parts[mid] = append(parts[mid], partRow{ordinal, ptype, data})
			}
		}
		prows.Close()
	}
	rows, err := db.Query(
		`SELECT id, type, time_created, data FROM session_message WHERE session_id=? ORDER BY seq`,
		id,
	)
	if err != nil {
		return nil
	}
	defer rows.Close()
	var out []TranscriptMessage
	for rows.Next() {
		var mid, mtype, data string
		var tc int64
		if err := rows.Scan(&mid, &mtype, &tc, &data); err != nil {
			continue
		}
		if mtype != "user" && mtype != "assistant" {
			continue
		}
		msg := TranscriptMessage{ID: mid, Role: mtype, CreatedAt: tc}
		var raw struct {
			Text  string          `json:"text"`
			Model json.RawMessage `json:"model"`
		}
		_ = json.Unmarshal([]byte(data), &raw)
		if mtype == "user" {
			msg.Text = cleanUserText(raw.Text)
		} else {
			msg.Model = raw.Model
			var texts, reasoning []string
			for _, p := range parts[mid] {
				var pd struct {
					Text string `json:"text"`
					Name string `json:"name"`
					State struct {
						Input map[string]interface{} `json:"input"`
					} `json:"state"`
				}
				if json.Unmarshal([]byte(p.data), &pd) != nil {
					continue
				}
				switch p.ptype {
				case "text":
					if pd.Text != "" {
						texts = append(texts, pd.Text)
					}
				case "reasoning":
					if pd.Text != "" {
						reasoning = append(reasoning, pd.Text)
					}
				case "tool":
					brief := ""
					if cmd, ok := pd.State.Input["command"].(string); ok {
						brief = cmd
					} else if fp, ok := pd.State.Input["file_path"].(string); ok {
						brief = fp
					}
					msg.ToolCalls = append(msg.ToolCalls, ToolCall{Name: pd.Name, Brief: lastRunes(brief, 160)})
				}
			}
			msg.Text = strings.Join(texts, "\n\n")
			msg.Reasoning = strings.Join(reasoning, "\n\n")
		}
		if msg.Text != "" || len(msg.ToolCalls) > 0 || msg.Reasoning != "" {
			out = append(out, msg)
		}
	}
	return out
}

// ----- Antigravity -----

func (m *Manager) agySummariesPath() string {
	return filepath.Join(m.HomeDir, ".gemini", "antigravity-cli", "conversation_summaries.db")
}

// agyMessages turns an Antigravity conversation into a clean transcript.
// step_type 14 is a user turn, 15 is an assistant turn; tools (132) stay out.
func (m *Manager) agyMessages(id string) []TranscriptMessage {
	dbPath := filepath.Join(m.agyConvosDir(), id+".db")
	if !fileExists(dbPath) {
		return nil
	}
	db, err := sql.Open("sqlite", fmt.Sprintf("file:%s?mode=ro", dbPath))
	if err != nil {
		return nil
	}
	defer db.Close()
	rows, err := db.Query(`SELECT idx, step_type, step_payload FROM steps ORDER BY idx`)
	if err != nil {
		return nil
	}
	defer rows.Close()
	var out []TranscriptMessage
	for rows.Next() {
		var idx int64
		var stype int64
		var payload []byte
		if err := rows.Scan(&idx, &stype, &payload); err != nil {
			continue
		}
		switch stype {
		case 14:
			if text := agyStepText(payload, "user"); text != "" {
				out = append(out, TranscriptMessage{
					ID:   fmt.Sprintf("agy-%s-%d", id, idx),
					Role: "user",
					Text: text,
				})
			}
		case 15:
			if text := agyStepText(payload, "assistant"); text != "" {
				out = append(out, TranscriptMessage{
					ID:   fmt.Sprintf("agy-%s-%d", id, idx),
					Role: "assistant",
					Text: text,
				})
			}
		}
	}
	return out
}

func (m *Manager) agyConvosDir() string {
	return filepath.Join(m.HomeDir, ".gemini", "antigravity-cli", "conversations")
}

func (m *Manager) agyChats() []Chat {
	db, err := sql.Open("sqlite", fmt.Sprintf("file:%s?mode=ro", m.agySummariesPath()))
	if err != nil {
		return nil
	}
	defer db.Close()
	rows, err := db.Query(
		`SELECT conversation_id, title, preview, step_count, last_modified_time, status
		 FROM conversation_summaries ORDER BY last_modified_time DESC`,
	)
	if err != nil {
		return nil
	}
	defer rows.Close()
	var out []Chat
	for rows.Next() {
		var id, lm string
		var title, preview, status sql.NullString
		var steps int64
		if err := rows.Scan(&id, &title, &preview, &steps, &lm, &status); err != nil {
			continue
		}
		ts := parseAgyTime(lm)
		t := title.String
		if t == "" {
			t = preview.String
		}
		if t == "" {
			t = id
		}
		out = append(out, Chat{
			Agent:     "antigravity",
			ID:        id,
			Title:     t,
			Preview:   preview.String,
			Steps:     steps,
			UpdatedAt: ts,
			CreatedAt: ts,
		})
	}
	return out
}

func (m *Manager) agyDelete(id string) (map[string]interface{}, error) {
	if id == "" || strings.ContainsAny(id, "/\\") {
		return nil, fmt.Errorf("bad id")
	}
	trash := filepath.Join(m.root(), "trash")
	_ = os.MkdirAll(trash, 0o700)
	stamp := nowMillis()
	var moved []string
	for _, src := range []string{
		filepath.Join(m.agyConvosDir(), id+".db"),
		filepath.Join(m.agyConvosDir(), id+".db-wal"),
		filepath.Join(m.agyConvosDir(), id+".db-shm"),
		filepath.Join(m.HomeDir, ".gemini", "antigravity-cli", "brain", id),
	} {
		if fileExists(src) {
			dest := filepath.Join(trash, fmt.Sprintf("agy-%s-%d-%s", id, stamp, filepath.Base(src)))
			if err := os.Rename(src, dest); err == nil {
				moved = append(moved, dest)
			}
		}
	}
	db, err := sql.Open("sqlite", m.agySummariesPath())
	if err != nil {
		return nil, err
	}
	defer db.Close()
	if _, err := db.Exec(`DELETE FROM conversation_summaries WHERE conversation_id=?`, id); err != nil {
		return nil, err
	}
	return map[string]interface{}{"ok": true, "moved": moved}, nil
}

func (m *Manager) agyRename(id, title string) (map[string]interface{}, error) {
	db, err := sql.Open("sqlite", m.agySummariesPath())
	if err != nil {
		return nil, err
	}
	defer db.Close()
	_, err = db.Exec(
		`UPDATE conversation_summaries SET title=?, preview=? WHERE conversation_id=?`,
		title, title, id,
	)
	if err != nil {
		return nil, err
	}
	return map[string]interface{}{"ok": true}, nil
}

// ----- Claude -----

func (m *Manager) claudeProjectsDir() string {
	return filepath.Join(m.HomeDir, ".claude", "projects")
}

func (m *Manager) claudeTranscript(id string) string {
	if id == "" || strings.ContainsAny(id, "/\\") {
		return ""
	}
	matches, _ := filepath.Glob(filepath.Join(m.claudeProjectsDir(), "*", id+".jsonl"))
	if len(matches) == 0 {
		return ""
	}
	return matches[0]
}

func (m *Manager) claudeChats() []Chat {
	files, _ := filepath.Glob(filepath.Join(m.claudeProjectsDir(), "*", "*.jsonl"))
	var out []Chat
	seen := map[string]bool{}
	for _, f := range files {
		id := strings.TrimSuffix(filepath.Base(f), ".jsonl")
		if seen[id] {
			continue
		}
		fi, err := os.Stat(f)
		if err != nil {
			continue
		}
		seen[id] = true
		title, preview := claudeHead(f)
		if side, err := os.ReadFile(strings.TrimSuffix(f, ".jsonl") + ".hubtitle"); err == nil {
			title = strings.TrimSpace(string(side))
		}
		if title == "" {
			title = id
		}
		out = append(out, Chat{
			Agent:     "claude",
			ID:        id,
			Title:     title,
			Preview:   preview,
			UpdatedAt: fi.ModTime().UnixMilli(),
			CreatedAt: fi.ModTime().UnixMilli(),
		})
	}
	return out
}

func (m *Manager) claudeMessages(id string) ([]TranscriptMessage, Chat, bool) {
	path := m.claudeTranscript(id)
	if path == "" {
		return nil, Chat{}, false
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, Chat{}, false
	}
	defer f.Close()
	var out []TranscriptMessage
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 64<<10), 4<<20)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}
		var rec struct {
			Type      string `json:"type"`
			Timestamp string `json:"timestamp"`
			Message   struct {
				Role    string `json:"role"`
				Content json.RawMessage `json:"content"`
			} `json:"message"`
		}
		if json.Unmarshal([]byte(line), &rec) != nil {
			continue
		}
		if rec.Type != "user" && rec.Type != "assistant" {
			continue
		}
		text := claudeContentText(rec.Message.Content)
		if text == "" {
			continue
		}
		role := rec.Message.Role
		if role == "" {
			role = rec.Type
		}
		ts := parseRFC3339Millis(rec.Timestamp)
		out = append(out, TranscriptMessage{
			ID:        fmt.Sprintf("claude-%s-%d", id, len(out)),
			Role:      role,
			Text:      text,
			CreatedAt: ts,
		})
	}
	info := Chat{Agent: "claude", ID: id, Title: id}
	for _, c := range m.claudeChats() {
		if c.ID == id {
			info = c
			break
		}
	}
	return out, info, true
}

// ----- shared helpers used by chats -----

func mustJSON(v interface{}) string {
	b, _ := json.Marshal(v)
	return string(b)
}

func lastRunes(s string, n int) string {
	s = strings.TrimSpace(s)
	r := []rune(s)
	if len(r) > n {
		return string(r[:n-1]) + "…"
	}
	return s
}

func shortHash(s string) string {
	sum := sha1.Sum([]byte(s))
	return hex.EncodeToString(sum[:12])
}

var _ = strings.TrimSpace // keep strings imported even if a branch trims differently
