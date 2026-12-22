#include "common.h"
#include "chat_bridge_adapter.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef struct WebPermPromptCtx {
    const ChatTurnSink *sink;
    unsigned int req_seq;
} WebPermPromptCtx;

typedef struct WebStreamCtx {
    const ChatTurnSink *sink;
} WebStreamCtx;

static void append_json_escaped_to_dyn(DynString *dst, const char *s) {
    const unsigned char *p = (const unsigned char *)(s ? s : "");
    char hex_buf[8];
    dyn_str_append(dst, "\"");
    while (*p != '\0') {
        unsigned char c = *p++;
        char ch[2];
        switch (c) {
        case '"':
            dyn_str_append(dst, "\\\"");
            break;
        case '\\':
            dyn_str_append(dst, "\\\\");
            break;
        case '\b':
            dyn_str_append(dst, "\\b");
            break;
        case '\f':
            dyn_str_append(dst, "\\f");
            break;
        case '\n':
            dyn_str_append(dst, "\\n");
            break;
        case '\r':
            dyn_str_append(dst, "\\r");
            break;
        case '\t':
            dyn_str_append(dst, "\\t");
            break;
        default:
            if (c < 0x20u) {
                snprintf(hex_buf, sizeof(hex_buf), "\\u%04x", (unsigned int)c);
                dyn_str_append(dst, hex_buf);
            } else {
                ch[0] = (char)c;
                ch[1] = '\0';
                dyn_str_append(dst, ch);
            }
            break;
        }
    }
    dyn_str_append(dst, "\"");
}

static void web_chat_stream_cb(const char *chunk, bool is_reasoning, void *userdata) {
    WebStreamCtx *sctx = (WebStreamCtx *)userdata;
    DynString fields;
    if (!sctx || !sctx->sink || !sctx->sink->emit_event || !chunk || chunk[0] == '\0') {
        return;
    }
    fields = dyn_str_new();
    dyn_str_append(&fields, "\"delta\":");
    append_json_escaped_to_dyn(&fields, chunk);
    if (fields.data) {
        (void)sctx->sink->emit_event(sctx->sink->turn_ctx,
                                     is_reasoning ? "thinking.delta" : "text.delta",
                                     fields.data);
    }
    dyn_str_free(&fields);
}

static void copy_str_trunc(char *dst, size_t cap, const char *src) {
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
        len = cap - 1u;
    }
    memcpy(dst, src, len);
    dst[len] = '\0';
}

static bool web_chat_permission_prompt_cb(BelyaHarness *h,
                                          const char *tool_name,
                                          const char *args_json,
                                          void *userdata) {
    WebPermPromptCtx *pctx = (WebPermPromptCtx *)userdata;
    char req_id[64];
    ChatApprovalResult res;
    (void)h;
    if (!pctx || !pctx->sink || !pctx->sink->request_approval) {
        return false;
    }
    pctx->req_seq++;
    snprintf(req_id, sizeof(req_id), "c99-req-%lld-%u", (long long)time(NULL), pctx->req_seq);
    res = pctx->sink->request_approval(pctx->sink->turn_ctx,
                                       req_id,
                                       tool_name ? tool_name : "unknown",
                                       args_json ? args_json : "{}");
    return res == CHAT_APPROVAL_APPROVED;
}

static bool bridge_get_status(void *ctx,
                              ChatStatusInfo *out_status,
                              char *err_buf,
                              size_t err_cap) {
    BelyaChatBridgeCtx *bctx = (BelyaChatBridgeCtx *)ctx;
    BelyaAgent *agent;
    if (!bctx || !bctx->harness || !bctx->harness->agent || !out_status) {
        copy_str_trunc(err_buf, err_cap, "harness unavailable");
        return false;
    }
    agent = bctx->harness->agent;
    memset(out_status, 0, sizeof(*out_status));
    copy_str_trunc(out_status->session_id,
                   sizeof(out_status->session_id),
                   bctx->active_session_id[0] ? bctx->active_session_id : "telegram_active");
    copy_str_trunc(out_status->model,
                   sizeof(out_status->model),
                   (agent->gateway && agent->gateway->model) ? agent->gateway->model : "unknown");
    out_status->msg_count = agent->msg_count;
    out_status->context_tokens = (uint64_t)belya_agent_total_tokens(agent);
    out_status->prompt_tokens = (uint64_t)agent->total_prompt_tokens;
    out_status->cached_tokens = (uint64_t)agent->total_cached_tokens;
    out_status->rss_mb = belya_get_current_rss_mb();
    return true;
}

