#include "DocumentHandler.h"

#include <algorithm>
#include <cctype>
#include <charconv>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <drogon/drogon.h>
#include <drogon/utils/Utilities.h>

#include <filesystem>
#include <memory>
#include <random>
#include <sstream>
#include <string>

#include "common/ApiResponse.h"
#include "common/ErrorMapper.h"

using namespace drogon;

namespace fs = std::filesystem;

namespace {
std::string fileExtension(std::string name) {
    auto pos = name.rfind('.');
    if (pos == std::string::npos) {
        return "";
    }

    auto ext = name.substr(pos + 1);
    std::transform(ext.begin(), ext.end(), ext.begin(), [](unsigned char ch) {
        return static_cast<char>(std::tolower(ch));
    });
    return ext;
}

bool isSupportedTextExtension(const std::string& ext) {
    return ext == "md" || ext == "txt" || ext == "json"
        || ext == "csv" || ext == "pdf" || ext == "docx"
        || ext == "xlsx";
}

std::string supportedDocumentTypesText() {
    return ".md, .txt, .json, .csv, .pdf, .docx, .xlsx";
}

std::string buildUniqueSuffix() {
    const auto now = std::chrono::high_resolution_clock::now().time_since_epoch().count();
    std::random_device rd;
    std::mt19937_64 gen(rd());
    std::uniform_int_distribution<unsigned long long> dist;

    std::ostringstream oss;
    oss << std::hex << now << dist(gen);
    return oss.str();
}

fs::path getRepoRoot() {
    if (const char* envRepoRoot = std::getenv("REPO_ROOT"); envRepoRoot && envRepoRoot[0] != '\0') {
        return fs::path(envRepoRoot);
    }

    return fs::current_path();
}

fs::path getUploadDir() {
    const char* envUploadDir = std::getenv("UPLOAD_DIR");
    fs::path uploadDir = (envUploadDir && envUploadDir[0] != '\0')
        ? fs::path(envUploadDir)
        : fs::path("./data/uploads");

    if (uploadDir.is_relative()) {
        uploadDir = getRepoRoot() / uploadDir;
    }

    return uploadDir.lexically_normal();
}

long long maxDocumentSizeBytes() {
    const char* envValue = std::getenv("MAX_DOCUMENT_SIZE_BYTES");
    if (!envValue || envValue[0] == '\0') {
        return 100LL * 1024LL * 1024LL;
    }

    try {
        const auto parsed = std::stoll(envValue);
        return parsed > 0 ? parsed : 100LL * 1024LL * 1024LL;
    } catch (...) {
        return 100LL * 1024LL * 1024LL;
    }
}

bool tryDeleteFile(const std::string& storagePath) {
    std::error_code error;
    fs::remove(storagePath, error);
    return !error;
}

}  // namespace

DocumentService::DocumentService(std::shared_ptr<PythonApiClient> pythonClient)
    : pythonClient_(std::move(pythonClient)) {}

std::string DocumentService::sanitizeFileName(const std::string& name) {
    std::string out = name;
    for (auto& ch : out) {
        if (ch == '/' || ch == '\\' || ch == ':' || ch == '*' ||
            ch == '?' || ch == '"' || ch == '<' || ch == '>' || ch == '|') {
            ch = '_';
        }
    }
    if (out.empty()) {
        out = "upload.bin";
    }
    return out;
}

std::string DocumentService::buildStoredFileName(
    long long userId,
    const std::string& originalName,
    const std::string& sha256
) {
    const auto clean = sanitizeFileName(originalName);
    const auto ext = fs::path(clean).extension().string();
    const auto shaPrefix = sha256.substr(0, std::min<size_t>(sha256.size(), 16));
    return std::to_string(userId) + "_" + shaPrefix + "_" + buildUniqueSuffix() + ext;
}

std::string DocumentService::guessMime(const HttpFile& file) {
    const auto ext = fileExtension(file.getFileName());
    if (ext.empty()) {
        return "application/octet-stream";
    }

    if (ext == "md") return "text/markdown";
    if (ext == "txt") return "text/plain";
    if (ext == "json") return "application/json";
    if (ext == "csv") return "text/csv";
    if (ext == "pdf") return "application/pdf";
    if (ext == "docx") {
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
    }
    if (ext == "xlsx") {
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
    }
    return "application/octet-stream";
}

