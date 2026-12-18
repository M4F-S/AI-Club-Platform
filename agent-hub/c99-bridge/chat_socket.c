#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE 1
#endif

#include "chat_socket.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define CHAT_JSON_MAX_DEPTH 64
#define CHAT_MAX_OUT_JSON_BYTES (16u * 1024u * 1024u)

/* --------------------------------------------------------------------------
 * Small Portable Utilities
 * -------------------------------------------------------------------------- */

static char *chat_strdup_n(const char *s, size_t n) {
    char *out = (char *)malloc(n + 1u);
    if (!out) {
        return NULL;
    }
    if (n > 0u) {
        memcpy(out, s, n);
    }
    out[n] = '\0';
    return out;
}

static char *chat_strdup(const char *s) {
    if (!s) {
        return NULL;
    }
    return chat_strdup_n(s, strlen(s));
}

static int64_t monotonic_now_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (int64_t)ts.tv_sec * 1000 + (int64_t)(ts.tv_nsec / 1000000L);
}

static bool set_fd_nonblock_cloexec(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) {
        return false;
    }
    flags = fcntl(fd, F_GETFD, 0);
    if (flags < 0 || fcntl(fd, F_SETFD, flags | FD_CLOEXEC) < 0) {
        return false;
    }
    return true;
}

static double current_rss_mb(void) {
#if defined(__linux__)
    FILE *fp = fopen("/proc/self/statm", "r");
    if (fp) {
        unsigned long size_pages = 0;
        unsigned long res_pages = 0;
        int matched = fscanf(fp, "%lu %lu", &size_pages, &res_pages);
        fclose(fp);
        if (matched == 2) {
            long page_sz = sysconf(_SC_PAGESIZE);
            if (page_sz > 0) {
                return ((double)res_pages * (double)page_sz) / (1024.0 * 1024.0);
            }
        }
    }
#endif
    {
        struct rusage ru;
        if (getrusage(RUSAGE_SELF, &ru) == 0) {
#if defined(__APPLE__)
            return (double)ru.ru_maxrss / (1024.0 * 1024.0);
#else
            return (double)ru.ru_maxrss / 1024.0;
#endif
        }
    }
    return 0.0;
}

/* --------------------------------------------------------------------------
 * Dynamic JSON String Builder
 * -------------------------------------------------------------------------- */

typedef struct ChatJsonBuf {
    char *data;
    size_t len;
    size_t cap;
    bool oom;
} ChatJsonBuf;

static void json_buf_init(ChatJsonBuf *b) {
    b->data = NULL;
    b->len = 0u;
    b->cap = 0u;
    b->oom = false;
}

static void json_buf_free(ChatJsonBuf *b) {
    free(b->data);
    b->data = NULL;
    b->len = 0u;
    b->cap = 0u;
}

static bool json_buf_reserve(ChatJsonBuf *b, size_t extra) {
    size_t needed;
    size_t new_cap;
    char *next;

    if (b->oom) {
        return false;
    }
    if (extra > CHAT_MAX_OUT_JSON_BYTES || b->len > CHAT_MAX_OUT_JSON_BYTES - extra) {
        b->oom = true;
        return false;
    }
    needed = b->len + extra + 1u;
    if (needed <= b->cap) {
        return true;
    }
    new_cap = (b->cap == 0u) ? 512u : b->cap;
    while (new_cap < needed) {
        if (new_cap > (CHAT_MAX_OUT_JSON_BYTES + 1u) / 2u) {
            new_cap = CHAT_MAX_OUT_JSON_BYTES + 1u;
            break;
        }
        new_cap *= 2u;
    }
    if (new_cap < needed) {
        b->oom = true;
        return false;
    }
    next = (char *)realloc(b->data, new_cap);
    if (!next) {
        b->oom = true;
        return false;
    }
    b->data = next;
    b->cap = new_cap;
    return true;
}

static bool json_buf_append_raw(ChatJsonBuf *b, const char *s, size_t n) {
    if (!json_buf_reserve(b, n)) {
        return false;
    }
    if (n > 0u) {
        memcpy(b->data + b->len, s, n);
        b->len += n;
    }
    b->data[b->len] = '\0';
    return true;
}

static bool json_buf_append_cstr(ChatJsonBuf *b, const char *s) {
    if (!s) {
        return true;
    }
    return json_buf_append_raw(b, s, strlen(s));
}

static bool json_buf_append_char(ChatJsonBuf *b, char ch) {
    return json_buf_append_raw(b, &ch, 1u);
}

static bool json_buf_append_printf(ChatJsonBuf *b, const char *fmt, ...) {
    va_list ap1;
    va_list ap2;
    int needed;

    if (b->oom) {
        return false;
    }
    va_start(ap1, fmt);
    va_copy(ap2, ap1);
    needed = vsnprintf(NULL, 0, fmt, ap1);
    va_end(ap1);
    if (needed < 0) {
        va_end(ap2);
        b->oom = true;
        return false;
    }
    if (!json_buf_reserve(b, (size_t)needed)) {
        va_end(ap2);
        return false;
    }
    vsnprintf(b->data + b->len, (size_t)needed + 1u, fmt, ap2);
    va_end(ap2);
    b->len += (size_t)needed;
    return true;
}

static bool json_buf_append_escaped_str(ChatJsonBuf *b, const char *s) {
    const unsigned char *p = (const unsigned char *)(s ? s : "");
    if (!json_buf_append_char(b, '"')) {
        return false;
    }
    while (*p != '\0') {
        unsigned char c = *p++;
        switch (c) {
        case '"':
            if (!json_buf_append_raw(b, "\\\"", 2u)) return false;
            break;
        case '\\':
            if (!json_buf_append_raw(b, "\\\\", 2u)) return false;
            break;
        case '\b':
            if (!json_buf_append_raw(b, "\\b", 2u)) return false;
            break;
        case '\f':
            if (!json_buf_append_raw(b, "\\f", 2u)) return false;
            break;
        case '\n':
            if (!json_buf_append_raw(b, "\\n", 2u)) return false;
            break;
        case '\r':
            if (!json_buf_append_raw(b, "\\r", 2u)) return false;
            break;
        case '\t':
            if (!json_buf_append_raw(b, "\\t", 2u)) return false;
            break;
        default:
            if (c < 0x20u) {
                if (!json_buf_append_printf(b, "\\u%04x", (unsigned int)c)) return false;
            } else {
                if (!json_buf_append_char(b, (char)c)) return false;
            }
            break;
        }
    }
    return json_buf_append_char(b, '"');
}

