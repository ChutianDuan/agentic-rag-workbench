#pragma once

#include <string>
#include <utility>

#include <drogon/HttpResponse.h>

namespace gateway {

inline drogon::HttpResponsePtr apiSuccess(Json::Value data) {
    Json::Value body;
    body["code"] = 0;
    body["message"] = "ok";
    body["data"] = std::move(data);
    return drogon::HttpResponse::newHttpJsonResponse(std::move(body));
}

inline drogon::HttpResponsePtr apiError(
    drogon::HttpStatusCode status,
    const std::string& message,
    Json::Value code = Json::nullValue,
    Json::Value data = Json::nullValue
) {
    Json::Value body;
    body["code"] = code.isNull() ? Json::Value(static_cast<int>(status)) : std::move(code);
    body["message"] = message;
    body["data"] = std::move(data);
    auto response = drogon::HttpResponse::newHttpJsonResponse(std::move(body));
    response->setStatusCode(status);
    return response;
}

}  // namespace gateway
