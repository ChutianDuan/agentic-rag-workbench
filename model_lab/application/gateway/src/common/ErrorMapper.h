#pragma once

#include <optional>
#include <string>

#include <drogon/HttpResponse.h>

namespace gateway {

drogon::HttpResponsePtr frameworkError(drogon::HttpStatusCode status);
drogon::HttpResponsePtr forwardApiResponse(const drogon::HttpResponsePtr& response);
bool submissionRejected(const drogon::HttpResponsePtr& response, const char* entity, Json::Int64 id);
std::optional<std::string> unconfirmedTaskId(
    const drogon::HttpResponsePtr& response, const char* entity, Json::Int64 id);
bool hasSuccessObject(const Json::Value& response);
std::optional<Json::Value> submittedTask(const Json::Value& response);

}  // namespace gateway
