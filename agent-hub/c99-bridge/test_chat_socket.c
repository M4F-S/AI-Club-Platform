#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE 1
#endif

#include "chat_socket.h"

#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

/* --------------------------------------------------------------------------
 * Mock Belya/Almaz Agent + Harness State (standalone unit test harness)
 * -------------------------------------------------------------------------- */

typedef struct MockSession {
    char session_id[128];
    char title[256];
    char updated_at[64];
    size_t msg_count;
    uint64_t total_tokens;
    char last_prompt[512];
} MockSession;

typedef struct MockAgent {
    char active_session[128];
    char model[128];
    size_t msg_count;
    uint64_t context_tokens;
    uint64_t prompt_tokens;
    uint64_t cached_tokens;
    MockSession sessions[16];
    size_t session_count;
    bool tool_requires_ask;
    bool tool_executed;
    bool permission_granted;
    bool step_aborted;
    char last_prompt[512];
    int save_calls;
    int load_calls;
    int clear_calls;
    int add_msg_calls;
} MockAgent;

static void mock_copy_str(char *dst, size_t cap, const char *src) {
    size_t len;
    if (!dst || cap == 0) {
        return;
    }
    if (!src) {
        dst[0] = '\0';
        return;
    }
    len = strlen(src);
    if (len >= cap) {
        len = cap - 1;
    }
    memcpy(dst, src, len);
    dst[len] = '\0';
}

static MockSession *mock_find_session(MockAgent *ag, const char *session_id) {
    size_t i;
    for (i = 0; i < ag->session_count; i++) {
        if (strcmp(ag->sessions[i].session_id, session_id) == 0) {
            return &ag->sessions[i];
        }
    }
    return NULL;
}

static uint64_t belya_agent_total_tokens(const MockAgent *ag) {
    return ag->context_tokens;
}

static bool belya_agent_save_session(MockAgent *ag, const char *session_id, const char *title) {
    MockSession *s;
    ag->save_calls++;
    s = mock_find_session(ag, session_id);
    if (!s) {
        if (ag->session_count >= 16) {
            return false;
        }
        s = &ag->sessions[ag->session_count++];
        memset(s, 0, sizeof(*s));
        mock_copy_str(s->session_id, sizeof(s->session_id), session_id);
        mock_copy_str(s->title, sizeof(s->title), title && title[0] ? title : session_id);
    } else if (title && title[0]) {
        mock_copy_str(s->title, sizeof(s->title), title);
    }
    mock_copy_str(s->updated_at, sizeof(s->updated_at), "2026-12-18T15:00:00Z");
    s->msg_count = ag->msg_count;
    s->total_tokens = belya_agent_total_tokens(ag);
    mock_copy_str(s->last_prompt, sizeof(s->last_prompt), ag->last_prompt);
    return true;
}

static bool belya_agent_load_session(MockAgent *ag, const char *session_id) {
    MockSession *s;
    ag->load_calls++;
    s = mock_find_session(ag, session_id);
    if (!s) {
        return false;
    }
    mock_copy_str(ag->active_session, sizeof(ag->active_session), s->session_id);
    ag->msg_count = s->msg_count;
    ag->context_tokens = s->total_tokens;
    return true;
}

static void belya_agent_clear_history(MockAgent *ag) {
    ag->clear_calls++;
    ag->msg_count = 0;
    ag->context_tokens = 0;
    ag->prompt_tokens = 0;
    ag->cached_tokens = 0;
}

static void belya_agent_add_message(MockAgent *ag, const char *role, const char *content) {
    ag->add_msg_calls++;
    ag->msg_count++;
    if (strcmp(role, "user") == 0 && content) {
        mock_copy_str(ag->last_prompt, sizeof(ag->last_prompt), content);
    }
}

static bool belya_harness_permission_gate(const ChatTurnSink *sink,
                                          BelyaPermTier tier,
                                          const char *tool,
                                          const char *args,
                                          bool *out_aborted) {
    ChatApprovalResult res;
    if (out_aborted) {
        *out_aborted = false;
    }
    if (tier == PERM_TIER_ALLOW) {
        return true;
    }
    if (tier == PERM_TIER_DENY) {
        return false;
    }
    res = sink->request_approval(sink->turn_ctx, "req-bash-1", tool, args);
    if (res == CHAT_APPROVAL_APPROVED) {
        return true;
    }
    if (out_aborted &&
        (res == CHAT_APPROVAL_CANCELLED ||
         res == CHAT_APPROVAL_TIMEOUT ||
         res == CHAT_APPROVAL_DISCONNECTED)) {
        *out_aborted = true;
    }
    return false;
}