static bool bridge_list_sessions(void *ctx,
                                 ChatSessionList *out_list,
                                 char *err_buf,
                                 size_t err_cap) {
    BelyaChatBridgeCtx *bctx = (BelyaChatBridgeCtx *)ctx;
    BelyaAgent *agent;
    sqlite3_stmt *stmt = NULL;
    const char *sql =
        "SELECT s.id, COALESCE(s.title, s.id), COALESCE(s.updated_at, ''), "
        "(SELECT COUNT(*) FROM session_messages m WHERE m.session_id = s.id), "
        "COALESCE((SELECT SUM(LENGTH(m.content)) / 4 FROM session_messages m WHERE m.session_id = s.id), 0) "
        "FROM sessions s ORDER BY s.updated_at DESC LIMIT 50;";

    if (!bctx || !bctx->harness || !bctx->harness->agent || !out_list) {
        copy_str_trunc(err_buf, err_cap, "harness unavailable");
        return false;
    }
    agent = bctx->harness->agent;
    if (!agent->db) {
        return true;
    }
    if (sqlite3_prepare_v2(agent->db, sql, -1, &stmt, NULL) != SQLITE_OK) {
        copy_str_trunc(err_buf, err_cap, "failed to query sessions");
        return false;
    }
    while (sqlite3_step(stmt) == SQLITE_ROW) {
        ChatSessionInfo info;
        const unsigned char *sid = sqlite3_column_text(stmt, 0);
        const unsigned char *title = sqlite3_column_text(stmt, 1);
        const unsigned char *updated = sqlite3_column_text(stmt, 2);
        int cnt = sqlite3_column_int(stmt, 3);
        sqlite3_int64 est_tok = sqlite3_column_int64(stmt, 4);
        memset(&info, 0, sizeof(info));
        copy_str_trunc(info.session_id, sizeof(info.session_id), sid ? (const char *)sid : "");
        copy_str_trunc(info.title, sizeof(info.title), title ? (const char *)title : "");
        copy_str_trunc(info.updated_at, sizeof(info.updated_at), updated ? (const char *)updated : "");
        info.msg_count = cnt > 0 ? (size_t)cnt : 0u;
        if (bctx->active_session_id[0] && strcmp(info.session_id, bctx->active_session_id) == 0) {
            info.total_tokens = (uint64_t)belya_agent_total_tokens(agent);
        } else {
            info.total_tokens = est_tok > 0 ? (uint64_t)est_tok : 0u;
        }
        if (!chat_session_list_push(out_list, &info)) {
            sqlite3_finalize(stmt);
            copy_str_trunc(err_buf, err_cap, "out of memory");
            return false;
        }
    }
    sqlite3_finalize(stmt);
    return true;
}

static bool bridge_load_session(void *ctx,
                                const char *session_id,
                                char *err_buf,
                                size_t err_cap) {
    BelyaChatBridgeCtx *bctx = (BelyaChatBridgeCtx *)ctx;
    if (!bctx || !bctx->harness || !bctx->harness->agent || !session_id || !session_id[0]) {
        copy_str_trunc(err_buf, err_cap, "invalid session_id");
        return false;
    }
    if (!belya_agent_load_session(bctx->harness->agent, session_id)) {
        copy_str_trunc(err_buf, err_cap, "session not found");
        return false;
    }
    copy_str_trunc(bctx->active_session_id, sizeof(bctx->active_session_id), session_id);
    copy_str_trunc(bctx->active_title, sizeof(bctx->active_title), session_id);
    return true;
}