/* --------------------------------------------------------------------------
 * Minimal Strict JSON Object Parser (Top-Level String Key/Value Extraction)
 * -------------------------------------------------------------------------- */

typedef struct ChatParsedCmd {
    char *op;
    char *session_id;
    char *title;
    char *prompt;
    char *choice;
    char *request_id;
} ChatParsedCmd;

static void parsed_cmd_free(ChatParsedCmd *cmd) {
    if (!cmd) {
        return;
    }
    free(cmd->op);
    free(cmd->session_id);
    free(cmd->title);
    free(cmd->prompt);
    free(cmd->choice);
    free(cmd->request_id);
    memset(cmd, 0, sizeof(*cmd));
}

static const char *skip_ws(const char *p) {
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') {
        p++;
    }
    return p;
}

static int hex_digit_val(char ch) {
    if (ch >= '0' && ch <= '9') return ch - '0';
    if (ch >= 'a' && ch <= 'f') return 10 + (ch - 'a');
    if (ch >= 'A' && ch <= 'F') return 10 + (ch - 'A');
    return -1;
}

static bool parse_hex4(const char *p, uint32_t *out) {
    uint32_t v = 0;
    int i;
    for (i = 0; i < 4; i++) {
        int d = hex_digit_val(p[i]);
        if (d < 0) {
            return false;
        }
        v = (v << 4) | (uint32_t)d;
    }
    *out = v;
    return true;
}

static bool append_utf8_cp(ChatJsonBuf *b, uint32_t cp) {
    char tmp[4];
    if (cp == 0u || cp > 0x10FFFFu) {
        return false;
    }
    if (cp <= 0x7Fu) {
        tmp[0] = (char)cp;
        return json_buf_append_raw(b, tmp, 1u);
    }
    if (cp <= 0x7FFu) {
        tmp[0] = (char)(0xC0u | (cp >> 6));
        tmp[1] = (char)(0x80u | (cp & 0x3Fu));
        return json_buf_append_raw(b, tmp, 2u);
    }
    if (cp <= 0xFFFFu) {
        tmp[0] = (char)(0xE0u | (cp >> 12));
        tmp[1] = (char)(0x80u | ((cp >> 6) & 0x3Fu));
        tmp[2] = (char)(0x80u | (cp & 0x3Fu));
        return json_buf_append_raw(b, tmp, 3u);
    }
    tmp[0] = (char)(0xF0u | (cp >> 18));
    tmp[1] = (char)(0x80u | ((cp >> 12) & 0x3Fu));
    tmp[2] = (char)(0x80u | ((cp >> 6) & 0x3Fu));
    tmp[3] = (char)(0x80u | (cp & 0x3Fu));
    return json_buf_append_raw(b, tmp, 4u);
}

static bool parse_json_string(const char **pp, char **out_str) {
    const char *p = *pp;
    ChatJsonBuf buf;

    if (*p != '"') {
        return false;
    }
    p++;
    json_buf_init(&buf);
    if (!json_buf_append_raw(&buf, "", 0u)) {
        json_buf_free(&buf);
        return false;
    }

    while (*p != '\0') {
        unsigned char c = (unsigned char)*p++;
        if (c == '"') {
            *pp = p;
            *out_str = buf.data;
            return true;
        }
        if (c < 0x20u) {
            json_buf_free(&buf);
            return false;
        }
        if (c == '\\') {
            char esc = *p++;
            switch (esc) {
            case '"':
            case '\\':
            case '/':
                if (!json_buf_append_char(&buf, esc)) goto fail;
                break;
            case 'b':
                if (!json_buf_append_char(&buf, '\b')) goto fail;
                break;
            case 'f':
                if (!json_buf_append_char(&buf, '\f')) goto fail;
                break;
            case 'n':
                if (!json_buf_append_char(&buf, '\n')) goto fail;
                break;
            case 'r':
                if (!json_buf_append_char(&buf, '\r')) goto fail;
                break;
            case 't':
                if (!json_buf_append_char(&buf, '\t')) goto fail;
                break;
            case 'u': {
                uint32_t cp = 0;
                if (!parse_hex4(p, &cp)) goto fail;
                p += 4;
                if (cp >= 0xD800u && cp <= 0xDBFFu) {
                    uint32_t low = 0;
                    if (p[0] != '\\' || p[1] != 'u' || !parse_hex4(p + 2, &low)) {
                        goto fail;
                    }
                    if (low < 0xDC00u || low > 0xDFFFu) {
                        goto fail;
                    }
                    p += 6;
                    cp = 0x10000u + (((cp - 0xD800u) << 10) | (low - 0xDC00u));
                } else if (cp >= 0xDC00u && cp <= 0xDFFFu) {
                    goto fail;
                }
                if (!append_utf8_cp(&buf, cp)) goto fail;
                break;
            }
            default:
                goto fail;
            }
        } else {
            if (!json_buf_append_char(&buf, (char)c)) goto fail;
        }
    }

fail:
    json_buf_free(&buf);
    return false;
}

static bool skip_json_string_scan(const char **pp) {
    const char *p = *pp;
    if (*p != '"') {
        return false;
    }
    p++;
    while (*p != '\0') {
        unsigned char c = (unsigned char)*p++;
        if (c == '"') {
            *pp = p;
            return true;
        }
        if (c < 0x20u) {
            return false;
        }
        if (c == '\\') {
            char esc = *p++;
            if (esc == '\0') {
                return false;
            }
            if (esc == 'u') {
                uint32_t dummy = 0;
                if (!parse_hex4(p, &dummy)) {
                    return false;
                }
                p += 4;
            } else if (esc != '"' && esc != '\\' && esc != '/' &&
                       esc != 'b' && esc != 'f' && esc != 'n' &&
                       esc != 'r' && esc != 't') {
                return false;
            }
        }
    }
    return false;
}

