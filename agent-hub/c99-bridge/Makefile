CC ?= cc
CFLAGS = -std=c99 -Wall -Wextra -Werror -Wpedantic -O2
ASAN_FLAGS = -fsanitize=address,undefined -fno-omit-frame-pointer -g
LDFLAGS ?= -lpthread

UNAME_S := $(shell uname -s)
ifeq ($(UNAME_S),Darwin)
ifeq ($(origin SDKROOT),undefined)
DARWIN_SDK := $(shell xcrun --sdk macosx --show-sdk-path 2>/dev/null)
ifneq ($(DARWIN_SDK),)
export SDKROOT := $(DARWIN_SDK)
endif
endif
endif

SRCS = chat_socket.c test_chat_socket.c
HDRS = chat_socket.h

.PHONY: all test test_asan clean

all: test_chat_socket

test_chat_socket: $(SRCS) $(HDRS)
	$(CC) $(CFLAGS) -o $@ $(SRCS) $(LDFLAGS)

test_chat_socket_asan: $(SRCS) $(HDRS)
	$(CC) $(CFLAGS) $(ASAN_FLAGS) -o $@ $(SRCS) $(LDFLAGS)

test: test_chat_socket
	./test_chat_socket

test_asan: test_chat_socket_asan
	./test_chat_socket_asan

clean:
	rm -rf test_chat_socket test_chat_socket_asan *.o *.dSYM
