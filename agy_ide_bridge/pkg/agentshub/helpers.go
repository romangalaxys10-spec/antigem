package agentshub

import (
	"bufio"
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

var (
	uuidRe     = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
	hexRe      = regexp.MustCompile(`^[0-9a-fA-F]{24,}$`)
	b64Re      = regexp.MustCompile(`^[A-Za-z0-9_\-+/]{40,}={0,2}$`)
	antigemRe  = regexp.MustCompile(`<antigem-expansion[^>]*>[\s\S]*?</antigem-expansion>`)
	memoryRe   = regexp.MustCompile(`\[AntiGem agent memory:[\s\S]*?\n\]\n?`)
	agyTimeRe  = regexp.MustCompile(`(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})`)
	idRe       = regexp.MustCompile(`[^A-Za-z0-9._-]`)
)

// cleanUserText drops the AntiGem memory expansion the app prepends to every
// first user message: the hub shows the user's own words.
func cleanUserText(s string) string {
	s = antigemRe.ReplaceAllString(s, "")
	s = memoryRe.ReplaceAllString(s, "")
	s = strings.Trim(s, "\n ")
	s = strings.ReplaceAll(s, "\n\n\n", "\n\n")
	return strings.TrimSpace(s)
}

func parseAgyTime(s string) int64 {
	m := agyTimeRe.FindStringSubmatch(s)
	if m == nil {
		return 0
	}
	t, err := time.ParseInLocation("2006-01-02 15:04:05", m[1], time.UTC)
	if err != nil {
		return 0
	}
	return t.UnixMilli()
}

func parseRFC3339Millis(s string) int64 {
	t, err := time.Parse(time.RFC3339, s)
	if err != nil {
		return 0
	}
	return t.UnixMilli()
}

// agyStepText pulls the user / assistant words out of an Antigravity step.
// Steps are protobuf; most of the bytes are ids, hashes and base64.
func agyStepText(payload []byte, kind string) string {
	var strings_ []string
	walkProtoStrings(payload, &strings_, 0)
	keep := make([]string, 0, len(strings_))
	seen := map[string]bool{}
	for _, s := range strings_ {
		s = strings.TrimSpace(s)
		if !keepAgyString(s) {
			continue
		}
		if seen[s] {
			continue
		}
		seen[s] = true
		keep = append(keep, s)
	}
	if len(keep) == 0 {
		return ""
	}
	if kind == "user" {
		// the user's words are usually the last human-looking string
		for i := len(keep) - 1; i >= 0; i-- {
			if looksHuman(keep[i]) {
				return keep[i]
			}
		}
		return keep[len(keep)-1]
	}
	for _, s := range keep {
		if utf8.RuneCountInString(s) >= 2 && looksHuman(s) {
			return s
		}
	}
	return ""
}

func looksHuman(s string) bool {
	if len(s) < 2 {
		return false
	}
	letters := 0
	for _, r := range s {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || r > 127 {
			letters++
		}
	}
	return letters >= 2
}

func keepAgyString(s string) bool {
	if s == "" || len(s) < 2 {
		return false
	}
	if uuidRe.MatchString(s) || hexRe.MatchString(s) || b64Re.MatchString(s) {
		return false
	}
	if strings.HasPrefix(s, "bot-") || strings.HasPrefix(s, "msg_") || strings.HasPrefix(s, "ses_") {
		return false
	}
	if strings.HasPrefix(s, "file://") || strings.HasPrefix(s, "/data/") || strings.HasPrefix(s, "/proc/") {
		return false
	}
	switch s {
	case "sessionID", "modelID", "assistant", "user", "tool", "tools", "cascade":
		return false
	}
	if strings.HasPrefix(s, "{") || strings.HasPrefix(s, "[") || strings.HasPrefix(s, "0.") {
		return false
	}
	if !anyLetter(s) {
		return false
	}
	if strings.Contains(s, "antigem-expansion") || strings.HasPrefix(s, "[AntiGem") {
		return false
	}
	return true
}

func anyLetter(s string) bool {
	for _, r := range s {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || r >= 0x80 {
			return true
		}
	}
	return false
}

// walkProtoStrings collects length-delimited UTF-8 fields of a protobuf message.
// Nested messages that do not decode as UTF-8 are walked as well. Depth is
// bounded: a truncated payload must not spin.
func walkProtoStrings(data []byte, out *[]string, depth int) {
	if depth > 16 || len(data) == 0 {
		return
	}
	i, n := 0, len(data)
	for i < n {
		var tag uint64
		var shift uint
		ok := false
		for i < n {
			b := data[i]
			i++
			tag |= uint64(b&0x7f) << shift
			if b&0x80 == 0 {
				ok = true
				break
			}
			shift += 7
			if shift > 35 {
				return
			}
		}
		if !ok {
			return
		}
		wire := tag & 7
		switch wire {
		case 0:
			for i < n {
				b := data[i]
				i++
				if b&0x80 == 0 {
					break
				}
			}
		case 1:
			i += 8
		case 2:
			var length uint64
			shift := uint(0)
			ok := false
			for i < n {
				b := data[i]
				i++
				length |= uint64(b&0x7f) << shift
				if b&0x80 == 0 {
					ok = true
					break
				}
				shift += 7
				if shift > 35 {
					return
				}
			}
			if !ok || i+int(length) > n {
				return
			}
			chunk := data[i : i+int(length)]
			i += int(length)
			if isUTF8(chunk) {
				*out = append(*out, string(chunk))
			} else {
				walkProtoStrings(chunk, out, depth+1)
			}
		case 5:
			i += 4
		default:
			return
		}
	}
}

func isUTF8(b []byte) bool {
	if len(b) == 0 {
		return false
	}
	if !utf8.Valid(b) {
		return false
	}
	printable := 0
	for _, r := range string(b) {
		if r == '\n' || r == '\r' || r == '\t' || r >= 0x20 {
			printable++
		}
	}
	return printable*10 >= len(b)*8
}

// ----- small io / path helpers -----

func writeJSONFile(path string, v interface{}) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func httpJSON(w http.ResponseWriter, status int, data interface{}) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Access-Control-Allow-Origin", "*")
	w.Header().Set("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
	w.Header().Set("Access-Control-Allow-Headers", "Content-Type, Authorization, *")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(data)
}

func readBodyJSON(r *http.Request, into interface{}) error {
	defer r.Body.Close()
	dec := json.NewDecoder(io.LimitReader(r.Body, 1<<20))
	return dec.Decode(into)
}

func sha1Hex(s string) string {
	sum := sha1.Sum([]byte(s))
	return hex.EncodeToString(sum[:])
}

// claudeContentText extracts the visible text of a Claude message content
// (a plain string, or an array of text blocks).
func claudeContentText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return strings.TrimSpace(s)
	}
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if json.Unmarshal(raw, &parts) == nil {
		var out []string
		for _, p := range parts {
			if p.Type == "text" && strings.TrimSpace(p.Text) != "" {
				out = append(out, strings.TrimSpace(p.Text))
			}
		}
		return strings.Join(out, "\n")
	}
	return ""
}

