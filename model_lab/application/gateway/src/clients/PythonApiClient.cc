#include "PythonApiClient.h"

#include <json/json.h>

#include "common/ApiResponse.h"
#include "common/ErrorMapper.h"

using namespace drogon;

namespace {
void forwardJson(
    const HttpClientPtr& client,
    const HttpRequestPtr& req,
    std::function<void(const HttpResponsePtr&)>&& callback,
    std::string failure = "python service unavailable"
) {
    client->sendRequest(req,
        [client, callback = std::move(callback), failure = std::move(failure)]
        (ReqResult result, const HttpResponsePtr& resp) {
            if (result != ReqResult::Ok || !resp) {
                callback(gateway::apiError(k502BadGateway, failure));
                return;
            }
            callback(gateway::forwardApiResponse(resp));
        });
}
}  // namespace

PythonApiClient::PythonApiClient(const std::string& baseUrl)
    : baseUrl_(baseUrl),
      readClient_(HttpClient::newHttpClient(baseUrl_)) {}

void PythonApiClient::getInternalHealth(std::function<void(bool)> callback) const {
    auto req = HttpRequest::newHttpRequest();
    req->setMethod(Get);
    req->setPath("/internal/health");

    readClient_->sendRequest(req,
        [callback = std::move(callback)](ReqResult result, const HttpResponsePtr& resp) {
            if (result != ReqResult::Ok || !resp || resp->statusCode() != k200OK) {
                callback(false);
                return;
            }

            const auto& json = resp->getJsonObject();
            callback(json && gateway::hasSuccessObject(*json) && (*json)["data"]["ok"] == true);
        },
        5.0);
}

void PythonApiClient::proxyTaskStatus(
    const std::string& taskId,
    std::function<void(const HttpResponsePtr&)>&& callback
) const {
    auto req = HttpRequest::newHttpRequest();
    req->setMethod(Get);
    req->setPath("/internal/tasks/" + taskId);

    forwardJson(readClient_, req, std::move(callback), "gateway failed to request python task status");
}

void PythonApiClient::forwardDelete(
    const std::string& path,
    std::function<void(const HttpResponsePtr&)>&& callback
) {
    auto req = HttpRequest::newHttpRequest();
    req->setMethod(Delete);
    req->setPath(path);

    forwardJson(HttpClient::newHttpClient(baseUrl_), req, std::move(callback));
}

void PythonApiClient::forwardJsonPost(
    const std::string& path,
    const Json::Value& body,
    std::function<void(const HttpResponsePtr&)>&& callback
) {
    auto req = HttpRequest::newHttpJsonRequest(body);
    req->setMethod(Post);
    req->setPath(path);

    // A response callback can submit the next POST before Drogon processes
    // Connection: close. Isolate writes to avoid retrying non-idempotent jobs.
    forwardJson(HttpClient::newHttpClient(baseUrl_), req, std::move(callback));
}

void PythonApiClient::forwardGet(
    const std::string& path,
    std::function<void(const HttpResponsePtr&)>&& callback
) {
    auto req = HttpRequest::newHttpRequest();
    req->setMethod(Get);
    req->setPath(path);

    forwardJson(readClient_, req, std::move(callback));
}
