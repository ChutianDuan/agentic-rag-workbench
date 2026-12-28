export interface UploadDocumentResponse {
  doc_id: number;
  filename: string;
  task_id: string;
  db_task_id: number;
  state: string;
  status_url: string;
  source_url?: string;
  final_url?: string;
  title?: string;
}

export interface DeletedDocumentResponse {
  doc_id: number;
  deleted: boolean;
  deleted_files: string[];
  deleted_documents: number;
  deleted_indexes: number;
  deleted_chunks: number;
  deleted_citations: number;
}

export interface DocumentDetail {
  doc_id: number;
  user_id: number;
  filename: string;
  mime: string;
  size_bytes: number;
  status: string;
  index_status: string;
  storage_path: string;
  error_message?: string | null;
  created_at: string;
  updated_at?: string | null;
}

export interface DocumentListItem extends DocumentDetail {
  chunks: number | null;
  vectorized: boolean;
}

export interface DocumentListResponse {
  items: DocumentListItem[];
}
