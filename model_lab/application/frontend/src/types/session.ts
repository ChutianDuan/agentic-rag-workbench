export interface Session {
  session_id: number;
  user_id: number;
  title: string;
  message_count?: number;
  created_at: string;
  updated_at?: string;
}

export interface MessageListData {
  session_id: number;
  items: import("./message").ChatMessage[];
}

export interface ChatSubmitData {
  message_id: number;
  task_id: string;
  db_task_id: number;
  state: string;
  status_url: string;
}
