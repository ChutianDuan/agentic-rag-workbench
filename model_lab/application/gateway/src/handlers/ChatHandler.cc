#include "ChatHandler.h"

#include <drogon/drogon.h>

#include "common/ApiResponse.h"
#include "common/ErrorMapper.h"
#include "handlers/ChatRequest.h"

using namespace drogon;

ChatService::ChatService(std::shared_ptr<PythonApiClient> pythonClient)
    : pythonClient_(std::move(pythonClient)) {}

void ChatService::createUserMessageAndSubmitChat(
    long long sessionId,
    const Json::Value& body,
    std::function<void(const HttpResponsePtr&)>&& callback
) {
    if (sessionId <= 0 || !body.isObject() || !gateway::hasText(body["content"])) {
        callback(gateway::apiError(k400BadRequest, "invalid session_id or content", 4002));
        return;
    }
    if (const auto error = gateway::chatOptionsError(body); !error.empty()) {
        callback(gateway::apiError(k400BadRequest, error, 4002));
        return;
    }
    auto sharedCallback =
        std::make_shared<std::function<void(const HttpResponsePtr&)>>(std::move(callback));

    Json::Value createMessageBody;
    createMessageBody["role"] = "user";
    createMessageBody["content"] = body.get("content", "").asString();
    createMessageBody["status"] = "PENDING";

    pythonClient_->forwardJsonPost(
        "/internal/sessions/" + std::to_string(sessionId) + "/messages",
        createMessageBody,
        [this, sharedCallback, sessionId, body](const HttpResponsePtr& msgResp) mutable {
            if (msgResp->statusCode() >= 400) {
                (*sharedCallback)(msgResp);
                return;
            }

            const auto userMessageId = gateway::createdMessageId(msgResp);
            if (!userMessageId) {
                (*sharedCallback)(gateway::apiError(
                    k502BadGateway,
                    "invalid response while creating user message"
                ));
                return;
            }

            Json::Value chatJobBody;
            chatJobBody["session_id"] = static_cast<Json::Int64>(sessionId);
            chatJobBody["user_message_id"] = userMessageId;
            chatJobBody["top_k"] = body.get("top_k", 3).asInt();
            if (body.isMember("doc_id")) {
                chatJobBody["doc_id"] = body["doc_id"];
            }
            if (body.isMember("doc_ids")) {
                chatJobBody["doc_ids"] = body["doc_ids"];
            }

            pythonClient_->forwardJsonPost(
                "/internal/jobs/chat",
                chatJobBody,
                [this, sharedCallback, sessionId, userMessageId](const HttpResponsePtr& chatResp) mutable {
                    const auto& json = chatResp->getJsonObject();
                    auto task = chatResp->statusCode() == k200OK && json
                        ? gateway::submittedTask(*json) : std::nullopt;
                    if (task) {
                        (*task)["message_id"] = userMessageId;
                        (*sharedCallback)(gateway::apiSuccess(std::move(*task)));
                        return;
                    }

                    if (!gateway::submissionRejected(chatResp, "message_id", userMessageId)) {
                        Json::Value details;
                        details["message_id"] = userMessageId;
                        if (const auto id = gateway::unconfirmedTaskId(chatResp, "message_id", userMessageId)) {
                            details["task_id"] = *id;
                        }
                        (*sharedCallback)(gateway::apiError(k502BadGateway,
                            "chat submission unconfirmed; check the task list", 502, std::move(details)));
                        return;
                    }
                    const auto error = chatResp;
                    Json::Value update;
                    update["status"] = "FAILURE";
                    pythonClient_->forwardJsonPost(
                        "/internal/sessions/" + std::to_string(sessionId)
                            + "/messages/" + std::to_string(userMessageId) + "/status",
                        update,
                        [sharedCallback, error](const HttpResponsePtr&) { (*sharedCallback)(error); }
                    );
                }
            );
        }
    );
}