static bool belya_agent_step(MockAgent *ag,
                             const ChatTurnSink *sink,
                             ChatTurnUsage *out_usage,
                             char *err_buf,
                             size_t err_cap) {
    bool aborted = false;

    if (ag->tool_requires_ask) {
        const char *args = "{\"cmd\":\"systemctl status belya\"}";
        if (!sink->emit_tool_started(sink->turn_ctx, "bash_exec", args)) {
            mock_copy_str(err_buf, err_cap, "emit_tool_started failed");
            return false;
        }
        ag->permission_granted = belya_harness_permission_gate(
            sink, PERM_TIER_ASK, "bash_exec", args, &aborted);
        if (!ag->permission_granted) {
            ag->step_aborted = aborted;
            if (aborted) {
                return false;
            }
            if (!sink->emit_tool_completed(sink->turn_ctx, "bash_exec", "denied by user")) {
                return false;
            }
            if (!sink->emit_assistant_completed(sink->turn_ctx, "Command denied.")) {
                return false;
            }
            belya_agent_add_message(ag, "assistant", "Command denied.");
            return true;
        }
        ag->tool_executed = true;
        if (!sink->emit_tool_completed(sink->turn_ctx, "bash_exec", "active (running)")) {
            return false;
        }
        if (!sink->emit_assistant_completed(sink->turn_ctx, "Service is running.")) {
            return false;
        }
        belya_agent_add_message(ag, "assistant", "Service is running.");
    } else {
        const char *args = "{\"path\":\"/etc/hostname\"}";
        if (!sink->emit_tool_started(sink->turn_ctx, "read_file", args)) {
            return false;
        }
        if (sink->is_cancelled && sink->is_cancelled(sink->turn_ctx)) {
            ag->step_aborted = true;
            return false;
        }
        ag->tool_executed = true;
        if (!sink->emit_tool_completed(sink->turn_ctx, "read_file", "vps-node-01\n")) {
            return false;
        }
        if (!sink->emit_assistant_completed(sink->turn_ctx, "Done reading file.")) {
            return false;
        }
        belya_agent_add_message(ag, "assistant", "Done reading file.");
    }

    ag->context_tokens = 1500;
    ag->prompt_tokens = 1200;
    ag->cached_tokens = 300;
    if (out_usage) {
        out_usage->context_tokens = ag->context_tokens;
        out_usage->prompt_tokens = ag->prompt_tokens;
        out_usage->cached_tokens = ag->cached_tokens;
    }
    return true;
}

static bool bridge_get_status(void *ctx, ChatStatusInfo *out, char *err, size_t err_cap) {
    MockAgent *ag = (MockAgent *)ctx;
    (void)err;
    (void)err_cap;
    memset(out, 0, sizeof(*out));
    mock_copy_str(out->session_id, sizeof(out->session_id), ag->active_session);
    mock_copy_str(out->model, sizeof(out->model), ag->model);
    out->msg_count = ag->msg_count;
    out->context_tokens = belya_agent_total_tokens(ag);
    out->prompt_tokens = ag->prompt_tokens;
    out->cached_tokens = ag->cached_tokens;
    out->rss_mb = 0.0; /* Let chat_socket fill real RSS */
    return true;
}

static bool bridge_list_sessions(void *ctx, ChatSessionList *out, char *err, size_t err_cap) {
    MockAgent *ag = (MockAgent *)ctx;
    size_t i;
    for (i = 0; i < ag->session_count; i++) {
        ChatSessionInfo info;
        memset(&info, 0, sizeof(info));
        mock_copy_str(info.session_id, sizeof(info.session_id), ag->sessions[i].session_id);
        mock_copy_str(info.title, sizeof(info.title), ag->sessions[i].title);
        mock_copy_str(info.updated_at, sizeof(info.updated_at), ag->sessions[i].updated_at);
        info.msg_count = ag->sessions[i].msg_count;
        info.total_tokens = ag->sessions[i].total_tokens;
        if (!chat_session_list_push(out, &info)) {
            mock_copy_str(err, err_cap, "oom listing sessions");
            return false;
        }
    }
    return true;
}

