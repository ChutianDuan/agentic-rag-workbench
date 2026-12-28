#include "GatewayRoutes.h"

#include <cctype>
#include <functional>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include <drogon/drogon.h>

#include "clients/PythonApiClient.h"
#include "clients/PythonSSEClient.h"
#include "common/ApiResponse.h"
#include "common/ErrorMapper.h"
#include "common/GatewayConfig.h"
#include "common/GatewaySecurity.h"
#include "handlers/ChatHandler.h"
#include "handlers/ChatRequest.h"
#include "handlers/DocumentHandler.h"
#include "handlers/HealthHandler.h"
#include "handlers/StreamChatHandler.h"

using namespace drogon;

namespace {
using Reply = GatewaySecurity::ResponseCallback;

HttpResponsePtr makeBadRequestResponse(const std::string& error) {
    return gateway::apiError(k400BadRequest, error, 4000);
}

void applyCorsHeaders(const HttpRequestPtr& req, const HttpResponsePtr& resp) {
    if (!resp) {
        return;
    }

    const auto origin = req ? req->getHeader("Origin") : std::string();
    resp->addHeader("Access-Control-Allow-Origin", origin.empty() ? "*" : origin);
    resp->addHeader("Vary", "Origin");
    resp->addHeader("Access-Control-Expose-Headers", "X-User-Message-ID, Retry-After");
    if (req->method() != Options || resp->statusCode() >= 400) {
        return;
    }
    // Drogon handles OPTIONS before the registered handler. Set preflight headers
    // here so routes with more than one handler advertise all supported methods.
    resp->setStatusCode(k204NoContent);
    resp->addHeader("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS");

    const auto requestedHeaders = req ? req->getHeader("Access-Control-Request-Headers") : std::string();
    if (!requestedHeaders.empty()) {
        resp->addHeader("Access-Control-Allow-Headers", requestedHeaders);
    } else {
        resp->addHeader(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-API-Key, X-User-Id, X-Requested-With, Last-Event-ID"
        );
    }

    resp->addHeader("Access-Control-Max-Age", "86400");
}

std::string urlEncode(const std::string& value) {
    static constexpr char hex[] = "0123456789ABCDEF";
    std::string encoded;
    encoded.reserve(value.size());

    for (const unsigned char ch : value) {
        if (std::isalnum(ch) || ch == '-' || ch == '_' || ch == '.' || ch == '~') {
            encoded.push_back(static_cast<char>(ch));
            continue;
        }

        encoded.push_back('%');
        encoded.push_back(hex[(ch >> 4) & 0x0F]);
        encoded.push_back(hex[ch & 0x0F]);
    }

    return encoded;
}

std::string queryPath(
    std::string path, const HttpRequestPtr& req, const std::vector<std::string>& allowed
) {
    char separator = '?';
    for (const auto& name : allowed) {
        if (req->getParameters().count(name)) {
            path += separator;
            path += name + "=" + urlEncode(req->getParameter(name));
            separator = '&';
        }
    }
    return path;
}
}  // namespace

