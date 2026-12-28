#pragma once

#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <string>
#include <string_view>

#include <json/json.h>

namespace gateway {

// One relay per HTTP connection. The resumable generation belongs to Python.
class SseRelay {
public:
    using Sink = std::function<bool(const std::string&)>;
    using EventId = std::uint64_t;

    static std::optional<EventId> parseId(std::string_view value);
    SseRelay(std::optional<EventId> cursor, Sink sink);

    bool push(std::string_view bytes);
    void finish(bool ok, long httpCode, const std::string& message);
    void fail(const std::string& message, const std::string& code, long httpCode = 0);

private:
    bool dispatch();
    bool send(const std::string& event);

    std::optional<EventId> cursor_;
    Sink sink_;
    std::unique_ptr<Json::CharReader> reader_;
    std::string frame_;
    bool previousCr_{false};
    bool stopped_{false};
};

}  // namespace gateway