static bool bridge_load_session(void *ctx, const char *session_id, char *err, size_t err_cap) {
    MockAgent *ag = (MockAgent *)ctx;
    if (!belya_agent_load_session(ag, session_id)) {
        mock_copy_str(err, err_cap, "session not found");
        return false;
    }
    return true;
}

static bool bridge_new_session(void *ctx,
                               const char *session_id,
                               const char *title,
                               char *out_session_id,
                               size_t out_cap,
                               char *err,
                               size_t err_cap) {
    MockAgent *ag = (MockAgent *)ctx;
    const char *eff_id = (session_id && session_id[0]) ? session_id : "web_generated_01";
    belya_agent_clear_history(ag);
    mock_copy_str(ag->active_session, sizeof(ag->active_session), eff_id);
    if (!belya_agent_save_session(ag, eff_id, title)) {
        mock_copy_str(err, err_cap, "failed to save new session");
        return false;
    }
    mock_copy_str(out_session_id, out_cap, eff_id);
    return true;
}

static bool bridge_run_turn(void *ctx,
                            const char *session_id,
                            const char *prompt,
                            const ChatTurnSink *sink,
                            ChatTurnUsage *out_usage,
                            char *err,
                            size_t err_cap) {
    MockAgent *ag = (MockAgent *)ctx;
    bool ok;

    if (session_id && session_id[0] && strcmp(ag->active_session, session_id) != 0) {
        if (!belya_agent_load_session(ag, session_id)) {
            belya_agent_clear_history(ag);
            mock_copy_str(ag->active_session, sizeof(ag->active_session), session_id);
        }
    }
    belya_agent_add_message(ag, "user", prompt);
    ok = belya_agent_step(ag, sink, out_usage, err, err_cap);
    if (ok) {
        belya_agent_save_session(ag, ag->active_session, NULL);
    }
    return ok;
}

static void init_mock_harness(BelyaHarness *harness, MockAgent *ag) {
    memset(ag, 0, sizeof(*ag));
    mock_copy_str(ag->active_session, sizeof(ag->active_session), "default");
    mock_copy_str(ag->model, sizeof(ag->model), "deepseek-chat");
    ag->msg_count = 2;
    ag->context_tokens = 420;
    ag->prompt_tokens = 300;
    ag->cached_tokens = 120;

    memset(harness, 0, sizeof(*harness));
    harness->bridge.ctx = ag;
    harness->bridge.get_status = bridge_get_status;
    harness->bridge.list_sessions = bridge_list_sessions;
    harness->bridge.load_session = bridge_load_session;
    harness->bridge.new_session = bridge_new_session;
    harness->bridge.run_turn = bridge_run_turn;
    harness->agent = ag;
}

/* --------------------------------------------------------------------------
 * Socket Client Test Helpers
 * -------------------------------------------------------------------------- */

static int64_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000 + (int64_t)(ts.tv_nsec / 1000000L);
}

static int connect_unix_client(const char *sock_path) {
    struct sockaddr_un addr;
    int fd;
    int tries;

    for (tries = 0; tries < 50; tries++) {
        fd = socket(AF_UNIX, SOCK_STREAM, 0);
        assert(fd >= 0);
        memset(&addr, 0, sizeof(addr));
        addr.sun_family = AF_UNIX;
        assert(strlen(sock_path) < sizeof(addr.sun_path));
        memcpy(addr.sun_path, sock_path, strlen(sock_path) + 1);
        if (connect(fd, (struct sockaddr *)&addr, (socklen_t)sizeof(addr)) == 0) {
#ifdef SO_NOSIGPIPE
            int one = 1;
            (void)setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, (socklen_t)sizeof(one));
#endif
            return fd;
        }
        close(fd);
        {
            struct timespec req = {0, 5000000L}; /* 5 ms */
            nanosleep(&req, NULL);
        }
    }
    assert(0 && "failed to connect to unix socket");
    return -1;
}

