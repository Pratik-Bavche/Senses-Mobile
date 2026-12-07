export type ConnectionState = 'disconnected' | 'connecting' | 'connected';

export type MessageStatus = 'sending' | 'acknowledged' | 'failed';

export interface PairingSession {
  backendUrl: string;
  pairId: string;
  laptopId: string;
  laptopName: string;
  mobileId: string;
  accessToken: string;
  refreshToken: string;
  tokenExpiresAt: number;
}

export interface ChatEntry {
  id: string;
  text: string;
  sentAt: string;
  status: MessageStatus;
  ackDetail?: string;
  ackTimestamp?: string;
  errorMessage?: string;
}

export interface ServerAuthenticatedFrame {
  type: 'authenticated';
  role: 'mobile';
  device_id: string;
  pair_id: string;
  laptop_id: string;
  expires_at: number;
}

export interface ServerLaptopStatusFrame {
  type: 'laptop_status';
  online: boolean;
  laptop_id: string;
  laptop_name: string;
}

export interface ServerAckFrame {
  type: 'ack';
  message_id: string;
  status: 'received';
  detail: string;
  timestamp: string;
  laptop_id: string;
}

export interface ServerErrorFrame {
  type: 'error';
  code: string;
  message: string;
  message_id?: string;
}

export interface ServerPongFrame {
  type: 'pong';
}

export type ServerFrame =
  | ServerAuthenticatedFrame
  | ServerLaptopStatusFrame
  | ServerAckFrame
  | ServerErrorFrame
  | ServerPongFrame;
