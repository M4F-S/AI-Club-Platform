#ifndef CHAT_BRIDGE_ADAPTER_H
#define CHAT_BRIDGE_ADAPTER_H

#include "belya_harness.h"
#include "chat_socket.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef void (*BelyaChatStepYieldFn)(void *userdata);

typedef struct BelyaChatBridgeCtx {
    BelyaHarness *harness;
    char active_session_id[128];
    char active_title[256];
    BelyaChatStepYieldFn on_step_yield;
    void *on_step_yield_ud;
} BelyaChatBridgeCtx;

ChatSocketServer *belya_chat_bridge_start(BelyaHarness *harness,
                                          BelyaChatBridgeCtx *ctx_out,
                                          const char *sock_path,
                                          int mode);

void belya_chat_bridge_poll(ChatSocketServer *srv,
                            BelyaHarness *harness,
                            int first_timeout_ms);

void belya_chat_bridge_stop(ChatSocketServer *srv);

#ifdef __cplusplus
}
#endif

#endif /* CHAT_BRIDGE_ADAPTER_H */
