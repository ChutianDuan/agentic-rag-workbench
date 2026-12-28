#pragma once

#include <algorithm>
#include <string>

#include <drogon/HttpResponse.h>

#include "common/ErrorMapper.h"

namespace gateway {

inline bool positiveId(const Json::Value& value) {
    return value.isInt64() && value.asInt64() > 0;
}

inline bool hasText(const Json::Value& value) {
    return value.isString() && value.asString().find_first_not_of(" \t\r\n\f\v") != std::string::npos;
}

inline std::string agentRequestError(const Json::Value& body, bool streaming) {
    if (!body.isObject() || !positiveId(body["session_id"])) {
        return "missing or invalid session_id";
    }
    if (body.isMember("stream")) {
        return "select the Agent endpoint instead of passing a stream field";
    }
    if (!hasText(body["message"])) {
        return "missing or invalid message";
    }
    if (!streaming && body["trace_id"].isNull()) {
        return {};
    }
    if (!hasText(body["trace_id"])) {
        return "missing or invalid trace_id";
    }
    const auto trace = body["trace_id"].asString();
    const auto length = std::count_if(trace.begin(), trace.end(),
                                      [](unsigned char ch) { return (ch & 0xc0) != 0x80; });
    return length > 128 ? "trace_id must be at most 128 characters" : "";
}

// Validate before writing a PENDING message, for both streaming and queued chat.
inline std::string chatOptionsError(const Json::Value& body) {
    if (body.isMember("top_k") && (!positiveId(body["top_k"]) || body["top_k"].asInt64() > 10)) {
        return "top_k must be an integer between 1 and 10";
    }
    if (body.isMember("doc_id") && !positiveId(body["doc_id"])) {
        return "invalid doc_id";
    }
    if (body.isMember("doc_ids")) {
        const auto& ids = body["doc_ids"];
        if (!ids.isArray() || ids.empty() || ids.size() > 100) {
            return "doc_ids must contain between 1 and 100 entries";
        }
        for (const auto& id : ids) {
            if (!positiveId(id)) {
                return "doc_ids must contain positive integers";
            }
        }
    }
    return {};
}

inline Json::Int64 createdMessageId(const drogon::HttpResponsePtr& response) {
    const auto& json = response->getJsonObject();
    if (!json || !hasSuccessObject(*json)) {
        return 0;
    }
    const auto& id = (*json)["data"]["message_id"];
    return positiveId(id) ? id.asInt64() : 0;
}

}  // namespace gateway