static bool skip_json_value(const char **pp, int depth) {
    const char *p;
    if (depth > CHAT_JSON_MAX_DEPTH) {
        return false;
    }
    p = skip_ws(*pp);
    if (*p == '"') {
        if (!skip_json_string_scan(&p)) return false;
        *pp = p;
        return true;
    }
    if (*p == '{') {
        p = skip_ws(p + 1);
        if (*p == '}') {
            *pp = p + 1;
            return true;
        }
        for (;;) {
            p = skip_ws(p);
            if (!skip_json_string_scan(&p)) return false;
            p = skip_ws(p);
            if (*p != ':') return false;
            p++;
            if (!skip_json_value(&p, depth + 1)) return false;
            p = skip_ws(p);
            if (*p == '}') {
                *pp = p + 1;
                return true;
            }
            if (*p != ',') return false;
            p++;
        }
    }
    if (*p == '[') {
        p = skip_ws(p + 1);
        if (*p == ']') {
            *pp = p + 1;
            return true;
        }
        for (;;) {
            if (!skip_json_value(&p, depth + 1)) return false;
            p = skip_ws(p);
            if (*p == ']') {
                *pp = p + 1;
                return true;
            }
            if (*p != ',') return false;
            p++;
        }
    }
    if (strncmp(p, "true", 4) == 0) {
        *pp = p + 4;
        return true;
    }
    if (strncmp(p, "false", 5) == 0) {
        *pp = p + 5;
        return true;
    }
    if (strncmp(p, "null", 4) == 0) {
        *pp = p + 4;
        return true;
    }
    /* Number */
    if (*p == '-') {
        p++;
    }
    if (*p == '0') {
        p++;
    } else if (*p >= '1' && *p <= '9') {
        while (*p >= '0' && *p <= '9') p++;
    } else {
        return false;
    }
    if (*p == '.') {
        p++;
        if (*p < '0' || *p > '9') return false;
        while (*p >= '0' && *p <= '9') p++;
    }
    if (*p == 'e' || *p == 'E') {
        p++;
        if (*p == '+' || *p == '-') p++;
        if (*p < '0' || *p > '9') return false;
        while (*p >= '0' && *p <= '9') p++;
    }
    *pp = p;
    return true;
}

static bool assign_cmd_field(char **dst, const char **pp, bool allow_null) {
    const char *p = skip_ws(*pp);
    if (*p == '"') {
        char *val = NULL;
        if (!parse_json_string(&p, &val)) {
            return false;
        }
        free(*dst);
        *dst = val;
        *pp = p;
        return true;
    }
    if (allow_null && strncmp(p, "null", 4) == 0) {
        free(*dst);
        *dst = NULL;
        *pp = p + 4;
        return true;
    }
    return false;
}

static bool parse_command_json(const char *line, ChatParsedCmd *cmd) {
    const char *p;
    memset(cmd, 0, sizeof(*cmd));
    if (!line) {
        return false;
    }
    p = skip_ws(line);
    if (*p != '{') {
        return false;
    }
    p = skip_ws(p + 1);
    if (*p == '}') {
        return false; /* missing required "op" */
    }
    for (;;) {
        char *key = NULL;
        bool ok_val = false;
        p = skip_ws(p);
        if (!parse_json_string(&p, &key)) {
            goto fail;
        }
        p = skip_ws(p);
        if (*p != ':') {
            free(key);
            goto fail;
        }
        p = skip_ws(p + 1);

        if (strcmp(key, "op") == 0) {
            ok_val = assign_cmd_field(&cmd->op, &p, false);
        } else if (strcmp(key, "session_id") == 0) {
            ok_val = assign_cmd_field(&cmd->session_id, &p, true);
        } else if (strcmp(key, "title") == 0) {
            ok_val = assign_cmd_field(&cmd->title, &p, true);
        } else if (strcmp(key, "prompt") == 0) {
            ok_val = assign_cmd_field(&cmd->prompt, &p, false);
        } else if (strcmp(key, "choice") == 0) {
            ok_val = assign_cmd_field(&cmd->choice, &p, true);
        } else if (strcmp(key, "request_id") == 0) {
            ok_val = assign_cmd_field(&cmd->request_id, &p, true);
        } else {
            ok_val = skip_json_value(&p, 0);
        }
        free(key);
        if (!ok_val) {
            goto fail;
        }

        p = skip_ws(p);
        if (*p == '}') {
            p = skip_ws(p + 1);
            if (*p != '\0') {
                goto fail;
            }
            if (!cmd->op || cmd->op[0] == '\0') {
                goto fail;
            }
            return true;
        }
        if (*p != ',') {
            goto fail;
        }
        p++;
    }

fail:
    parsed_cmd_free(cmd);
    return false;
}

/* --------------------------------------------------------------------------
 * Buffered Non-Blocking Socket Connection I/O
 * -------------------------------------------------------------------------- */

typedef struct ChatConn {
    int fd;
    char *buf;
    size_t len;
    size_t cap;
    size_t max_line_bytes;
    int io_timeout_ms;
    bool eof;
    bool broken;
    bool line_too_long;
} ChatConn;

static void conn_init(ChatConn *c, int fd, size_t max_line_bytes, int io_timeout_ms) {
    memset(c, 0, sizeof(*c));
    c->fd = fd;
    c->max_line_bytes = (max_line_bytes > 0u) ? max_line_bytes : CHAT_SOCKET_MAX_LINE_BYTES;
    c->io_timeout_ms = (io_timeout_ms > 0) ? io_timeout_ms : CHAT_SOCKET_DEFAULT_IO_TIMEOUT_MS;
}

static void conn_free(ChatConn *c) {
    free(c->buf);
    c->buf = NULL;
    c->len = 0u;
    c->cap = 0u;
    if (c->fd >= 0) {
        close(c->fd);
        c->fd = -1;
    }
}

static bool conn_send_all(ChatConn *c, const char *data, size_t len) {
    size_t sent = 0u;
    int64_t deadline = monotonic_now_ms() + (int64_t)c->io_timeout_ms;

    if (c->broken || c->fd < 0) {
        return false;
    }

    while (sent < len) {
        ssize_t n;
#ifdef MSG_NOSIGNAL
        n = send(c->fd, data + sent, len - sent, MSG_NOSIGNAL);
#else
        n = write(c->fd, data + sent, len - sent);
#endif
        if (n > 0) {
            sent += (size_t)n;
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            struct pollfd pfd;
            int64_t rem = deadline - monotonic_now_ms();
            int rc;
            if (rem <= 0) {
                c->broken = true;
                return false;
            }
            pfd.fd = c->fd;
            pfd.events = POLLOUT;
            pfd.revents = 0;
            rc = poll(&pfd, 1, (rem > (int64_t)INT_MAX) ? INT_MAX : (int)rem);
            if (rc <= 0) {
                if (rc < 0 && errno == EINTR) {
                    continue;
                }
                c->broken = true;
                return false;
            }
            if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
                c->broken = true;
                return false;
            }
            continue;
        }
        c->broken = true;
        return false;
    }
    return true;
}

static bool conn_send_json_buf(ChatConn *c, ChatJsonBuf *b) {
    if (b->oom) {
        return false;
    }
    if (!json_buf_append_char(b, '\n')) {
        return false;
    }
    return conn_send_all(c, b->data, b->len);
}

