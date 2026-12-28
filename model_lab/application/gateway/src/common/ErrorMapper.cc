#include "ErrorMapper.h"

#include "common/ApiResponse.h"

using namespace drogon;

namespace gateway {
namespace {
std::optional<std::string> taskId(const Json::Value& data) {
    if (!data.isObject() || !data["task_id"].isString()) return std::nullopt;
    const auto id = data["task_id"].asString();
    constexpr auto allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_";
    if (id.empty() || id.size() > 128 || id.find_first_not_of(allowed) != id.npos) {
        return std::nullopt;
    }
    return id;
}

bool matchesEntity(const Json::Value& data, const char* entity, Json::Int64 id) {
    return data.isObject() && data[entity].isInt64() && data[entity].asInt64() == id;
}
}  // namespace

// Only a validation error or a matching pre-publish rejection permits compensation.
bool submissionRejected(const HttpResponsePtr& response, const char* entity, Json::Int64 id) {
    if (!response) return false;
    const auto status = response->statusCode();
    const auto& json = response->getJsonObject();
    if (!json || !json->isObject() || !(*json)["code"].isInt() ||
        !(*json)["message"].isString() || !json->isMember("data")) return false;
    const auto code = (*json)["code"].asInt();
    const auto& data = (*json)["data"];
    constexpr int rejected = 5007;  // ERR_SUBMISSION_REJECTED
    if (status == k500InternalServerError && code == rejected) {
        return matchesEntity(data, entity, id) && data.size() == 1;
    }
    return (status == k400BadRequest || status == k404NotFound || status == k409Conflict ||
            status == k422UnprocessableEntity) && code >= 4000 && code <= 4006 &&
           (data.isNull() || (data.isObject() && data.size() == 1 && data["errors"].isArray()));
}

std::optional<std::string> unconfirmedTaskId(
    const HttpResponsePtr& response, const char* entity, Json::Int64 id) {
    if (!response || response->statusCode() != k502BadGateway) return std::nullopt;
    const auto& json = response->getJsonObject();
    if (!json || !json->isObject() || (*json)["code"] != 502 || !(*json)["message"].isString() ||
        !matchesEntity((*json)["data"], entity, id)) return std::nullopt;
    return taskId((*json)["data"]);
}

bool hasSuccessObject(const Json::Value& response) {
    return response.isObject() && response["code"].isInt() && response["code"].asInt() == 0 &&
           response["message"].isString() && response["data"].isObject();
}

std::optional<Json::Value> submittedTask(const Json::Value& response) {
    if (!hasSuccessObject(response)) {
        return std::nullopt;
    }
    const auto& task = response["data"];
    const auto id = taskId(task);
    if (!id) return std::nullopt;
    auto data = task;
    data["status_url"] = "/v1/tasks/" + *id;
    return data;
}

HttpResponsePtr frameworkError(HttpStatusCode status) {
    switch (status) {
        case k404NotFound:
            return apiError(status, "route not found");
        case k405MethodNotAllowed:
            return apiError(status, "method not allowed");
        case k413RequestEntityTooLarge:
            return apiError(status, "request body too large");
        default:
            return apiError(status, status >= 500 ? "gateway internal error" : "invalid request");
    }
}

HttpResponsePtr forwardApiResponse(const HttpResponsePtr& response) {
    if (!response) {
        return apiError(k502BadGateway, "python service unavailable");
    }
    const auto& json = response->getJsonObject();
    if (!json || !json->isObject() ||
        (!(*json)["code"].isIntegral() && !(*json)["code"].isString()) ||
        !(*json)["message"].isString() || !json->isMember("data")) {
        return apiError(k502BadGateway, "invalid response from python service");
    }
    auto out = HttpResponse::newHttpResponse();
    out->setStatusCode(response->statusCode());
    out->setContentTypeCode(CT_APPLICATION_JSON);
    out->setBody(std::string(response->body()));
    return out;
}

}  // namespace gateway
