#include <iostream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#ifndef _WIN32
#include <csignal>
#include <cstdlib>
#include <filesystem>
#include <sys/resource.h>
#endif

#include "GatewayRoutes.h"
#include "clients/PythonSSEClient.h"
#include "clients/SseRelay.h"
#include "common/ApiResponse.h"
#include "common/ErrorMapper.h"
#include "common/GatewayConfig.h"
#include "handlers/ChatHandler.h"
#include "handlers/ChatRequest.h"
#include "handlers/DocumentHandler.h"
#include "handlers/StreamChatHandler.h"

using namespace drogon;
using gateway::SseRelay;

namespace {
void check(bool condition, const std::string& description) {
    if (!condition) {
        throw std::runtime_error(description);
    }
}

Json::Value payload(const std::string& event, int expectedId, const std::string& type) {
    check(event.rfind("id: " + std::to_string(expectedId) + "\n", 0) == 0, "bad event ID: " + event);
    const auto data = event.find("data: ");
    check(data != std::string::npos, "missing event data");
    Json::Value result;
    std::unique_ptr<Json::CharReader> reader(Json::CharReaderBuilder().newCharReader());
    check(reader->parse(event.data() + data + 6, event.data() + event.size(), &result, nullptr),
          "bad event data: " + event);
    check(result["type"] == type && result["event_id"] == expectedId, "bad payload: " + event);
    return result;
}

void testRelay() {
    std::vector<std::string> events;
    auto collect = [&](const std::string& event) {
        events.push_back(event);
        return true;
    };
    SseRelay relay(std::nullopt, collect);
    const std::string fragmented =
        ": keep-alive\r\n\r\n"
        "id: 1\r\ndata: {\"type\":\"delta\",\r\ndata: \"delta\":\"\xe4\xb8\xad\"}\r\n\r\n"
        "id: 2\r\ndata: {\"type\":\"done\",\"event_id\":2}\r\n\r\n";
    for (char ch : fragmented) {
        relay.push(std::string_view(&ch, 1));
    }
    relay.push("id: 3\ndata: {\"type\":\"error\"}\n\n");
    relay.finish(false, 200, "late network error");
    check(events.size() == 3 && events.front() == ": keep-alive\n\n", "heartbeat or duplicate terminal");
    check(events[1] == "id: 1\ndata: {\"type\":\"delta\",\ndata: \"delta\":\"\xe4\xb8\xad\"}\n\n",
          "fragmented UTF-8 or multiline data changed");
    payload(events.back(), 2, "done");

    for (const std::string partial : {
             "", "<html>error</html>\n\n", "id: 8\ndata: {", "data: {\"type\":\"delta\"}\n\n",
             "id: 7\ndata: {\"type\":\"delta\"}\n\n", "id: 8\ndata: {}\n\n",
             "id: 8\ndata: {\"type\":\"done\",\"event_id\":9}\n\n",
             "id: 8\ndata: invalid\n\n"}) {
        events.clear();
        SseRelay resumed(7, collect);
        resumed.push(partial);
        resumed.finish(true, 200, "");
        check(events.size() == 1, "bad frame or incomplete EOF must terminate once");
        payload(events.front(), 8, "error");
    }

    int attempts = 0;
    SseRelay closed(std::nullopt, [&](const std::string&) { ++attempts; return false; });
    check(!closed.push("id: 1\ndata: {\"type\":\"delta\"}\n\n"), "must stop reading upstream");
    closed.finish(false, 200, "closed");
    check(attempts == 1, "must not write an error to a closed subscriber");
}

void testRequests() {
    GatewaySseProxyConfig config;
    config.maxConcurrentStreams = 1;
    StreamChatService service(nullptr, nullptr, config);
    auto subscribe = [&](const Json::Value& body, const std::string& cursor, bool agent = false) {
        auto req = HttpRequest::newHttpJsonRequest(body);
        req->addHeader("Last-Event-ID", cursor);
        HttpResponsePtr response;
        auto capture = [&](const HttpResponsePtr& resp) { response = resp; };
        if (agent) {
            service.handleAgentStream(req, capture);
        } else {
            service.handleStream(req, capture);
        }
        return response;
    };
    auto badRequest = [](const HttpResponsePtr& response) {
        check(response && response->statusCode() == k400BadRequest, "expected HTTP 400");
        const auto& body = *response->getJsonObject();
        check(body["code"] == 4002 && body["message"].isString() && body.isMember("data"),
              "invalid request did not use API envelope");
    };
    Json::Value body;
    body["session_id"] = 3;
    body["content"] = "question";
    badRequest(subscribe(body, "0"));
    badRequest(subscribe(body, "5"));
    body["user_message_id"] = 9;
    for (const auto* cursor : {"-1", "1x", "1.5", "18446744073709551616"}) {
        badRequest(subscribe(body, cursor));
    }
    for (const auto& field : {"session_id", "user_message_id", "doc_id", "top_k"}) {
        auto bad = body;
        bad[field] = 0;
        badRequest(subscribe(bad, ""));
    }
    body["top_k"] = 11;
    badRequest(subscribe(body, ""));
    ChatService(nullptr).createUserMessageAndSubmitChat(3, body, badRequest);
    body["top_k"] = 10;
    body["doc_ids"] = Json::Value(Json::arrayValue);
    badRequest(subscribe(body, ""));
    for (int i = 1; i <= 101; ++i) {
        body["doc_ids"].append(i);
    }
    badRequest(subscribe(body, ""));
    body["doc_ids"].resize(100);
    auto held = subscribe(body, "0");
    check(held->expiredTime() < 0, "a one-shot stream response must never be cached");
    check(held->getHeader("X-User-Message-ID") == "9", "stable subscription ID lost");
    check(subscribe(body, "7")->statusCode() == k429TooManyRequests, "stream limit bypassed");
    held.reset();
    check(subscribe(body, "7")->statusCode() == k200OK, "stream lease not released");
    Json::Value agent;
    agent["session_id"] = 3;
    agent["message"] = "question";
    check(gateway::agentRequestError(agent, false).empty(), "non-stream Agent request rejected");
    badRequest(subscribe(agent, "", true));
    badRequest(subscribe(agent, "1", true));
    agent["trace_id"] = "   ";
    badRequest(subscribe(agent, "", true));
    agent["trace_id"] = "run-42";
    check(subscribe(agent, "", true)->statusCode() == k200OK, "initial agent stream rejected");
    check(subscribe(agent, "1", true)->statusCode() == k200OK, "agent resume rejected");
    for (const bool value : {true, false}) {
        agent["stream"] = value;
        badRequest(subscribe(agent, "", true));
        check(!gateway::agentRequestError(agent, false).empty(), "accepted stream flag on JSON endpoint");
    }
    agent.removeMember("stream");
    agent["trace_id"] = std::string(129, 'a');
    badRequest(subscribe(agent, "", true));
}

void testTaskSubmission() {
    Json::Value data;
    data["task_id"] = "worker-id";
    data["db_task_id"] = 9;
    data["state"] = "PENDING";
    data["status_url"] = "/internal/tasks/worker-id";
    data["doc_id"] = 8;
    const auto response = gateway::apiSuccess(data);
    auto json = *response->getJsonObject();
    auto task = gateway::submittedTask(json);
    check(task && (*task)["status_url"] == "/v1/tasks/worker-id" && (*task)["doc_id"] == 8,
          "public task URL or associated metadata lost");
    check(!gateway::submittedTask(data), "accepted unwrapped task");
    auto incomplete = json;
    incomplete["data"].removeMember("task_id");
    check(!gateway::submittedTask(incomplete), "accepted incomplete task");
    for (const auto type : {Json::nullValue, Json::arrayValue, Json::stringValue, Json::intValue}) {
        auto invalid = json;
        invalid["data"] = Json::Value(type);
        check(!gateway::submittedTask(invalid), "accepted malformed task");
    }
    for (const auto badId : {"  ", "invalid/id", "invalid?key"}) {
        json["data"]["task_id"] = badId;
        check(!gateway::submittedTask(json), "accepted invalid task ID");
    }
    json["data"] = data;
    json["data"]["message_id"] = 5;
    json["code"] = 9000;
    check(!gateway::submittedTask(json), "accepted failed task");
    check(!gateway::createdMessageId(HttpResponse::newHttpJsonResponse(json)),
          "accepted message ID from failed response");
    const auto failure = gateway::apiError(k502BadGateway, "invalid task", 502, data);
    const auto rejected = [](const HttpResponsePtr& receipt) {
        return gateway::submissionRejected(receipt, "doc_id", 8);
    };
    check(!rejected(failure) && !rejected(response) && !rejected(nullptr),
          "uncertain submission considered rejected");
    Json::Value document;
    document["doc_id"] = 8;
    const auto refusal = gateway::apiError(k500InternalServerError, "record failed", 5007, document);
    Json::Value invalid;
    invalid["errors"] = Json::arrayValue;
    check(rejected(gateway::apiError(k422UnprocessableEntity, "invalid job", 4000, invalid)) && rejected(refusal),
          "explicit rejection was ignored");
    invalid["doc_id"] = 9;
    check(!gateway::submissionRejected(refusal, "doc_id", 9) &&
          !rejected(gateway::apiError(k422UnprocessableEntity, "invalid job", 4000, invalid)) &&
          !rejected(gateway::apiError(k500InternalServerError, "conflicting receipt", 5007, data)),
          "mismatched receipt permitted cleanup");
    check(!rejected(gateway::apiError(k408RequestTimeout, "timeout", 4000))
              && !rejected(gateway::apiError(k500InternalServerError, "unconfirmed"))
              && !rejected(gateway::apiError(k500InternalServerError, "enqueue failed", 5003))
              && !rejected(gateway::apiError(k400BadRequest, "enqueue failed", 5003)),
          "timeout or ambiguous queue failure considered rejected");
    check(gateway::unconfirmedTaskId(failure, "doc_id", 8) == "worker-id" &&
          !gateway::unconfirmedTaskId(failure, "doc_id", 9) &&
          !gateway::unconfirmedTaskId(failure, "message_id", 8),
          "unconfirmed receipt lost or trusted for the wrong entity");
    data["task_id"] = "../bad";
    check(!gateway::unconfirmedTaskId(gateway::apiError(k502BadGateway, "invalid", 502, data), "doc_id", 8),
          "unsafe task ID accepted on unconfirmed submission");
    check(failure->statusCode() == k502BadGateway && (*failure->getJsonObject())["data"]["doc_id"] == 8,
          "missing document ID for unconfirmed task");
}

#ifndef _WIN32
void testConfiguration() {
    unsetenv("GATEWAY_LISTEN_HOST");
    unsetenv("MYSQL_PASSWORD");
    unsetenv("GATEWAY_AUTH_ENABLED");
    setenv("GATEWAY_API_KEYS", "dev=abc123,raw-key", 1);
    const auto config = GatewayConfig::fromEnv();
    check(config.listen.address == "127.0.0.1" && config.mysql.password.empty(),
          "non-local gateway or built-in database password");
    check(config.security.authEnabled && config.security.apiKeys.at("abc123") == "dev" &&
          config.security.apiKeys.count("raw-key") == 1, "configured identities missing");
    setenv("GATEWAY_API_KEYS", "dev=", 1);
    const auto invalid = GatewaySecurityConfig::fromEnv();
    check(invalid.authEnabled && invalid.apiKeys.empty(), "invalid credentials disabled authentication");
}
#endif

void testErrors() {
    app().setCustomErrorHandler(gateway::frameworkError);
    const auto missing = HttpResponse::newNotFoundResponse();
    check(missing->statusCode() == k404NotFound && (*missing->getJsonObject())["code"] == 404,
          "framework 404 is not wrapped");
    auto bad = HttpResponse::newHttpResponse();
    bad->setBody("<html>error</html>");
    const auto mapped = gateway::forwardApiResponse(bad);
    check(mapped->statusCode() == k502BadGateway && mapped->getJsonObject()->isMember("data"),
          "non-JSON upstream body leaked");
    auto good = HttpResponse::newHttpResponse();
    good->setStatusCode(k422UnprocessableEntity);
    good->setContentTypeCode(CT_APPLICATION_JSON);
    good->setBody(R"({"code":4000,"message":"validation failed","data":{"errors":[]}})");
    const auto preserved = gateway::forwardApiResponse(good);
    check(preserved->statusCode() == good->statusCode() && preserved->body() == good->body(),
          "valid upstream error was rewritten");
}

#ifndef _WIN32
void testUploads() {
    namespace fs = std::filesystem;
    const auto dir = fs::temp_directory_path() / ("gateway-upload-test-" + utils::getUuid());
    check(fs::create_directory(dir), "cannot create private test directory");
    check(setenv("UPLOAD_DIR", dir.c_str(), 1) == 0, "cannot isolate the upload directory");
    check(setenv("MAX_DOCUMENT_SIZE_BYTES", "1024", 1) == 0, "cannot set test upload size");

    // Only this short-lived test process gets a one-byte file limit. A small
    // buffered write succeeds initially but flushing at close must fail.
    struct rlimit limit {};
    check(getrlimit(RLIMIT_FSIZE, &limit) == 0, "cannot read test file limit");
    limit.rlim_cur = 1;
    check(std::signal(SIGXFSZ, SIG_IGN) != SIG_ERR && setrlimit(RLIMIT_FSIZE, &limit) == 0,
          "cannot simulate a partial upload");

    const auto upload = [](const char* userId) {
        auto req = HttpRequest::newHttpRequest();
        req->setMethod(Post);
        req->addHeader("content-type", "multipart/form-data; boundary=test-boundary");
        std::string body;
        if (userId) {
            body += "--test-boundary\r\nContent-Disposition: form-data; name=\"user_id\"\r\n\r\n";
            body += userId;
            body += "\r\n";
        }
        body += "--test-boundary\r\nContent-Disposition: form-data; name=\"file\"; "
                "filename=\"check.md\"\r\n\r\nsample\r\n--test-boundary--\r\n";
        req->setBody(std::move(body));
        HttpResponsePtr response;
        DocumentService(nullptr).uploadAndSubmit(req, [&](const auto& result) { response = result; });
        return response;
    };
    for (const auto* userId : {"", "0", "-2", "1x", "1.5", "bad", "9223372036854775808"}) {
        const auto response = upload(userId);
        check(response->statusCode() == k400BadRequest &&
              (*response->getJsonObject())["message"] == "user_id must be a positive integer",
              "invalid upload user must not fall back to user 1");
    }
    for (const char* userId : std::vector<const char*>{nullptr, "3"}) {
        const auto response = upload(userId);
        check(response->statusCode() == k500InternalServerError &&
              (*response->getJsonObject())["message"] == "failed to save file",
              "failed write should stop before inserting a document");
        check(fs::is_empty(dir), "partial upload not cleaned up");
    }
    fs::remove(dir);
}
#endif

void testHttp(const std::string& baseUrl) {
    auto request = [&](const std::string& path, const std::string& cursor, bool metrics = true) {
        GatewaySseProxyConfig config;
        config.emitGatewayMetrics = metrics;
        config.upstreamIdleTimeoutSeconds = 2;
        PythonSSEClient client(baseUrl, config);
        std::vector<std::string> events;
        SseRelay relay(SseRelay::parseId(cursor), [&](const std::string& event) {
            events.push_back(event);
            return true;
        });
        client.postStream(
            path, Json::Value(Json::objectValue),
            [&](const std::string& chunk) { return relay.push(chunk); },
            [&](bool ok, long status, const std::string& message) { relay.finish(ok, status, message); },
            cursor
        );
        return events;
    };

    auto events = request("/stream", "");
    check(events.size() == 3, "initial stream should contain metrics and two events");
    payload(events[0], 0, "gateway_metrics");
    payload(events[1], 1, "delta");
    payload(events[2], 2, "done");
    check(request("/stream", "", false).size() == 2, "cannot disable gateway metrics");
    for (const auto* cursor : {"0", "7"}) {
        events = request("/stream", cursor);
        check(events.size() == 2, "resume repeated gateway metrics");
        payload(events.front(), std::stoi(cursor) + 1, "delta");
        payload(events.back(), std::stoi(cursor) + 2, "done");
    }
    events = request("/expired", "5");
    check(events.size() == 1 && payload(events.front(), 6, "error")["code"] == 6004,
          "upstream expired state must be preserved");
    events = request("/broken", "5");
    check(events.size() == 2, "truncated frame must be dropped");
    payload(events.front(), 6, "delta");
    payload(events.back(), 7, "error");
    for (const auto* path : {"/http-error", "/wrong-content", "/redirect"}) {
        events = request(path, "13");
        check(events.size() == 1 && events.front().find("private") == std::string::npos,
              "non-SSE response leaked");
        const auto error = payload(events.front(), 14, "error");
        check(error["code"] == (std::string(path) == "/wrong-content" ?
              "UPSTREAM_STREAM_ERROR" : "UPSTREAM_HTTP_ERROR"), "unexpected proxy error");
    }
}

void runGateway(const std::string& upstream, int databasePort) {
    // Exercise production routes with isolated loopback dependencies.
    GatewayConfig config;
    config.security.rateLimitEnabled = false;
    config.pythonInternalBaseUrl = upstream;
    config.mysql.port = config.redis.port = databasePort;
    auto settings = config.toDrogonConfigJson();
    settings.removeMember("listeners");
    settings.removeMember("log");
    app().loadConfigJson(settings);
    gateway::registerRoutes(config);
    std::thread stop;
    app().setThreadNum(1).addListener("127.0.0.1", 0);
    app().registerBeginningAdvice([&stop]() {
        std::cout << "READY " << app().getListeners().at(0).toPort() << std::endl;
        stop = std::thread([] {
            std::cin.get();
            app().quit();
        });
    });
    app().run();
    stop.join();
}
}  // namespace

int main(int argc, char* argv[]) {
    try {
        if (argc == 4 && std::string(argv[1]) == "--gateway") {
            runGateway(argv[2], std::stoi(argv[3]));
            return 0;
        }
#ifndef _WIN32
        if (argc == 2 && std::string(argv[1]) == "--uploads") {
            testUploads();
            return 0;
        }
#endif
        if (argc == 2) {
            testHttp(argv[1]);
            return 0;
        }
        testRelay();
        testRequests();
        testTaskSubmission();
        testErrors();
#ifndef _WIN32
        testConfiguration();
#endif
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