static bool conn_send_ok_error(ChatConn *c, const char *err_msg) {
    ChatJsonBuf b;
    bool ok;
    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"ok\":false,\"error\":");
    json_buf_append_escaped_str(&b, err_msg ? err_msg : "error");
    json_buf_append_char(&b, '}');
    ok = conn_send_json_buf(c, &b);
    json_buf_free(&b);
    return ok;
}

static bool conn_send_turn_error(ChatConn *c, const char *err_msg) {
    ChatJsonBuf b;
    bool ok;
    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"event\":\"error\",\"message\":");
    json_buf_append_escaped_str(&b, err_msg ? err_msg : "turn failed");
    json_buf_append_char(&b, '}');
    ok = conn_send_json_buf(c, &b);
    json_buf_free(&b);
    return ok;
}

static bool conn_ensure_rx_cap(ChatConn *c, size_t min_cap) {
    size_t new_cap;
    char *next;

    if (min_cap > c->max_line_bytes) {
        min_cap = c->max_line_bytes;
    }
    if (c->cap >= min_cap) {
        return true;
    }
    new_cap = (c->cap == 0u) ? 4096u : c->cap;
    while (new_cap < min_cap) {
        if (new_cap > c->max_line_bytes / 2u) {
            new_cap = c->max_line_bytes;
            break;
        }
        new_cap *= 2u;
    }
    next = (char *)realloc(c->buf, new_cap);
    if (!next) {
        return false;
    }
    c->buf = next;
    c->cap = new_cap;
    return true;
}

/* Pops one complete '\n'-terminated line from c->buf.
 * Returns: 1 = line returned in *out_line, 0 = need more bytes, -1 = line exceeded max_line_bytes or OOM. */
static int conn_pop_line(ChatConn *c, char **out_line) {
    size_t i;
    for (i = 0u; i < c->len; i++) {
        if (c->buf[i] == '\n') {
            size_t line_len = i;
            size_t rem;
            char *line;
            if (line_len > 0u && c->buf[line_len - 1u] == '\r') {
                line_len--;
            }
            line = chat_strdup_n(c->buf, line_len);
            if (!line) {
                return -1;
            }
            rem = c->len - (i + 1u);
            if (rem > 0u) {
                memmove(c->buf, c->buf + i + 1u, rem);
            }
            c->len = rem;
            *out_line = line;
            return 1;
        }
    }
    if (c->len >= c->max_line_bytes) {
        c->line_too_long = true;
        return -1;
    }
    return 0;
}

static int conn_read_available(ChatConn *c) {
    if (c->eof || c->broken || c->line_too_long) {
        return 0;
    }
    for (;;) {
        size_t avail;
        ssize_t n;
        if (c->len >= c->max_line_bytes) {
            c->line_too_long = true;
            return -1;
        }
        if (!conn_ensure_rx_cap(c, c->len + 4096u)) {
            return -1;
        }
        avail = c->cap - c->len;
        if (avail == 0u) {
            c->line_too_long = true;
            return -1;
        }
        n = read(c->fd, c->buf + c->len, avail);
        if (n > 0) {
            c->len += (size_t)n;
            /* Stop eagerly once we already have a newline so we do not block on next read */
            if (memchr(c->buf, '\n', c->len) != NULL) {
                return 1;
            }
            continue;
        }
        if (n == 0) {
            c->eof = true;
            return 0;
        }
        if (errno == EINTR) {
            continue;
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            return 1;
        }
        c->broken = true;
        return -1;
    }
}

typedef enum ConnReadStatus {
    CONN_LINE_OK = 0,
    CONN_LINE_TIMEOUT = 1,
    CONN_LINE_EOF = 2,
    CONN_LINE_TOO_LONG = 3,
    CONN_LINE_ERROR = 4
} ConnReadStatus;

static ConnReadStatus conn_read_line_timeout(ChatConn *c, int timeout_ms, char **out_line) {
    int64_t deadline;
    *out_line = NULL;

    {
        int pop = conn_pop_line(c, out_line);
        if (pop == 1) return CONN_LINE_OK;
        if (pop < 0) return c->line_too_long ? CONN_LINE_TOO_LONG : CONN_LINE_ERROR;
    }

    if (c->eof) return CONN_LINE_EOF;
    if (c->broken) return CONN_LINE_ERROR;

    deadline = monotonic_now_ms() + (int64_t)(timeout_ms >= 0 ? timeout_ms : 0);

    for (;;) {
        struct pollfd pfd;
        int64_t rem = deadline - monotonic_now_ms();
        int poll_ms;
        int rc;

        if (rem <= 0) {
            return CONN_LINE_TIMEOUT;
        }
        poll_ms = (rem > (int64_t)INT_MAX) ? INT_MAX : (int)rem;
        pfd.fd = c->fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        rc = poll(&pfd, 1, poll_ms);
        if (rc == 0) {
            return CONN_LINE_TIMEOUT;
        }
        if (rc < 0) {
            if (errno == EINTR) {
                continue;
            }
            c->broken = true;
            return CONN_LINE_ERROR;
        }
        if (pfd.revents & (POLLERR | POLLNVAL)) {
            c->broken = true;
            return CONN_LINE_ERROR;
        }
        if (pfd.revents & (POLLIN | POLLHUP)) {
            int rrc = conn_read_available(c);
            int pop = conn_pop_line(c, out_line);
            if (pop == 1) return CONN_LINE_OK;
            if (pop < 0) return c->line_too_long ? CONN_LINE_TOO_LONG : CONN_LINE_ERROR;
            if (rrc < 0) return c->line_too_long ? CONN_LINE_TOO_LONG : CONN_LINE_ERROR;
            if (c->eof) return CONN_LINE_EOF;
        }
    }
}

/* --------------------------------------------------------------------------
 * Active Turn Streaming & Bounded 60s HITL Approval Sink
 * -------------------------------------------------------------------------- */

typedef struct ChatTurnCtx {
    ChatSocketServer *srv;
    ChatConn *conn;
    bool terminal_emitted;
    bool cancelled;
    bool timed_out;
    bool disconnected;
    uint64_t req_seq;
} ChatTurnCtx;

static bool conn_peek_line_is_cancel(const ChatConn *c, size_t *out_consume_len) {
    const char *nl;
    size_t raw_len;
    size_t trim_len;
    char *copy;
    ChatParsedCmd cmd;
    bool is_cancel = false;

    if (!c || c->len == 0u || !c->buf) {
        return false;
    }
    nl = (const char *)memchr(c->buf, '\n', c->len);
    if (!nl) {
        return false;
    }
    raw_len = (size_t)(nl - c->buf) + 1u;
    trim_len = raw_len - 1u;
    if (trim_len > 0u && c->buf[trim_len - 1u] == '\r') {
        trim_len--;
    }
    copy = chat_strdup_n(c->buf, trim_len);
    if (!copy) {
        return false;
    }
    if (parse_command_json(copy, &cmd) && strcmp(cmd.op, "cancel") == 0) {
        is_cancel = true;
        *out_consume_len = raw_len;
    }
    parsed_cmd_free(&cmd);
    free(copy);
    return is_cancel;
}

