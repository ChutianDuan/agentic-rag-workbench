#include "PythonSSEClient.h"

#include <curl/curl.h>

#include <algorithm>
#include <cctype>
#include <chrono>
#include <memory>
#include <mutex>
#include <sstream>
#include <string>
#include <utility>

namespace {
using Clock = std::chrono::steady_clock;

struct CurlWriteContext {
    // 每次上游连接的状态；接收 HTTP 头后才能决定正文是否可以作为 SSE 转发。
    PythonSSEClient::ChunkCallback onChunk;
    Clock::time_point startedAt{Clock::now()};
    long responseCode{0};
    bool isEventStream{false};
    bool seenFirstByte{false};
    bool cancelled{false};
    bool emitGatewayMetrics{true};
    const char* localError{nullptr};
};

long long elapsedMs(Clock::time_point startedAt) {
    return std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now() - startedAt).count();
}

std::string buildGatewayMetricsEvent(long long ttftMs) {
    Json::Value payload(Json::objectValue);
    payload["type"] = "gateway_metrics";
    payload["event_id"] = 0;
    payload["ttft_ms"] = Json::Int64(ttftMs < 0 ? 0 : ttftMs);

    Json::StreamWriterBuilder builder;
    builder["indentation"] = "";
    return "id: 0\nevent: gateway_metrics\ndata: " + Json::writeString(builder, payload) + "\n\n";
}

bool sendChunk(CurlWriteContext* ctx, const std::string& chunk) {
    if (!ctx->onChunk) {
        ctx->localError = "missing onChunk callback";
        ctx->cancelled = true;
        return false;
    }

    const bool ok = ctx->onChunk(chunk);
    if (!ok) {
        ctx->localError = "downstream stream closed";
        ctx->cancelled = true;
        return false;
    }
    return true;
}

size_t writeCallback(char* ptr, size_t size, size_t nmemb, void* userdata) noexcept try {
    const size_t total = size * nmemb;
    if (total == 0 || userdata == nullptr) {
        return 0;
    }

    auto* ctx = static_cast<CurlWriteContext*>(userdata);
    if (ctx->responseCode != 200 || !ctx->isEventStream) {
        // Never mix HTML, redirects or JSON error bodies into the event stream.
        return 0;
    }

    if (!ctx->seenFirstByte) {
        ctx->seenFirstByte = true;
        if (ctx->emitGatewayMetrics) {
            const auto metrics = buildGatewayMetricsEvent(elapsedMs(ctx->startedAt));
            if (!sendChunk(ctx, metrics)) {
                return 0;
            }
        }
    }

    if (!sendChunk(ctx, std::string(ptr, total))) {
        // 结束已无订阅者的网关代理连接；这不会取消 Python 已经启动的独立生成。
        return 0;
    }

    return total;
} catch (...) {
    static_cast<CurlWriteContext*>(userdata)->localError = "failed to process upstream stream";
    return 0;
}

int progressCallback(void* userdata, curl_off_t, curl_off_t, curl_off_t, curl_off_t) {
    auto* ctx = static_cast<CurlWriteContext*>(userdata);
    return ctx && ctx->cancelled ? 1 : 0;
}