static bool bridge_new_session(void *ctx,
                               const char *session_id,
                               const char *title,
                               char *out_session_id,
                               size_t out_session_id_cap,
                               char *err_buf,
                               size_t err_cap) {
    BelyaChatBridgeCtx *bctx = (BelyaChatBridgeCtx *)ctx;
    char generated[128];
    const char *eff_sid;
    const char *eff_title;

    if (!bctx || !bctx->harness || !bctx->harness->agent) {
        copy_str_trunc(err_buf, err_cap, "harness unavailable");
        return false;
    }
    if (session_id && session_id[0]) {
        eff_sid = session_id;
    } else {
        snprintf(generated, sizeof(generated), "web-%lld", (long long)time(NULL));
        eff_sid = generated;
    }
    eff_title = (title && title[0]) ? title : eff_sid;

    belya_agent_clear_history(bctx->harness->agent);
    if (bctx->harness->agent->db) {
        (void)belya_agent_save_session(bctx->harness->agent, eff_sid, eff_title);
    }
    copy_str_trunc(bctx->active_session_id, sizeof(bctx->active_session_id), eff_sid);
    copy_str_trunc(bctx->active_title, sizeof(bctx->active_title), eff_title);
    copy_str_trunc(out_session_id, out_session_id_cap, eff_sid);
    return true;
}

