#include "HealthHandler.h"

#include <exception>
#include <mutex>
#include <utility>

#include "common/ApiResponse.h"

using namespace drogon;

namespace {
struct ProbeState {
    std::mutex mutex;
    std::function<void(const HttpResponsePtr&)> reply;
    Json::Value data;
    bool healthy{true};

    void finish(const char* service, bool ok) {
        // The clients and deadline can complete on different event loops.
        std::unique_lock<std::mutex> lock(mutex);
        if (!reply || data.isMember(service)) {
            return;
        }
        auto& probe = data[service];
        probe["ok"] = ok;
        probe["error"] = ok ? "" : std::string(service) + " health check failed";
        healthy = healthy && ok;
        if (data.size() != 3) {
            return;
        }
        data["ok"] = healthy;
        auto callback = std::exchange(reply, {});
        auto payload = std::move(data);
        lock.unlock();
        callback(healthy ? gateway::apiSuccess(std::move(payload)) :
            gateway::apiError(k503ServiceUnavailable, "service unavailable", 5000, std::move(payload)));
    }
};
}  // namespace

HealthService::HealthService(std::shared_ptr<PythonApiClient> pythonClient)
    : pythonClient_(std::move(pythonClient)) {}

void HealthService::handle(std::function<void(const HttpResponsePtr&)>&& callback) const {
    auto state = std::make_shared<ProbeState>();
    state->reply = std::move(callback);
    app().getLoop()->runAfter(5.0, [state] {
        for (const auto* service : {"mysql", "redis", "python"}) {
            state->finish(service, false);
        }
    });
    const auto finish = [weak = std::weak_ptr<ProbeState>(state)](const char* service, bool ok) {
        if (auto active = weak.lock()) {
            active->finish(service, ok);
        }
    };

    try {
        app().getDbClient("default")->execSqlAsync(
            "SELECT 1",
            [finish](const orm::Result& rows) { finish("mysql", rows.size() == 1); },
            [finish](const orm::DrogonDbException&) { finish("mysql", false); }
        );
    } catch (const std::exception&) {
        finish("mysql", false);
    }

    try {
        app().getRedisClient("default")->execCommandAsync(
            [finish](const nosql::RedisResult& result) {
                const auto type = result.type();
                const bool text = type == nosql::RedisResultType::kStatus || type == nosql::RedisResultType::kString;
                finish("redis", text && result.asString() == "PONG");
            },
            [finish](const std::exception&) { finish("redis", false); },
            "PING"
        );
    } catch (const std::exception&) {
        finish("redis", false);
    }

    try {
        pythonClient_->getInternalHealth([finish](bool ok) { finish("python", ok); });
    } catch (const std::exception&) {
        finish("python", false);
    }
}