// 文件上传链路：Gateway 校验并落盘 -> 写入 documents -> 调用 Python 提交异步入库任务。
void DocumentService::uploadAndSubmit(
    const HttpRequestPtr& req,
    std::function<void(const HttpResponsePtr&)>&& callback
) const {
    MultiPartParser parser;
    if (parser.parse(req) != 0) {
        callback(gateway::apiError(k400BadRequest, "invalid multipart form data"));
        return;
    }

    const auto& files = parser.getFiles();
    if (files.size() != 1) {
        callback(gateway::apiError(k400BadRequest, "exactly one file is required"));
        return;
    }

    const auto& file = files[0];
    long long userId = 1;
    const auto& params = parser.getParameters();
    if (const auto it = params.find("user_id"); it != params.end()) {
        const auto& value = it->second;
        const auto end = value.data() + value.size();
        const auto parsed = std::from_chars(value.data(), end, userId);
        if (parsed.ec != std::errc() || parsed.ptr != end || userId <= 0) {
            callback(gateway::apiError(k400BadRequest, "user_id must be a positive integer"));
            return;
        }
    }

    const std::string originalName = sanitizeFileName(file.getFileName());
    const std::string ext = fileExtension(originalName);
    if (!isSupportedTextExtension(ext)) {
        callback(gateway::apiError(k400BadRequest,
            "unsupported file type; currently supported: " + supportedDocumentTypesText()));
        return;
    }
    const auto content = file.fileContent();
    const auto sizeBytes = static_cast<long long>(content.size());
    const auto maxSizeBytes = maxDocumentSizeBytes();
    if (sizeBytes > maxSizeBytes) {
        Json::Value json;
        json["code"] = 400;
        json["message"] = "upload file is too large";
        json["data"]["max_document_size_bytes"] = Json::Int64(maxSizeBytes);
        auto resp = HttpResponse::newHttpJsonResponse(json);
        resp->setStatusCode(k400BadRequest);
        callback(resp);
        return;
    }

    const auto uploadDir = getUploadDir();
    std::error_code directoryError;
    fs::create_directories(uploadDir, directoryError);
    if (directoryError) {
        callback(gateway::apiError(k500InternalServerError, "failed to create upload dir"));
        return;
    }
    const std::string mime = guessMime(file);
    const std::string sha256 = utils::getSha256(content.data(), content.size());
    const std::string storedName = buildStoredFileName(userId, originalName, sha256);
    const fs::path uploadFile = uploadDir / storedName;
    const std::string storagePath = uploadFile.string();
    const auto relative = uploadFile.lexically_relative(getRepoRoot().lexically_normal());
    const auto recordPath = relative.empty() || *relative.begin() == ".." ? storagePath : relative.string();

    // Exclusive creation protects existing files. Buffered writes can fail only at close.
    std::unique_ptr<std::FILE, decltype(&std::fclose)> output(
        std::fopen(storagePath.c_str(), "wbx"), std::fclose);
    if (!output) {
        callback(gateway::apiError(k500InternalServerError, "failed to create upload file"));
        return;
    }
    const auto written = std::fwrite(content.data(), 1, content.size(), output.get());
    const bool complete = written == content.size() && !std::ferror(output.get());
    const int closed = std::fclose(output.release());
    if (!complete || closed != 0) {
        tryDeleteFile(storagePath);
        callback(gateway::apiError(k500InternalServerError, "failed to save file"));
        return;
    }

    auto sharedCallback =
        std::make_shared<std::function<void(const HttpResponsePtr&)>>(std::move(callback));
    auto dbClient = app().getDbClient("default");
    dbClient->execSqlAsync(
        R"(
            INSERT INTO documents (
                user_id, filename, mime, sha256, size_bytes, storage_path, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        )",
        [this, dbClient, sharedCallback, originalName, storagePath]
        (const drogon::orm::Result& r) mutable {
            const auto docId = static_cast<long long>(r.insertId());
            if (docId <= 0) {
                (*sharedCallback)(gateway::apiError(k500InternalServerError, "missing inserted document ID"));
                return;
            }

            Json::Value body;
            body["doc_id"] = Json::Int64(docId);
            pythonClient_->forwardJsonPost(
                "/internal/jobs/ingest", body,
                [dbClient, sharedCallback, docId, originalName, storagePath](const HttpResponsePtr& response) {
                    const auto& json = response->getJsonObject();
                    auto task = response->statusCode() == k200OK && json
                        ? gateway::submittedTask(*json) : std::nullopt;
                    if (task) {
                        (*task)["doc_id"] = Json::Int64(docId);
                        (*task)["filename"] = originalName;
                        (*sharedCallback)(gateway::apiSuccess(std::move(*task)));
                        return;
                    }
                    auto report = [sharedCallback, docId](const std::string& error, bool rolledBack,
                                                         const std::optional<std::string>& taskId = std::nullopt) {
                        Json::Value details;
                        details["doc_id"] = Json::Int64(docId);
                        details["rolled_back"] = rolledBack;
                        if (taskId) details["task_id"] = *taskId;
                        (*sharedCallback)(gateway::apiError(k502BadGateway, error, 502, std::move(details)));
                    };
                    if (!gateway::submissionRejected(response, "doc_id", docId)) {
                        report("ingest submission unconfirmed; check the task list", false,
                               gateway::unconfirmedTaskId(response, "doc_id", docId));
                        return;
                    }
                    // An explicit rejection permits cleanup. Keep the file if the database delete fails.
                    dbClient->execSqlAsync(
                        "DELETE FROM documents WHERE id=?",
                        [report, storagePath](const drogon::orm::Result&) {
                            report("ingest submission rejected", tryDeleteFile(storagePath));
                        },
                        [report](const drogon::orm::DrogonDbException&) {
                            report("ingest submission rejected; document cleanup failed", false);
                        },
                        docId
                    );
                }
            );
        },
        [sharedCallback, storagePath](const drogon::orm::DrogonDbException& e) {
            tryDeleteFile(storagePath);
            const bool duplicate = std::string(e.base().what()).find("Duplicate entry") != std::string::npos;
            (*sharedCallback)(gateway::apiError(
                duplicate ? k409Conflict : k500InternalServerError,
                duplicate ? "document already exists for this user" : "failed to store document metadata"));
        },
        userId,
        originalName,
        mime,
        sha256,
        sizeBytes,
        recordPath,
        "uploaded"
    );
}