static bool bridge_run_turn(void *ctx,
                            const char *session_id,
                            const char *prompt,
                            const ChatTurnSink *sink,
                            ChatTurnUsage *out_usage,
                            char *err_buf,
                            size_t err_cap) {
    BelyaChatBridgeCtx *bctx = (BelyaChatBridgeCtx *)ctx;
    BelyaHarness *harness;
    BelyaAgent *agent;
    BelyaPermissionPromptFn prev_perm_fn;
    void *prev_perm_ud;
    WebPermPromptCtx perm_ctx;
    TokenStreamCallback prev_stream_cb = NULL;
    void *prev_stream_ud = NULL;
    bool prev_streaming = false;
    bool stream_hooked = false;
    WebStreamCtx stream_ctx;
    bool turn_running = true;
    int max_steps = 10;
    char *final_response_text = NULL;
    DynString accum_content;
    bool cancelled = false;

    if (!bctx || !bctx->harness || !bctx->harness->agent || !prompt || !prompt[0]) {
        copy_str_trunc(err_buf, err_cap, "invalid turn arguments");
        return false;
    }
    harness = bctx->harness;
    agent = harness->agent;

    if (session_id && session_id[0] && strcmp(session_id, bctx->active_session_id) != 0) {
        if (!belya_agent_load_session(agent, session_id)) {
            belya_agent_clear_history(agent);
            if (agent->db) {
                (void)belya_agent_save_session(agent, session_id, session_id);
            }
        }
        copy_str_trunc(bctx->active_session_id, sizeof(bctx->active_session_id), session_id);
        copy_str_trunc(bctx->active_title, sizeof(bctx->active_title), session_id);
    } else if (!bctx->active_session_id[0]) {
        copy_str_trunc(bctx->active_session_id, sizeof(bctx->active_session_id), "telegram_active");
        copy_str_trunc(bctx->active_title, sizeof(bctx->active_title), "Active Telegram Session");
    }

    prev_perm_fn = harness->permission_prompt_fn;
    prev_perm_ud = harness->permission_userdata;
    perm_ctx.sink = sink;
    perm_ctx.req_seq = 0u;
    harness->permission_prompt_fn = web_chat_permission_prompt_cb;
    harness->permission_userdata = &perm_ctx;

    stream_ctx.sink = sink;
    if (agent->gateway && sink && sink->emit_event) {
        prev_stream_cb = agent->gateway->stream_cb;
        prev_stream_ud = agent->gateway->stream_userdata;
        prev_streaming = agent->gateway->streaming;
        agent->gateway->stream_cb = web_chat_stream_cb;
        agent->gateway->stream_userdata = &stream_ctx;
        agent->gateway->streaming = true;
        stream_hooked = true;
    }

    accum_content = dyn_str_new();
    belya_agent_add_message(agent, "user", prompt);
    belya_harness_reset_turn_state(harness);

    while (turn_running && max_steps-- > 0) {
        ModelGatewayResponse resp;
        if (sink && sink->is_cancelled && sink->is_cancelled(sink->turn_ctx)) {
            cancelled = true;
            break;
        }
        resp = belya_agent_step(agent);

        if (resp.content && resp.content[0] != '\0') {
            if (!resp.has_tool_call) {
                free(final_response_text);
                final_response_text = xstrdup(resp.content);
                turn_running = false;
            } else {
                if (accum_content.len > 0) {
                    dyn_str_append(&accum_content, "\n\n");
                }
                dyn_str_append(&accum_content, resp.content);
            }
        } else if (!resp.has_tool_call) {
            turn_running = false;
        }

        if (resp.has_tool_call) {
            size_t k;
            for (k = 0; k < resp.tool_call_count; k++) {
                ModelParsedToolCall *tc = &resp.tool_calls[k];
                BelyaRegisteredTool *matched = NULL;
                size_t t;
                PermTier call_tier;
                JsonValue *args_parsed;
                char *obs = NULL;
                char *breaker_alert = NULL;
                const char *final_obs;

                if (sink && sink->is_cancelled && sink->is_cancelled(sink->turn_ctx)) {
                    cancelled = true;
                    break;
                }
                if (sink && sink->emit_tool_started) {
                    (void)sink->emit_tool_started(sink->turn_ctx,
                                                  tc->name ? tc->name : "unknown",
                                                  tc->arguments_json ? tc->arguments_json : "{}");
                }

                for (t = 0; t < harness->tool_count; t++) {
                    if (strcmp(harness->tools[t].name, tc->name) == 0) {
                        matched = &harness->tools[t];
                        break;
                    }
                }
                if (!matched) {
                    const char *msg = "Error: Unknown tool.";
                    belya_agent_add_tool_result(agent, tc->id, tc->name, msg);
                    if (sink && sink->emit_tool_completed) {
                        (void)sink->emit_tool_completed(sink->turn_ctx, tc->name, msg);
                    }
                    continue;
                }

                call_tier = belya_harness_permission_gate(harness, tc->name, tc->arguments_json);
                if (matched->security == PERM_DENY || call_tier == PERM_TIER_DENY) {
                    const char *msg = "Error: Tool blocked by security policy.";
                    belya_agent_add_tool_result(agent, tc->id, tc->name, msg);
                    if (sink && sink->emit_tool_completed) {
                        (void)sink->emit_tool_completed(sink->turn_ctx, tc->name, msg);
                    }
                    continue;
                }

                if (matched->security == PERM_ASK_USER || call_tier == PERM_TIER_ASK) {
                    bool permitted = false;
                    if (harness->permission_prompt_fn) {
                        permitted = harness->permission_prompt_fn(harness,
                                                                  tc->name,
                                                                  tc->arguments_json,
                                                                  harness->permission_userdata);
                    }
                    if (!permitted) {
                        const char *msg = "Error: User denied permission for this tool call.";
                        belya_agent_add_tool_result(agent, tc->id, tc->name, msg);
                        if (sink && sink->emit_tool_completed) {
                            (void)sink->emit_tool_completed(sink->turn_ctx, tc->name, msg);
                        }
                        if (sink && sink->is_cancelled && sink->is_cancelled(sink->turn_ctx)) {
                            cancelled = true;
                            break;
                        }
                        continue;
                    }
                }

                args_parsed = json_parse(tc->arguments_json);
                if (!args_parsed) {
                    const char *msg = "Error: tool call arguments were not valid JSON.";
                    belya_agent_add_tool_result(agent, tc->id, tc->name, msg);
                    if (sink && sink->emit_tool_completed) {
                        (void)sink->emit_tool_completed(sink->turn_ctx, tc->name, msg);
                    }
                    continue;
                }

                g_active_custom_script_path = matched->custom_script_path;
                if (matched->mcp_client) {
                    obs = mcp_client_call_tool(matched->mcp_client, tc->name, args_parsed);
                } else if (matched->callback) {
                    obs = matched->callback(agent, args_parsed);
                }
                g_active_custom_script_path = NULL;
                json_free(args_parsed);

                (void)belya_harness_record_tool_observation(harness,
                                                            tc->name,
                                                            tc->arguments_json,
                                                            obs,
                                                            &breaker_alert);
                final_obs = breaker_alert ? breaker_alert : (obs ? obs : "Error: tool returned no result");
                belya_agent_add_tool_result(agent, tc->id, tc->name, final_obs);
                if (sink && sink->emit_tool_completed) {
                    (void)sink->emit_tool_completed(sink->turn_ctx, tc->name, final_obs);
                }
                free(obs);
                free(breaker_alert);
            }
        }

        model_gateway_response_free(&resp);
        if (cancelled) {
            break;
        }
        if (turn_running && bctx->on_step_yield) {
            bctx->on_step_yield(bctx->on_step_yield_ud);
        }
    }

    if (stream_hooked && agent->gateway) {
        agent->gateway->stream_cb = prev_stream_cb;
        agent->gateway->stream_userdata = prev_stream_ud;
        agent->gateway->streaming = prev_streaming;
    }
    harness->permission_prompt_fn = prev_perm_fn;
    harness->permission_userdata = prev_perm_ud;

    if (agent->db) {
        (void)belya_agent_save_session(agent, bctx->active_session_id, bctx->active_title);
    }

    if (out_usage) {
        out_usage->context_tokens = (uint64_t)belya_agent_total_tokens(agent);
        out_usage->prompt_tokens = (uint64_t)agent->total_prompt_tokens;
        out_usage->cached_tokens = (uint64_t)agent->total_cached_tokens;
    }

    if (!cancelled && sink && sink->emit_assistant_completed) {
        const char *reply = final_response_text
            ? final_response_text
            : (accum_content.len > 0 ? accum_content.data : "Action completed.");
        (void)sink->emit_assistant_completed(sink->turn_ctx, reply);
    }

    free(final_response_text);
    dyn_str_free(&accum_content);
    if (cancelled) {
        copy_str_trunc(err_buf, err_cap, "turn cancelled");
        return false;
    }
    return true;
}