size_t headerCallback(char* ptr, size_t size, size_t nmemb, void* userdata) noexcept try {
    const size_t total = size * nmemb;
    if (total == 0 || userdata == nullptr) {
        return total;
    }

    auto* ctx = static_cast<CurlWriteContext*>(userdata);
    std::string header(ptr, total);
    if (header.rfind("HTTP/", 0) == 0) {
        std::istringstream stream(header);
        std::string httpVersion;
        long code = 0;
        stream >> httpVersion >> code;
        if (code > 0) {
            ctx->responseCode = code;
            ctx->isEventStream = false;
        }
    } else {
        std::transform(header.begin(), header.end(), header.begin(),
                       [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
        if (header.rfind("content-type:", 0) == 0) {
            const auto start = header.find_first_not_of(" \t", 13);
            const auto end = header.find_first_of(" \t;\r\n", start);
            ctx->isEventStream = start != std::string::npos &&
                header.compare(start, end - start, "text/event-stream") == 0;
        }
    }
    return total;
} catch (...) {
    static_cast<CurlWriteContext*>(userdata)->localError = "failed to process upstream headers";
    return 0;
}

void ensureCurlGlobalInit() {
    static std::once_flag once;
    std::call_once(once, []() {
        curl_global_init(CURL_GLOBAL_DEFAULT);
    });
}

std::string curlErrorMessage(CURLcode rc) {
    switch (rc) {
        case CURLE_OPERATION_TIMEDOUT:
            return "upstream stream timed out";
        case CURLE_COULDNT_CONNECT:
        case CURLE_COULDNT_RESOLVE_HOST:
        case CURLE_COULDNT_RESOLVE_PROXY:
            return std::string("upstream connection failed: ") + curl_easy_strerror(rc);
        case CURLE_ABORTED_BY_CALLBACK:
        case CURLE_WRITE_ERROR:
            return "downstream stream closed";
        default:
            return curl_easy_strerror(rc);
    }
}
}  // namespace

PythonSSEClient::PythonSSEClient(std::string baseUrl, GatewaySseProxyConfig config)
    : baseUrl_(std::move(baseUrl)),
      config_(config) {}

std::string PythonSSEClient::joinUrl(const std::string& baseUrl, const std::string& path) {
    if (baseUrl.empty()) {
        return path;
    }
    if (path.empty()) {
        return baseUrl;
    }

    const bool baseEndsWithSlash = baseUrl.back() == '/';
    const bool pathStartsWithSlash = path.front() == '/';

    if (baseEndsWithSlash && pathStartsWithSlash) {
        return baseUrl + path.substr(1);
    }
    if (!baseEndsWithSlash && !pathStartsWithSlash) {
        return baseUrl + "/" + path;
    }
    return baseUrl + path;
}

std::string PythonSSEClient::jsonToString(const Json::Value& value) {
    Json::StreamWriterBuilder builder;
    builder["indentation"] = "";
    return Json::writeString(builder, value);
}

void PythonSSEClient::postStream(
    const std::string& path,
    const Json::Value& body,
    const ChunkCallback& onChunk,
    const FinishCallback& onFinish,
    const std::string& lastEventId
) const {
    // 此方法在代理线程中同步消费 curl 数据，chunk 回调只负责转发，不解析业务事件。
    ensureCurlGlobalInit();

    const std::string url = joinUrl(baseUrl_, path);
    const std::string bodyStr = jsonToString(body);

    std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> handle(curl_easy_init(), curl_easy_cleanup);
    CURL* curl = handle.get();
    if (!curl) {
        if (onFinish) {
            onFinish(false, 0, "curl_easy_init failed");
        }
        return;
    }

    std::unique_ptr<curl_slist, decltype(&curl_slist_free_all)> headers(nullptr, curl_slist_free_all);
    auto addHeader = [&headers](const std::string& value) {
        auto* list = curl_slist_append(headers.get(), value.c_str());
        if (!list) {
            throw std::bad_alloc();
        }
        headers.release();
        headers.reset(list);
    };
    addHeader("Content-Type: application/json");
    addHeader("Accept: text/event-stream");
    addHeader("Cache-Control: no-cache");
    if (!lastEventId.empty()) {
        addHeader("Last-Event-ID: " + lastEventId);
    }

    CurlWriteContext writeCtx{onChunk};
    writeCtx.emitGatewayMetrics = config_.emitGatewayMetrics && lastEventId.empty();

    curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers.get());
    curl_easy_setopt(curl, CURLOPT_POST, 1L);
    curl_easy_setopt(curl, CURLOPT_NOPROXY, "*");
    curl_easy_setopt(curl, CURLOPT_PROXY, "");
    curl_easy_setopt(curl, CURLOPT_POSTFIELDS, bodyStr.c_str());
    curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE, static_cast<long>(bodyStr.size()));

    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, writeCallback);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &writeCtx);
    curl_easy_setopt(curl, CURLOPT_HEADERFUNCTION, headerCallback);
    curl_easy_setopt(curl, CURLOPT_HEADERDATA, &writeCtx);
    curl_easy_setopt(curl, CURLOPT_XFERINFOFUNCTION, progressCallback);
    curl_easy_setopt(curl, CURLOPT_XFERINFODATA, &writeCtx);
    curl_easy_setopt(curl, CURLOPT_NOPROGRESS, 0L);
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_TCP_NODELAY, 1L);

    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, config_.connectTimeoutSeconds);
    // 不限制生成总时长，改用低速/空闲超时检测失去响应的上游连接。
    curl_easy_setopt(curl, CURLOPT_TIMEOUT, 0L);
    curl_easy_setopt(curl, CURLOPT_LOW_SPEED_LIMIT, config_.upstreamLowSpeedLimitBytesPerSecond);
    curl_easy_setopt(curl, CURLOPT_LOW_SPEED_TIME, config_.upstreamIdleTimeoutSeconds);
    curl_easy_setopt(curl, CURLOPT_BUFFERSIZE, config_.curlBufferSizeBytes);

    CURLcode rc = curl_easy_perform(curl);

    long httpCode = 0;
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &httpCode);

    std::string errorMessage;
    bool ok = true;

    if (httpCode > 0 && httpCode != 200) {
        ok = false;
        errorMessage = "upstream http error: " + std::to_string(httpCode);
    } else if (httpCode == 200 && !writeCtx.isEventStream) {
        ok = false;
        errorMessage = "upstream did not return text/event-stream";
    } else if (rc != CURLE_OK) {
        ok = false;
        errorMessage = writeCtx.localError ? writeCtx.localError : curlErrorMessage(rc);
    }

    if (onFinish) {
        onFinish(ok, httpCode, errorMessage);
    }
}