// claudeHead returns a title and preview from a Claude transcript.
func claudeHead(path string) (string, string) {
	f, err := os.Open(path)
	if err != nil {
		return "", ""
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 64<<10), 4<<20)
	title, preview := "", ""
	for sc.Scan() {
		var rec struct {
			Type    string          `json:"type"`
			Summary string          `json:"summary"`
			Message struct {
				Content json.RawMessage `json:"content"`
			} `json:"message"`
		}
		if json.Unmarshal(sc.Bytes(), &rec) != nil {
			continue
		}
		if rec.Type == "summary" && rec.Summary != "" {
			title = rec.Summary
			continue
		}
		if rec.Type == "user" && preview == "" {
			preview = cleanUserText(claudeContentText(rec.Message.Content))
		}
		if title != "" && preview != "" {
			break
		}
	}
	if title == "" {
		title = firstLine(preview)
	}
	if len(preview) > 160 {
		preview = preview[:160] + "…"
	}
	return firstLine(title), firstLine(preview)
}

func firstLine(s string) string {
	s = strings.TrimSpace(s)
	if i := strings.IndexAny(s, "\r\n"); i >= 0 {
		s = strings.TrimSpace(s[:i])
	}
	if len(s) > 100 {
		s = s[:100] + "…"
	}
	return s
}