static void write_buf_best_effort(int fd, const char *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
#ifdef MSG_NOSIGNAL
        ssize_t n = send(fd, buf + off, len - off, MSG_NOSIGNAL);
#else
        ssize_t n = write(fd, buf + off, len - off);
#endif
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            break;
        }
        off += (size_t)n;
    }
}

static void write_str_all(int fd, const char *s) {
    size_t len = strlen(s);
    size_t off = 0;
    while (off < len) {
#ifdef MSG_NOSIGNAL
        ssize_t n = send(fd, s + off, len - off, MSG_NOSIGNAL);
#else
        ssize_t n = write(fd, s + off, len - off);
#endif
        if (n < 0 && errno == EINTR) {
            continue;
        }
        assert(n > 0);
        off += (size_t)n;
    }
}

static bool read_line_fd(int fd, char *buf, size_t cap) {
    size_t i = 0;
    while (i + 1 < cap) {
        char ch = 0;
        ssize_t n = read(fd, &ch, 1);
        if (n == 0) {
            break;
        }
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        if (ch == '\n') {
            buf[i] = '\0';
            return true;
        }
        buf[i++] = ch;
    }
    buf[i] = '\0';
    return i > 0;
}

typedef struct ServerThreadCtx {
    ChatSocketServer *srv;
    BelyaHarness *harness;
    int iterations;
    int handled_count;
} ServerThreadCtx;

static void *server_loop_thread(void *arg) {
    ServerThreadCtx *ctx = (ServerThreadCtx *)arg;
    int i;
    for (i = 0; i < ctx->iterations; i++) {
        if (chat_socket_poll_once(ctx->srv, ctx->harness, 2000)) {
            ctx->handled_count++;
        }
    }
    return NULL;
}

static void make_temp_sock_path(char *buf, size_t cap, const char *suffix) {
    snprintf(buf, cap, "/tmp/test_c99_bridge_%ld_%s.sock", (long)getpid(), suffix);
    unlink(buf);
}

/* --------------------------------------------------------------------------
 * Test 1: status & session lifecycle + 0660 permissions + clean unlink
 * -------------------------------------------------------------------------- */

static void test_status_and_session_lifecycle(void) {
    char sock_path[100];
    ChatSocketServer *srv;
    struct stat st;
    MockAgent ag;
    BelyaHarness harness;
    pthread_t th;
    ServerThreadCtx sctx;
    char line[4096];
    int fd;

    make_temp_sock_path(sock_path, sizeof(sock_path), "t1");
    srv = chat_socket_init(sock_path, 0660);
    assert(srv != NULL);
    assert(stat(sock_path, &st) == 0);
    assert((st.st_mode & 0777) == 0660);

    init_mock_harness(&harness, &ag);
    assert(chat_socket_poll_once(srv, &harness, 0) == false);

    sctx.srv = srv;
    sctx.harness = &harness;
    sctx.iterations = 5;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    /* 1. status */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"status\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"ok\":true") != NULL);
    assert(strstr(line, "\"session_id\":\"default\"") != NULL);
    assert(strstr(line, "\"model\":\"deepseek-chat\"") != NULL);
    assert(strstr(line, "\"msg_count\":2") != NULL);
    assert(strstr(line, "\"context_tokens\":420") != NULL);
    assert(strstr(line, "\"prompt_tokens\":300") != NULL);
    assert(strstr(line, "\"cached_tokens\":120") != NULL);
    assert(strstr(line, "\"rss_mb\":") != NULL);
    close(fd);

    /* 2. new_session with escapable characters */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"new_session\",\"session_id\":\"web_01\",\"title\":\"Test \\\"Session\\\"\\nLine\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"ok\":true") != NULL);
    assert(strstr(line, "\"session_id\":\"web_01\"") != NULL);
    close(fd);

    /* 3. sessions */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"sessions\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"ok\":true") != NULL);
    assert(strstr(line, "\"sessions\":[") != NULL);
    assert(strstr(line, "\"session_id\":\"web_01\"") != NULL);
    assert(strstr(line, "\"title\":\"Test \\\"Session\\\"\\nLine\"") != NULL);
    close(fd);

    /* 4. load_session (existing) */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"load_session\",\"session_id\":\"web_01\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"ok\":true") != NULL);
    assert(strstr(line, "\"session_id\":\"web_01\"") != NULL);
    close(fd);

    /* 5. load_session (missing) */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"load_session\",\"session_id\":\"missing_id\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"ok\":false") != NULL);
    assert(strstr(line, "\"error\":") != NULL);
    close(fd);

    pthread_join(th, NULL);
    assert(sctx.handled_count == 5);
    assert(ag.clear_calls == 1);
    assert(ag.save_calls == 1);
    assert(ag.load_calls == 2);

    chat_socket_free(srv);
    assert(stat(sock_path, &st) != 0 && errno == ENOENT);
    printf("PASS: test_status_and_session_lifecycle\n");
}