ChatSocketServer *belya_chat_bridge_start(BelyaHarness *harness,
                                          BelyaChatBridgeCtx *ctx_out,
                                          const char *sock_path,
                                          int mode) {
    ChatSocketServer *srv;
    ChatHarnessBridge bridge;
    if (!harness || !ctx_out || !sock_path || !sock_path[0]) {
        return NULL;
    }
    memset(ctx_out, 0, sizeof(*ctx_out));
    ctx_out->harness = harness;
    copy_str_trunc(ctx_out->active_session_id, sizeof(ctx_out->active_session_id), "telegram_active");
    copy_str_trunc(ctx_out->active_title, sizeof(ctx_out->active_title), "Active Telegram Session");

    srv = chat_socket_init(sock_path, mode);
    if (!srv) {
        fprintf(stderr, "[chat-bridge] WARN: failed to bind %s\n", sock_path);
        return NULL;
    }
    memset(&bridge, 0, sizeof(bridge));
    bridge.ctx = ctx_out;
    bridge.get_status = bridge_get_status;
    bridge.list_sessions = bridge_list_sessions;
    bridge.load_session = bridge_load_session;
    bridge.new_session = bridge_new_session;
    bridge.run_turn = bridge_run_turn;
    chat_socket_set_bridge(srv, &bridge);
    printf("[chat-bridge] listening on %s (mode %04o)\n", sock_path, (unsigned)mode);
    return srv;
}

void belya_chat_bridge_poll(ChatSocketServer *srv,
                            BelyaHarness *harness,
                            int first_timeout_ms) {
    int burst = 0;
    if (!srv || !harness) {
        return;
    }
    if (chat_socket_poll_once(srv, harness, first_timeout_ms)) {
        while (burst < 8 && chat_socket_poll_once(srv, harness, 0)) {
            burst++;
        }
    }
}

void belya_chat_bridge_stop(ChatSocketServer *srv) {
    chat_socket_free(srv);
}
