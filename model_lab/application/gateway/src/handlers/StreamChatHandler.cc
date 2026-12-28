#include "StreamChatHandler.h"

#include <algorithm>
#include <cctype>
#include <exception>
#include <memory>
#include <thread>
#include <utility>

#include <json/json.h>

#include "clients/PythonApiClient.h"
#include "clients/PythonSSEClient.h"
#include "clients/SseRelay.h"
#include "common/ApiResponse.h"
#include "handlers/ChatRequest.h"

using namespace drogon;

namespace {
std::string validateStreamRequest(const Json::Value& body, bool agent, const std::string& lastEventId) {
    if (!lastEventId.empty() && !gateway::SseRelay::parseId(lastEventId)) {
        return "Last-Event-ID must be a nonnegative integer";
    }
    if (agent) {
        return gateway::agentRequestError(body, true);
    }
    if (!body.isObject() || !gateway::positiveId(body["session_id"])) {
        return "missing or invalid session_id";
    }
    if (body.isMember("user_message_id")) {
        if (!gateway::positiveId(body["user_message_id"])) {
            return "invalid user_message_id";
        }
    } else if (!lastEventId.empty()) {
        return "user_message_id is required to resume chat";
    } else if (!gateway::hasText(body["content"])) {
        return "missing user_message_id or content";
    }
    return gateway::chatOptionsError(body);
}
}  // namespace

struct StreamChatService::StreamSlotLease {
    // 槽位随最后一个持有者释放，覆盖响应创建、后台代理和提前失败等不同退出路径。
    explicit StreamSlotLease(std::shared_ptr<std::atomic<int>> activeStreams)
        : activeStreams_(std::move(activeStreams)) {}

    ~StreamSlotLease() {
        if (!activeStreams_) {
            return;
        }

        const int previous = activeStreams_->fetch_sub(1);
        if (previous <= 0) {
            activeStreams_->store(0);
        }
    }

private:
    std::shared_ptr<std::atomic<int>> activeStreams_;
};

StreamChatService::StreamChatService(
    std::shared_ptr<PythonSSEClient> pythonSSEClient,
    std::shared_ptr<PythonApiClient> pythonApiClient,
    GatewaySseProxyConfig config
)
    : pythonSSEClient_(std::move(pythonSSEClient)),
      pythonApiClient_(std::move(pythonApiClient)),
      maxConcurrentStreams_(config.maxConcurrentStreams),
      activeStreams_(std::make_shared<std::atomic<int>>(0)) {}

std::shared_ptr<StreamChatService::StreamSlotLease> StreamChatService::acquireStreamSlot() const {
    // 用原子比较交换同时检查和占用槽位，避免多个请求越过并发上限。
    int current = activeStreams_->load();
    while (current < maxConcurrentStreams_) {
        if (activeStreams_->compare_exchange_weak(current, current + 1)) {
            return std::make_shared<StreamSlotLease>(activeStreams_);
        }
    }

    return nullptr;
}

void StreamChatService::startStreamResponse(
    Json::Value body,
    std::string upstreamPath,
    std::string lastEventId,
    std::shared_ptr<StreamSlotLease> streamSlot,
    std::function<void(const HttpResponsePtr&)>&& callback
) {
    const auto messageId = upstreamPath == "/internal/chat/stream"
        ? body.get("user_message_id", Json::nullValue) : Json::Value();
    auto resp = HttpResponse::newAsyncStreamResponse(
        [
            client = pythonSSEClient_,
            body = std::move(body),
            upstreamPath = std::move(upstreamPath),
            lastEventId = std::move(lastEventId),
            streamSlot = std::move(streamSlot)
        ](ResponseStreamPtr stream) mutable {
            auto downstream = std::shared_ptr<ResponseStream>(std::move(stream));
            auto relay = std::make_shared<gateway::SseRelay>(
                gateway::SseRelay::parseId(lastEventId),
                [downstream](const std::string& event) { return downstream->send(event); }
            );
            try {
                std::thread([
                    client, relay,
                    body = std::move(body),
                    upstreamPath = std::move(upstreamPath),
                    lastEventId = std::move(lastEventId),
                    streamSlot = std::move(streamSlot)
                ] {
                    // The worker owns the stream lease. Dropping the final
                    // ResponseStream reference closes just this subscription.
                    (void)streamSlot;
                    try {
                        client->postStream(
                            upstreamPath, body,
                            [relay](const std::string& chunk) { return relay->push(chunk); },
                            [relay](bool ok, long status, const std::string& message) {
                                relay->finish(ok, status, message);
                            },
                            lastEventId
                        );
                    } catch (const std::exception& e) {
                        LOG_ERROR << "SSE proxy failed: " << e.what();
                        relay->fail("gateway stream failed", "UPSTREAM_STREAM_ERROR");
                    }
                }).detach();
            } catch (const std::exception& e) {
                LOG_ERROR << "Failed to start SSE proxy worker: " << e.what();
                relay->fail("gateway failed to start stream worker", "GATEWAY_STREAM_WORKER_UNAVAILABLE");
            }
        },
        true
    );

    resp->setContentTypeString("text/event-stream; charset=utf-8");
    resp->addHeader("Cache-Control", "no-cache");
    resp->addHeader("Connection", "keep-alive");
    resp->addHeader("X-Accel-Buffering", "no");
    resp->addHeader("X-Gateway-Max-Streams", std::to_string(maxConcurrentStreams_));
    if (gateway::positiveId(messageId)) {
        resp->addHeader("X-User-Message-ID", std::to_string(messageId.asInt64()));
    }
    // Each subscription owns a one-shot callback. Expiry 0 would cache it forever.
    resp->setExpiredTime(-1);
    callback(resp);
}