static void turn_check_nonblocking_control(ChatTurnCtx *tctx) {
    struct pollfd pfd;
    int rc;
    size_t consume_len = 0u;

    if (tctx->cancelled || tctx->disconnected) {
        return;
    }

    /* Inspect already-buffered lines first (handles pipelined cancel). */
    if (conn_peek_line_is_cancel(tctx->conn, &consume_len)) {
        size_t rem = tctx->conn->len - consume_len;
        if (rem > 0u) {
            memmove(tctx->conn->buf, tctx->conn->buf + consume_len, rem);
        }
        tctx->conn->len = rem;
        tctx->cancelled = true;
        return;
    }

    if (tctx->conn->broken || tctx->conn->line_too_long) {
        tctx->disconnected = true;
        tctx->cancelled = true;
        return;
    }
    if (tctx->conn->eof) {
        return;
    }

    pfd.fd = tctx->conn->fd;
    pfd.events = POLLIN;
    pfd.revents = 0;
    rc = poll(&pfd, 1, 0);
    if (rc > 0) {
        if (pfd.revents & (POLLERR | POLLNVAL)) {
            tctx->disconnected = true;
            tctx->cancelled = true;
            return;
        }
        if (pfd.revents & (POLLIN | POLLHUP)) {
            (void)conn_read_available(tctx->conn);
            if (conn_peek_line_is_cancel(tctx->conn, &consume_len)) {
                size_t rem = tctx->conn->len - consume_len;
                if (rem > 0u) {
                    memmove(tctx->conn->buf, tctx->conn->buf + consume_len, rem);
                }
                tctx->conn->len = rem;
                tctx->cancelled = true;
            } else if (tctx->conn->broken || tctx->conn->line_too_long) {
                tctx->disconnected = true;
                tctx->cancelled = true;
            }
        }
    }
}

static bool turn_emit_kv2(void *vctx,
                          const char *event_name,
                          const char *k1,
                          const char *v1,
                          const char *k2,
                          const char *v2) {
    ChatTurnCtx *tctx = (ChatTurnCtx *)vctx;
    ChatJsonBuf b;
    bool ok;

    if (!tctx || tctx->disconnected || tctx->conn->broken) {
        return false;
    }
    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"event\":");
    json_buf_append_escaped_str(&b, event_name);
    if (k1) {
        json_buf_append_char(&b, ',');
        json_buf_append_escaped_str(&b, k1);
        json_buf_append_char(&b, ':');
        json_buf_append_escaped_str(&b, v1 ? v1 : "");
    }
    if (k2) {
        json_buf_append_char(&b, ',');
        json_buf_append_escaped_str(&b, k2);
        json_buf_append_char(&b, ':');
        json_buf_append_escaped_str(&b, v2 ? v2 : "");
    }
    json_buf_append_char(&b, '}');
    ok = conn_send_json_buf(tctx->conn, &b);
    json_buf_free(&b);
    if (!ok) {
        tctx->disconnected = true;
        tctx->cancelled = true;
    }
    return ok;
}

static bool turn_emit_tool_started(void *vctx, const char *name, const char *args) {
    return turn_emit_kv2(vctx, "tool.started", "name", name, "args", args);
}

static bool turn_emit_tool_completed(void *vctx, const char *name, const char *result) {
    return turn_emit_kv2(vctx, "tool.completed", "name", name, "result", result);
}

static bool turn_emit_assistant_completed(void *vctx, const char *content) {
    return turn_emit_kv2(vctx, "assistant.completed", "content", content, NULL, NULL);
}

static bool turn_emit_error(void *vctx, const char *message) {
    ChatTurnCtx *tctx = (ChatTurnCtx *)vctx;
    bool ok = turn_emit_kv2(vctx, "error", "message", message, NULL, NULL);
    if (tctx) {
        tctx->terminal_emitted = true;
    }
    return ok;
}

static bool turn_emit_raw_event(void *vctx, const char *event_name, const char *json_fields_raw) {
    ChatTurnCtx *tctx = (ChatTurnCtx *)vctx;
    ChatJsonBuf b;
    bool ok;

    if (!tctx || tctx->disconnected || tctx->conn->broken) {
        return false;
    }
    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"event\":");
    json_buf_append_escaped_str(&b, event_name);
    if (json_fields_raw && json_fields_raw[0] != '\0') {
        json_buf_append_char(&b, ',');
        json_buf_append_cstr(&b, json_fields_raw);
    }
    json_buf_append_char(&b, '}');
    ok = conn_send_json_buf(tctx->conn, &b);
    json_buf_free(&b);
    if (!ok) {
        tctx->disconnected = true;
        tctx->cancelled = true;
    }
    return ok;
}

static bool turn_is_cancelled(void *vctx) {
    ChatTurnCtx *tctx = (ChatTurnCtx *)vctx;
    if (!tctx) {
        return true;
    }
    turn_check_nonblocking_control(tctx);
    return tctx->cancelled || tctx->disconnected;
}

