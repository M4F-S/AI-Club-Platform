#ifndef CHAT_SOCKET_H
#define CHAT_SOCKET_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define CHAT_SOCKET_MAX_LINE_BYTES (256u * 1024u)
#define CHAT_SOCKET_DEFAULT_APPROVAL_TIMEOUT_MS 60000
#define CHAT_SOCKET_DEFAULT_IO_TIMEOUT_MS 5000
#define CHAT_SOCKET_LISTEN_BACKLOG 8

typedef enum ChatApprovalResult {
    CHAT_APPROVAL_DENIED = 0,
    CHAT_APPROVAL_APPROVED = 1,
    CHAT_APPROVAL_TIMEOUT = 2,
    CHAT_APPROVAL_CANCELLED = 3,
    CHAT_APPROVAL_DISCONNECTED = 4
} ChatApprovalResult;

typedef struct ChatStatusInfo {
    char session_id[128];
    char model[128];
    size_t msg_count;
    uint64_t context_tokens;
    uint64_t prompt_tokens;
    uint64_t cached_tokens;
    double rss_mb;
} ChatStatusInfo;

typedef struct ChatSessionInfo {
    char session_id[128];
    char title[256];
    char updated_at[64];
    size_t msg_count;
    uint64_t total_tokens;
} ChatSessionInfo;

typedef struct ChatSessionList {
    ChatSessionInfo *items;
    size_t count;
    size_t capacity;
} ChatSessionList;

typedef struct ChatTurnUsage {
    uint64_t context_tokens;
    uint64_t prompt_tokens;
    uint64_t cached_tokens;
} ChatTurnUsage;

typedef struct ChatTurnSink {
    void *turn_ctx;
    bool (*emit_tool_started)(void *turn_ctx, const char *name, const char *args);
    bool (*emit_tool_completed)(void *turn_ctx, const char *name, const char *result);
    bool (*emit_assistant_completed)(void *turn_ctx, const char *content);
    bool (*emit_error)(void *turn_ctx, const char *message);
    bool (*emit_event)(void *turn_ctx, const char *event_name, const char *json_fields_raw);
    ChatApprovalResult (*request_approval)(void *turn_ctx,
                                           const char *request_id,
                                           const char *tool,
                                           const char *args);
    bool (*is_cancelled)(void *turn_ctx);
} ChatTurnSink;

typedef struct ChatHarnessBridge {
    void *ctx;
    bool (*get_status)(void *ctx, ChatStatusInfo *out_status, char *err_buf, size_t err_cap);
    bool (*list_sessions)(void *ctx, ChatSessionList *out_list, char *err_buf, size_t err_cap);
    bool (*load_session)(void *ctx, const char *session_id, char *err_buf, size_t err_cap);
    bool (*new_session)(void *ctx,
                        const char *session_id,
                        const char *title,
                        char *out_session_id,
                        size_t out_session_id_cap,
                        char *err_buf,
                        size_t err_cap);
    bool (*run_turn)(void *ctx,
                     const char *session_id,
                     const char *prompt,
                     const ChatTurnSink *sink,
                     ChatTurnUsage *out_usage,
                     char *err_buf,
                     size_t err_cap);
} ChatHarnessBridge;

typedef struct ChatSocketServer {
    int listen_fd;
    char *sock_path;
    int mode;
    int approval_timeout_ms;
    int io_timeout_ms;
    size_t max_line_bytes;
    ChatHarnessBridge default_bridge;
    bool has_default_bridge;
} ChatSocketServer;

#ifdef BELYA_HARNESS_INTEGRATION
#include "belya_agent.h"
#include "belya_harness.h"
#else
typedef enum BelyaPermTier {
    PERM_TIER_ALLOW = 0,
    PERM_TIER_ASK = 1,
    PERM_TIER_DENY = 2
} BelyaPermTier;

typedef struct BelyaHarness {
    ChatHarnessBridge bridge;
    void *agent;
} BelyaHarness;
#endif

ChatSocketServer *chat_socket_init(const char *sock_path, int mode);
void chat_socket_set_bridge(ChatSocketServer *srv, const ChatHarnessBridge *bridge);
bool chat_socket_poll_once_bridge(ChatSocketServer *srv,
                                  const ChatHarnessBridge *bridge,
                                  int accept_timeout_ms);
bool chat_socket_poll_once(ChatSocketServer *srv, BelyaHarness *harness, int accept_timeout_ms);
void chat_socket_free(ChatSocketServer *srv);

bool chat_session_list_push(ChatSessionList *list, const ChatSessionInfo *item);
void chat_session_list_free(ChatSessionList *list);

#ifdef __cplusplus
}
#endif

#endif /* CHAT_SOCKET_H */