void StreamChatService::handleStream(
    const HttpRequestPtr& req,
    std::function<void(const HttpResponsePtr&)>&& callback
) {
    handleRequest(req, std::move(callback), false);
}

void StreamChatService::handleAgentStream(
    const HttpRequestPtr& req,
    std::function<void(const HttpResponsePtr&)>&& callback
) {
    handleRequest(req, std::move(callback), true);
}

void StreamChatService::handleRequest(
    const HttpRequestPtr& req,
    std::function<void(const HttpResponsePtr&)>&& callback,
    bool agent
) {
    // Drogon skips the async stream callback on a closing connection. Reject it
    // before allocating a stream slot or saving a pending user message.
    auto connection = req->getHeader("Connection");
    std::transform(connection.begin(), connection.end(), connection.begin(),
                   [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
    if (req->version() != Version::kHttp11 || connection == "close") {
        callback(gateway::apiError(k400BadRequest, "SSE requires a persistent HTTP/1.1 connection", 4002));
        return;
    }
    const auto& json = req->getJsonObject();
    if (!json) {
        callback(gateway::apiError(k400BadRequest, "request body must be valid json", 4001));
        return;
    }

    const auto& lastEventId = req->getHeader("Last-Event-ID");
    const auto error = validateStreamRequest(*json, agent, lastEventId);
    if (!error.empty()) {
        callback(gateway::apiError(k400BadRequest, error, 4002));
        return;
    }

    auto streamSlot = acquireStreamSlot();
    if (!streamSlot) {
        auto resp = gateway::apiError(k429TooManyRequests, "too many active streams", 4290);
        resp->addHeader("Retry-After", "1");
        callback(resp);
        return;
    }

    Json::Value body = *json;
    if (agent) {
        startStreamResponse(std::move(body), "/internal/agent/chat/stream", lastEventId,
                            std::move(streamSlot), std::move(callback));
        return;
    }
    if (body.isMember("user_message_id")) {
        body.removeMember("content");
        startStreamResponse(std::move(body), "/internal/chat/stream", lastEventId,
                            std::move(streamSlot), std::move(callback));
        return;
    }

    // Only an initial chat request is allowed to create a PENDING user message.
    Json::Value createMessageBody;
    createMessageBody["role"] = "user";
    body.removeMember("content", &createMessageBody["content"]);
    createMessageBody["status"] = "PENDING";
    const auto sessionId = body["session_id"].asInt64();
    pythonApiClient_->forwardJsonPost(
        "/internal/sessions/" + std::to_string(sessionId) + "/messages",
        createMessageBody,
        [this, callback = std::move(callback), body = std::move(body), streamSlot = std::move(streamSlot)]
        (const HttpResponsePtr& msgResp) mutable {
            if (msgResp->statusCode() >= 400) {
                callback(msgResp);
                return;
            }
            const auto id = gateway::createdMessageId(msgResp);
            if (!id) {
                callback(gateway::apiError(k502BadGateway, "invalid response while creating user message", 4003));
                return;
            }
            body["user_message_id"] = id;
            startStreamResponse(std::move(body), "/internal/chat/stream", "",
                                std::move(streamSlot), std::move(callback));
        }
    );
}