void gateway::registerRoutes(const GatewayConfig& gatewayConfig) {
    // The API gateway must never serve files from its working directory.
    app().setFileTypes({}).setImplicitPageEnable(false);
    app().registerPreSendingAdvice(applyCorsHeaders);
    app().setCustomErrorHandler([](HttpStatusCode status, const HttpRequestPtr&) {
        return gateway::frameworkError(status);
    });

    auto pythonClient = std::make_shared<PythonApiClient>(gatewayConfig.pythonInternalBaseUrl);
    auto pythonSSEClient = std::make_shared<PythonSSEClient>(
        gatewayConfig.pythonInternalBaseUrl,
        gatewayConfig.sse
    );

    auto healthHandler = std::make_shared<HealthService>(pythonClient);
    auto documentHandler = std::make_shared<DocumentService>(pythonClient);
    auto chatHandler = std::make_shared<ChatService>(pythonClient);
    auto streamChatHandler = std::make_shared<StreamChatService>(
        pythonSSEClient,
        pythonClient,
        gatewayConfig.sse
    );
    auto gatewaySecurity = std::make_shared<GatewaySecurity>(gatewayConfig.security);

    app().registerHandler(
        "/health",
        [healthHandler](const HttpRequestPtr&, Reply&& callback) {
            healthHandler->handle(std::move(callback));
        }, {Get, Options});

    // Only register the explicit public subset of the internal API.
    const auto list = [&](std::string path, std::vector<std::string> fields) {
        app().registerHandler(
            "/v1" + path,
            [gatewaySecurity, pythonClient, path, fields](const HttpRequestPtr& req, Reply&& callback) {
                gatewaySecurity->authorize(req, std::move(callback),
                    [pythonClient, req, path, fields](Reply&& reply) {
                        pythonClient->forwardGet(queryPath("/internal" + path, req, fields), std::move(reply));
                    });
            }, {Get, Options});
    };
    list("/tasks", {"limit", "state"});
    list("/documents", {"user_id", "status", "limit"});
    list("/sessions", {"user_id", "limit"});
    list("/users/latest", {"limit"});
    list("/monitor/overview", {});

    const auto item = [&](std::string path, std::string suffix = "") {
        app().registerHandler(
            "/v1" + path + "/{1}" + suffix,
            [gatewaySecurity, pythonClient, path, suffix](const HttpRequestPtr& req, Reply&& callback,
                                                        long long id) {
                gatewaySecurity->authorize(req, std::move(callback),
                    [pythonClient, path, id, suffix](Reply&& reply) {
                        if (id <= 0) {
                            reply(makeBadRequestResponse("invalid id"));
                            return;
                        }
                        pythonClient->forwardGet(
                            "/internal" + path + "/" + std::to_string(id) + suffix, std::move(reply));
                    });
            }, {Get, Options});
    };
    item("/users");
    item("/documents");
    item("/sessions", "/messages");
    item("/agent/runs");
    item("/agent/runs", "/steps");

    app().registerHandler(
        "/v1/tasks/{1}",
        [gatewaySecurity, pythonClient](const HttpRequestPtr& req, Reply&& callback, const std::string& taskId) {
            gatewaySecurity->authorize(req, std::move(callback),
                [pythonClient, taskId](Reply&& reply) {
                    pythonClient->proxyTaskStatus(taskId, std::move(reply));
                });
        }, {Get, Options});

    const auto postJson = [&](std::string target) {
        return [gatewaySecurity, pythonClient, target](const HttpRequestPtr& req, Reply&& callback) {
            gatewaySecurity->authorize(req, std::move(callback),
                [pythonClient, req, target](Reply&& reply) {
                    const auto& body = req->getJsonObject();
                    if (!body || !body->isObject()) {
                        reply(makeBadRequestResponse("json object is required"));
                        return;
                    }
                    pythonClient->forwardJsonPost(target, *body, std::move(reply));
                });
        };
    };
    app().registerHandler("/v1/users", postJson("/internal/users"), {Post, Options});
    app().registerHandler("/v1/sessions", postJson("/internal/sessions"), {Post});
    app().registerHandler("/v1/documents/web", postJson("/internal/documents/web/ingest"), {Post, Options});

    app().registerHandler(
        "/v1/documents",
        [gatewaySecurity, documentHandler](const HttpRequestPtr& req, Reply&& callback) {
            gatewaySecurity->authorize(req, std::move(callback),
                [documentHandler, req](Reply&& reply) {
                    documentHandler->uploadAndSubmit(req, std::move(reply));
                });
        }, {Post});

    app().registerHandler(
        "/v1/documents/{1}",
        [gatewaySecurity, pythonClient](const HttpRequestPtr& req, Reply&& callback, long long docId) {
            gatewaySecurity->authorize(req, std::move(callback),
                [pythonClient, docId](Reply&& reply) {
                    if (docId <= 0) {
                        reply(makeBadRequestResponse("invalid doc_id"));
                        return;
                    }
                    pythonClient->forwardDelete("/internal/documents/" + std::to_string(docId), std::move(reply));
                });
        }, {Delete});

    app().registerHandler(
        "/v1/sessions/{1}/messages",
        [gatewaySecurity, chatHandler](const HttpRequestPtr& req, Reply&& callback, long long sessionId) {
            gatewaySecurity->authorize(req, std::move(callback),
                [chatHandler, req, sessionId](Reply&& reply) {
                    const auto& json = req->getJsonObject();
                    if (!json) {
                        reply(makeBadRequestResponse("invalid json"));
                        return;
                    }
                    chatHandler->createUserMessageAndSubmitChat(sessionId, *json, std::move(reply));
                });
        }, {Post});

    app().registerHandler(
        "/v1/agent/chat",
        [gatewaySecurity, pythonClient](const HttpRequestPtr& req, Reply&& callback) {
            gatewaySecurity->authorize(req, std::move(callback),
                [pythonClient, req](Reply&& reply) {
                    const auto& body = req->getJsonObject();
                    if (!body || !req->getHeader("Last-Event-ID").empty()) {
                        reply(makeBadRequestResponse("expected a JSON request without Last-Event-ID"));
                        return;
                    }
                    if (const auto error = gateway::agentRequestError(*body, false); !error.empty()) {
                        reply(makeBadRequestResponse(error));
                        return;
                    }
                    pythonClient->forwardJsonPost("/internal/agent/chat", *body, std::move(reply));
                });
        }, {Post, Options});

    app().registerHandler(
        "/v1/chat/stream",
        [gatewaySecurity, streamChatHandler](const HttpRequestPtr& req, Reply&& callback) {
            gatewaySecurity->authorize(req, std::move(callback),
                [streamChatHandler, req](Reply&& reply) {
                    streamChatHandler->handleStream(req, std::move(reply));
                });
        }, {Post, Options});

    app().registerHandler(
        "/v1/agent/chat/stream",
        [gatewaySecurity, streamChatHandler](const HttpRequestPtr& req, Reply&& callback) {
            gatewaySecurity->authorize(req, std::move(callback),
                [streamChatHandler, req](Reply&& reply) {
                    streamChatHandler->handleAgentStream(req, std::move(reply));
                });
        }, {Post, Options});
}