/* --------------------------------------------------------------------------
 * Test 2: turn streaming & tool events
 * -------------------------------------------------------------------------- */

static void test_turn_streaming_and_tool_events(void) {
    char sock_path[100];
    ChatSocketServer *srv;
    MockAgent ag;
    BelyaHarness harness;
    pthread_t th;
    ServerThreadCtx sctx;
    char line[8192];
    int fd;

    make_temp_sock_path(sock_path, sizeof(sock_path), "t2");
    srv = chat_socket_init(sock_path, 0660);
    assert(srv != NULL);

    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = false;

    sctx.srv = srv;
    sctx.harness = &harness;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"hello \\\"world\\\"\\nline2\"}\n");

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(strstr(line, "\"name\":\"read_file\"") != NULL);
    assert(strstr(line, "\"args\":\"{\\\"path\\\":\\\"/etc/hostname\\\"}\"") != NULL);

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.completed\"") != NULL);
    assert(strstr(line, "\"name\":\"read_file\"") != NULL);
    assert(strstr(line, "\"result\":\"vps-node-01\\n\"") != NULL);

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"assistant.completed\"") != NULL);
    assert(strstr(line, "\"content\":\"Done reading file.\"") != NULL);

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"done\"") != NULL);
    assert(strstr(line, "\"context_tokens\":1500") != NULL);
    assert(strstr(line, "\"prompt_tokens\":1200") != NULL);
    assert(strstr(line, "\"cached_tokens\":300") != NULL);

    close(fd);
    pthread_join(th, NULL);
    assert(sctx.handled_count == 1);
    assert(ag.tool_executed == true);
    assert(strcmp(ag.last_prompt, "hello \"world\"\nline2") == 0);

    chat_socket_free(srv);
    printf("PASS: test_turn_streaming_and_tool_events\n");
}

/* --------------------------------------------------------------------------
 * Test 3: approval, cancel, timeout (150ms), and EOF disconnect never hang
 * -------------------------------------------------------------------------- */

