#pragma once

#include <drogon/drogon.h>
#include <functional>
#include <memory>
#include <string>

class PythonApiClient {
public:
    explicit PythonApiClient(const std::string& baseUrl);

    void getInternalHealth(std::function<void(bool)> callback) const;

    void proxyTaskStatus(
        const std::string& taskId,
        std::function<void(const drogon::HttpResponsePtr&)>&& callback
    ) const;

    void forwardGet(
        const std::string& path,
        std::function<void(const drogon::HttpResponsePtr&)>&& callback
    );

    void forwardDelete(
        const std::string& path,
        std::function<void(const drogon::HttpResponsePtr&)>&& callback
    );

    void forwardJsonPost(
        const std::string& path,
        const Json::Value& body,
        std::function<void(const drogon::HttpResponsePtr&)>&& callback
    );

private:
    std::string baseUrl_;
    drogon::HttpClientPtr readClient_;
};