static ChatApprovalResult turn_request_approval(void *vctx,
                                                const char *request_id,
                                                const char *tool,
                                                const char *args) {
    ChatTurnCtx *tctx = (ChatTurnCtx *)vctx;
    char auto_req_id[64];
    const char *eff_req_id;
    int timeout_ms;
    int timeout_s;
    ChatJsonBuf b;
    bool sent;
    char *line = NULL;
    ConnReadStatus rstat;
    ChatParsedCmd cmd;
    ChatApprovalResult result = CHAT_APPROVAL_DENIED;

    if (!tctx) {
        return CHAT_APPROVAL_DISCONNECTED;
    }
    turn_check_nonblocking_control(tctx);
    if (tctx->disconnected) {
        return CHAT_APPROVAL_DISCONNECTED;
    }
    if (tctx->cancelled) {
        return CHAT_APPROVAL_CANCELLED;
    }

    tctx->req_seq++;
    if (request_id && request_id[0] != '\0') {
        eff_req_id = request_id;
    } else {
        snprintf(auto_req_id, sizeof(auto_req_id), "req-%llu", (unsigned long long)tctx->req_seq);
        eff_req_id = auto_req_id;
    }

    timeout_ms = (tctx->srv->approval_timeout_ms > 0)
                     ? tctx->srv->approval_timeout_ms
                     : CHAT_SOCKET_DEFAULT_APPROVAL_TIMEOUT_MS;
    timeout_s = (timeout_ms + 999) / 1000;
    if (timeout_s < 1) {
        timeout_s = 1;
    }

    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"event\":\"approval.requested\",\"request_id\":");
    json_buf_append_escaped_str(&b, eff_req_id);
    json_buf_append_cstr(&b, ",\"tool\":");
    json_buf_append_escaped_str(&b, tool ? tool : "");
    json_buf_append_cstr(&b, ",\"args\":");
    json_buf_append_escaped_str(&b, args ? args : "");
    json_buf_append_printf(&b, ",\"timeout_s\":%d}", timeout_s);
    sent = conn_send_json_buf(tctx->conn, &b);
    json_buf_free(&b);
    if (!sent) {
        tctx->disconnected = true;
        tctx->cancelled = true;
        return CHAT_APPROVAL_DISCONNECTED;
    }

    rstat = conn_read_line_timeout(tctx->conn, timeout_ms, &line);
    if (rstat == CONN_LINE_TIMEOUT) {
        tctx->timed_out = true;
        tctx->cancelled = true;
        return CHAT_APPROVAL_TIMEOUT;
    }
    if (rstat == CONN_LINE_EOF || rstat == CONN_LINE_ERROR) {
        tctx->disconnected = true;
        tctx->cancelled = true;
        return CHAT_APPROVAL_DISCONNECTED;
    }
    if (rstat == CONN_LINE_TOO_LONG) {
        tctx->cancelled = true;
        return CHAT_APPROVAL_CANCELLED;
    }

    if (!parse_command_json(line, &cmd)) {
        free(line);
        tctx->cancelled = true;
        return CHAT_APPROVAL_CANCELLED;
    }
    free(line);

    if (strcmp(cmd.op, "cancel") == 0) {
        tctx->cancelled = true;
        result = CHAT_APPROVAL_CANCELLED;
    } else if (strcmp(cmd.op, "approval") == 0) {
        if (cmd.request_id && cmd.request_id[0] != '\0' &&
            strcmp(cmd.request_id, eff_req_id) != 0) {
            result = CHAT_APPROVAL_DENIED;
        } else if (cmd.choice && strcmp(cmd.choice, "once") == 0) {
            result = CHAT_APPROVAL_APPROVED;
        } else {
            result = CHAT_APPROVAL_DENIED;
        }
    } else {
        tctx->cancelled = true;
        result = CHAT_APPROVAL_CANCELLED;
    }

    parsed_cmd_free(&cmd);
    return result;
}

/* --------------------------------------------------------------------------
 * NDJSON Command Handlers
 * -------------------------------------------------------------------------- */

static void handle_status(ChatConn *c, const ChatHarnessBridge *bridge) {
    ChatStatusInfo st;
    char err[256];
    ChatJsonBuf b;

    if (!bridge || !bridge->get_status) {
        conn_send_ok_error(c, "status handler unavailable");
        return;
    }
    memset(&st, 0, sizeof(st));
    memset(err, 0, sizeof(err));
    if (!bridge->get_status(bridge->ctx, &st, err, sizeof(err))) {
        conn_send_ok_error(c, err[0] ? err : "failed to query status");
        return;
    }
    if (st.rss_mb <= 0.0) {
        st.rss_mb = current_rss_mb();
    }
    if (!(st.rss_mb >= 0.0 && st.rss_mb < 1e12)) {
        st.rss_mb = 0.0;
    }

    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"ok\":true,\"session_id\":");
    json_buf_append_escaped_str(&b, st.session_id);
    json_buf_append_cstr(&b, ",\"model\":");
    json_buf_append_escaped_str(&b, st.model);
    json_buf_append_printf(&b,
                           ",\"msg_count\":%zu,\"context_tokens\":%llu,"
                           "\"prompt_tokens\":%llu,\"cached_tokens\":%llu,\"rss_mb\":%.2f}",
                           st.msg_count,
                           (unsigned long long)st.context_tokens,
                           (unsigned long long)st.prompt_tokens,
                           (unsigned long long)st.cached_tokens,
                           st.rss_mb);
    (void)conn_send_json_buf(c, &b);
    json_buf_free(&b);
}

static void handle_sessions(ChatConn *c, const ChatHarnessBridge *bridge) {
    ChatSessionList list;
    char err[256];
    ChatJsonBuf b;
    size_t i;

    if (!bridge || !bridge->list_sessions) {
        conn_send_ok_error(c, "sessions handler unavailable");
        return;
    }
    memset(&list, 0, sizeof(list));
    memset(err, 0, sizeof(err));
    if (!bridge->list_sessions(bridge->ctx, &list, err, sizeof(err))) {
        chat_session_list_free(&list);
        conn_send_ok_error(c, err[0] ? err : "failed to list sessions");
        return;
    }

    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"ok\":true,\"sessions\":[");
    for (i = 0u; i < list.count; i++) {
        const ChatSessionInfo *item = &list.items[i];
        if (i > 0u) {
            json_buf_append_char(&b, ',');
        }
        json_buf_append_cstr(&b, "{\"session_id\":");
        json_buf_append_escaped_str(&b, item->session_id);
        json_buf_append_cstr(&b, ",\"title\":");
        json_buf_append_escaped_str(&b, item->title);
        json_buf_append_cstr(&b, ",\"updated_at\":");
        json_buf_append_escaped_str(&b, item->updated_at);
        json_buf_append_printf(&b,
                               ",\"msg_count\":%zu,\"total_tokens\":%llu}",
                               item->msg_count,
                               (unsigned long long)item->total_tokens);
    }
    json_buf_append_cstr(&b, "]}");
    (void)conn_send_json_buf(c, &b);
    json_buf_free(&b);
    chat_session_list_free(&list);
}

static void handle_load_session(ChatConn *c,
                                const ChatHarnessBridge *bridge,
                                const ChatParsedCmd *cmd) {
    char err[256];
    ChatJsonBuf b;

    if (!bridge || !bridge->load_session) {
        conn_send_ok_error(c, "load_session handler unavailable");
        return;
    }
    if (!cmd->session_id || cmd->session_id[0] == '\0') {
        conn_send_ok_error(c, "missing session_id");
        return;
    }
    memset(err, 0, sizeof(err));
    if (!bridge->load_session(bridge->ctx, cmd->session_id, err, sizeof(err))) {
        conn_send_ok_error(c, err[0] ? err : "failed to load session");
        return;
    }

    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"ok\":true,\"session_id\":");
    json_buf_append_escaped_str(&b, cmd->session_id);
    json_buf_append_char(&b, '}');
    (void)conn_send_json_buf(c, &b);
    json_buf_free(&b);
}

