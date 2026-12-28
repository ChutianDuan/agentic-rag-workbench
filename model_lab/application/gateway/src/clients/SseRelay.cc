#include "SseRelay.h"

#include <charconv>
#include <limits>
#include <utility>

namespace gateway {

std::optional<SseRelay::EventId> SseRelay::parseId(std::string_view value) {
    if (value.empty()) {
        return std::nullopt;
    }
    EventId id = 0;
    const auto end = value.data() + value.size();
    const auto result = std::from_chars(value.data(), end, id);
    // Reserve one higher number for a local terminal error.
    if (result.ec != std::errc() || result.ptr != end || id == std::numeric_limits<EventId>::max()) {
        return std::nullopt;
    }
    return id;
}

SseRelay::SseRelay(std::optional<EventId> cursor, Sink sink)
    : cursor_(cursor), sink_(std::move(sink)) {
    Json::CharReaderBuilder builder;
    Json::CharReaderBuilder::strictMode(&builder.settings_);
    reader_.reset(builder.newCharReader());
}

bool SseRelay::send(const std::string& event) {
    if (!sink_(event)) {
        stopped_ = true;
        return false;
    }
    return true;
}

bool SseRelay::push(std::string_view bytes) {
    // curl can split even a CRLF pair. Never forward a partial frame: on EOF
    // its unfinished data would otherwise swallow the gateway's error event.
    for (const char byte : bytes) {
        if (stopped_) {
            return false;
        }
        if (previousCr_ && byte == '\n') {
            previousCr_ = false;
            continue;
        }
        previousCr_ = byte == '\r';
        const char ch = previousCr_ ? '\n' : byte;
        const bool end = ch == '\n' && !frame_.empty() && frame_.back() == '\n';
        frame_.push_back(ch);
        if (end) {
            if (!dispatch()) {
                fail("invalid upstream SSE event", "UPSTREAM_STREAM_ERROR");
                return false;
            }
            frame_.clear();
        }
    }
    return !stopped_;
}

bool SseRelay::dispatch() {
    std::string_view remaining(frame_);
    std::string data;
    std::optional<EventId> id;
    bool heartbeat = true;
    while (!remaining.empty()) {
        const auto eol = remaining.find('\n');
        const auto line = remaining.substr(0, eol);
        remaining.remove_prefix(eol + 1);
        if (line.empty() || line.front() == ':') {
            continue;
        }
        heartbeat = false;
        const auto colon = line.find(':');
        const auto field = line.substr(0, colon);
        auto value = colon == line.npos ? std::string_view{} : line.substr(colon + 1);
        if (!value.empty() && value.front() == ' ') {
            value.remove_prefix(1);
        }
        if (field == "id") {
            if (id) {
                return false;
            }
            id = parseId(value);
            if (!id) {
                return false;
            }
        } else if (field == "data") {
            data.append(value);
            data.push_back('\n');
        }
    }

    if (data.empty()) {
        return heartbeat && send(frame_);  // Heartbeats never advance the cursor.
    }
    Json::Value payload;
    if (!id || (cursor_ && *id <= *cursor_) ||
        !reader_->parse(data.data(), data.data() + data.size(), &payload, nullptr) ||
        !payload.isObject() || !payload["type"].isString()) {
        return false;
    }
    const auto type = payload["type"].asString();
    if (type.empty() || (*id == 0 && type != "gateway_metrics")) {
        return false;
    }
    if (payload.isMember("event_id") &&
        (!payload["event_id"].isUInt64() || payload["event_id"].asUInt64() != *id)) {
        return false;
    }
    if (!send(frame_)) {
        return false;
    }
    cursor_ = id;
    stopped_ = type == "done" || type == "error";
    return true;
}

void SseRelay::finish(bool ok, long httpCode, const std::string& message) {
    if (stopped_) {
        return;
    }
    const bool httpError = httpCode > 0 && httpCode != 200;
    fail(ok || message.empty() ? "upstream stream ended without a terminal event" : message,
         httpError ? "UPSTREAM_HTTP_ERROR" : "UPSTREAM_STREAM_ERROR", httpCode);
}

void SseRelay::fail(const std::string& message, const std::string& code, long httpCode) {
    if (stopped_) {
        return;
    }
    stopped_ = true;
    const EventId id = cursor_.value_or(0) + 1;
    Json::Value error;
    error["type"] = "error";
    error["code"] = code;
    error["message"] = message;
    error["event_id"] = Json::UInt64(id);
    if (httpCode > 0) {
        error["upstream_http_status"] = Json::Int64(httpCode);
    }
    Json::StreamWriterBuilder builder;
    builder["indentation"] = "";
    send("id: " + std::to_string(id) + "\ndata: " + Json::writeString(builder, error) + "\n\n");
}

}  // namespace gateway