static void test_approval_timeout_and_cancel_never_hang(void) {
    char sock_path[100];
    ChatSocketServer *srv;
    MockAgent ag;
    BelyaHarness harness;
    pthread_t th;
    ServerThreadCtx sctx;
    char line[8192];
    int fd;
    int64_t t0;
    int64_t elapsed;

    make_temp_sock_path(sock_path, sizeof(sock_path), "t3");
    srv = chat_socket_init(sock_path, 0660);
    assert(srv != NULL);
    assert(srv->approval_timeout_ms == 60000);

    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = true;

    /* (a) Approved via {"op":"approval","choice":"once"} */
    sctx.srv = srv;
    sctx.harness = &harness;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"run safe cmd\"}\n");

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"approval.requested\"") != NULL);
    assert(strstr(line, "\"tool\":\"bash_exec\"") != NULL);
    assert(strstr(line, "\"timeout_s\":60") != NULL);

    write_str_all(fd, "{\"op\":\"approval\",\"choice\":\"once\"}\n");

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.completed\"") != NULL);
    assert(strstr(line, "\"active (running)\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"assistant.completed\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"done\"") != NULL);
    close(fd);
    pthread_join(th, NULL);
    assert(ag.permission_granted == true);
    assert(ag.tool_executed == true);

    /* (a2) Explicit deny via {"op":"approval","choice":"deny"} continues gracefully */
    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = true;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"run denied cmd\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"approval.requested\"") != NULL);
    write_str_all(fd, "{\"op\":\"approval\",\"choice\":\"deny\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.completed\"") != NULL);
    assert(strstr(line, "denied by user") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"assistant.completed\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"done\"") != NULL);
    close(fd);
    pthread_join(th, NULL);
    assert(ag.permission_granted == false);
    assert(ag.tool_executed == false);
    assert(ag.step_aborted == false);

    /* (b) Cancelled via {"op":"cancel"} */
    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = true;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"run cancelled cmd\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"approval.requested\"") != NULL);

    write_str_all(fd, "{\"op\":\"cancel\"}\n");

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"error\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)) == false);
    close(fd);
    pthread_join(th, NULL);
    assert(ag.permission_granted == false);
    assert(ag.tool_executed == false);
    assert(ag.step_aborted == true);

    /* (b2) Invalid JSON during approval wait aborts cleanly without assistant.completed */
    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = true;
    srv->approval_timeout_ms = 5000;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"bad approval json\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"approval.requested\"") != NULL);

    write_str_all(fd, "{not valid json\n");

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"error\"") != NULL);
    assert(strstr(line, "turn cancelled") != NULL);
    assert(strstr(line, "assistant.completed") == NULL);
    assert(read_line_fd(fd, line, sizeof(line)) == false);
    close(fd);
    pthread_join(th, NULL);
    assert(ag.permission_granted == false);
    assert(ag.tool_executed == false);
    assert(ag.step_aborted == true);

    /* (b3) Unexpected op during approval wait aborts cleanly without assistant.completed */
    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = true;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"unexpected op during approval\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"approval.requested\"") != NULL);

    write_str_all(fd, "{\"op\":\"status\"}\n");

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"error\"") != NULL);
    assert(strstr(line, "turn cancelled") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)) == false);
    close(fd);
    pthread_join(th, NULL);
    assert(ag.permission_granted == false);
    assert(ag.tool_executed == false);
    assert(ag.step_aborted == true);

    /* (b4) Oversized line during approval wait aborts cleanly without assistant.completed */
    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = true;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"oversized approval\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"approval.requested\"") != NULL);

    {
        size_t big_len = CHAT_SOCKET_MAX_LINE_BYTES + 128u;
        char *big = (char *)malloc(big_len + 2u);
        assert(big != NULL);
        memset(big, 'x', big_len);
        memcpy(big, "{\"op\":\"approval\",\"choice\":\"", 27);
        big[big_len - 2] = '"';
        big[big_len - 1] = '}';
        big[big_len] = '\n';
        big[big_len + 1] = '\0';
        write_buf_best_effort(fd, big, big_len + 1);
        free(big);
    }

    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"error\"") != NULL);
    assert(strstr(line, "turn cancelled") != NULL);
    assert(strstr(line, "assistant.completed") == NULL);
    assert(read_line_fd(fd, line, sizeof(line)) == false);
    close(fd);
    pthread_join(th, NULL);
    assert(ag.permission_granted == false);
    assert(ag.tool_executed == false);
    assert(ag.step_aborted == true);

    /* (c) Short 150 ms configurable timeout auto-denies without hanging */
    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = true;
    srv->approval_timeout_ms = 150;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    t0 = now_ms();
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"run timeout cmd\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"approval.requested\"") != NULL);

    /* Do NOT send approval; wait for server auto-deny error */
    assert(read_line_fd(fd, line, sizeof(line)));
    elapsed = now_ms() - t0;
    assert(strstr(line, "\"event\":\"error\"") != NULL);
    assert(elapsed >= 100 && elapsed < 2000);
    close(fd);
    pthread_join(th, NULL);
    assert(ag.permission_granted == false);
    assert(ag.tool_executed == false);
    assert(ag.step_aborted == true);

    /* (d) Immediate EOF / client disconnect during approval wait */
    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = true;
    srv->approval_timeout_ms = 5000;
    sctx.iterations = 1;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    t0 = now_ms();
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"web_01\",\"prompt\":\"run eof cmd\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"approval.requested\"") != NULL);
    close(fd); /* Drop connection immediately */
    pthread_join(th, NULL);
    elapsed = now_ms() - t0;
    assert(elapsed < 2000);
    assert(ag.permission_granted == false);
    assert(ag.tool_executed == false);
    assert(ag.step_aborted == true);

    chat_socket_free(srv);
    printf("PASS: test_approval_timeout_and_cancel_never_hang\n");
}