static void handle_new_session(ChatConn *c,
                               const ChatHarnessBridge *bridge,
                               const ChatParsedCmd *cmd) {
    char err[256];
    char resolved_id[128];
    ChatJsonBuf b;

    if (!bridge || !bridge->new_session) {
        conn_send_ok_error(c, "new_session handler unavailable");
        return;
    }
    memset(err, 0, sizeof(err));
    memset(resolved_id, 0, sizeof(resolved_id));
    if (!bridge->new_session(bridge->ctx,
                             cmd->session_id ? cmd->session_id : "",
                             cmd->title ? cmd->title : "",
                             resolved_id,
                             sizeof(resolved_id),
                             err,
                             sizeof(err))) {
        conn_send_ok_error(c, err[0] ? err : "failed to create session");
        return;
    }
    if (resolved_id[0] == '\0' && cmd->session_id) {
        size_t slen = strlen(cmd->session_id);
        if (slen >= sizeof(resolved_id)) {
            slen = sizeof(resolved_id) - 1u;
        }
        memcpy(resolved_id, cmd->session_id, slen);
        resolved_id[slen] = '\0';
    }

    json_buf_init(&b);
    json_buf_append_cstr(&b, "{\"ok\":true,\"session_id\":");
    json_buf_append_escaped_str(&b, resolved_id);
    json_buf_append_char(&b, '}');
    (void)conn_send_json_buf(c, &b);
    json_buf_free(&b);
}

static void handle_turn(ChatSocketServer *srv,
                        ChatConn *c,
                        const ChatHarnessBridge *bridge,
                        const ChatParsedCmd *cmd) {
    ChatTurnCtx tctx;
    ChatTurnSink sink;
    ChatTurnUsage usage;
    char err[256];
    bool ok;

    if (!bridge || !bridge->run_turn) {
        conn_send_turn_error(c, "turn handler unavailable");
        return;
    }
    if (!cmd->prompt || cmd->prompt[0] == '\0') {
        conn_send_turn_error(c, "missing prompt");
        return;
    }

    memset(&tctx, 0, sizeof(tctx));
    tctx.srv = srv;
    tctx.conn = c;

    memset(&sink, 0, sizeof(sink));
    sink.turn_ctx = &tctx;
    sink.emit_tool_started = turn_emit_tool_started;
    sink.emit_tool_completed = turn_emit_tool_completed;
    sink.emit_assistant_completed = turn_emit_assistant_completed;
    sink.emit_error = turn_emit_error;
    sink.emit_event = turn_emit_raw_event;
    sink.request_approval = turn_request_approval;
    sink.is_cancelled = turn_is_cancelled;

    memset(&usage, 0, sizeof(usage));
    memset(err, 0, sizeof(err));

    ok = bridge->run_turn(bridge->ctx,
                          cmd->session_id ? cmd->session_id : "",
                          cmd->prompt,
                          &sink,
                          &usage,
                          err,
                          sizeof(err));

    if (tctx.disconnected || c->broken) {
        return;
    }
    if (!tctx.terminal_emitted) {
        if (tctx.timed_out) {
            (void)conn_send_turn_error(c, "approval timed out");
        } else if (tctx.cancelled) {
            (void)conn_send_turn_error(c, "turn cancelled");
        } else if (!ok) {
            (void)conn_send_turn_error(c, err[0] ? err : "turn failed");
        } else {
            ChatJsonBuf b;
            json_buf_init(&b);
            json_buf_append_printf(
                &b,
                "{\"event\":\"done\",\"usage\":{\"context_tokens\":%llu,"
                "\"prompt_tokens\":%llu,\"cached_tokens\":%llu}}",
                (unsigned long long)usage.context_tokens,
                (unsigned long long)usage.prompt_tokens,
                (unsigned long long)usage.cached_tokens);
            (void)conn_send_json_buf(c, &b);
            json_buf_free(&b);
        }
    }
}

/* --------------------------------------------------------------------------
 * Public API
 * -------------------------------------------------------------------------- */

bool chat_session_list_push(ChatSessionList *list, const ChatSessionInfo *item) {
    if (!list || !item) {
        return false;
    }
    if (list->count == list->capacity) {
        size_t new_cap = (list->capacity == 0u) ? 8u : list->capacity * 2u;
        ChatSessionInfo *next;
        if (new_cap < list->capacity || new_cap > SIZE_MAX / sizeof(*next)) {
            return false;
        }
        next = (ChatSessionInfo *)realloc(list->items, new_cap * sizeof(*next));
        if (!next) {
            return false;
        }
        list->items = next;
        list->capacity = new_cap;
    }
    list->items[list->count++] = *item;
    return true;
}

void chat_session_list_free(ChatSessionList *list) {
    if (!list) {
        return;
    }
    free(list->items);
    list->items = NULL;
    list->count = 0u;
    list->capacity = 0u;
}

ChatSocketServer *chat_socket_init(const char *sock_path, int mode) {
    struct sockaddr_un addr;
    struct stat st;
    size_t path_len;
    int fd = -1;
    int eff_mode;
    ChatSocketServer *srv = NULL;

    if (!sock_path || sock_path[0] == '\0') {
        errno = EINVAL;
        return NULL;
    }
    path_len = strlen(sock_path);
    if (path_len >= sizeof(addr.sun_path)) {
        errno = ENAMETOOLONG;
        return NULL;
    }

    if (lstat(sock_path, &st) == 0) {
        if (!S_ISSOCK(st.st_mode)) {
            errno = EEXIST;
            return NULL;
        }
        if (unlink(sock_path) != 0) {
            return NULL;
        }
    } else if (errno != ENOENT) {
        return NULL;
    }

    fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        return NULL;
    }
    if (!set_fd_nonblock_cloexec(fd)) {
        close(fd);
        return NULL;
    }

    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, sock_path, path_len + 1u);

    if (bind(fd, (struct sockaddr *)&addr, (socklen_t)sizeof(addr)) != 0) {
        close(fd);
        return NULL;
    }

    eff_mode = (mode > 0) ? mode : 0660;
    if (chmod(sock_path, (mode_t)eff_mode) != 0) {
        close(fd);
        unlink(sock_path);
        return NULL;
    }

    if (listen(fd, CHAT_SOCKET_LISTEN_BACKLOG) != 0) {
        close(fd);
        unlink(sock_path);
        return NULL;
    }

    srv = (ChatSocketServer *)calloc(1u, sizeof(*srv));
    if (!srv) {
        close(fd);
        unlink(sock_path);
        return NULL;
    }
    srv->sock_path = chat_strdup(sock_path);
    if (!srv->sock_path) {
        free(srv);
        close(fd);
        unlink(sock_path);
        return NULL;
    }
    srv->listen_fd = fd;
    srv->mode = eff_mode;
    srv->approval_timeout_ms = CHAT_SOCKET_DEFAULT_APPROVAL_TIMEOUT_MS;
    srv->io_timeout_ms = CHAT_SOCKET_DEFAULT_IO_TIMEOUT_MS;
    srv->max_line_bytes = CHAT_SOCKET_MAX_LINE_BYTES;
    return srv;
}

