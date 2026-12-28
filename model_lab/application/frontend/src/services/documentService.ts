import { DOCUMENT_LIST_LIMIT } from "../app/appConfig";
import { requestEnvelope, type Gateway } from "./apiClient";
import type {
  DocumentDetail, DocumentListItem, DocumentListResponse, DeletedDocumentResponse, UploadDocumentResponse,
} from "../types/document";

export function uploadDocument(gateway: Gateway, userId: number, source: File | string) {
  if (typeof source === "string") {
    return requestEnvelope<UploadDocumentResponse>(gateway, "/v1/documents/web", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user_id: userId, url: source }),
    });
  }
  const body = new FormData();
  body.append("user_id", String(userId));
  body.append("file", source);
  return requestEnvelope<UploadDocumentResponse>(gateway, "/v1/documents", { method: "POST", body });
}

export function deleteDocument(gateway: Gateway, docId: number) {
  return requestEnvelope<DeletedDocumentResponse>(gateway, `/v1/documents/${docId}`, { method: "DELETE" });
}

export function getDocumentDetail(gateway: Gateway, docId: number) {
  return requestEnvelope<DocumentDetail>(gateway, `/v1/documents/${docId}`);
}

export async function listDocuments(gateway: Gateway, userId: number): Promise<DocumentListItem[]> {
  const data = await requestEnvelope<DocumentListResponse>(gateway, `/v1/documents?limit=${DOCUMENT_LIST_LIMIT}&user_id=${userId}`);
  return data.items;
}