/* --------------------------------------------------------------------------
 * Test 4: Oversized NDJSON line (> 256 KiB), malformed JSON, nested JSON keys
 * -------------------------------------------------------------------------- */

static void test_line_cap_and_malformed_json_and_escaping(void) {
    char sock_path[100];
    ChatSocketServer *srv;
    MockAgent ag;
    BelyaHarness harness;
    pthread_t th;
    ServerThreadCtx sctx;
    char line[8192];
    int fd;

    make_temp_sock_path(sock_path, sizeof(sock_path), "t4");
    srv = chat_socket_init(sock_path, 0660);
    assert(srv != NULL);

    init_mock_harness(&harness, &ag);
    ag.tool_requires_ask = false;

    sctx.srv = srv;
    sctx.harness = &harness;
    sctx.iterations = 4;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    /* 1. Malformed JSON */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{not valid json\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"ok\":false") != NULL);
    close(fd);

    /* 2. Prompt containing embedded {"op":"cancel"} string must still parse outer op="turn" */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"s1\",\"prompt\":\"explain {\\\"op\\\":\\\"cancel\\\"}\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.completed\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"assistant.completed\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"done\"") != NULL);
    close(fd);
    assert(strcmp(ag.last_prompt, "explain {\"op\":\"cancel\"}") == 0);

    /* 3. Oversized line > 262144 bytes */
    {
        size_t big_len = CHAT_SOCKET_MAX_LINE_BYTES + 128u;
        char *big = (char *)malloc(big_len + 2u);
        assert(big != NULL);
        memset(big, 'a', big_len);
        memcpy(big, "{\"op\":\"status\",\"pad\":\"", 22);
        big[big_len - 2] = '"';
        big[big_len - 1] = '}';
        big[big_len] = '\n';
        big[big_len + 1] = '\0';

        fd = connect_unix_client(sock_path);
        write_buf_best_effort(fd, big, big_len + 1);
        assert(read_line_fd(fd, line, sizeof(line)));
        assert(strstr(line, "\"ok\":false") != NULL);
        assert(strstr(line, "line exceeds max 262144 bytes") != NULL);
        close(fd);
        free(big);
    }

    /* 4. Server remains healthy after oversized line */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"status\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"ok\":true") != NULL);
    close(fd);

    pthread_join(th, NULL);
    assert(sctx.handled_count == 4);

    /* 5. Unicode escape decoding (\u0041 and surrogate pair \uD83D\uDE80), SHUT_WR, pipelined cancel, and default bridge */
    chat_socket_set_bridge(srv, &harness.bridge);
    sctx.harness = NULL;
    sctx.iterations = 2;
    sctx.handled_count = 0;
    assert(pthread_create(&th, NULL, server_loop_thread, &sctx) == 0);

    /* 5a. SHUT_WR after turn request with unicode escapes */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"s1\",\"prompt\":\"hi \\u0041 \\uD83D\\uDE80\"}\n");
    assert(shutdown(fd, SHUT_WR) == 0);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.completed\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"assistant.completed\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"done\"") != NULL);
    close(fd);
    assert(strcmp(ag.last_prompt, "hi A \xF0\x9F\x9A\x80") == 0);

    /* 5b. Pipelined cancel in same write as turn */
    fd = connect_unix_client(sock_path);
    write_str_all(fd, "{\"op\":\"turn\",\"session_id\":\"s1\",\"prompt\":\"abort me\"}\n{\"op\":\"cancel\"}\n");
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"tool.started\"") != NULL);
    assert(read_line_fd(fd, line, sizeof(line)));
    assert(strstr(line, "\"event\":\"error\"") != NULL);
    close(fd);

    pthread_join(th, NULL);
    assert(sctx.handled_count == 2);
    chat_socket_free(NULL);
    chat_socket_free(srv);
    printf("PASS: test_line_cap_and_malformed_json_and_escaping\n");
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);
    test_status_and_session_lifecycle();
    test_turn_streaming_and_tool_events();
    test_approval_timeout_and_cancel_never_hang();
    test_line_cap_and_malformed_json_and_escaping();
    printf("ALL C99 BRIDGE TESTS PASSED\n");
    return 0;
}