void chat_socket_set_bridge(ChatSocketServer *srv, const ChatHarnessBridge *bridge) {
    if (!srv) {
        return;
    }
    if (!bridge) {
        memset(&srv->default_bridge, 0, sizeof(srv->default_bridge));
        srv->has_default_bridge = false;
        return;
    }
    srv->default_bridge = *bridge;
    srv->has_default_bridge = true;
}

bool chat_socket_poll_once_bridge(ChatSocketServer *srv,
                                  const ChatHarnessBridge *bridge,
                                  int accept_timeout_ms) {
    struct pollfd pfd;
    int rc;
    int client_fd = -1;
    ChatConn conn;
    char *line = NULL;
    ConnReadStatus rstat;
    ChatParsedCmd cmd;
    int64_t deadline;

    if (!srv || srv->listen_fd < 0) {
        return false;
    }

    if (accept_timeout_ms > 0) {
        deadline = monotonic_now_ms() + (int64_t)accept_timeout_ms;
        for (;;) {
            int64_t rem = deadline - monotonic_now_ms();
            if (rem <= 0) {
                return false;
            }
            pfd.fd = srv->listen_fd;
            pfd.events = POLLIN;
            pfd.revents = 0;
            rc = poll(&pfd, 1, (rem > (int64_t)INT_MAX) ? INT_MAX : (int)rem);
            if (rc > 0) {
                break;
            }
            if (rc == 0) {
                return false;
            }
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
    } else if (accept_timeout_ms < 0) {
        for (;;) {
            pfd.fd = srv->listen_fd;
            pfd.events = POLLIN;
            pfd.revents = 0;
            rc = poll(&pfd, 1, -1);
            if (rc > 0) {
                break;
            }
            if (rc < 0 && errno == EINTR) {
                continue;
            }
            return false;
        }
    } else {
        pfd.fd = srv->listen_fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        rc = poll(&pfd, 1, 0);
        if (rc <= 0) {
            return false;
        }
    }

    for (;;) {
        client_fd = accept(srv->listen_fd, NULL, NULL);
        if (client_fd >= 0) {
            break;
        }
        if (errno == EINTR) {
            continue;
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            return false;
        }
        return false;
    }

    if (!set_fd_nonblock_cloexec(client_fd)) {
        close(client_fd);
        return false;
    }
#ifdef SO_NOSIGPIPE
    {
        int one = 1;
        (void)setsockopt(client_fd, SOL_SOCKET, SO_NOSIGPIPE, &one, (socklen_t)sizeof(one));
    }
#endif

    conn_init(&conn, client_fd, srv->max_line_bytes, srv->io_timeout_ms);
    rstat = conn_read_line_timeout(&conn, conn.io_timeout_ms, &line);
    if (rstat == CONN_LINE_TOO_LONG) {
        (void)conn_send_ok_error(&conn, "line exceeds max 262144 bytes");
        conn_free(&conn);
        return true;
    }
    if (rstat != CONN_LINE_OK || !line) {
        conn_free(&conn);
        return false;
    }

    if (!parse_command_json(line, &cmd)) {
        free(line);
        (void)conn_send_ok_error(&conn, "invalid json command");
        conn_free(&conn);
        return true;
    }
    free(line);

    if (strcmp(cmd.op, "status") == 0) {
        handle_status(&conn, bridge);
    } else if (strcmp(cmd.op, "sessions") == 0) {
        handle_sessions(&conn, bridge);
    } else if (strcmp(cmd.op, "load_session") == 0) {
        handle_load_session(&conn, bridge, &cmd);
    } else if (strcmp(cmd.op, "new_session") == 0) {
        handle_new_session(&conn, bridge, &cmd);
    } else if (strcmp(cmd.op, "turn") == 0) {
        handle_turn(srv, &conn, bridge, &cmd);
    } else {
        (void)conn_send_ok_error(&conn, "unsupported op");
    }

    parsed_cmd_free(&cmd);
    conn_free(&conn);
    return true;
}

#ifdef BELYA_HARNESS_INTEGRATION
#ifdef BELYA_HARNESS_EXTERNAL_BIND
extern bool belya_chat_bridge_bind(BelyaHarness *harness, ChatHarnessBridge *out_bridge);
#endif

bool chat_socket_poll_once(ChatSocketServer *srv, BelyaHarness *harness, int accept_timeout_ms) {
    ChatHarnessBridge bound;
    if (!srv) {
        return false;
    }
    if (srv->has_default_bridge) {
        bound = srv->default_bridge;
        if (!bound.ctx) {
            bound.ctx = harness;
        }
        return chat_socket_poll_once_bridge(srv, &bound, accept_timeout_ms);
    }
#ifdef BELYA_HARNESS_EXTERNAL_BIND
    memset(&bound, 0, sizeof(bound));
    if (harness && belya_chat_bridge_bind(harness, &bound)) {
        return chat_socket_poll_once_bridge(srv, &bound, accept_timeout_ms);
    }
#endif
    return chat_socket_poll_once_bridge(srv, NULL, accept_timeout_ms);
}
#else
bool chat_socket_poll_once(ChatSocketServer *srv, BelyaHarness *harness, int accept_timeout_ms) {
    const ChatHarnessBridge *bridge = NULL;
    if (!srv) {
        return false;
    }
    if (harness) {
        bridge = &harness->bridge;
    } else if (srv->has_default_bridge) {
        bridge = &srv->default_bridge;
    }
    return chat_socket_poll_once_bridge(srv, bridge, accept_timeout_ms);
}
#endif

void chat_socket_free(ChatSocketServer *srv) {
    if (!srv) {
        return;
    }
    if (srv->listen_fd >= 0) {
        close(srv->listen_fd);
        srv->listen_fd = -1;
    }
    if (srv->sock_path) {
        (void)unlink(srv->sock_path);
        free(srv->sock_path);
        srv->sock_path = NULL;
    }
    free(srv);
}
